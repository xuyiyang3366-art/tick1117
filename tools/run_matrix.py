"""参数矩阵 CLI: 按日分片 + 两阶段粗扫/细扫 + 并行批量回测。

用法:
    python tools/run_matrix.py --data data/shards --preset examples/matrix_preset.json \
        --out results/matrix --workers 8

    # 直接从大文件开始(先按交易日切片, 再并行):
    python tools/run_matrix.py --data data/raw.csv --shards data/shards \
        --preset examples/matrix_preset.json --out results/matrix --workers 8

preset 是 JSON, 字段见 examples/matrix_preset.json。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

from fbt import MatrixSpec, ParamDef, prepare_shards, run_matrix  # noqa: E402


def build_spec(p: dict, data, trade_data=None) -> MatrixSpec:
    params = [ParamDef(**d) for d in p.get("params", [])]
    return MatrixSpec(
        name=p.get("name", "matrix"),
        base_cfg=p.get("base_cfg", {}),
        params=params,
        data=data,
        strategy=p.get("strategy", "examples.simple_mm:SimpleMM"),
        strategy_params=p.get("strategy_params", {}),
        colmap=p.get("colmap"),
        instruments=p.get("instruments"),
        spec_overrides=p.get("spec_overrides"),
        rule_overrides=p.get("rule_overrides"),
        trade_data=trade_data or p.get("trade_data"),
        trade_colmap=p.get("trade_colmap"),
        objective=p.get("objective", "pnl_per_lot"),
        objective_direction=p.get("direction", "max"),
        fine_top_k=int(p.get("fine_top_k", 3)),
        max_combos=int(p.get("max_combos", 120)),
        min_days=int(p.get("min_days", 2)),
    )


def main():
    ap = argparse.ArgumentParser(description="两阶段参数矩阵并行批量回测")
    ap.add_argument("--data", required=True, help="行情文件/目录/glob; 若给 --shards 则为原始大文件")
    ap.add_argument("--shards", help="指定则先把 --data 按交易日切到该目录, 再以分片作为回测输入")
    ap.add_argument("--shard-fmt", default="csv", choices=["csv", "parquet"])
    ap.add_argument("--preset", required=True, help="参数矩阵 JSON 配置")
    ap.add_argument("--out", required=True, help="结果输出目录")
    ap.add_argument("--workers", type=int, default=None, help="进程数, 默认 CPU 核数")
    ap.add_argument("--trade-data", help="逐笔数据(可选), 覆盖 preset 中的 trade_data")
    ap.add_argument("--objective", help="覆盖 preset 的排序指标")
    ap.add_argument("--no-resume", action="store_true", help="忽略已有缓存, 全部重跑")
    args = ap.parse_args()

    with open(args.preset, encoding="utf-8") as f:
        p = json.load(f)
    spec = build_spec(p, args.shards or args.data, args.trade_data)
    if args.objective:
        spec.objective = args.objective

    data = args.data
    if args.shards:
        print(f"按交易日切分数据 -> {args.shards}", flush=True)
        files = prepare_shards(args.data, args.shards, colmap=p.get("colmap"), fmt=args.shard_fmt)
        print(f"得到 {len(files)} 个分片", flush=True)
        data = args.shards

    spec.data = data
    report = run_matrix(spec, args.out, n_workers=args.workers, resume=not args.no_resume)
    board = report["leaderboard"]
    print("\n===== 排名(前 20) =====", flush=True)
    cols = [c for c in ("rank", "combo_id", "n_days", spec.objective,
                        "sharpe_like", "min_daily_pnl", "win_day_ratio") if c in board.columns]
    with pd_option_context():
        print(board[cols].head(20).to_string(index=False), flush=True)
    print(f"\n结果目录: {args.out}", flush=True)


class pd_option_context:
    """仅在此处放宽列宽, 不影响调用方。"""
    def __enter__(self):
        import pandas as pd
        self._old = pd.get_option("display.width")
        pd.set_option("display.width", 240)
        return self

    def __exit__(self, *exc):
        import pandas as pd
        pd.set_option("display.width", self._old)
        return False


if __name__ == "__main__":
    main()
