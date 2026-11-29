"""股票逐笔成交 -> 期货成交档位分布。

思路：逐笔数据给出的是事件级真实成交价/量/方向，不再依赖“成交额增量反推均价”。
先把逐笔按区间对齐到快照边界，再按股票 tick 相对基准的偏移量映射到期货价格网格：
    futures_price = round((futures_ref + offset_ticks * futures_tick_size) / futures_tick_size) * futures_tick_size
    offset_ticks  = round((stock_price - stock_ref) / stock_tick_size)
volume 可按期货区间成交量自动缩放，因此只借用量价“形状”，不混用两套市场的绝对量。
"""
from __future__ import annotations
from bisect import bisect_right, bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
import math

from .core import BUY, SELL


@dataclass
class IntervalTradeAlloc:
    alloc: list                  # 映射到期货价格网格后的 [(价格, 量), ...]
    raw_alloc: list              # 股票原始价格网格上的 [(价格, 量), ...]
    case: str                    # stock_tick / stock_tick_capped / stock_tick_empty
    n_trades: int
    vwap: float
    stock_ref: float
    futures_ref: float
    mapped_volume: float
    unmapped_volume: float
    buy_volume: float = 0.0
    sell_volume: float = 0.0


def interval_bounds_clock(ticks, trades) -> dict:
    """按时间戳把逐笔归入 (prev.ts, tick.ts]。返回 snapshot_index -> trade_end_index。"""
    times = [t.ts for t in trades]
    return {i: bisect_right(times, tick.ts) for i, tick in enumerate(ticks)}


def interval_bounds_cumulative(ticks, trades, window_ms: int, amount_scale: float = 1.0) -> dict:
    """用累计笔数/量/额的共同偏移识别快照边界（与 tools/validate_stock.py 同一准则）。

    多个同样强的偏移视为歧义，直接留空；调用方应回退到均价推断。
    """
    times = [t.ts for t in trades]
    prefix = [(0, 0, 0)]          # 笔数, 量(分), 额(分)
    for tr in trades:
        q, a = prefix[-1][1], prefix[-1][2]
        prefix.append((prefix[-1][0] + 1, q + int(round(tr.volume * 100)),
                       a + int(round(tr.price * tr.volume * amount_scale * 100))))
    groups = defaultdict(dict)
    for i, snap in enumerate(ticks):
        left, right = bisect_left(times, snap.ts - window_ms), bisect_right(times, snap.ts + window_ms)
        for end in range(left + 1, right + 1):
            n, q, a = prefix[end]
            need_n = int(round(snap.volume))
            need_a = int(round((snap.turnover if snap.turnover == snap.turnover else 0.0) * 100))
            key = (end - need_n, q - int(round(need_n * 100)), a - need_a)
            groups[key][i] = end
    ranked = sorted(groups.values(), key=len, reverse=True)
    if not ranked or len(ranked[0]) < 2:
        return {}
    if len(ranked) > 1 and len(ranked[0]) == len(ranked[1]):
        return {}
    return ranked[0]


def stock_level_alloc(trades, stock_tick_size: float, ref_mode: str = "vwap"):
    """把区间逐笔汇总到股票价格网格，返回 ([(价,量),...], 基准价, VWAP)。"""
    if not trades:
        return [], math.nan, math.nan
    c = Counter()
    for tr in trades:
        key = round(tr.price / stock_tick_size)
        c[key] += tr.volume
    total = sum(c.values())
    if total <= 0:
        return [], math.nan, math.nan
    vwap = sum(tr.price * tr.volume for tr in trades) / total
    if ref_mode == "first":
        ref = trades[0].price
    elif ref_mode == "last":
        ref = trades[-1].price
    else:
        ref = vwap
    alloc = [(k * stock_tick_size, v) for k, v in sorted(c.items())]
    return alloc, ref, vwap


def map_to_futures(raw_alloc, stock_ref: float, stock_tick_size: float,
                   futures_ref: float, futures_tick_size: float,
                   max_offset_ticks: float = 0.0, *, prev=None, tick=None):
    """按相对 tick 偏移映射股票档位到期货价格网格。返回 (alloc, 未映射量)。"""
    out = Counter()
    unmapped = 0.0
    for price, volume in raw_alloc:
        off = (price - stock_ref) / stock_tick_size
        if max_offset_ticks > 0 and abs(off) > max_offset_ticks:
            unmapped += volume
            continue
        k = round((futures_ref + round(off) * futures_tick_size) / futures_tick_size)
        out[k] += volume
    return [(k * futures_tick_size, v) for k, v in sorted(out.items())], unmapped


def build_interval_alloc(prev, tick, trade_slice, cfg, spec, *, stock_price_scale=1.0):
    """构造一个快照区间的期货成交档位分布。trade_slice 已按时间/锚点对齐。"""
    if prev is None or not trade_slice:
        return None
    raw, sref, vwap = stock_level_alloc(trade_slice, cfg.stock_tick_size, cfg.stock_ref_mode)
    if not raw or not math.isfinite(sref):
        return None
    fref = prev.mid if prev.bid_p and prev.ask_p else prev.last
    alloc, unmapped = map_to_futures(raw, sref, cfg.stock_tick_size, fref, spec.tick_size,
                                     cfg.stock_max_offset_ticks)
    if not alloc:
        return None
    buy_v = sum(t.volume for t in trade_slice if t.side == BUY)
    sell_v = sum(t.volume for t in trade_slice if t.side == SELL)
    case = "stock_tick_capped" if unmapped > 0 else "stock_tick"
    return IntervalTradeAlloc(alloc, raw, case, len(trade_slice), vwap, sref, fref,
                              sum(v for _, v in alloc), unmapped, buy_v, sell_v)


def align_trade_allocs(ticks, trades, cfg, spec) -> list:
    """为每个快照区间生成 IntervalTradeAlloc；无法对齐/无逐笔的位置为 None。"""
    n = max(0, len(ticks) - 1)
    out = [None] * n
    if not trades or n == 0:
        return out
    trades = sorted(trades, key=lambda t: (t.ts, t.trade_index, t.channel))
    if cfg.stock_align_mode == "cumulative":
        bounds = interval_bounds_cumulative(ticks, trades, cfg.stock_align_window_ms)
    else:
        bounds = interval_bounds_clock(ticks, trades)
    for i in range(n):
        if i not in bounds or i + 1 not in bounds:
            continue
        lo, hi = bounds[i], bounds[i + 1]
        if hi <= lo:
            continue
        out[i] = build_interval_alloc(ticks[i], ticks[i + 1], trades[lo:hi], cfg, spec)
    return out


def scale_alloc(alloc, target: float) -> list:
    """把分配量缩放到 target；target<=0 时返回空。"""
    total = sum(v for _, v in alloc)
    if total <= 0 or target <= 0:
        return []
    k = target / total
    return [(p, v * k) for p, v in alloc]
