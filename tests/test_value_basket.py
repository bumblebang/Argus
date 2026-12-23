"""밸류 묶음 그림자 포트폴리오 — 시점 복원(미래 정보 차단)·변형 선택·주간 재구성·비용·요약."""
import json
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pytest

from src.eval import value_basket as VB

KST = VB.KST


def _ts(d: date, h=9, m=0):
    return datetime.combine(d, dtime(h, m), KST).timestamp()


def _bdays(a: date, b: date):
    d, out = a, []
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _bdays(date(2026, 4, 1), date(2026, 9, 30))


def _path(kind):
    out, px = {}, 100.0
    for i, d in enumerate(DAYS):
        if kind == "steady":
            px *= 1.001
        elif kind == "wild":
            px *= 1.05 if i % 2 == 0 else 0.955
        elif kind == "flat":
            px = 100.0
        elif kind == "down":
            px *= 0.999
        out[d] = px
    return out


CLOSES = {"069500": _path("flat"), "SPY": _path("flat"),
          "000001": _path("steady"), "000002": _path("wild"), "000003": _path("down"),
          "AAA": _path("steady"), "BBB": _path("wild")}


def closes_fn(s):
    return CLOSES.get(s, {})


def _rec(sym, d, stance="undervalued", conv=0.5, score=None, mkt=None, h=9):
    r = {"symbol": sym, "ts": _ts(d, h), "stance": stance, "conviction": conv,
         "market": mkt or ("KR" if sym[0].isdigit() else "US")}
    if score is not None:
        r["score"] = score
    return r


def test_undervalued_at_blocks_future_and_stale_and_uses_last_stance():
    h = sorted([_rec("000001", date(2026, 7, 1)),
                _rec("000002", date(2026, 7, 1)),
                _rec("000002", date(2026, 7, 3), stance="fair"),      # 마지막 판정 fair → 제외
                _rec("000003", date(2026, 5, 1)),                     # 30일 초과 → 제외
                _rec("000004", date(2026, 7, 10))],                   # 미래 → 제외
               key=lambda r: r["ts"])
    got = VB.undervalued_at(h, VB.cut_ts(date(2026, 7, 6), "KR"), "KR")
    assert set(got) == {"000001"}


def test_cut_ts_us_is_after_us_close():
    d = date(2026, 7, 6)
    assert VB.cut_ts(d, "US") == datetime.combine(d + timedelta(days=1), dtime(6, 0), KST).timestamp()
    assert VB.cut_ts(d, "KR") == datetime.combine(d, dtime(15, 30), KST).timestamp()


def test_pick_variants():
    day = date(2026, 7, 6)
    cand = {"000001": {"conviction": 0.4, "score": 0.9}, "000002": {"conviction": 0.7},
            "000003": {"conviction": 0.6, "score": 0.1}}
    assert VB.pick("breadth", cand, "KR", day, closes_fn) == ["000001", "000002", "000003"]
    assert VB.pick("conv5", cand, "KR", day, closes_fn)[0] == "000002"
    # score 없으면 conviction 으로 대체: 0.9, 0.7(대체), 0.1
    assert VB.pick("score5", cand, "KR", day, closes_fn) == ["000001", "000002", "000003"]
    assert VB.pick("lowvol5", cand, "KR", day, closes_fn)[-1] == "000002"   # 가장 변동 큼 = 마지막
    assert VB.pick("mixed5", cand, "KR", day, closes_fn) == VB.pick("lowvol5", cand, "KR", day,
                                                                     closes_fn)
    us = {"AAA": {"conviction": 0.4}, "BBB": {"conviction": 0.9}}
    assert set(VB.pick("mixed5", us, "US", day, closes_fn)) == {"AAA", "BBB"}
    with pytest.raises(ValueError):
        VB.pick("nope", cand, "KR", day, closes_fn)


def test_simulate_weekly_rebalance_cost_and_returns():
    h = [_rec("000001", date(2026, 7, 1))]
    sim = VB.simulate("KR", "breadth", h, closes_fn, start=date(2026, 7, 6), end=date(2026, 7, 17))
    path = sim["path"]
    assert path[0][0] == date(2026, 7, 7)
    # 첫 재구성은 매수만(편도 교체율 0.5) → 왕복 비용의 절반, 이후 같은 종목이라 비용 없음
    n = len(path)
    expect = (1 - VB.COST["KR"] * 0.5) * 1.001 ** n
    assert path[-1][1] == pytest.approx(expect, rel=1e-9)
    assert path[-1][2] == pytest.approx(1.0)                 # 지수 평평
    assert sim["avg_n"] == 1
    assert sim["turnover"] == pytest.approx(0.25)            # (0.5 + 0) / 재구성 2회


def test_simulate_empty_basket_holds_cash():
    sim = VB.simulate("KR", "breadth", [], closes_fn, start=date(2026, 7, 6), end=date(2026, 7, 10))
    assert all(p[1] == pytest.approx(1.0) for p in sim["path"])


def test_summarize_rebases_at_oos_start():
    path = [(date(2026, 7, 1), 1.10, 1.0), (date(2026, 7, 2), 1.21, 1.0),
            (date(2026, 7, 3), 1.089, 1.1)]
    s = VB.summarize(path, since=date(2026, 7, 2))
    assert s["cum"] == pytest.approx(1.089 / 1.10 - 1)
    assert s["bench"] == pytest.approx(0.10)
    assert s["mdd"] == pytest.approx(1.089 / 1.21 - 1)
    assert VB.summarize(path, since=date(2026, 8, 1))["cum"] is None


def test_build_save_and_weekly_lines(tmp_path):
    # 매주 재판정(30일 만료 안 되게)
    h = []
    for d in _bdays(date(2026, 7, 1), date(2026, 9, 30))[::5]:
        h += [_rec("000001", d), _rec("000002", d, conv=0.8), _rec("AAA", d), _rec("BBB", d, conv=0.8)]
    h.sort(key=lambda r: r["ts"])
    res = VB.build(tmp_path, history=h, closes_fn=closes_fn, oos_start=date(2026, 8, 3))
    kr = res["markets"]["KR"]["variants"]
    assert set(kr) == {v for v, _ in VB.VARIANTS}
    assert kr["breadth"]["avg_n"] == pytest.approx(2.0, abs=0.01)
    # 저변동성 5 = 두 종목 모두(5개 미만), 확신도 5 도 동일 → 같은 결과
    assert kr["conv5"]["oos"]["cum"] == pytest.approx(kr["breadth"]["oos"]["cum"])
    assert kr["breadth"]["oos"]["from"] >= "2026-08-03"
    assert res["markets"]["KR"]["basket_now"] == 2
    lines = VB.weekly_lines(res)
    assert len(lines) == 2 and lines[0].startswith("묶음 KR 표본외")
    VB.save(res, tmp_path)
    md = (tmp_path / VB.LATEST_MD).read_text(encoding="utf-8")
    assert "저변동성 5" in md and "표본 외 시작 2026-08-03" in md
    assert json.loads((tmp_path / VB.LATEST_JSON).read_text(encoding="utf-8"))["oos_start"] == "2026-08-03"


def test_build_without_history(tmp_path):
    assert VB.build(tmp_path, history=[], closes_fn=closes_fn)["markets"] == {}


def test_symbols_to_refresh_includes_benchmarks():
    now = _ts(date(2026, 7, 10))
    h = [_rec("000001", date(2026, 7, 1)), _rec("000009", date(2026, 1, 1)),
         _rec("000002", date(2026, 7, 2), stance="fair")]
    got = VB.symbols_to_refresh(h, now=now)
    assert "000001" in got and "000009" not in got and "000002" not in got
    assert {"069500", "SPY"} <= got


def test_weekly_report_appends_basket(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import weekly_report as WR
    md, lines = WR._with_basket("# r", ["a", "b", "c"], tmp_path)
    assert lines == ["a", "b", "c"]                         # 파일 없으면 그대로
    h = [_rec("000001", date(2026, 7, 1)), _rec("AAA", date(2026, 7, 1))]
    VB.save(VB.build(tmp_path, history=h, closes_fn=closes_fn, oos_start=date(2026, 8, 3)), tmp_path)
    md, lines = WR._with_basket("# r", ["a", "b", "c"], tmp_path)
    assert len(lines) == 5 and "## 밸류 묶음 그림자 포트폴리오" in md


def test_cheap_variant_ranks_by_pb_and_pe_and_adjusts_for_price_move():
    day = date(2026, 7, 6)
    flat = lambda s: {day: 100.0}
    f = lambda pb, pe, price=100.0: {"price": price, "fundamentals": {"pb": pb, "pe_trailing": pe}}
    cand = {"A": f(0.5, 5), "B": f(1.0, 10), "C": f(-9.0, 4), "D": f(2.0, None), "E": {"conviction": 1}}
    got = VB.pick("cheap5", cand, "US", day, flat)
    assert got[0] == "A" and got[-1] == "D"          # 적자·자본잠식은 싸다고 보지 않음
    assert "E" not in got                             # 재무 기록 없음 → 제외
    # B 가 판정 뒤 4분의 1로 떨어졌으면 지금은 A 보다 싸다
    assert VB.pick("cheap5", {"A": f(0.5, 5), "B": f(1.0, 10, price=400.0)}, "US", day, flat)[0] == "B"
    many = {f"S{i:02d}": f(i + 1, i + 1) for i in range(15)}
    assert len(VB.pick("cheap5", many, "US", day, flat)) == 5
    assert VB.pick("cheap10", many, "US", day, flat) == [f"S{i:02d}" for i in range(10)]


def test_cheap_variant_has_no_replay(tmp_path):
    h = [_rec("000001", d) for d in _bdays(date(2026, 7, 1), date(2026, 9, 30))[::5]]
    for r in h[len(h) // 2:]:                       # 기록은 중간부터 시작
        r["fundamentals"] = {"pb": 0.5, "pe_trailing": 5}
    cut = date(2026, 9, 1)
    kr = VB.build(tmp_path, history=h, closes_fn=closes_fn,
                  oos_start=cut)["markets"]["KR"]["variants"]
    assert kr["cheap5"]["replay"]["cum"] is None
    assert kr["cheap5"]["avg_n"] == 1.0
    assert kr["cheap5"]["oos"]["cum"] == pytest.approx(kr["breadth"]["oos"]["cum"])


def test_seed_fills_only_missing_fundamentals(tmp_path):
    rows = [{"ts": 1.5, "symbol": "A", "stance": "undervalued"},
            {"ts": 2.5, "symbol": "A", "stance": "undervalued", "fundamentals": {"pb": 9}}]
    (tmp_path / VB.HISTORY_FILE).write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    assert "fundamentals" not in VB.load_history(tmp_path)[0]          # 시드 없으면 그대로
    seed = {"A|1.5": {"fundamentals": {"pb": 1}}, "A|2.5": {"fundamentals": {"pb": 1}}}
    (tmp_path / VB.SEED_FILE).write_text(json.dumps(seed), encoding="utf-8")
    h = VB.load_history(tmp_path)
    assert h[0]["fundamentals"] == {"pb": 1} and h[1]["fundamentals"] == {"pb": 9}
