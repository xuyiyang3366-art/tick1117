"""探查: 股票逐笔成交价位分布, 相对"均价落点"是否存在可预测规律。

老师会议提问: "均价在 Ask2 之上时成交分布是怎么样的? 能不能找到相关性?
如果完全随机这条路就走不通。" 本脚本用已对齐的逐笔快照对, 输出:

1. 每个快照区间: 均价相对 ask1 的 tick 偏移、真实成交加权均价偏移、
   成交价位个数、成交价跨度、按档位(ask1/ask2/...)的量分布。
2. 按均价落点分桶后的统计, 以及"均价偏移 vs 真实成交重心偏移"的相关系数。

用法:
    python tools/analyze_distribution.py \
        --snapshots data/hq-szl2-300750-1-20261123103814723.csv \
        --trades    data/hq-szl2-300750-1-20261123103814723-1.xlsx

这是独立探查工具, 不参与 allocator 主逻辑。
"""
from __future__ import annotations

import argparse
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

QUOTE_COLS = ["securityid", "market", "date", "time", "quote_type", "trading_phase_code",
              "num_trades", "total_volume_trade", "total_value_trade", "last",
              "bid_prices", "bid_volumes", "offer_prices", "offer_volumes"]
TRADE_COLS = ["securityid", "market", "date", "time", "quote_type", "trade_index",
              "trade_price", "trade_volume", "trade_bs_flag"]


def _read(path, cols):
    """只读必要列; csv 与 xlsx 都支持。大文件用 csv 分块能力由 pandas 处理。"""
    return pd.read_csv(path, usecols=lambda c: c in cols) if Path(path).suffix.lower() == ".csv" \
        else pd.read_excel(path, usecols=lambda c: c in cols)


def extract(snapshots_path, trades_path, *, depth=5, price_scale=10000,
            tick_size=0.01, window_ms=3000, dates=None):
    quotes, events = _read(snapshots_path, QUOTE_COLS), _read(trades_path, TRADE_COLS)
    for frame in (quotes, events):
        frame["securityid"] = frame.securityid.astype(str).str.zfill(6)
        frame["ms"] = frame.time.map(milliseconds)
    if dates:
        keep = set(int(d) for d in dates)
        quotes = quotes[quotes.date.isin(keep)].copy()
        events = events[events.date.isin(keep)].copy()
    eligible = events.quote_type.eq("trade") & events.trade_bs_flag.isin(["B", "S"])
    events = events[eligible].copy()
    events["amount_cents"] = [cents(Decimal(str(p)) * Decimal(str(v)) / price_scale)
                              for p, v in zip(events.trade_price, events.trade_volume)]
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
                vol = sum(t.trade_volume for t in actual)
                pt = prev.tick
                if not actual or vol <= 0 or not (pt.ask_p and pt.bid_p):
                    continue
                ask1, bid1 = pt.ask_p[0], pt.bid_p[0]
                avg = sum(t.amount_cents for t in actual) / 100 / vol
                vwap_true = sum(t.trade_price / price_scale * t.trade_volume for t in actual) / vol
                # 成交落在各档的量: 以 ask1 为 0, 向上为卖 n 档, 向下为买 n 档
                by_level = {}
                for t in actual:
                    px = round(t.trade_price / price_scale / tick_size)  # tick 索引
                    lvl = px - round(ask1 / tick_size)
                    by_level[lvl] = by_level.get(lvl, 0) + t.trade_volume
                lo_px = min(t.trade_price for t in actual) / price_scale
                hi_px = max(t.trade_price for t in actual) / price_scale
                # 非恒等形态指标:
                # 1) 成交价中位数 - 均价 (偏斜度); 均值与均价恒等, 中位数不恒等
                lvl_sorted = sorted(by_level.items())
                half, acc, median_lvl = vol / 2, 0, lvl_sorted[0][0]
                for lvl, qty in lvl_sorted:
                    acc += qty
                    if acc >= half:
                        median_lvl = lvl
                        break
                median_px = (round(ask1 / tick_size) + median_lvl) * tick_size
                skew_ticks = (median_px - avg) / tick_size
                # 2) 成交价越出 prev 五档范围的量占比 (检验"越界"假设)
                lo_book, hi_book = pt.bid_p[-1], pt.ask_p[-1]
                beyond = sum(q for lvl, q in by_level.items()
                             if (round(ask1 / tick_size) + lvl) * tick_size < lo_book - 1e-9
                             or (round(ask1 / tick_size) + lvl) * tick_size > hi_book + 1e-9)
                # 3) 按盘口五档显示量加权的均价 vs 真实均价 (检验 β=1 假设)
                book = list(zip(pt.bid_p + pt.ask_p, pt.bid_v + pt.ask_v))
                book_vwap = sum(p * v for p, v in book) / sum(v for _, v in book)
                rows.append(dict(
                    symbol=symbol, date=date, start_ms=prev.ts, end_ms=curr.ts,
                    n_trades=len(actual), volume=vol, ask1=ask1, bid1=bid1,
                    avg=avg, off_ask1_ticks=(avg - ask1) / tick_size,
                    vwap_true=vwap_true, off_true_ticks=(vwap_true - ask1) / tick_size,
                    bias_ticks=(vwap_true - avg) / tick_size,
                    skew_ticks=skew_ticks,
                    beyond5_share=beyond / vol,
                    book_vwap_bias=(book_vwap - avg) / tick_size,
                    n_levels=len(by_level), span_ticks=(hi_px - lo_px) / tick_size,
                    level_dist=",".join(f"{k}:{v}" for k, v in sorted(by_level.items())),
                ))
    return pd.DataFrame(rows)


def bucket(off):
    """均价落点分桶(以 ask1 为 0, 单位 tick)。"""
    if off <= 0:
        return "<=ask1"
    if off <= 1:
        return "ask1~ask2"
    if off <= 2:
        return "ask2~ask3"
    if off <= 3:
        return "ask3~ask4"
    return ">ask4"


def report(df: pd.DataFrame, out: str | None):
    if df.empty:
        print("没有可分析的对齐区间")
        return
    df = df.copy()
    df["bucket"] = df.off_ask1_ticks.map(bucket)
    order = ["<=ask1", "ask1~ask2", "ask2~ask3", "ask3~ask4", ">ask4"]
    print(f"对齐区间总数: {len(df)}\n")
    summ = (df.groupby("bucket")
            .agg(n=("off_ask1_ticks", "size"),
                 avg_off=("off_ask1_ticks", "mean"),
                 skew=("skew_ticks", "mean"),
                 beyond5=("beyond5_share", "mean"),
                 book_bias=("book_vwap_bias", "mean"),
                 n_levels=("n_levels", "mean"),
                 span=("span_ticks", "mean"))
            .reindex(order).dropna(how="all"))
    print("按均价落点分桶(真实成交形态, 单位 tick):")
    print(summ.round(2).to_string())
    print("\n注: off_ask1=真实成交重心偏移, 与均价偏移数学恒等(相关=1, 偏差=0), 不构成规律证据。")
    print("    真正有信息量的是 skew(中位数-均价, 看偏斜方向是否稳定)、")
    print("    beyond5(成交越出五档的比例)、book_bias(盘口显示量加权价的偏差, 检验 β=1)。")
    print(f"\n成交中位数-均价 绝对值均值: {df.skew_ticks.abs().mean():.2f} ticks")
    print(f"成交中位数低于/高于均价 占比: {(df.skew_ticks<0).mean():.0%} / {(df.skew_ticks>0).mean():.0%}")
    print(f"成交越出 prev 五档的量占比 均值/最大: {df.beyond5_share.mean():.1%} / {df.beyond5_share.max():.1%}")
    print(f"盘口显示量加权价-均价 绝对值均值: {df.book_vwap_bias.abs().mean():.2f} ticks")
    print(f"每区间成交价位个数 均值/最大: {df.n_levels.mean():.1f} / {df.n_levels.max()}")
    print(f"每区间成交价跨度 均值/最大: {df.span_ticks.mean():.1f} / {df.span_ticks.max():.1f} ticks")
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(out, index=False, encoding="utf-8-sig")
        print(f"\n明细已写入: {out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--snapshots", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--out", default=None)
    ap.add_argument("--tick-size", type=float, default=0.01)
    ap.add_argument("--price-scale", type=int, default=10000)
    ap.add_argument("--window-ms", type=int, default=3000)
    ap.add_argument("--dates", nargs="*", default=None,
                    help="只分析指定交易日(如 20261013); 默认全部")
    a = ap.parse_args()
    df = extract(a.snapshots, a.trades, tick_size=a.tick_size,
                 price_scale=a.price_scale, window_ms=a.window_ms, dates=a.dates)
    report(df, a.out)


if __name__ == "__main__":
    main()
