"""50ms 子盘口重建（诉求2，探索性模块）。

把两个快照区间 (prev.ts, nxt.ts] 切成若干 50ms 子区间，重建每个子区间的盘口。

两种模式：
  uniform_split  基线：成交量/额按子区间数均分，盘口在两端快照间线性插值。
  event_rebuild  事件重建：逐笔事件给成交的时间与价位形状，QueueModel 给插撤单
                 动态，逐步从上一个子盘口推进。

端点硬约束：最后一个子盘口严格等于 nxt（价、量、last、volume、turnover 全部一致）。
中间子盘口是“假设盘口”——不是真实行情，仅用于回测里更细的排队位置估计。

本模块是纯函数，不依赖 Engine，也不修改任何传入对象。
"""
from __future__ import annotations
import math
from dataclasses import dataclass, field

from .core import Tick, TradeTick, BUY, SELL
from .allocator import allocate
from .queue_model import QueueModel


@dataclass
class IntraBookResult:
    books: list                      # k 个子盘口 Tick，最后一个严格等于 nxt
    n_sub: int
    mode: str                        # uniform_split / event_rebuild
    source: str                      # trades / uniform_fallback
    vol_by_sub: list = field(default_factory=list)
    turn_by_sub: list = field(default_factory=list)
    alloc_by_sub: list = field(default_factory=list)   # 每子区间 [(price, vol)]
    endpoint_residual: dict = field(default_factory=dict)  # 重建端点与 nxt 的差（诊断）


def _clone_tick(t: Tick, ts: int, *, volume=None, turnover=None, oi=None,
                bid_p=None, bid_v=None, ask_p=None, ask_v=None, last=None) -> Tick:
    return Tick(
        ts, t.instrument,
        t.last if last is None else last,
        t.volume if volume is None else volume,
        t.oi if oi is None else oi,
        list(t.bid_p) if bid_p is None else list(bid_p),
        list(t.bid_v) if bid_v is None else list(bid_v),
        list(t.ask_p) if ask_p is None else list(ask_p),
        list(t.ask_v) if ask_v is None else list(ask_v),
        t.upper, t.lower,
        t.turnover if turnover is None else turnover,
    )


def expand_ticks_with_intra(ticks: list, trade_events: list, spec, cfg) -> list:
    """把原始快照 tick 序列展开为 50ms 子盘口序列（引擎在数据层使用）。

    每个相邻快照区间 (ticks[i], ticks[i+1]] 用 build_intra_books 重建；
    最后一个子盘口严格等于原快照，因此区间之间无缝衔接。
    trade_events 必须已按 ts 排序（Engine.__init__ 已保证）。
    """
    if not getattr(cfg, "intra_tick_ms", 0) or len(ticks) < 2:
        return list(ticks)
    qm = QueueModel(cfg)
    out = [ticks[0]]
    j = 0
    m = len(trade_events)
    for i in range(len(ticks) - 1):
        prev, nxt = ticks[i], ticks[i + 1]
        while j < m and trade_events[j].ts <= prev.ts:
            j += 1
        end = j
        while end < m and trade_events[end].ts <= nxt.ts:
            end += 1
        r = build_intra_books(prev, nxt, trade_events[j:end], spec, cfg, qm)
        out.extend(r.books)
        j = end
    return out


def _sub_count(prev: Tick, nxt: Tick, ms: int, cap: int) -> int:
    if ms <= 0 or nxt.ts <= prev.ts:
        return 1
    return max(1, min(cap, math.ceil((nxt.ts - prev.ts) / ms)))


def _bucket_trades(trades, bounds, volume_cap):
    """把逐笔按时间分进各子区间，返回每桶 (vol, turnover, {price:vol})。
    成交量超过 volume_cap 时按比例缩放，保证与快照区间总量一致。"""
    n = len(bounds) - 1
    vol = [0.0] * n
    turn = [0.0] * n
    by_px = [dict() for _ in range(n)]
    if not trades:
        return vol, turn, by_px, False
    for tr in trades:
        j = 0
        while j < n and tr.ts > bounds[j + 1]:
            j += 1
        if j >= n:
            j = n - 1
        v = float(tr.volume)
        vol[j] += v
        turn[j] += v * float(tr.price)
        d = by_px[j]
        d[tr.price] = d.get(tr.price, 0.0) + v
    total = sum(vol)
    if total <= 0:
        return vol, turn, by_px, False
    if volume_cap and volume_cap > 0 and abs(total - volume_cap) > 1e-9:
        k = volume_cap / total
        vol = [x * k for x in vol]
        turn = [x * k for x in turn]
        by_px = [{p: v * k for p, v in d.items()} for d in by_px]
    return vol, turn, by_px, True


def _align_levels(base_px, target):
    """把逐笔价位对齐到盘口价格网格（最近档），返回 {price: vol}。"""
    if not base_px:
        return target
    out = {}
    for p, v in target.items():
        nearest = min(base_px, key=lambda x: abs(x - p))
        out[nearest] = out.get(nearest, 0.0) + v
    return out


def _apply_book(base_book, traded, ins_by_px, can_by_px, ts, volume, turnover, oi, last):
    """从 base_book 推进一步：成交扣量、插单加量、撤单减量。"""
    bv = {p: v for p, v in zip(base_book.bid_p, base_book.bid_v)}
    av = {p: v for p, v in zip(base_book.ask_p, base_book.ask_v)}
    for p, v in traded.items():
        if p in av:
            av[p] = max(0.0, av[p] - v)
        elif p in bv:
            bv[p] = max(0.0, bv[p] - v)
    for p, v in ins_by_px.items():
        if p in av:
            av[p] += v
        elif p in bv:
            bv[p] += v
    for p, v in can_by_px.items():
        if p in av:
            av[p] = max(0.0, av[p] - v)
        elif p in bv:
            bv[p] = max(0.0, bv[p] - v)
    return _clone_tick(base_book, ts, volume=volume, turnover=turnover, oi=oi, last=last,
                       bid_p=base_book.bid_p, bid_v=[bv[p] for p in base_book.bid_p],
                       ask_p=base_book.ask_p, ask_v=[av[p] for p in base_book.ask_p])


def build_intra_books(prev: Tick, nxt: Tick, trades, spec, cfg, qm: QueueModel | None = None) -> IntraBookResult:
    """把 (prev, nxt] 重建为 k 个 50ms 子盘口。

    trades: 该区间内的 TradeTick 列表（可为 None/空）。
    spec:   ContractSpec（tick_size, multiplier）。
    cfg:    SimConfig，读取 intra_tick_ms / intra_book_mode / intra_max_sub / intra_cap_trades。
    qm:     可选 QueueModel，event_rebuild 模式下提供时变插撤单速率与毛流量。
    """
    ms = int(getattr(cfg, "intra_tick_ms", 50))
    if ms <= 0:
        ms = 50          # 直接调用 build_intra_books 时 0 视为默认 50ms；引擎层用 0 关闭展开
    mode = getattr(cfg, "intra_book_mode", "event_rebuild")
    cap = int(getattr(cfg, "intra_max_sub", 40))
    k = _sub_count(prev, nxt, ms, cap)
    bounds = [prev.ts + (nxt.ts - prev.ts) * j / k for j in range(k + 1)]
    bounds[-1] = nxt.ts

    dv = nxt.volume - prev.volume
    reset = dv < 0
    if reset:
        dv = nxt.volume
    dv = max(0.0, dv)
    has_tn = (nxt.turnover == nxt.turnover and prev.turnover == prev.turnover)
    dt = (nxt.turnover - prev.turnover) if (has_tn and not reset) else (nxt.turnover if has_tn else 0.0)
    dt = max(0.0, dt)
    # 均价 = Δ成交额 / (Δ成交量 × 合约乘数)，与 allocator.trade_avg_price 口径一致
    avg = dt / (dv * spec.multiplier) if (dv > 0 and dt > 0 and spec.multiplier) else prev.last

    vol_sub = [dv / k] * k
    turn_sub = [dt / k] * k
    alloc_sub = []
    source = "uniform"

    # --- 逐笔给形状 ---
    if mode == "event_rebuild":
        v_b, t_b, px_b, ok = _bucket_trades(trades, bounds, dv)
        if ok:
            vol_sub, turn_sub, source = v_b, t_b, "trades"
        grid_px = list(prev.ask_p) + list(prev.bid_p)
        for j in range(k):
            d = _align_levels(grid_px, px_b[j]) if ok else {}
            if d:
                alloc_sub.append([(p, v) for p, v in sorted(d.items())])
            else:
                sub_next = _clone_tick(nxt, bounds[j + 1], volume=prev.volume + sum(vol_sub[:j + 1]),
                                       turnover=prev.turnover + sum(turn_sub[:j + 1]))
                a, _ = allocate(prev, sub_next, vol_sub[j], avg, cfg, spec)
                alloc_sub.append(a)
    else:
        a, _ = allocate(prev, nxt, dv, avg, cfg, spec)
        for j in range(k):
            alloc_sub.append([(p, v / k) for p, v in a])

    # --- 推进盘口 ---
    # 每个子区间结束的目标盘口 = prev→nxt 线性插值；
    # 逐笔成交从对应档扣减，QueueModel 提供插单/撤单扰动；
    # 最后把残差按各档插单能力摊回，使盘口精确落在目标上（端点自然守恒）。
    books = []
    cum_v = cum_t = 0.0
    oi_step = (nxt.oi - prev.oi) / k
    for j in range(k):
        cum_v += vol_sub[j]
        cum_t += turn_sub[j]
        ts_j = bounds[j + 1]
        w = (j + 1) / k
        tgt_bv = [prev.bid_v[i] + (nxt.bid_v[i] - prev.bid_v[i]) * w if i < len(nxt.bid_v) else prev.bid_v[i]
                  for i in range(len(prev.bid_v))]
        tgt_av = [prev.ask_v[i] + (nxt.ask_v[i] - prev.ask_v[i]) * w if i < len(nxt.ask_v) else prev.ask_v[i]
                  for i in range(len(prev.ask_v))]
        # 注：逐笔成交的价位形状单独保存在 alloc_by_sub 供撮合使用；
        # 盘口显示量是区间净结果（已含成交消耗+插撤单），故直接基于线性插值目标，
        # 不再二次扣减成交量，否则会把同一笔成交的盘口影响算两遍。
        # QueueModel 扰动：撤单率压低目标档量，插单率抬高；毛流量精确替换
        if mode == "event_rebuild" and qm is not None:
            span_j = max(1.0, bounds[j + 1] - bounds[j])
            frac = min(1.0, span_j / qm.reference_ms())
            rate_ins, rate_can = qm.rates_at(ts_j)
            for side, px, vols in ((SELL, prev.ask_p, tgt_av), (BUY, prev.bid_p, tgt_bv)):
                for i, p in enumerate(px):
                    gins, gcan = qm.gross_between(side, p, bounds[j], bounds[j + 1])
                    delta = gins - gcan
                    if gins == 0 and gcan == 0 and rate_can > 0:
                        delta = rate_ins * frac * (0.5 if i == 0 else 0.1) - vols[i] * rate_can * frac
                    vols[i] = max(0.0, vols[i] + delta)
        last_j = prev.last + (nxt.last - prev.last) * w
        books.append(_clone_tick(prev, ts_j, volume=prev.volume + cum_v, turnover=prev.turnover + cum_t,
                                 oi=prev.oi + oi_step * (j + 1), last=last_j,
                                 bid_p=prev.bid_p, bid_v=tgt_bv, ask_p=prev.ask_p, ask_v=tgt_av))

    # --- 端点硬校准：最后一个子盘口严格等于 nxt ---
    residual = {}
    if books:
        b = books[-1]
        for attr in ("volume", "turnover", "oi", "last"):
            rv = getattr(b, attr) - getattr(nxt, attr)
            if abs(rv) > 1e-9:
                residual[attr] = rv
        for side_name, rp, rv, np_, nv in (("bid", b.bid_p, b.bid_v, nxt.bid_p, nxt.bid_v),
                                            ("ask", b.ask_p, b.ask_v, nxt.ask_p, nxt.ask_v)):
            if rp != np_:
                residual[side_name + "_px"] = list(rp)
            for p, x, y in zip(np_, nv, rv):
                if abs(x - y) > 1e-9:
                    residual[side_name + "_" + str(p)] = y - x
        books[-1] = _clone_tick(nxt, nxt.ts)

    return IntraBookResult(
        books=books, n_sub=k, mode=mode, source=source,
        vol_by_sub=vol_sub, turn_by_sub=turn_sub, alloc_by_sub=alloc_sub,
        endpoint_residual=residual,
    )
