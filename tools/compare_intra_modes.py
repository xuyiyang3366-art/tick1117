"""探索性 A/B：50ms 子盘口重建两种模式对回测结果的影响。

用法: python tools/compare_intra_modes.py [期货快照文件]
默认用 FG605 样本。由于该样本没有逐笔，event_rebuild 退化为与均匀相同的形状
（source=uniform_fallback）；要看到形状差异，需传入 --trades 提供同标的逐笔。

本脚本用于答辩展示"为什么值得做 50ms 细分"：
对比 原始快照节奏 / uniform_split / event_rebuild 三种口径下的成交手数、订单数、
成交时间分布，量化细分带来的差异。
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))

from fbt.data import read_file, normalize, build_ticks, read_trade_file, normalize_trades
from fbt.contracts import get_spec, get_rule
from fbt import Engine, SimConfig
from simple_mm import SimpleMM


def run(path, cfg, trades=None):
    ticks = build_ticks(normalize(read_file(path), None, True), "fg605")
    spec, rule = get_spec("fg605"), get_rule("fg605")
    eng = Engine(SimpleMM(dict(half_spread_ticks=1, size=1, max_pos=5)),
                 ticks, spec, rule, cfg, trade_events=trades)
    r = eng.run()
    fills = [t.ts for t in eng.ex.trades]
    return dict(ticks=len(eng.ticks), orders=r.get("n_orders", 0),
                trades=len(fills), pnl=r.get("pnl_net", 0.0),
                fill_ts=fills)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(ROOT / "data" / "snap_FG605_2026-03-02_2026-03-02.xlsx"))
    ap.add_argument("--trades", default=None, help="可选：同标的逐笔文件(csv/xlsx)")
    a = ap.parse_args()

    trades = None
    if a.trades:
        df = read_trade_file(a.trades)
        trades = normalize_trades(df, price_scale=1.0)
        print(f"逐笔载入 {len(trades)} 笔")

    base = dict(submit_latency_ms=5, cancel_latency_ms=5, timer_ms=10,
                queue_ratio=1.0, cancel_model="prob")
    rows = [
        ("原始快照节奏", SimConfig(**base, intra_tick_ms=0)),
        ("50ms 均分基线", SimConfig(**base, intra_tick_ms=50, intra_book_mode="uniform_split")),
        ("50ms 事件重建", SimConfig(**base, intra_tick_ms=50, intra_book_mode="event_rebuild")),
    ]
    print(f"{'口径':16s} {'tick数':>8s} {'订单数':>8s} {'成交数':>8s} {'净盈亏':>10s}")
    for name, cfg in rows:
        r = run(a.data, cfg, trades)
        print(f"{name:16s} {r['ticks']:8d} {r['orders']:8d} {r['trades']:8d} {r['pnl']:10.2f}")
    print("\n说明: 无逐笔时 event_rebuild 自动回退到均分形状，两组应一致；")
    print("提供同标的逐笔后，成交时间分布会随逐笔形状改变——这就是细分的意义。")


if __name__ == "__main__":
    main()
