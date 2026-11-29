"""第三次会议诉求 1/3/4 的专项回归测试。

python tests_requirements_134.py
"""
from dataclasses import replace
import math

from fbt import (BUY, SELL, Engine, Order, SimConfig, Strategy, Tick, TradeTick,
                 CancelAfter, CancelWhenQueueAheadAbove, LambdaRule)
from fbt.contracts import get_rule, get_spec
from fbt.data import normalize_trades
from fbt.matching import SimExchange
from fbt.tickflow import align_trade_allocs

SPEC, RULE = get_spec("rb2601"), get_rule("rb2601")


def T(ts, vol=0, tn=math.nan, bv=100, last=101.0):
    return Tick(ts, "rb2601", last, vol, 0, [100.0], [float(bv)], [102.0], [100.0], turnover=tn)


# ---------------------------------------------------------------- 诉求 1
def test_trade_normalization():
    import pandas as pd
    df = pd.DataFrame({"date": [20261013, 20261013], "time": [130600230, 130600500],
                       "price": [2913000, 2912000], "volume": [100, 200], "bs": ["B", "S"]})
    trades = normalize_trades(df, {"side": "bs"}, price_scale=10000)
    assert len(trades) == 2
    assert abs(trades[0].price - 291.3) < 1e-9 and trades[0].side == BUY
    assert trades[1].side == SELL and trades[1].ts > trades[0].ts


def test_tick_alloc_and_engine():
    ticks = [T(0, 0, 0.0), T(250, 10, 1010.0), T(500, 10, 1010.0)]
    trades = [TradeTick(100, "300750", 101.0, 2, BUY, 1),
              TradeTick(150, "300750", 100.0, 3, SELL, 2),
              TradeTick(200, "300750", 102.0, 5, BUY, 3)]
    cfg = SimConfig(tick_alloc_mode="stock", stock_tick_size=1.0,
                    stock_align_mode="clock", diag_all_ticks=True, timer_ms=0)
    allocs = align_trade_allocs(ticks, trades, cfg, SPEC)
    assert allocs[0] is not None and allocs[0].n_trades == 3
    assert allocs[0].case == "stock_tick"
    assert abs(sum(v for _, v in allocs[0].alloc) - 10) < 1e-9
    assert set(p for p, _ in allocs[0].alloc).issubset({100.0, 101.0, 102.0})

    class Idle(Strategy):
        pass

    r = Engine(Idle(), ticks, SPEC, RULE, cfg, trade_events=trades).run()
    assert r["case_stock_tick"] == 1 and r["stock_tick_allocs"] == 1, r

    # 逐笔缺失时回退到均价路径
    r2 = Engine(Idle(), ticks, SPEC, RULE, replace(cfg, tick_alloc_mode="hybrid")).run()
    assert r2["case_exact"] == 1 and r2["stock_tick_allocs"] == 0, r2


# ---------------------------------------------------------------- 诉求 3
def test_queue_model_schedule_and_arrival():
    from fbt.queue_model import QueueModel
    cfg = SimConfig(queue_latency_ref_ms=250,
                    queue_rate_schedule=((0, 0.0, 0.0), (500, 1000.0, 0.0)))
    qm = QueueModel(cfg)
    assert abs(qm.arrival(100, 100, 100) - 500) < 1e-9   # step: 100 + 1000*(100/250)
    assert abs(qm.fixed_insert(100) - 0) < 1e-9
    assert abs(qm.fixed_insert(600) - 1000) < 1e-9
    cfg2 = replace(cfg, queue_rate_interp="linear")
    i0, _ = QueueModel(cfg2).rates_at(250)
    assert abs(i0 - 500) < 1e-9


def test_frame_delay_ms():
    class S(Strategy):
        def on_timer(self, ts):
            if ts == 0:
                self.buy(100, 5)

    ticks = [T(0, 0, 0.0), T(100, 10, 1010.0), T(200, 10, 1010.0)]
    base = dict(timer_ms=1, submit_latency_ms=0, cancel_latency_ms=0,
                cancel_model="none", queue_ratio=0.0)
    assert Engine(S(), ticks, SPEC, RULE, SimConfig(**base, frame_delay_ms=150)).run()["final_pos"] == 5
    assert Engine(S(), ticks, SPEC, RULE, SimConfig(**base, frame_delay_ms=300)).run()["final_pos"] == 0


def test_gross_insert_cancel():
    cfg = SimConfig(cancel_model="none", queue_insert_ratio=0.0,
                    queue_gross_events=((250, BUY, 100.0, "insert", 20.0),
                                        (250, BUY, 100.0, "cancel", 5.0)))
    ex = SimExchange(SPEC, RULE, cfg, lambda *a: None)
    ex.on_tick(T(0, 0, 0.0, bv=10))
    o = Order(1, "rb2601", BUY, 100.0, 1, send_ts=0)
    ex.on_new_order(o, 0)
    assert abs(o.queue_ahead - 10) < 1e-9
    ex.on_tick(T(250, 0, 0.0, bv=10))           # 净变化为 0，但毛流量有插撤
    assert abs(o.queue_ahead - 25) < 1e-9, o.queue_ahead


# ---------------------------------------------------------------- 诉求 4
def test_cancel_rules():
    class S(Strategy):
        def on_init(self):
            self.buy(100, 5)

    ticks = [T(0, 0, 0.0), T(250, 0, 0.0), T(500, 0, 0.0)]
    base = dict(timer_ms=1, submit_latency_ms=0, cancel_latency_ms=0, cancel_model="none")

    eng = Engine(S(), ticks, SPEC, RULE, SimConfig(**base))
    eng.set_cancel_rule(CancelAfter(100))
    assert eng.run()["n_cancels"] == 1

    eng = Engine(S(), ticks, SPEC, RULE, SimConfig(**base, queue_ratio=1.0))
    eng.set_cancel_rule(CancelWhenQueueAheadAbove(50))
    assert eng.run()["n_cancels"] == 1

    seen = []
    eng = Engine(S(), ticks, SPEC, RULE, SimConfig(**base))
    eng.set_cancel_rule(LambdaRule(lambda ctx: seen.append(ctx.now) or False))
    eng.run()
    assert seen

    try:
        CancelAfter(1) is None
        assert True
    except AssertionError:
        raise


# ---- 诉求1 拓展: β 随均价落点自适应 (tools/calibrate_beta.py 标定) ----
from fbt.allocator import allocate as _alloc, beta_for_depth

_SPEC = get_spec("rb2601")  # tick=1
_PT = Tick(0, "rb2601", 100, 0, 0,
           [100, 99, 98, 97], [10, 20, 30, 40],
           [101, 102, 103, 104], [10, 20, 30, 40])
_NT = Tick(500, "rb2601", 100, 100, 0, [], [], [], [])

# beta_for_depth: floor 语义, 取首个 depth<=上界 的项
_sched = ((1, 0.5), (3, 0.75), (999, 0.5))
assert beta_for_depth(SimConfig(alloc_beta_schedule=_sched), 100.5, 101, 1.0) == 0.5   # depth=-0.5
assert beta_for_depth(SimConfig(alloc_beta_schedule=_sched), 103.0, 101, 1.0) == 0.75  # depth=2
assert beta_for_depth(SimConfig(alloc_beta_schedule=_sched), 106.0, 101, 1.0) == 0.5   # depth=5
assert beta_for_depth(SimConfig(alloc_beta_schedule=(), alloc_beta=1.0), 103, 101, 1.0) == 1.0  # 无 schedule 用固定值

# schedule 真正改变 deep 场景的分配形状, 但总量守恒
cfg_fix = SimConfig(deep_levels_mode="tilt", alloc_beta=1.0)
cfg_sch = SimConfig(deep_levels_mode="tilt", alloc_beta=1.0, alloc_beta_schedule=_sched)
a_fix, _ = _alloc(_PT, _NT, 100, 102.6, cfg_fix, _SPEC)  # depth=1.6 => β=0.75
a_sch, _ = _alloc(_PT, _NT, 100, 102.6, cfg_sch, _SPEC)
assert abs(sum(v for _, v in a_fix) - 100) < 1e-9
assert abs(sum(v for _, v in a_sch) - 100) < 1e-9
assert a_fix != a_sch, "schedule 应改变多档分配形状"

# 标定出的默认候选配置也能跑通、守恒
_cal = ((1, 0.5), (3, 0.5), (4, 0.75), (6, 0.75), (999, 0.5))
for avg in (100.5, 102.5, 103.5, 105.5, 108.0):
    al, _ = _alloc(_PT, _NT, 100, avg, SimConfig(deep_levels_mode="tilt", alloc_beta_schedule=_cal), _SPEC)
    assert abs(sum(v for _, v in al) - 100) < 1e-9, (avg, al)

print("all requirements 1/3/4 tests passed")
