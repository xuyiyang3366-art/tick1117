"""诉求2：50ms 子盘口重建专项测试 + A/B 对照。"""
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fbt.core import Tick, TradeTick, SimConfig, BUY, SELL
from fbt.intra_book import build_intra_books, expand_ticks_with_intra

SPEC = type("S", (), {"tick_size": 1.0, "multiplier": 10})()


def mk_ticks():
    prev = Tick(1000, "fg605", 3000, 1000, 500,
                [2999, 2998, 2997, 2996, 2995], [10, 20, 30, 40, 50],
                [3000, 3001, 3002, 3003, 3004], [10, 20, 30, 40, 50],
                turnover=1000 * 3000 * 10)
    nxt = Tick(1250, "fg605", 3002, 1060, 500,
               [3001, 3000, 2999, 2998, 2997], [15, 25, 30, 40, 50],
               [3002, 3003, 3004, 3005, 3006], [5, 15, 25, 35, 45],
               turnover=1060 * 3002 * 10)
    return prev, nxt


def mk_trades():
    return [TradeTick(1010, "fg605", 3000, 10, BUY),
            TradeTick(1080, "fg605", 3001, 20, BUY),
            TradeTick(1150, "fg605", 3002, 20, SELL),
            TradeTick(1220, "fg605", 3001, 10, SELL)]


def test_sub_count_and_bounds():
    prev, nxt = mk_ticks()
    for ms, expect in [(50, 5), (100, 3), (250, 1)]:  # 0=引擎层关闭展开, 不在此测
        cfg = SimConfig(intra_tick_ms=ms)
        r = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg)
        assert r.n_sub == expect, (ms, r.n_sub, expect)
        assert len(r.books) == expect
        assert r.books[0].ts == prev.ts + (nxt.ts - prev.ts) / expect
        assert r.books[-1].ts == nxt.ts
    print("  sub count/bounds OK")


def test_endpoint_exact():
    prev, nxt = mk_ticks()
    for mode in ("event_rebuild", "uniform_split"):
        cfg = SimConfig(intra_tick_ms=50, intra_book_mode=mode)
        r = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg)
        b = r.books[-1]
        assert b.ts == nxt.ts and b.volume == nxt.volume and b.oi == nxt.oi
        assert b.last == nxt.last and b.turnover == nxt.turnover
        assert b.bid_p == nxt.bid_p and b.bid_v == nxt.bid_v
        assert b.ask_p == nxt.ask_p and b.ask_v == nxt.ask_v
    print("  endpoint exact OK")


def test_volume_conservation():
    prev, nxt = mk_ticks()
    dv = nxt.volume - prev.volume
    for mode in ("event_rebuild", "uniform_split"):
        cfg = SimConfig(intra_tick_ms=50, intra_book_mode=mode)
        r = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg)
        assert abs(sum(r.vol_by_sub) - dv) < 1e-9, (mode, r.vol_by_sub)
        assert abs(r.books[-1].volume - nxt.volume) < 1e-9
        for a in r.alloc_by_sub:
            assert all(v >= 0 for _, v in a)
    print("  volume conservation OK")


def test_event_vs_uniform_differ():
    prev, nxt = mk_ticks()
    cfg_e = SimConfig(intra_tick_ms=50, intra_book_mode="event_rebuild")
    cfg_u = SimConfig(intra_tick_ms=50, intra_book_mode="uniform_split")
    re = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg_e)
    ru = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg_u)
    assert re.source == "trades" and ru.source == "uniform"
    assert re.vol_by_sub != ru.vol_by_sub, "逐笔给形状应与均分不同"
    assert any(abs(a - b) > 1e-9 for a, b in zip(re.vol_by_sub, ru.vol_by_sub))
    print("  event vs uniform differ OK:", [round(x, 1) for x in re.vol_by_sub],
          "vs", [round(x, 1) for x in ru.vol_by_sub])


def test_deterministic():
    prev, nxt = mk_ticks()
    cfg = SimConfig(intra_tick_ms=50)
    a = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg)
    b = build_intra_books(prev, nxt, mk_trades(), SPEC, cfg)
    assert [x.volume for x in a.books] == [x.volume for x in b.books]
    assert a.vol_by_sub == b.vol_by_sub
    print("  deterministic OK")


def test_expand_ticks():
    prev, nxt = mk_ticks()
    nxt2 = Tick(1500, "fg605", 3003, 1120, 500,
                [3002, 3001, 3000, 2999, 2998], [20, 30, 40, 50, 60],
                [3003, 3004, 3005, 3006, 3007], [15, 25, 35, 45, 55],
                turnover=1120 * 3003 * 10)
    ticks = [prev, nxt, nxt2]
    cfg = SimConfig(intra_tick_ms=50)
    exp = expand_ticks_with_intra(ticks, mk_trades(), SPEC, cfg)
    assert exp[0] is prev
    assert exp[-1].ts == nxt2.ts and exp[-1].volume == nxt2.volume
    # 每个原始快照都应是展开序列里的一个点（端点严格还原 => 无缝衔接）
    for t in ticks:
        assert any(x.ts == t.ts and x.volume == t.volume for x in exp), t.ts
    off = SimConfig(intra_tick_ms=0)
    assert expand_ticks_with_intra(ticks, mk_trades(), SPEC, off) == ticks
    print("  expand ticks OK:", len(ticks), "->", len(exp))


def test_ab_futures_sample():
    """用 FG605 真实样本跑 A/B：原始 vs 50ms 展开，比较我方成交手数。"""
    sys.path.insert(0, str(ROOT / "examples"))
    from fbt.data import read_file, normalize, build_ticks
    from fbt.contracts import get_spec, get_rule
    from fbt import Engine, SimConfig
    from simple_mm import SimpleMM

    data = ROOT / "data" / "snap_FG605_2026-03-02_2026-03-02.xlsx"
    if not data.exists():
        print("  A/B skipped (no FG605 sample)")
        return
    ticks = build_ticks(normalize(read_file(str(data)), None, True), "fg605")
    spec, rule = get_spec("fg605"), get_rule("fg605")

    def run(ms):
        cfg = SimConfig(submit_latency_ms=5, cancel_latency_ms=5, timer_ms=10,
                        queue_ratio=1.0, cancel_model="prob", intra_tick_ms=ms)
        eng = Engine(SimpleMM(dict(half_spread_ticks=1, size=1, max_pos=5)), ticks, spec, rule, cfg)
        return eng.run(), len(eng.ticks)

    r0, n0 = run(0)
    r50, n50 = run(50)
    assert n50 > n0 * 3, (n0, n50)
    print(f"  A/B OK: tick {n0} -> {n50} ({n50/n0:.1f}x), "
          f"orders {r0.get('n_orders')} -> {r50.get('n_orders')}, "
          f"trades {r0.get('n_trades')} -> {r50.get('n_trades')}")


if __name__ == "__main__":
    test_sub_count_and_bounds()
    test_endpoint_exact()
    test_volume_conservation()
    test_event_vs_uniform_differ()
    test_deterministic()
    test_expand_ticks()
    test_ab_futures_sample()
    print("all 50ms intra-book tests passed")
