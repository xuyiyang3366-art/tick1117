"""成交价位分配穷举测试：落点 × 跨档数 × 越界 × 缺档 × 涨跌停。

断言：每种场景都有分支接住；手数守恒、金额守恒（使用 avg 越界模式，不引入降级）。
python tests_allocator_exhaustive.py
"""
from itertools import product
import math

from fbt import SimConfig, Tick
from fbt.allocator import allocate
from fbt.contracts import get_spec

SPEC = get_spec("rb2601")                      # tick_size=1, multiplier=10
TICK = SPEC.tick_size


def book(kind):
    if kind == "full":
        return ([100, 99, 98, 97, 96], [10, 20, 30, 40, 50],
                [101, 102, 103, 104, 105], [10, 20, 30, 40, 50])
    if kind == "gap":                          # 买二缺档，卖三缺档
        return ([100, 98, 97, 96], [10, 30, 40, 50],
                [101, 102, 104, 105], [10, 20, 40, 50])
    if kind == "one_side_bid":
        return ([100, 99, 98], [10, 20, 30], [], [])
    return ([], [], [101, 102, 103], [10, 20, 30])


def mk_tick(ts, last, vol, kind, limit):
    bp, bv, ap, av = book(kind)
    up, lo = (200.0, 1.0) if limit == "normal" else (100.0, 100.0)
    return Tick(ts, "rb2601", last, vol, 0, bp, bv, ap, av, up, lo)


CASES = ["exact", "inside_spread", "between_l1_l2", "deep", "beyond_depth", "no_book"]
MODES = [
    dict(inside_spread_mode=m) for m in ("linear_bid_ask", "last_anchored", "at_last", "nearest")
] + [
    dict(between_levels_mode=m) for m in ("linear_two", "with_last", "at_inner", "at_outer", "at_last")
] + [
    dict(deep_levels_mode=m) for m in ("linear_two", "with_last", "tilt_depth", "tilt_uniform", "tilt")
] + [
    dict(beyond_depth_mode=m) for m in ("avg", "deepest", "skip", "extend", "last", "mid", "sweep", "depth_weighted")
]

n = 0
for kind, limit, mode_i in product(("full", "gap", "one_side_bid", "one_side_ask"),
                                   ("normal", "limit"), range(len(MODES))):
    prev = mk_tick(0, 100.5, 0.0, kind, limit)
    mode = MODES[mode_i]
    # 只有在“线性/指数倾斜/均价兜底”这类可解模式下，金额才按设计守恒。
    conserve = (
        mode.get("inside_spread_mode", "last_anchored") in ("linear_bid_ask", "last_anchored")
        and mode.get("between_levels_mode", "linear_two") in ("linear_two", "with_last")
        and mode.get("deep_levels_mode", "tilt_depth") in ("linear_two", "with_last", "tilt_depth", "tilt_uniform", "tilt")
        and mode.get("beyond_depth_mode", "avg") in ("avg", "extend")
    )
    for avg in (96.0, 97.5, 99.5, 100.0, 100.5, 101.0, 101.5, 103.5, 105.0, 108.0):
        for dv in (1.0, 12.34, 100.0):
            kwargs = {"beyond_depth_mode": "avg"}
            kwargs.update(mode)
            cfg = SimConfig(**kwargs)
            tick = mk_tick(500, avg, dv, kind, limit)
            alloc, case = allocate(prev, tick, dv, avg, cfg, SPEC)
            assert case in CASES or case == "degraded", (kind, avg, case)
            n += 1
            total = sum(v for _, v in alloc)
            if mode.get("beyond_depth_mode") != "skip":
                assert abs(total - dv) < 1e-6, (kind, avg, dv, case, alloc)
            if conserve and case not in ("degraded", "skip"):
                weighted = sum(p * v for p, v in alloc)
                assert abs(weighted - avg * dv) < 1e-6 * max(1.0, abs(avg * dv)), \
                    (kind, limit, avg, dv, case, mode, alloc, weighted)

print(f"exhaustive allocator cases passed: {n}")
