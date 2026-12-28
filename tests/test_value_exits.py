"""밸류 매도 추적 — 보전율·청산 후 수익·이전 트레일 규칙 비교."""
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.eval import value_exits as VX

KST = timezone(timedelta(hours=9))


def _ts(d: date, hh=10) -> float:
    return datetime(d.year, d.month, d.day, hh, tzinfo=KST).timestamp()


def _days(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _flat(start, prices):
    return [(d, p, p, p, p) for d, p in zip(_days(start, len(prices)), prices)]


def _pos(**kw):
    base = {"symbol": "000001", "market": "KR", "state": "closed", "avg_price": 100.0,
            "opened_at": _ts(date(2026, 12, 28)), "closed_at": _ts(date(2027, 1, 11)),
            "exit_price": 111.6, "exit_reason": "trail_stop", "stop_price": 111.6,
            "trail_peak": 120.0, "trail_active": True}
    return {**base, **kw}


def test_keep_ratio_and_after_returns():
    bars = _flat(date(2027, 1, 12), [112.0, 113, 114, 115, 122.76] + [120.0] * 20)
    r = VX.evaluate(_pos(), bars)
    assert r["status"] == "closed" and r["peak"] == pytest.approx(0.20)
    assert r["ret"] == pytest.approx(0.116) and r["keep"] == pytest.approx(0.58)
    assert r["giveback"] == pytest.approx(0.084)
    assert r["after"]["5"] == pytest.approx(0.10, abs=1e-3)
    assert r["new_rule"] and not r["backfill"]


def test_old_rule_sells_later_at_wider_stop_or_marks_at_horizon():
    # 최고 120: 12% 선 105.6 / 19.2% 선 96.96. 104 까지 하락 → 12% 만 발동.
    bars = _flat(date(2027, 1, 12), [110.0, 104.0] + [118.0] * 18)
    r = VX.evaluate(_pos(), bars)
    w12, w19 = r["old"]["w12"], r["old"]["w19"]
    assert w12["sold"] and w12["ret"] == pytest.approx(0.04)          # 갭 하락 → 시가 체결
    assert w12["delta"] == pytest.approx(0.116 - 0.04)
    assert not w19["sold"] and w19["final"] and w19["ret"] == pytest.approx(0.18)
    assert w19["delta"] == pytest.approx(0.116 - 0.18)


def test_old_rule_intraday_break_fills_at_stop_and_ratchets_peak():
    d = _days(date(2027, 1, 12), 2)
    # 첫날 고가 150 → 둘째 날 12% 선 132
    bars = [(d[0], 120, 150, 119, 148), (d[1], 140, 141, 130, 131)]
    r = VX.old_rule(120.0, 0.12, bars)
    assert r["sold"] and r["price"] == pytest.approx(132.0) and r["date"] == str(d[1])


def test_old_rule_unfinished_window_not_final():
    r = VX.evaluate(_pos(), _flat(date(2027, 1, 12), [112.0] * 5))
    assert r["old"]["w12"]["final"] is False


def test_non_trail_exit_and_pre_rule_exit_have_no_old_rule_comparison():
    bars = _flat(date(2026, 11, 2), [112.0] * 80)
    assert "old" not in VX.evaluate(_pos(exit_reason="brain"), bars)
    old = VX.evaluate(_pos(opened_at=_ts(date(2026, 11, 2)), closed_at=_ts(date(2026, 12, 1))), bars)
    assert "old" not in old and not old["new_rule"]


def test_peak_falls_back_to_bars_held_only():
    bars = [(date(2026, 12, 28), 1, 999, 1, 100), (date(2026, 12, 29), 100, 130, 99, 110),
            (date(2027, 1, 11), 110, 888, 100, 105)]          # 진입일·청산일 고가는 제외
    r = VX.evaluate(_pos(trail_peak=None), bars)
    assert r["peak"] == pytest.approx(0.30)


def test_losing_exit_without_gain_has_no_keep_ratio():
    r = VX.evaluate(_pos(trail_peak=None, exit_price=80.0, exit_reason="stop"), [])
    assert r["peak"] == 0 and r["keep"] is None and r["ret"] == pytest.approx(-0.20)


def test_gain_turned_into_loss_keeps_zero():
    r = VX.evaluate(_pos(exit_price=88.0), [])
    assert r["keep"] == 0 and r["giveback"] == pytest.approx(0.32)


def test_missing_exit_price_and_open_position():
    assert VX.evaluate(_pos(exit_price=None), [])["status"] == "no_price"
    o = VX.evaluate(_pos(state="open", closed_at=None, exit_price=None, stop_price=111.6),
                    _flat(date(2026, 12, 29), [110.0, 115.0]))
    assert o["status"] == "open" and o["ret"] == pytest.approx(0.15) and o["trail"]
    assert o["stop"] == pytest.approx(0.116)


def test_build_excludes_backfill_and_survives_bar_failure():
    bf = _pos(symbol="000002", opened_at=_ts(date(2026, 12, 1)), closed_at=_ts(date(2026, 12, 23)))

    def bars(s, m):
        if s == "000003":
            raise RuntimeError("x")
        return _flat(date(2026, 12, 24), [112.0] * 60)
    res = VX.build([_pos(), bf, _pos(symbol="000003")], bars)
    assert res["trail"]["n"] == 2 and res["trail"]["backfill"] == 1
    assert res["trail"]["final"] == 1                       # 일봉 없는 건은 확정 아님
    assert "표본 부족 (확정 1/8)" == res["judge"]
    md = VX.to_markdown(res)
    assert "trail_stop (소급)" in md and "000003" in md
    assert VX.to_markdown(json.loads(json.dumps(res))) == md   # 저장·재로딩 후에도 동일


def test_judge_rules():
    o = lambda a, b: {"w12": {"mean_delta": a}, "w19": {"mean_delta": b}}
    assert VX.judge(o(1, 1), 7).startswith("표본 부족")
    assert VX.judge(o(0.01, 0.02), 8).startswith("새 규칙 유지")
    assert "재검토" in VX.judge(o(-0.01, -0.02), 8)
    assert VX.judge(o(0.01, -0.02), 8).startswith("엇갈림")


def test_load_and_empty_build(tmp_path):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE positions (symbol, market, state, avg_price, opened_at, closed_at, "
              "exit_price, exit_reason, stop_price, strategy, meta)")
    rows = [("A", "value", json.dumps({"trail_peak": 12.5, "trail_active": True})),
            ("B", "llm", json.dumps({"source": "value"})), ("C", "llm", "{}"), ("D", "value", "깨짐")]
    for s, st, m in rows:
        c.execute("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (s, "US", "open", 10, 1.0, None, None, None, 8, st, m))
    got = {p["symbol"]: p for p in VX.load_value_positions(c)}
    assert set(got) == {"A", "B", "D"} and got["A"]["trail_peak"] == 12.5
    res = VX.build([], lambda s, m: [])
    assert "아직 매도 없음 · 아직 판단하기 일러요 (0/" in VX.weekly_lines(res)[0] and "밸류 매도 추적" in VX.to_markdown(res)


def test_weekly_report_appends_section(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import weekly_report as WR
    assert WR._with_exits("# R", ["x"], tmp_path) == ("# R", ["x"])
    VX.save(VX.build([_pos()], lambda s, m: []), tmp_path)
    md, lines = WR._with_exits("# R", ["x"], tmp_path)
    assert "## 밸류 매도 추적" in md and len(lines) == 2
    (tmp_path / VX.LATEST_JSON).write_text("{}", encoding="utf-8")
    assert WR._with_exits("# R", ["x"], tmp_path) == ("# R", ["x"])
