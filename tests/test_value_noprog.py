"""밸류 무진전 정리 그림자 — 순수 판정·요약·리포트 검증(네트워크·DB 쓰기 0)."""
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from src.eval import value_noprog as NP

KST = timezone(timedelta(hours=9))


def _ts(d: date, hh=10) -> float:
    return datetime(d.year, d.month, d.day, hh, tzinfo=KST).timestamp()


def _bars(start: date, highs, closes):
    out, d = [], start
    for h, c in zip(highs, closes):
        d += timedelta(days=1)
        out.append((d, float(h), float(c)))
    return out


D0 = date(2027, 1, 4)


def _pos(**kw):
    p = {"symbol": "005930", "market": "KR", "state": "open", "avg_price": 100.0,
         "opened_at": _ts(D0), "closed_at": None, "exit_price": None}
    p.update(kw)
    return p


def test_fires_when_no_progress_and_compares_to_open_mark():
    bars = _bars(D0, [103] * 25, [98] * 19 + [96] + [90] * 5)
    r = NP.evaluate(_pos(), bars, 20, 0.05)
    assert r["status"] == "fired"
    assert r["shadow_ret"] == pytest.approx(-0.04)      # 20번째 봉 종가 96
    assert r["actual_ret"] == pytest.approx(-0.10)      # 보유 — 최근 종가 90
    assert r["delta"] == pytest.approx(0.06)
    assert r["final"] is False and r["open"] is True


def test_progressed_when_peak_reaches_threshold():
    bars = _bars(D0, [100] * 10 + [105.5] + [100] * 14, [99] * 25)
    assert NP.evaluate(_pos(), bars, 20, 0.05)["status"] == "progressed"


def test_pending_before_n_bars():
    r = NP.evaluate(_pos(), _bars(D0, [101] * 7, [100] * 7), 20, 0.05)
    assert r["status"] == "pending" and r["days_left"] == 13


def test_entry_day_bar_excluded():
    bars = [(D0, 200.0, 100.0)] + _bars(D0, [101] * 20, [99] * 20)  # 진입일 고가는 무시
    assert NP.evaluate(_pos(), bars, 20, 0.05)["status"] == "fired"


def test_exited_before_day_n_not_applicable():
    bars = _bars(D0, [101] * 25, [95] * 25)
    p = _pos(state="closed", closed_at=_ts(D0 + timedelta(days=10)), exit_price=80.0)
    assert NP.evaluate(p, bars, 20, 0.05)["status"] == "exited_before"
    p2 = _pos(state="closed", closed_at=_ts(D0 + timedelta(days=5)), exit_price=80.0)
    assert NP.evaluate(p2, bars[:8], 20, 0.05)["status"] == "exited_before"


def test_closed_after_day_n_uses_exit_price_final():
    bars = _bars(D0, [101] * 40, [97] * 40)
    p = _pos(state="closed", closed_at=_ts(D0 + timedelta(days=35)), exit_price=88.0)
    r = NP.evaluate(p, bars, 20, 0.05)
    assert r["final"] is True and r["delta"] == pytest.approx(0.09)


def test_closed_without_exit_price_unknown_delta():
    bars = _bars(D0, [101] * 40, [97] * 40)
    p = _pos(state="closed", closed_at=_ts(D0 + timedelta(days=35)), exit_price=None)
    r = NP.evaluate(p, bars, 20, 0.05)
    assert r["status"] == "fired" and r["delta"] is None
    s = NP.summarize([r])
    assert s["fired"] == 1 and s["known"] == 0 and s["mean_delta"] is None


def test_us_entry_uses_local_date():
    # 23:40 KST 진입 = 미 동부 같은 날 09:40 → 그날 봉은 진입일(제외)
    d = date(2027, 1, 4)
    p = _pos(symbol="AAPL", market="US",
             opened_at=datetime(2027, 1, 4, 23, 40, tzinfo=KST).timestamp())
    bars = [(d, 300.0, 100.0)] + _bars(d, [101] * 20, [99] * 20)
    assert NP.evaluate(p, bars, 20, 0.05)["status"] == "fired"


def test_judge_rules():
    assert NP.judge({"final": 3}).startswith("표본 부족")
    ok = {"final": 8, "final_mean_delta": 0.01, "final_sum_delta": 0.08}
    assert NP.judge(ok).startswith("기준 충족")
    bad = {"final": 9, "final_mean_delta": -0.01, "final_sum_delta": -0.09}
    assert NP.judge(bad).startswith("기준 미충족")


def test_build_splits_oos_and_lists_now_targets():
    old = _pos(symbol="000001", opened_at=_ts(date(2026, 10, 1)))
    new = _pos(symbol="000002", opened_at=_ts(D0))
    flat = {
        "000001": _bars(date(2026, 10, 1), [101] * 30, [97] * 30),
        "000002": _bars(D0, [101] * 30, [97] * 30),
    }
    res = NP.build([old, new], lambda s, m: flat[s])
    main = res["variants"][res["main"]]
    assert main["replay"]["fired"] == 2 and main["oos"]["fired"] == 1
    assert {r["symbol"] for r in res["now_targets"]} == {"000001", "000002"}
    md = NP.to_markdown(res)
    assert "무진전 정리 그림자" in md and "000002" in md
    assert NP.weekly_lines(res)[0].startswith("무진전 정리 그림자 표본외: 발동 1")


def test_build_survives_bars_failure():
    def boom(s, m):
        raise RuntimeError("network")
    res = NP.build([_pos()], boom)
    assert res["variants"][res["main"]]["replay"]["fired"] == 0


def test_load_value_positions_filters_by_strategy_or_meta(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE positions (symbol, market, state, avg_price, opened_at, closed_at,"
                 " exit_price, strategy, meta)")
    rows = [("A", "KR", "open", 1, 1, None, None, "value", None),
            ("B", "KR", "closed", 1, 2, 3, 1.1, "brain", '{"source": "value"}'),
            ("C", "KR", "open", 1, 3, None, None, "swing", '{"source": "brain"}'),
            ("D", "KR", "armed", 1, 4, None, None, "value", None)]
    conn.executemany("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?)", rows)
    got = [p["symbol"] for p in NP.load_value_positions(conn)]
    assert got == ["A", "B"]


def test_weekly_report_appends_section(tmp_path):
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location(
        "wr", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "weekly_report.py")
    wr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wr)
    res = NP.build([_pos()], lambda s, m: _bars(D0, [101] * 30, [97] * 30))
    NP.save(res, tmp_path)
    md, lines = wr._with_noprog("# R", ["x"], tmp_path)
    assert "## 밸류 무진전 정리 그림자" in md and len(lines) == 2
    md2, lines2 = wr._with_noprog("# R", ["x"], tmp_path / "none")
    assert md2 == "# R" and lines2 == ["x"]
