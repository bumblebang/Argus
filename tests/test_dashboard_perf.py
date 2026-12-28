"""0-F 성과 카드·주간 리포트 — NAV 기간 수익·곡선, 슬리브 기간 경계, 신호 요약, 리포트 3줄, HTML."""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from src import dashboard_perf as P
from src.engine.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import dashboard as dash  # noqa: E402

DATES = [(date(2026, 12, 1) + timedelta(days=i)).isoformat() for i in range(18)
         if (date(2026, 12, 1) + timedelta(days=i)).weekday() < 5]


def _nav(book, d, eq, bench, ccy):
    return {"date": d, "book": book, "ccy": ccy, "equity": eq, "cash": eq / 2, "mv": eq / 2,
            "ext_flow": 0.0, "gross_exposure": 0.5, "bench": bench, "fx_usdkrw": 1400.0,
            "source": "backfill", "created_at": 1.0}


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "b.db")
    for i, d in enumerate(DATES):
        st.upsert_nav(_nav("KR", d, 1000.0 * (1.01 ** i), {"069500": 100.0}, "KRW"))
        st.upsert_nav(_nav("US", d, 100.0, {"SPY": 50.0 * (1.02 ** i)}, "USD"))
        rows = [{"date": d, "book": "KR", "sleeve": "value", "pnl": 0.0 if i == 0 else
                 1000.0 * (1.01 ** i) - 1000.0 * (1.01 ** (i - 1)), "realized": 0.0,
                 "cost_basis": 500.0, "mv": 500.0, "n": 1, "source": "backfill"},
                {"date": d, "book": "KR", "sleeve": "residual", "pnl": 0.0, "source": "backfill"}]
        st.upsert_sleeves(rows)
    return st


def test_nav_overview_windows_and_curve(store):
    nav = P.nav_overview(store)
    kr, us = nav["KR"], nav["US"]
    n = len(DATES) - 1
    assert kr["summary"]["twr"] == pytest.approx(1.01 ** n - 1)
    w1 = [d for d in DATES if d > (date.fromisoformat(DATES[-1]) - timedelta(days=7)).isoformat()]
    assert kr["w1"]["n"] == len(w1)
    assert kr["w1"]["twr"] == pytest.approx(1.01 ** len(w1) - 1)
    assert us["w1"]["bench"] == pytest.approx(1.02 ** len(w1) - 1) and us["w1"]["twr"] == 0
    assert kr["curve"][-1]["twr"] == pytest.approx(kr["summary"]["twr"])
    assert nav["TOTAL"]["summary"]["n_days"] > 0 and nav["TOTAL"]["ccy"] == "KRW"


def test_curve_thins_points_keeps_last():
    daily = [{"date": str(i), "r": 0.001, "bench_r": None} for i in range(500)]
    c = P._curve(daily, max_points=50)
    assert len(c) == 50 and c[-1]["twr"] == pytest.approx(1.001 ** 500 - 1)


def test_sleeve_overview_week_matches_nav_week(store):
    nav = P.nav_overview(store)
    wk = P.sleeve_overview(store, nav, recent_days=7)["KR"]
    # 슬리브 기여 합(단리) ≈ 같은 기간 일간 수익률 합
    w = [d["r"] for d in nav["KR"]["daily"] if d["date"] > (date.fromisoformat(DATES[-1])
                                                             - timedelta(days=7)).isoformat()]
    assert wk["value"]["contrib"] == pytest.approx(sum(w))
    assert P.sleeve_overview(store, nav)["US"] == {}


def test_signal_overview(tmp_path):
    assert P.signal_overview(tmp_path) == {"asof": None, "rows": []}
    (tmp_path / "signal_registry_latest.json").write_text(json.dumps({
        "asof": 1, "today": "2026-12-20", "signals": {
            "a": {"note": "n", "markets": {"KR": [{"name": "x − y", "status": "harmful",
                                                   "spread_pp": -1.0, "ci95": [-2, -0.5],
                                                   "n_treat": 40, "n_base": 50,
                                                   "recent60": {"spread_pp": -3.0}}]}},
            "b": {"markets": {}, "error": "E"}}}), encoding="utf-8")
    rows = P.signal_overview(tmp_path)["rows"]
    assert rows[0]["status"] == "harmful" and rows[0]["recent60"] == -3.0
    assert rows[1] == {"id": "b", "market": "—", "name": "—", "status": "no_data",
                       "error": "E", "note": None}


def test_weekly_report_lines_and_changes(store, tmp_path):
    (tmp_path / "signal_registry_latest.json").write_text(json.dumps({
        "today": "t", "signals": {"a": {"markets": {"KR": [
            {"name": "x − y", "status": "effective", "spread_pp": 2.0, "ci95": [0.5, 3.0]}]}}}}),
        encoding="utf-8")
    prev = {"rows": [{"id": "a", "market": "KR", "name": "x − y", "status": "inconclusive"}]}
    md, lines = P.weekly_report(store, tmp_path, {}, prev_signals=prev)
    assert "## 수익률" in md and "| KR | 밸류 |" in md and "유효 1 · 역효과 0" in md
    assert lines[0].startswith("이번 주 수익률") and lines[1].startswith("한국 ")
    assert "가장 보탬 된 매매: 한국 밸류" in lines[3]
    assert lines[4:] == ["판단 성적 변화 1건",
                         "- 한국 · a x − y: 판단 보류 → 도움 됨 (기대대로 맞고 있어요)"]
    _, lines2 = P.weekly_report(store, tmp_path, {}, prev_signals=None)
    assert lines2[4].startswith("판단 성적: 지난주와 같음")


def test_dashboard_perf_card_renders(store, tmp_path):
    perf = P.gather_perf(store, tmp_path, {})
    html = dash._perf_card_html({"perf": perf})
    assert "성과 · 일별 NAV 원장" in html and "<svg" in html and "밸류" in html
    assert "argus signals" in html                       # 레지스트리 미실행 안내
    strip = dash._perf_strip_html({"perf": perf})
    assert "TOTAL" in strip and "vs 지수" in strip
    assert "오류" in dash._perf_card_html({"perf": {"error": "boom"}})
    assert "비어 있음" in dash._perf_card_html({"perf": {"nav": {}}})
    assert dash._perf_strip_html({}) == ""
    assert "부족" in dash._curve_svg([{"twr": 0.1}])
