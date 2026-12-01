"""参数矩阵框架测试: 网格构造 / 稳健性聚合 / 按日分片 / 两阶段端到端 / 断点续跑。"""
import json
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

from fbt import MatrixSpec, ParamDef, prepare_shards, run_matrix, build_coarse_grid, build_fine_grid, aggregate  # noqa: E402


def make_raw(tmp):
    frames = []
    for d in range(2):
        date = f"2025-03-{3 + d:02d}"
        rng = np.random.default_rng(100 + d)
        n = 240
        ts = pd.date_range(f"{date} 09:00:00", periods=n, freq="500ms")
        walk = np.cumsum(rng.choice([-1, 0, 1], size=n, p=[.12, .76, .12]))
        bid = 3300.0 + walk
        ask = bid + 1.0
        df = {
            "ts": ts.strftime("%Y-%m-%d %H:%M:%S.%f").str[:-3],
            "instrument": "rb2601",
            "last_price": np.where(rng.random(n) < .5, ask, bid),
            "volume": np.cumsum(rng.integers(0, 15, n)),
            "open_interest": 100000,
        }
        for k in range(1, 6):
            df[f"bid_price{k}"] = bid - (k - 1)
            df[f"ask_price{k}"] = ask + (k - 1)
            df[f"bid_volume{k}"] = rng.integers(5, 100, n)
            df[f"ask_volume{k}"] = rng.integers(5, 100, n)
        frames.append(pd.DataFrame(df))
    raw = os.path.join(tmp, "raw.csv")
    pd.concat(frames, ignore_index=True).to_csv(raw, index=False)
    return raw


def spec_for(data):
    return MatrixSpec(
        name="test_matrix", data=data,
        base_cfg={"timer_ms": 20},
        strategy="examples.simple_mm:SimpleMM",
        strategy_params={"size": 1, "max_pos": 3},
        params=[
            ParamDef("queue_ratio", [0.0, 0.5, 1.0], "queue", "both"),
            ParamDef("cancel_model", ["none", "prob"], "queue", "both"),
        ],
        objective="pnl_per_lot", fine_top_k=1, max_combos=6, min_days=2,
    )


def test_coarse_is_oat_not_cartesian():
    s = spec_for("dummy")
    coarse = build_coarse_grid(s)
    ids = [c[0] for c in coarse]
    assert len(coarse) == 1 + 3 + 2, f"粗扫应为 OAT: {len(coarse)}"
    assert ids[0] == "baseline"
    for cid, ov, param, group in coarse[1:]:
        assert len(ov) == 1 and param in ov, (cid, ov)
    print("OK 粗扫 OAT 未展开笛卡尔积")


def test_fine_is_bounded():
    s = spec_for("dummy")
    coarse = build_coarse_grid(s)
    fake = pd.DataFrame([
        dict(combo_id=cid, param=param, pnl_per_lot=(0.5 if param == "queue_ratio" and ov.get("queue_ratio") == 0.5 else 0.0),
             value_key=json.dumps(ov, sort_keys=True))
        for cid, ov, param, group in coarse
    ])
    fine = build_fine_grid(s, fake)
    assert 0 < len(fine) <= s.max_combos, len(fine)
    assert all(len(ov) == 1 for _, ov, _, _ in fine), fine
    assert all(p == "fine" for _, _, p, _ in fine)
    print(f"OK 细扫受上限约束: {len(fine)} 组合")


def test_prepare_shards(tmp):
    raw = make_raw(tmp)
    shards = os.path.join(tmp, "shards")
    files = prepare_shards(raw, shards)
    assert len(files) == 2, files
    for f in files:
        df = pd.read_csv(f)
        assert df["trading_day"].nunique() == 1, f
    print("OK 按交易日切分:", [os.path.basename(f) for f in files])


def test_aggregate_robustness():
    spec = spec_for("dummy")
    daily = pd.DataFrame([
        dict(trading_day="A", pnl_net=100.0, volume=100, n_orders=10, n_trades=5, combo_id="x", config_hash="h"),
        dict(trading_day="B", pnl_net=-20.0, volume=100, n_orders=10, n_trades=5, combo_id="x", config_hash="h"),
    ])
    leader, _ = aggregate({"x": daily}, spec, [("x", {}, "baseline", "baseline")])
    row = leader.iloc[0]
    assert abs(row["total_pnl"] - 80.0) < 1e-9
    assert abs(row["pnl_per_lot"] - 0.4) < 1e-9
    assert abs(row["win_day_ratio"] - 0.5) < 1e-9
    assert abs(row["min_daily_pnl"] + 20.0) < 1e-9
    assert row["n_days"] == 2 and row["eligible"]
    print("OK 稳健性聚合(最差日/胜日率/类Sharpe)")


def test_end_to_end_and_resume(tmp):
    raw = make_raw(tmp)
    shards = os.path.join(tmp, "shards_e2e")
    prepare_shards(raw, shards)
    out = os.path.join(tmp, "matrix_out")
    s = spec_for(shards)
    report = run_matrix(s, out, n_workers=1)
    assert not report["coarse"].empty, "粗扫无结果"
    assert not report["leaderboard"].empty, "排名为空"
    for fn in ("meta.json", "leaderboard.csv", "coarse/combos.csv", "coarse/daily.csv"):
        assert os.path.exists(os.path.join(out, fn)), fn
    meta = json.load(open(os.path.join(out, "meta.json"), encoding="utf-8"))
    assert meta["n_coarse"] == 6 and meta["version"].startswith("matrix-")
    n1 = len(report["leaderboard"])
    # 断点续跑: 第二次不应产生新结果
    report2 = run_matrix(s, out, n_workers=1, resume=True)
    assert len(report2["leaderboard"]) == n1, (n1, len(report2["leaderboard"]))
    print(f"OK 端到端 + 断点续跑: {n1} 个组合")


if __name__ == "__main__":
    import tempfile
    test_coarse_is_oat_not_cartesian()
    test_fine_is_bounded()
    test_aggregate_robustness()
    with tempfile.TemporaryDirectory() as tmp:
        test_prepare_shards(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        test_end_to_end_and_resume(tmp)
    print("ALL MATRIX TESTS PASSED")
