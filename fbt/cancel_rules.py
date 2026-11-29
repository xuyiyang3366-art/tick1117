"""准则化撤单函数。

这里解决的是“按什么准则撤”，与 Engine.cancel/SimExchange.on_cancel 的“怎么执行撤”分开。
规则既可用内置组合，也可传入任意 callable(ctx)->bool 的自定义函数。
"""
from __future__ import annotations
from dataclasses import dataclass
from .core import BUY, SELL


@dataclass
class CancelContext:
    order: object                 # 策略视角订单
    exchange_order: object | None # 交易所视角订单（含 queue_ahead）
    now: int
    tick: object | None
    spec: object
    pos: int = 0


class CancelRule:
    def should_cancel(self, ctx: CancelContext) -> bool:
        raise NotImplementedError

    def __call__(self, ctx: CancelContext) -> bool:
        return self.should_cancel(ctx)


class LambdaRule(CancelRule):
    def __init__(self, fn):
        if not callable(fn):
            raise TypeError("fn must be callable")
        self.fn = fn

    def should_cancel(self, ctx):
        return bool(self.fn(ctx))


class CancelAfter(CancelRule):
    """挂单超过 age_ms 仍未成交则撤。"""

    def __init__(self, age_ms: int):
        self.age_ms = int(age_ms)

    def should_cancel(self, ctx):
        return ctx.now - ctx.order.send_ts >= self.age_ms


class CancelWhenQueueAheadAbove(CancelRule):
    """前方排队量超过 lots 则撤；交易所侧无订单时不触发。"""

    def __init__(self, lots: float):
        self.lots = float(lots)

    def should_cancel(self, ctx):
        return ctx.exchange_order is not None and ctx.exchange_order.queue_ahead > self.lots


class CancelWhenPriceAway(CancelRule):
    """限价单偏离盘口超过 ticks 跳则撤（买单低于买一、卖单高于卖一）。"""

    def __init__(self, ticks: float):
        self.ticks = float(ticks)

    def should_cancel(self, ctx):
        tick, spec = ctx.tick, ctx.spec
        if tick is None or ctx.order.price <= 0:
            return False
        if ctx.order.side == BUY and tick.bid1 == tick.bid1:
            return tick.bid1 - ctx.order.price >= self.ticks * spec.tick_size
        if ctx.order.side == SELL and tick.ask1 == tick.ask1:
            return ctx.order.price - tick.ask1 >= self.ticks * spec.tick_size
        return False


class CancelWhenFillProbBelow(CancelRule):
    """用显示量粗估成交概率 display/(display+queue_ahead)，低于阈值则撤。"""

    def __init__(self, prob: float):
        if not 0.0 <= prob <= 1.0:
            raise ValueError("prob must be in [0, 1]")
        self.prob = prob

    def should_cancel(self, ctx):
        o, tick = ctx.exchange_order, ctx.tick
        if o is None or tick is None:
            return False
        vols = tick.bid_v if o.side == BUY else tick.ask_v
        prices = tick.bid_p if o.side == BUY else tick.ask_p
        disp = dict(zip(prices, vols)).get(o.price, 0.0) if prices else 0.0
        if disp <= 0:
            return True
        p = disp / (disp + max(0.0, o.queue_ahead))
        return p < self.prob


class CompositeCancelRule(CancelRule):
    """多个规则的 any/all 组合。"""

    def __init__(self, *rules, mode: str = "any"):
        if mode not in ("any", "all"):
            raise ValueError("mode must be any or all")
        self.rules, self.mode = rules, mode

    def should_cancel(self, ctx):
        results = [bool(r(ctx)) for r in self.rules]
        return any(results) if self.mode == "any" else all(results)
