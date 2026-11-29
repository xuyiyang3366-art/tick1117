"""标定 β(depth): 用同标的逐笔真值, 网格搜索每个落点深度桶的最优先验权重指数。

背景: allocator._tilt 的先验 u_i = q_i^β (β=1 即按盘口显示量加权)。
实测发现落点越深, 真实成交重心越偏离"盘口显示量加权价"(>ask4 时差 7.5 tick),
说明固定 β=1 不合理。本脚本用逐笔真值对每个落点桶标定 β, 输出可直接填入
SimConfig.alloc_beta_schedule 的配置。

口径: 均价用快照 Δ额/Δ量 (线上可得), 真值分布用逐笔, 二者对照才是公平标定。
这是独立标定工具, 不参与 allocator 主逻辑。

用法:
    python tools/calibrate_beta.py \
        --snapshots data/hq-szl2-300750-1-20261123103814723.csv \
        --trades    data/hq-szl2-300750-3-20261124180350602.csv \
        --grid 0,0.25,0.5,0.75,1,1.5,2 --max-per-bucket 300
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate_stock import milliseconds, stock_tick, cumulative_anchors, cents  # noqa: E402
from analyze_distribution import _read, QUOTE_COLS, TRADE_COLS  # noqa: E402
from fbt import SimConfig  # noqa: E402
from fbt.allocator import allocate  # noqa: E402


def build_rows(snapshots_path, trades_path, *, price_scale=10000, tick_size=0.01,
               window_ms=3000, depth=5):
    quotes = _read(snapshots_path, QUOTE_COLS)
    events = _read(trades_path, TRADE_COLS)
    for frame in (quotes, events):
        frame["securityid"] = frame.securityid.astype(str).str.zfill(6)
        frame["ms"] = frame.time.map(milliseconds)
    events = events[events.quote_type.eq("trade") & events.trade_bs_flag.isin(["B", "S"])].copy()
    events["px"] = (events.trade_price / price_scale).round(6)
    events["amount_cents"] = [cents(Decimal(str(p)) * Decimal(str(v)) / price_scale)
                              for p, v in zip(events.trade_price, events.trade_volume)]
    spec = SimpleNamespace(tick_size=tick_size, multiplier=1)
    rows = []
    for (symbol, market, date), group in events.groupby(["securityid", "market", "date"]):
        supplied = quotes[(quotes.securityid == symbol) & (quotes.market == market) & (quotes.date == date)]
        cont = supplied[supplied.trading_phase_code.eq("T0")].sort_values("ms", kind="stable")
        for session in (cont[cont.ms < 43_200_000], cont[cont.ms >= 43_200_000]):
            if session.empty:
                continue
            morning = session.ms.iloc[0] < 43_200_000
            trades = list(group[group.ms.lt(43_200_000).eq(morning)]
                          .sort_values(["ms", "trade_index"], kind="stable").itertuples(index=False))
            if not trades:
                continue
            times = [t.ms for t in trades]
            window = session[session.ms.between(times[0], times[-1])]
            snaps = [SimpleNamespace(ts=r.ms, count=int(r.num_trades),
                                     tick=stock_tick(r, depth, price_scale))
                     for r in window.itertuples(index=False)]
            bounds = cumulative_anchors(snaps, trades, window_ms)
            for i, (prev, curr) in enumerate(pairwise(snaps)):
                if i not in bounds or i + 1 not in bounds:
                    continue
                actual = trades[bounds[i]:bounds[i + 1]]
                dv = curr.tick.volume - prev.tick.volume
                dt = curr.tick.turnover - prev.tick.turnover
                if not actual or dv <= 0 or not (prev.tick.ask_p and prev.tick.bid_p):
                    continue
                if dt != dt or dt <= 0:
                    continue
                avg_snap = dt / dv
                true = Counter()
                for t in actual:
                    true[round(t.px / tick_size) * tick_size] += t.trade_volume
                ask1 = prev.tick.ask_p[0]
                depth_ticks = (avg_snap - ask1) / tick_size
                rows.append(dict(symbol=symbol, date=date, start_ms=prev.ts,
                                 prev=prev.tick, curr=curr.tick, dv=dv,
                                 avg_snap=avg_snap, true=true, depth_ticks=depth_ticks))
    return rows, spec


def bucket(depth_ticks):
    if depth_ticks <= 0:
        return "<=ask1"
    if depth_ticks <= 1:
        return "ask1~ask2"
    if depth_ticks <= 2:
        return "ask2~ask3"
    if depth_ticks <= 3:
        return "ask3~ask4"
    if depth_ticks <= 5:
        return "ask4~ask6"
    return ">ask6"


def l1(pred, true):
    keys = set(pred) | set(true)
    return sum(abs(pred.get(k, 0.0) - true.get(k, 0.0)) for k in keys) / 2.0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--snapshots", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--price-scale", type=int, default=10000)
    ap.add_argument("--tick-size", type=float, default=0.01)
    ap.add_argument("--window-ms", type=int, default=3000)
    ap.add_argument("--grid", default="0,0.25,0.5,0.75,1,1.5,2")
    ap.add_argument("--max-per-bucket", type=int, default=300)
    a = ap.parse_args()
    grid = [float(x) for x in a.grid.split(",")]
    rows, spec = build_rows(a.snapshots, a.trades, price_scale=a.price_scale,
                            tick_size=a.tick_size, window_ms=a.window_ms)
    by_bucket = defaultdict(list)
    for r in rows:
        by_bucket[bucket(r["depth_ticks"])].append(r)
    print(f"对齐区间: {len(rows)}; 分桶: {', '.join(f'{k}={len(v)}' for k, v in by_bucket.items())}\n")
    base_cfg = SimConfig(deep_levels_mode="tilt", beyond_depth_mode="extend",
                         inside_spread_mode="linear_bid_ask", book_ref="prev")
    results = {}
    for bk, items in by_bucket.items():
        if len(items) > a.max_per_bucket:
            step = len(items) / a.max_per_bucket
            items = [items[int(i * step)] for i in range(a.max_per_bucket)]
        errors = {}
        for beta in grid:
            cfg = SimConfig(**{**base_cfg.__dict__, "alloc_beta": beta})
            tot = 0.0
            for r in items:
                alloc, _ = allocate(r["prev"], r["curr"], r["dv"], r["avg_snap"], cfg, spec)
                pred = {round(k / spec.tick_size) * spec.tick_size: v for k, v in alloc}
                tot += l1(pred, r["true"])
            errors[beta] = tot / len(items)
        spread = max(errors.values()) - min(errors.values())
        best = min(errors, key=errors.get)
        # L1 对所有 β 几乎无差别 => 该桶不走 tilt 分支, β 不生效, 不报假最优值
        effective = spread > 1.0
        results[bk] = best if effective else None
        err_str = "  ".join(f"β={g}:{errors[g]:.0f}" for g in grid)
        tag = f"最优β={best:<5}" if effective else "β不生效(走非tilt分支)"
        print(f"{bk:10s} n={len(items):4d} {tag} | {err_str}")
    print("\n建议配置 (SimConfig.alloc_beta_schedule, 仅列 β 生效的桶):")
    order = [("<=ask1", 1), ("ask1~ask2", 2), ("ask2~ask3", 3),
             ("ask3~ask4", 4), ("ask4~ask6", 6), (">ask6", 999)]
    parts = [f"({edge}, {results[bk]})" for bk, edge in order if results.get(bk) is not None]
    print("(", ", ".join(parts), ")")


if __name__ == "__main__":
    main()
