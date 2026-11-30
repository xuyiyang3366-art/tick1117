"""单合约单交易日的事件驱动回测引擎。

事件: 交易所tick(直接按序推进) + 堆里的 [订单/撤单到达交易所, 策略收到行情, 回报到达策略, 定时器]。
同一时刻的先后顺序: 交易所tick < 订单到达 < 策略收行情 < 回报 < 定时器。
"""
from __future__ import annotations
import heapq, math
from .core import *
from .matching import SimExchange
from .contracts import ContractSpec, ExchangeRule
from .tickflow import align_trade_allocs
from .intra_book import expand_ticks_with_intra
from .cancel_rules import CancelContext

K_ARRIVE, K_STRAT_TICK, K_REPORT, K_TIMER = 1, 2, 3, 4


class Engine:
    def __init__(self, strategy, ticks: list, spec: ContractSpec, rule: ExchangeRule,
                 cfg: SimConfig, trading_day: str = "", trade_events: list | None = None):
        self.strategy, self.spec, self.rule, self.cfg = strategy, spec, rule, cfg
        self.trade_events = sorted(trade_events or [], key=lambda t: (t.ts, t.trade_index, t.channel))
        # 50ms 子盘口重建（探索性）：在数据层展开 tick，事件循环自然按子节奏推进
        self.intra_enabled = bool(getattr(cfg, "intra_tick_ms", 0))
        self.raw_ticks = list(ticks)
        if self.intra_enabled:
            self.ticks = expand_ticks_with_intra(self.raw_ticks, self.trade_events, spec, cfg)
        else:
            self.ticks = list(ticks)
        self.trade_allocs = (align_trade_allocs(self.ticks, self.trade_events, cfg, spec)
                             if self.trade_events else [None] * max(0, len(self.ticks) - 1))
        self.instrument = self.ticks[0].instrument
        self.trading_day = trading_day
        self.ex = SimExchange(spec, rule, cfg, self._ex_emit)
        self.heap, self._seq = [], 0
        self.now, self.pos = 0, 0
        self.orders: dict[int, Order] = {}     # 策略视角的存活订单
        self._oid = 1
        self._cancel_pending: set = set()
        self.last_tick: Tick | None = None
        self._i = 0
        self.equity_curve: list = []
        self.n_cancel_sent = 0
        self.cancel_rule = None           # 准则化撤单函数

    # ---------------- 策略 -> 引擎 ----------------
    def send_order(self, side, price, qty, otype=LIMIT, tif=GFD) -> int:
        oid = self._oid; self._oid += 1
        args = (oid, self.instrument, side, float(price), int(qty), otype, tif)
        self.orders[oid] = Order(*args, send_ts=self.now)
        self._push(self.now + self.cfg.submit_latency_ms, K_ARRIVE, ("new", Order(*args, send_ts=self.now)))
        return oid

    def cancel(self, oid: int) -> bool:
        if oid not in self.orders or oid in self._cancel_pending:
            return False
        self._cancel_pending.add(oid)
        self.n_cancel_sent += 1
        self._push(self.now + self.cfg.cancel_latency_ms, K_ARRIVE, ("cancel", oid))
        return True

    def set_cancel_rule(self, rule):
        """设置准则化撤单函数；None 关闭。规则在每个事件点后评估。"""
        self.cancel_rule = rule

    def _apply_cancel_rules(self):
        if self.cancel_rule is None or not self.orders:
            return
        for oid in list(self.orders):
            if oid in self._cancel_pending:
                continue
            o = self.orders[oid]
            if not o.active:
                continue
            ctx = CancelContext(o, self.ex.orders.get(oid), self.now,
                                self.last_tick, self.spec, self.pos)
            try:
                hit = bool(self.cancel_rule(ctx))
            except Exception:
                raise
            if hit:
                self.cancel(oid)

    # ---------------- 内部 ----------------
    def _push(self, t, kind, payload):
        self._seq += 1
        heapq.heappush(self.heap, (t, kind, self._seq, payload))

    def _ex_emit(self, ts, payload):
        self._push(ts + self.cfg.report_latency_ms, K_REPORT, payload)

    def _on_report(self, p):
        st = self.strategy
        if p[0] == "trade":
            t: Trade = p[1]
            self.pos += t.side * t.qty
            st.on_trade(t)
        elif p[0] == "order":
            _, oid, status, filled, avg, reason = p
            o = self.orders.get(oid)
            if o is None: return
            o.status, o.filled, o.avg_price, o.reason = status, filled, avg, reason
            if not o.active:
                self.orders.pop(oid, None); self._cancel_pending.discard(oid)
            st.on_order(o)
        else:  # cancel_reject
            _, oid, reason = p
            self._cancel_pending.discard(oid)
            o = self.orders.get(oid)
            if o is not None:
                o.reason = reason
                st.on_order(o)

    def _timer(self, t):
        cfg = self.cfg
        if self.last_tick is None: return
        if t - self.last_tick.ts > cfg.session_gap_ms:       # 休市: 跳到下一个tick再恢复
            if self._i < len(self.ticks):
                self._push(self.ticks[self._i].ts + cfg.md_latency_ms, K_TIMER, None)
            return
        self.strategy.on_timer(t)
        nxt = t + cfg.timer_ms
        if nxt <= self.ticks[-1].ts + cfg.md_latency_ms + cfg.timer_ms:
            self._push(nxt, K_TIMER, None)

    # ---------------- 主循环 ----------------
    def run(self) -> dict:
        ticks, n, heap, cfg = self.ticks, len(self.ticks), self.heap, self.cfg
        INF = float("inf")
        self.strategy._eng = self
        self.strategy.on_init()
        timer_started, last_sample = cfg.timer_ms <= 0, -INF
        while True:
            tt = ticks[self._i].ts if self._i < n else INF
            te = heap[0][0] if heap else INF
            if tt == INF and te == INF: break
            if tt <= te:
                i = self._i
                tk = ticks[i]; self._i += 1
                self.now = tk.ts
                if i < len(self.trade_allocs) and self.trade_allocs[i] is not None:
                    self.ex.set_trade_alloc(self.trade_allocs[i])
                else:
                    self.ex.clear_trade_alloc()
                self.ex.on_tick(tk)
                if tk.ts - last_sample >= cfg.equity_sample_ms:
                    last_sample = tk.ts
                    self.equity_curve.append((tk.ts, self._equity(tk.mid)))
                self._push(tk.ts + cfg.md_latency_ms, K_STRAT_TICK, tk)
                if not timer_started:
                    timer_started = True
                    self._push(tk.ts + cfg.md_latency_ms, K_TIMER, None)
                self._apply_cancel_rules()
                continue
            t, kind, _, p = heapq.heappop(heap)
            self.now = t
            if kind == K_ARRIVE:
                if p[0] == "new": self.ex.on_new_order(p[1], t)
                else: self.ex.on_cancel(p[1], t)
            elif kind == K_STRAT_TICK:
                self.last_tick = p
                self.strategy.on_tick(p)
            elif kind == K_REPORT:
                self._on_report(p)
            else:
                self._timer(t)
            self._apply_cancel_rules()
        # 收盘: 撤掉所有挂单, 再把在途回报处理完
        self.ex.cancel_all(self.now)
        while heap:
            t, kind, _, p = heapq.heappop(heap)
            self.now = t
            if kind == K_REPORT: self._on_report(p)
        self.strategy.on_finish()
        return self._summary()

    def _equity(self, mark: float) -> float:
        return self.ex.cash + self.ex.pos * mark * self.spec.multiplier - self.ex.fees

    def _summary(self) -> dict:
        ex, mark = self.ex, self.ticks[-1].mid
        gross = ex.cash + ex.pos * mark * self.spec.multiplier
        return dict(
            trading_day=self.trading_day, instrument=self.instrument, n_ticks=len(self.ticks),
            n_orders=ex.n_orders, n_rejected=ex.n_rejected, n_cancels=self.n_cancel_sent,
            n_trades=len(ex.trades), volume=ex.volume,
            maker_ratio=(ex.maker_volume / ex.volume) if ex.volume else 0.0,
            final_pos=ex.pos, max_abs_pos=ex.max_abs_pos,
            pnl_gross=gross, fees=ex.fees, pnl_net=gross - ex.fees,
            avg_from_turnover=ex.n_avg_turnover, avg_fallback_last=ex.n_avg_fallback,
            **{f"case_{k}": ex.case_count.get(k, 0)
               for k in ("exact", "inside_spread", "between_l1_l2", "deep", "beyond_depth", "degraded",
                         "no_book", "legacy", "stock_tick", "stock_tick_capped", "stock_tick_unavailable")},
            stock_tick_allocs=len(self.trade_allocs) - self.trade_allocs.count(None) if self.trade_allocs else 0,
            dir_flags=ex.n_dir_flag, n_alloc=ex.n_alloc,
            alloc_err_mean_ticks=(ex.alloc_err_sum / ex.n_alloc) if ex.n_alloc else 0.0, alloc_err_max_ticks=ex.alloc_err_max,
            alloc_abs_amount_err=ex.alloc_amount_err,
            aggr_buy_vol=ex.aggr["buy"], aggr_sell_vol=ex.aggr["sell"], aggr_mid_vol=ex.aggr["mid"])
