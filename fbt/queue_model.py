"""队列变化模型（函数化）。

旧实现把插单/撤单写成几处内联的常量公式；这里把它们收拢成可替换的模型：
  - initial/arrival: 订单到达前按经过时间推算队列变化，可用时变速率表；
  - interval: 区间内固定插单 δ/ξ 与时变速率；
  - gross: 支持外部提供逐笔撤单/插单事件（毛流量），避免净变化把两者抵消；
  - cancel: 市场方撤单推进队列的标准函数。

SimConfig 里的旧参数全部保留；queue_model_enabled=False 时撮合器走旧内联路径。
"""
from __future__ import annotations
from bisect import bisect_right
import math

from .queue_flow import arrival_queue, cancel_ahead, insert_ahead


class QueueModel:
    def __init__(self, cfg, rng=None):
        self.cfg, self.rng = cfg, rng
        sched = sorted((tuple(x) for x in cfg.queue_rate_schedule), key=lambda x: x[0])
        self.schedule = [(float(x[0]), float(x[1]), float(x[2])) for x in sched]
        events = []
        for e in cfg.queue_gross_events:
            ts, side, price, kind, lots = e
            if kind not in ("insert", "cancel") or lots <= 0:
                continue
            events.append((float(ts), int(side), float(price), kind, float(lots)))
        self.gross = sorted(events, key=lambda x: x[0])
        self._gross_ts = [e[0] for e in self.gross]

    # ---- 时变速率 -------------------------------------------------------
    def rates_at(self, ts: float) -> tuple[float, float]:
        """返回 (每个参考间隔插单量, 每个参考间隔撤单比例)。"""
        if not self.schedule:
            return self.cfg.queue_insert_lots, self.cfg.queue_cancel_rate
        s = self.schedule
        if ts <= s[0][0]:
            return s[0][1], s[0][2]
        if ts >= s[-1][0]:
            return s[-1][1], s[-1][2]
        j = bisect_right([x[0] for x in s], ts) - 1
        t0, i0, c0 = s[j]
        t1, i1, c1 = s[j + 1]
        w = (ts - t0) / (t1 - t0) if t1 > t0 else 0.0
        if self.cfg.queue_rate_interp == "linear":
            return i0 + (i1 - i0) * w, c0 + (c1 - c0) * w
        return i0, c0                      # step

    def reference_ms(self) -> float:
        return max(1.0, float(self.cfg.queue_latency_ref_ms or self.cfg.timer_ms or 250))

    def fixed_insert(self, ts: float) -> float:
        return max(0.0, self.rates_at(ts)[0])

    def fixed_cancel(self, ts: float) -> float:
        return min(1.0, max(0.0, self.rates_at(ts)[1]))

    # ---- 到达前 ---------------------------------------------------------
    def arrival(self, initial: float, elapsed_ms: float, ts: float) -> float:
        cfg = self.cfg
        fraction = min(1.0, max(0.0, elapsed_ms / self.reference_ms()))
        if self.schedule:
            ins, can = self.rates_at(ts)
            return max(0.0, initial * (1.0 - can * fraction) + ins * fraction)
        if not cfg.queue_latency_ref_ms:
            return initial
        return arrival_queue(initial, elapsed_ms, cfg.queue_latency_ref_ms,
                             cfg.queue_latency_insert_lots, cfg.queue_latency_cancel_fraction)

    # ---- 区间毛流量 ------------------------------------------------------
    def gross_between(self, side: int, price: float, start_ts: float, end_ts: float) -> tuple[float, float]:
        """返回 (insert_lots, cancel_lots)。价格用最小变动价位容差匹配。"""
        left, right = bisect_right(self._gross_ts, start_ts), bisect_right(self._gross_ts, end_ts)
        tol = 1e-9
        ins = can = 0.0
        for _, sd, px, kind, lots in self.gross[left:right]:
            if sd == side and abs(px - price) <= tol:
                if kind == "insert":
                    ins += lots
                else:
                    can += lots
        return ins, can

    def apply_gross(self, ahead: float, ins: float, can: float, own_before: float = 0.0) -> float:
        """先插后撤；撤单只削减排在我方前面的外部队列。"""
        ext = max(0.0, ahead - own_before)
        if ins > 0:
            ext += ins * self.cfg.queue_gross_share
        if can > 0:
            ext = max(0.0, ext - can * self.cfg.queue_gross_share)
        return ext + own_before

    # ---- 标准撤单推进 ---------------------------------------------------
    def cancel_update(self, ahead: float, remaining: float, displayed: float,
                      model: str, share: float, fraction: float = 1.0) -> float:
        return cancel_ahead(ahead, remaining, displayed, model, share, fraction)

    def insert_update(self, net_added: float, share: float, fraction: float = 1.0) -> float:
        return insert_ahead(net_added, share, fraction)
