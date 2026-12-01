"""参数矩阵与两阶段批量回测框架。

为什么不是直接铺满笛卡尔积：
    SimConfig 有 50+ 个参数, 每个给 3~5 个候选值就是 3^20 量级的组合, 既跑不动也没有统计意义。
    这里用两阶段把"找方向"和"定参数"分开:

    阶段一 粗扫 (one-at-a-time):
        以 baseline 为锚, 每次只动一个参数, 其余保持不变。
        N 个参数 × 平均 K 个候选 = O(N·K) 次回测, 用来筛出"真正起作用"的少数参数。

    阶段二 细扫 (local interaction):
        只在粗扫里影响最大的 top-k 参数上, 取其最优值及左右邻居做小规模笛卡尔积,
        并设 max_combos 硬上限。用来捕捉参数间的交互, 而不是重新铺满网格。

并行口径:
    任务单元 = (参数组合, 数据分片)。数据分片按交易日切(见 prepare_shards),
    所有任务展平后由一个进程池统一调度; 逐笔事件通过 initializer 注入, 每个进程只反序列化一次。

结果口径:
    不只看总收益, 同时落盘均值/波动/最差日/胜日率/类 Sharpe, 防止挑到"单日暴利其余皆亏"的参数。
    每个组合的 config 做 hash 写进 meta.json, 保证可复现; 已完成的组合可断点续跑。

本模块不改动任何主分配/撮合逻辑, 只是把既有 run_backtest 按参数矩阵重新调度。
"""
from __future__ import annotations

import glob
import hashlib
import itertools
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any

import pandas as pd

from .core import SimConfig
from .data import normalize, read_file, read_trade_file, normalize_trades

BASELINE_ID = "baseline"
_VERSION = "matrix-1.0"

# 进程池全局: 逐笔事件只反序列化一次
_G: dict[str, Any] = {}


# --------------------------------------------------------------------------- #
# 矩阵定义
# --------------------------------------------------------------------------- #
@dataclass
class ParamDef:
    """一个待扫描参数的候选集。

    name:  SimConfig 字段名
    values: 候选值列表(至少 2 个)
    group: 分组标签, 便于阅读(如 matching / queue / alloc / latency)
    stage: coarse / fine / both —— 是否参与粗扫、是否参与细扫
    label: 展示用别名
    """
    name: str
    values: list[Any]
    group: str = "matching"
    stage: str = "both"
    label: str = ""

    def __post_init__(self):
        if self.stage not in ("coarse", "fine", "both"):
            raise ValueError(f"{self.name}: stage 必须是 coarse/fine/both")
        if len(self.values) < 2:
            raise ValueError(f"{self.name}: 至少需要 2 个候选值")


@dataclass
class MatrixSpec:
    """一次参数矩阵实验的完整定义。

    base_cfg:             baseline 配置(SimConfig.asdict() 的子集即可)
    params:               待扫描参数
    data:                 行情分片路径(目录 / glob / 文件列表), 建议用 prepare_shards 按日切好
    strategy:             "module:Class" 或策略类
    objective:            leaderboard 排序指标, 取 aggregate 输出的列名
    objective_direction:  max / min
    fine_top_k:           细扫选几个参数
    max_combos:           细扫组合数硬上限(粗扫 OAT 不受此限制, 由参数个数自然约束)
    min_days:             少于该交易日数的分片组合不参与排名(避免噪声)
    """
    name: str
    base_cfg: dict[str, Any]
    params: list[ParamDef]
    data: str | list[str]
    strategy: str = "simple_mm:SimpleMM"
    strategy_params: dict[str, Any] = field(default_factory=dict)
    colmap: dict | None = None
    instruments: list[str] | None = None
    spec_overrides: dict | None = None
    rule_overrides: dict | None = None
    trade_data: str | list[str] | None = None
    trade_colmap: dict | None = None
    objective: str = "pnl_per_lot"
    objective_direction: str = "max"
    fine_top_k: int = 3
    max_combos: int = 120
    min_days: int = 2

    def __post_init__(self):
        if self.objective_direction not in ("max", "min"):
            raise ValueError("objective_direction 必须是 max 或 min")
        if self.fine_top_k < 1 or self.max_combos < 1:
            raise ValueError("fine_top_k / max_combos 必须为正整数")
        names = [p.name for p in self.params]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"重复的参数定义: {dup}")
        base_fields = {f.name for f in fields(SimConfig)}
        unknown = [n for n in names if n not in base_fields]
        if unknown:
            raise ValueError(f"SimConfig 不存在的字段: {unknown}")
        unknown_base = [k for k in self.base_cfg if k not in base_fields]
        if unknown_base:
            raise ValueError(f"base_cfg 含未知字段: {unknown_base}")


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _slug(v: Any) -> str:
    s = str(v)
    s = re.sub(r"[^\w.+=-]+", "_", s).strip("_")
    return s[:40] or "v"


def _combo_id(param_name: str, value: Any) -> str:
    return f"{param_name}={_slug(value)}"


def _value_key(v: Any) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def _cfg_hash(cfg_dict: dict) -> str:
    blob = json.dumps(cfg_dict, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def _resolve_files(data: str | list[str]) -> list[str]:
    if isinstance(data, (list, tuple)):
        files = [str(x) for x in data]
    elif os.path.isdir(data):
        files = glob.glob(os.path.join(data, "*"))
    else:
        files = glob.glob(str(data))
    files = [f for f in files
             if f.lower().endswith((".csv", ".parquet", ".pq", ".xlsx", ".xls"))
             and not os.path.basename(f).startswith("~$")]
    return sorted(files)


def _load_trade_events(spec: MatrixSpec) -> list:
    if spec.trade_data is None:
        return []
    paths = _resolve_files(spec.trade_data)
    events: list = []
    for p in paths:
        events.extend(normalize_trades(
            read_trade_file(p), spec.trade_colmap,
            price_scale=SimConfig(**spec.base_cfg).stock_price_scale,
            time_shift_ms=SimConfig(**spec.base_cfg).stock_time_shift_ms))
    return events


# --------------------------------------------------------------------------- #
# 网格构造: 两阶段, 不铺满笛卡尔积
# --------------------------------------------------------------------------- #
def build_coarse_grid(spec: MatrixSpec) -> list[tuple[str, dict, str, str]]:
    """返回 [(combo_id, overrides, 参数名/BASELINE_ID, 分组标签), ...]。

    粗扫 = 单参数敏感性(OAT): baseline + 每个参数的每个候选值, 其它参数保持在 baseline。
    """
    combos: list[tuple[str, dict, str, str]] = [
        (BASELINE_ID, {}, BASELINE_ID, "baseline")
    ]
    seen = {_value_key({})}
    for p in spec.params:
        if p.stage not in ("coarse", "both"):
            continue
        for v in p.values:
            ov = {p.name: v}
            k = _value_key(ov)
            if k in seen:
                continue
            seen.add(k)
            combos.append((_combo_id(p.name, v), ov, p.name, p.group))
    return combos


def _neighbor_values(values: list[Any], best: Any) -> list[Any]:
    """取最优值及其在候选序列中的左右邻居, 最多 3 个值。"""
    keys = [_value_key(v) for v in values]
    bk = _value_key(best)
    if bk not in keys:
        return [best]
    i = keys.index(bk)
    idx = sorted({max(0, i - 1), i, min(len(values) - 1, i + 1)})
    return [values[j] for j in idx]


def build_fine_grid(spec: MatrixSpec, coarse_table: pd.DataFrame,
                    exclude_keys: set[str] | None = None) -> list[tuple[str, dict, str, str]]:
    """根据粗扫结果挑 top-k 参数, 在其最优值邻域做小规模笛卡尔积。

    coarse_table 需含列: combo_id, objective 值列, param(参数名), value_key。
    exclude_keys 传入粗扫已跑过的参数组合, 避免重复计算。
    """
    if coarse_table.empty or "param" not in coarse_table.columns:
        return []
    obj = spec.objective
    if obj not in coarse_table.columns:
        return []

    # 影响度: 每个参数在其候选值上取得的最好 objective 与 baseline 的差
    base_rows = coarse_table[coarse_table["param"] == BASELINE_ID]
    if base_rows.empty:
        return []
    base_val = float(base_rows[obj].iloc[0])
    sign = 1.0 if spec.objective_direction == "max" else -1.0
    influence = []
    for p in spec.params:
        if p.stage not in ("fine", "both"):
            continue
        rows = coarse_table[coarse_table["param"] == p.name]
        if rows.empty:
            continue
        best = float(rows[obj].max() if sign > 0 else rows[obj].min())
        influence.append((sign * (best - base_val), p))
    influence.sort(key=lambda x: -x[0])
    chosen = [p for delta, p in influence[:spec.fine_top_k] if delta > 0]
    if not chosen:
        return []

    # 每个参数取 最优值 + 左右邻居
    local_values: list[tuple[ParamDef, list[Any]]] = []
    for p in chosen:
        rows = coarse_table[coarse_table["param"] == p.name].copy()
        rows["_score"] = rows[obj].astype(float) * sign
        best_row = rows.sort_values("_score", ascending=False).iloc[0]
        # value_key 存的是完整 overrides 的 JSON, 取本参数对应的值
        best = json.loads(best_row["value_key"])[p.name]
        local_values.append((p, _neighbor_values(p.values, best)))

    combos: list[tuple[str, dict, str, str]] = []
    seen = set(exclude_keys or ())
    for parts in itertools.product(*[vals for _, vals in local_values]):
        ov = {p.name: v for (p, _), v in zip(local_values, parts)}
        k = _value_key(ov)
        if k in seen:
            continue
        seen.add(k)
        name = " × ".join(_combo_id(p.name, v) for p, v in zip([p for p, _ in local_values], parts))
        combos.append((name[:120], ov, "fine", "+".join(p.group for p, _ in local_values)))
        if len(combos) >= spec.max_combos:
            break
    return combos


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #
def _init_worker(trade_events: list):
    _G["trade_events"] = trade_events


def _matrix_worker(task: tuple):
    """处理 (combo_id, combo_name, overrides, cfg_dict, file) 一个任务, 返回 (combo_id, summaries)。"""
    from .runner import _run_file  # 延迟导入, 避免进程池 spawn 时的循环依赖

    combo_id, combo_name, overrides, cfg_dict, path, spec_dict = task
    job = (path, spec_dict["strategy"], spec_dict["strategy_params"], cfg_dict,
           spec_dict["colmap"], spec_dict["instruments"], spec_dict["spec_overrides"],
           spec_dict["rule_overrides"], None, _G.get("trade_events", []))
    rows = _run_file(job)
    for r in rows:
        r["combo_id"] = combo_id
        r["combo"] = combo_name
        r["config_hash"] = _cfg_hash(cfg_dict)
    return combo_id, combo_name, rows


def _run_combos(combos: list[tuple[str, dict, str, str]], spec: MatrixSpec,
                stage_dir: str, n_workers: int, resume: bool) -> dict[str, pd.DataFrame]:
    """执行一批组合, 每个组合的日度结果单独落盘, 返回 {combo_id: daily_df}。"""
    os.makedirs(stage_dir, exist_ok=True)
    files = _resolve_files(spec.data)
    if not files:
        raise FileNotFoundError(f"没有找到行情分片: {spec.data}")
    trade_events = _load_trade_events(spec)
    meta = dict(strategy=spec.strategy, strategy_params=spec.strategy_params,
                colmap=spec.colmap, instruments=spec.instruments,
                spec_overrides=spec.spec_overrides, rule_overrides=spec.rule_overrides)
    base_cfg = SimConfig(**spec.base_cfg)

    pending: list[tuple] = []
    for cid, ov, param, group in combos:
        out_path = os.path.join(stage_dir, f"{_slug(cid)}.daily.csv")
        if resume and os.path.exists(out_path):
            continue
        cfg = replace(base_cfg, **ov)
        cfg_dict = asdict(cfg)
        for f in files:
            pending.append((cid, f"{cid} [{group}]", ov, cfg_dict, f, meta))

    # 已有结果的组合直接读回
    results: dict[str, pd.DataFrame] = {}
    if resume:
        for cid, ov, param, group in combos:
            out_path = os.path.join(stage_dir, f"{_slug(cid)}.daily.csv")
            if os.path.exists(out_path):
                try:
                    df = pd.read_csv(out_path)
                    if not df.empty:
                        results[cid] = df
                except Exception:
                    pass  # 损坏的缓存当作未完成, 重跑覆盖

    if not pending:
        return results

    t0 = time.time()
    collected: dict[str, list[dict]] = defaultdict(list)
    done_files: set[str] = set()
    if n_workers <= 1:
        for task in pending:
            cid, name, rows = _matrix_worker(task)
            collected[cid].extend(rows)
            done_files.add(task[4])
    else:
        with ProcessPoolExecutor(
                max_workers=n_workers, initializer=_init_worker, initargs=(trade_events,)) as pool:
            futs = {pool.submit(_matrix_worker, t): t for t in pending}
            for k, fu in enumerate(as_completed(futs), 1):
                cid, name, rows = fu.result()
                collected[cid].extend(rows)
                done_files.add(futs[fu][4])
                if k % max(1, len(pending) // 10) == 0:
                    print(f"  [{k}/{len(pending)}] {os.path.basename(futs[fu][4])} "
                          f"done, {time.time() - t0:.1f}s", flush=True)

    # 落盘每个组合的日度明细
    combo_meta = {cid: (ov, param, group) for cid, ov, param, group in combos}
    for cid, rows in collected.items():
        df = pd.DataFrame(rows)
        out_path = os.path.join(stage_dir, f"{_slug(cid)}.daily.csv")
        if df.empty:
            df = pd.DataFrame(columns=["trading_day", "instrument", "pnl_net", "volume"])
        df.to_csv(out_path, index=False)
        results[cid] = df

    print(f"  阶段完成: {len(collected)} 个新组合 / {len(pending)} 个任务, "
          f"{len(done_files)} 个分片, {time.time() - t0:.1f}s", flush=True)
    return results


# --------------------------------------------------------------------------- #
# 聚合
# --------------------------------------------------------------------------- #
def aggregate(results: dict[str, pd.DataFrame], spec: MatrixSpec,
              combos: list[tuple[str, dict, str, str]]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """返回 (leaderboard, daily_all)。

    leaderboard 一行一个参数组合, 含稳健性指标; daily_all 是所有日度明细的拼接。
    """
    combo_meta = {cid: (ov, param, group) for cid, ov, param, group in combos}
    daily_frames, rows = [], []
    for cid, df in results.items():
        if df is None or df.empty:
            continue
        d = df.copy()
        d["combo_id"] = cid
        daily_frames.append(d)

        pnl_col = "pnl_net" if "pnl_net" in d else "pnl"
        pnl = pd.to_numeric(d.get(pnl_col, 0), errors="coerce").fillna(0.0)
        vol = pd.to_numeric(d.get("volume", 0), errors="coerce").fillna(0.0)
        orders = pd.to_numeric(d.get("n_orders", 0), errors="coerce").fillna(0.0)
        trades = pd.to_numeric(d.get("n_trades", 0), errors="coerce").fillna(0.0)
        by_day = pnl.groupby(d.get("trading_day", pd.Series(["all"] * len(d)))).sum()
        n_days = int(by_day.size)
        mean_d = float(by_day.mean()) if n_days else 0.0
        std_d = float(by_day.std(ddof=0)) if n_days > 1 else 0.0
        total_v = float(vol.sum())
        ov, param, group = combo_meta.get(cid, ({}, cid, ""))
        row = {
            "combo_id": cid, "param": param, "group": group,
            "n_days": n_days,
            "total_pnl": float(pnl.sum()),
            "total_volume": total_v,
            "pnl_per_lot": float(pnl.sum() / total_v) if total_v else 0.0,
            "mean_daily_pnl": mean_d,
            "std_daily_pnl": std_d,
            "min_daily_pnl": float(by_day.min()) if n_days else 0.0,
            "win_day_ratio": float((by_day > 0).mean()) if n_days else 0.0,
            "sharpe_like": mean_d / std_d if std_d > 1e-12 else 0.0,
            "fill_rate": float(trades.sum() / orders.sum()) if orders.sum() else 0.0,
            "config_hash": str(d.get("config_hash", pd.Series([""] * len(d))).iloc[0]),
            "value_key": json.dumps(ov, sort_keys=True, default=str),
            "eligible": n_days >= spec.min_days,
        }
        row.update({k: v for k, v in ov.items()})
        rows.append(row)

    leader = pd.DataFrame(rows)
    daily_all = pd.concat(daily_frames, ignore_index=True) if daily_frames else pd.DataFrame()
    if not leader.empty and spec.objective in leader.columns:
        sign = -1 if spec.objective_direction == "min" else 1
        leader["_rank_key"] = leader[spec.objective].astype(float) * sign
        leader = leader.sort_values(["eligible", "_rank_key"], ascending=[False, False])
        leader = leader.drop(columns=["_rank_key"])
        leader.insert(0, "rank", range(1, len(leader) + 1))
    return leader, daily_all


# --------------------------------------------------------------------------- #
# 对外主入口
# --------------------------------------------------------------------------- #
def run_matrix(spec: MatrixSpec, out_dir: str, *, n_workers: int | None = None,
               resume: bool = True) -> dict[str, pd.DataFrame]:
    """执行完整两阶段参数矩阵, 结果写入 out_dir, 返回各阶段表格。

    产物:
        meta.json                  实验定义与 config hash(复现用)
        coarse/combos.csv          粗扫排名
        coarse/daily.csv           粗扫日度明细
        coarse/<combo>.daily.csv   每个组合缓存(断点续跑)
        fine/combos.csv            细扫排名
        fine/daily.csv             细扫日度明细
        leaderboard.csv            两阶段合并排名
    """
    os.makedirs(out_dir, exist_ok=True)
    n_workers = n_workers or os.cpu_count() or 1
    coarse_dir = os.path.join(out_dir, "coarse")
    fine_dir = os.path.join(out_dir, "fine")

    coarse = build_coarse_grid(spec)
    print(f"[{spec.name}] 粗扫 {len(coarse)} 个组合 (OAT, 未展开笛卡尔积)", flush=True)
    coarse_res = _run_combos(coarse, spec, coarse_dir, n_workers, resume)
    coarse_leader, coarse_daily = aggregate(coarse_res, spec, coarse)
    coarse_leader.to_csv(os.path.join(coarse_dir, "combos.csv"), index=False)
    if not coarse_daily.empty:
        coarse_daily.to_csv(os.path.join(coarse_dir, "daily.csv"), index=False)

    exclude = set(coarse_leader["value_key"]) if "value_key" in coarse_leader.columns else set()
    fine = build_fine_grid(spec, coarse_leader, exclude)
    print(f"[{spec.name}] 细扫 {len(fine)} 个组合 "
          f"(top-{spec.fine_top_k} 参数邻域, 上限 {spec.max_combos}, 排除粗扫重复)", flush=True)
    if fine:
        fine_res = _run_combos(fine, spec, fine_dir, n_workers, resume)
        fine_leader, fine_daily = aggregate(fine_res, spec, fine)
        fine_leader.to_csv(os.path.join(fine_dir, "combos.csv"), index=False)
        if not fine_daily.empty:
            fine_daily.to_csv(os.path.join(fine_dir, "daily.csv"), index=False)
    else:
        fine_leader = pd.DataFrame()
        fine_daily = pd.DataFrame()

    if not coarse_leader.empty:
        coarse_leader = coarse_leader.assign(stage="coarse")
    if not fine_leader.empty:
        fine_leader = fine_leader.assign(stage="fine")
    both = pd.concat([x for x in (coarse_leader, fine_leader) if not x.empty], ignore_index=True)
    both = both.drop(columns=["rank"], errors="ignore")
    if not both.empty and spec.objective in both.columns:
        sign = -1 if spec.objective_direction == "min" else 1
        both = both.assign(_k=both[spec.objective].astype(float) * sign)
        both = both.sort_values(["eligible", "_k"], ascending=[False, False]).drop(columns=["_k"])
        both.insert(0, "rank", range(1, len(both) + 1))
    both.to_csv(os.path.join(out_dir, "leaderboard.csv"), index=False)

    meta = {
        "version": _VERSION,
        "spec": {
            "name": spec.name, "strategy": spec.strategy,
            "objective": spec.objective, "direction": spec.objective_direction,
            "fine_top_k": spec.fine_top_k, "max_combos": spec.max_combos,
            "base_cfg": spec.base_cfg,
            "params": [asdict(p) for p in spec.params],
        },
        "data_files": _resolve_files(spec.data),
        "base_cfg_hash": _cfg_hash(asdict(SimConfig(**spec.base_cfg))),
        "n_coarse": len(coarse), "n_fine": len(fine),
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2, default=str)

    return {"coarse": coarse_leader, "fine": fine_leader,
            "leaderboard": both, "coarse_daily": coarse_daily, "fine_daily": fine_daily}


# --------------------------------------------------------------------------- #
# 数据分片
# --------------------------------------------------------------------------- #
def prepare_shards(source: str | list[str], out_dir: str, *, colmap: dict | None = None,
                   fmt: str = "csv") -> list[str]:
    """把大行情文件按 (trading_day, instrument) 切成小分片, 供按日并行调度。

    这样每个进程只读一个小文件, 避免多个进程同时读同一个 GB 级 CSV。
    fmt="csv" 无需额外依赖; fmt="parquet" 需 pip install pyarrow(读取更快)。
    返回写出的分片路径列表。
    """
    os.makedirs(out_dir, exist_ok=True)
    files = _resolve_files(source)
    if not files:
        raise FileNotFoundError(f"没有找到行情文件: {source}")
    written: list[str] = []
    for path in files:
        df = normalize(read_file(path), colmap)
        keys = ["trading_day"] if "trading_day" in df.columns else []
        if "instrument" in df.columns:
            keys.append("instrument")
        if not keys:
            out = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + "." + fmt)
            _write_shard(df, out, fmt)
            written.append(out)
            continue
        for key_val, g in df.groupby(keys, sort=True):
            tag = "_".join(str(x) for x in (key_val if isinstance(key_val, tuple) else (key_val,)))
            tag = re.sub(r"[^\w.-]+", "_", tag)
            out = os.path.join(out_dir, f"{tag}.{fmt}")
            if os.path.exists(out):  # 多次调用时追加同一天的数据
                old = read_file(out)
                g = pd.concat([old, g], ignore_index=True).drop_duplicates(subset=["ts"])
                g = g.sort_values("ts").reset_index(drop=True)
            _write_shard(g, out, fmt)
            if out not in written:
                written.append(out)
        print(f"分片 {os.path.basename(path)} -> {len(written)} 个文件", flush=True)
    return written


def _write_shard(df: pd.DataFrame, out: str, fmt: str):
    if fmt == "parquet":
        df.to_parquet(out, index=False)
    elif fmt == "csv":
        df.to_csv(out, index=False)
    else:
        raise ValueError("fmt 只能是 csv 或 parquet")
