"""휴장일 — 정적 캘린더 + 토스 통보, 미갱신 경보."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import src.market_hours as mh
from src.datasources import market_calendar as mc
from src.eval import nav

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
TZ = {"KR": KST, "US": ET}


@pytest.fixture(autouse=True)
def _caches(tmp_path, monkeypatch):
    path = tmp_path / "market_sessions.json"
    monkeypatch.setattr(mh, "_SESSIONS_CACHE", path)
    monkeypatch.setattr(mc, "CACHE_PATH", path)


def _at(market, iso, hour=11):
    y, m, d = map(int, iso.split("-"))
    return datetime(y, m, d, hour, 0, tzinfo=TZ[market])


class _Client:
    def __init__(self, today):
        self.today = today

    def get_market_calendar(self, market, date=None):
        return {"today": self.today}


US_NULL = {"dayMarket": None, "preMarket": None, "regularMarket": None, "afterMarket": None}


def _kr_open(iso):
    return {"date": iso, "integrated": {
        "preMarket": None, "afterMarket": None,
        "regularMarket": {"startTime": f"{iso}T09:00:00+09:00",
                          "endTime": f"{iso}T15:30:00+09:00"}}}


# ── 정적 표 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("market,iso", [
    ("KR", "2026-07-17"), ("KR", "2027-01-01"), ("US", "2027-01-01"),
    ("KR", "2027-02-09"), ("KR", "2027-05-03"), ("KR", "2027-07-19"),
    ("US", "2027-06-18"), ("US", "2027-12-24"),
])
def test_known_holidays_are_closed(market, iso):
    dt = _at(market, iso)
    assert mh.is_holiday(market, dt)
    assert not mh.is_open(market, dt)
    assert mh.current_session(market, dt.timestamp()) == "closed"


def test_static_dates_are_weekdays():
    """주말 날짜가 섞였으면 대체공휴일을 잘못 옮긴 것이다."""
    for market, days in mh.HOLIDAYS.items():
        for d in days:
            assert datetime.fromisoformat(d).weekday() < 5, (market, d)


@pytest.mark.parametrize("market,iso", [("KR", "2027-01-04"), ("US", "2027-01-04"),
                                        ("KR", "2027-02-10"), ("US", "2027-02-08")])
def test_ordinary_days_stay_open(market, iso):
    assert mh.is_open(market, _at(market, iso))


# ── 토스 통보 ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("market,today", [
    ("KR", {"date": "2027-04-14", "integrated": None}),          # 임시공휴일
    ("US", {"date": "2027-04-14", **US_NULL}),
])
def test_declared_closure_closes_that_day_everywhere(market, today):
    dt = _at(market, "2027-04-14")
    assert mh.is_open(market, dt)
    mc.refresh_sessions(_Client(today), (market,))
    assert not mh.is_open(market, dt)
    assert mh.is_holiday(market, dt)
    assert mh.current_session(market, dt.timestamp()) == "closed"
    assert nav.record_due(market, _at(market, "2027-04-14", 21).timestamp()) is None
    assert mh.is_open(market, _at(market, "2027-04-15"))          # 다음 날은 그대로


def test_declared_closure_keeps_running_session():
    """미국 '오늘'이 먼저 넘어가 휴장으로 와도 진행 중인 전날 세션은 살아 있어야 한다."""
    start, end = _at("US", "2027-11-24", 17).timestamp(), _at("US", "2027-11-25", 3).timestamp()
    mc.save_sessions({"US": {"market": "US", "date": "2027-11-24", "sessions": [
        {"name": "aftermarket", "start": start, "end": end}]}})
    mc.refresh_sessions(_Client({"date": "2027-11-25", **US_NULL}), ("US",))
    assert mh.current_session("US", end - 3600) == "aftermarket"


def test_wrong_closure_is_corrected_by_later_response():
    assert mc.note_day("KR", "2027-04-14", closed=True)
    assert not mh.is_open("KR", _at("KR", "2027-04-14"))
    mc.refresh_sessions(_Client(_kr_open("2027-04-14")), ("KR",))
    assert mh.is_open("KR", _at("KR", "2027-04-14"))


def test_api_trading_day_beats_static_holiday():
    """정적 표가 틀렸으면(실제로 열리는 날) 토스를 따른다 — NAV 기록도 함께."""
    dt = _at("KR", "2027-05-03")
    mc.refresh_sessions(_Client(_kr_open("2027-05-03")), ("KR",))
    assert not mh.is_holiday("KR", dt) and mh.is_open("KR", dt)
    assert nav.record_due("KR", _at("KR", "2027-05-03", 21).timestamp()) == "2027-05-03"


@pytest.mark.parametrize("today", [
    {},                                                           # 날짜 없음
    {"integrated": None},
    {"date": "이상한값", "integrated": None},
    {"date": "2027-04-17", "integrated": None},                   # 토요일
    {"date": "2027-04-14", "integrated": {
        "regularMarket": {"startTime": "bad", "endTime": "bad"}}},  # 시각을 못 읽음 ≠ 휴장
])
def test_ambiguous_responses_are_not_closures(today):
    mc.refresh_sessions(_Client(today), ("KR",))
    assert mh.holidays()["KR"] == mh.HOLIDAYS["KR"]
    assert mh.is_open("KR", _at("KR", "2027-04-14"))


def test_failed_call_is_not_a_closure():
    class Boom:
        def get_market_calendar(self, market, date=None):
            raise RuntimeError("500")
    mc.refresh_sessions(Boom(), ("KR", "US"))
    assert mh.holidays() == mh.HOLIDAYS


@pytest.mark.parametrize("text", ["", "[]", "{깨짐", '{"KR": 3}', '{"KR": {"closed": "x"}}'])
def test_broken_file_falls_back_to_static(text):
    mh._HOLIDAY_CACHE.write_text(text, encoding="utf-8")
    assert mh.holidays() == mh.HOLIDAYS


def test_session_cache_entry_has_no_extra_key():
    mc.refresh_sessions(_Client(_kr_open("2027-04-14")), ("KR",))
    assert set(mc.load_sessions()["KR"]) == {"market", "date", "sessions", "fetched"}


# ── 미갱신 경보 ─────────────────────────────────────────────────────────
def test_missing_year_is_warned_from_december(monkeypatch):
    monkeypatch.setattr(mh, "HOLIDAYS", {"KR": {"2026-01-01"}, "US": {"2026-01-01", "2027-01-01"}})
    nov, dec = datetime(2026, 11, 30, 12, tzinfo=KST), datetime(2026, 12, 1, 12, tzinfo=KST)
    assert mh.calendar_covers("KR", nov)
    assert mh.calendar_missing_years("KR", dec) == ["2027"]
    assert not mh.calendar_covers("KR", dec) and mh.calendar_covers("US", dec)


def test_alert_pushes_missing_calendar(monkeypatch):
    import scripts.alert_check as ac
    from src.ops_playbook import actions_for
    monkeypatch.setattr(mh, "HOLIDAYS", {"KR": {"2026-01-01"}, "US": {"2027-01-01"}})
    out = ac._calendar_reasons(datetime(2027, 1, 4, 9, tzinfo=KST).timestamp())
    assert out == ["휴장일 캘린더 미갱신: KR 2027년"]
    assert any("HOLIDAYS" in a for a in actions_for(out))


def test_current_table_raises_no_alert_until_next_december():
    import scripts.alert_check as ac
    assert ac._calendar_reasons(datetime(2026, 12, 28, 12, tzinfo=KST).timestamp()) == []
    assert ac._calendar_reasons(datetime(2027, 11, 30, 12, tzinfo=KST).timestamp()) == []
    assert len(ac._calendar_reasons(datetime(2027, 12, 2, 12, tzinfo=KST).timestamp())) == 2
