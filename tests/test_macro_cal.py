"""매크로 캘린더 — 공식 페이지 파싱 · yaml 대조 · 경보 · focus 연동."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.datasources.macro_cal import (BOK_URL, REQUIRED, build_calendar,
                                       calendar_reasons, fetch_official, load_curated,
                                       parse_bok, parse_fomc, plausible, release_at)
from src.focus import build_focus

KST = ZoneInfo("Asia/Seoul")
TODAY = date(2027, 1, 2)


def _row(month, days, extra=""):
    return (f'<div class="row fomc-meeting"><div class="fomc-meeting__month col"><strong>{month}'
            f'</strong></div><div class="fomc-meeting__date col">{days}</div>{extra}</div>')


# 2027 일정표 원문 구조 — 전략 회의(10월)가 섞여 있다.
FED = "<h4>2027 FOMC Meetings</h4>" + "".join([
    _row("January", "26-27"), _row("March", "16-17*"), _row("April", "27-28"),
    _row("June", "8-9*"), _row("July", "27-28"), _row("September", "14-15*"),
    _row("October", "26-27", "<div>Monetary Policy Strategy Meeting</div>"),
    _row("November", "16-17*")]) + "<h4>2026 FOMC Meetings</h4>" + _row("August", "22 (notation vote)")
FOMC27 = ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28",
          "2027-09-15", "2027-11-17"]
BOK = "".join(f'<th scope="row">{t}</th>' for t in (
    "01월 14일(목)", "02월 25일(목)", "04월 09일(금)", "05월 27일(목)", "07월 15일(목)",
    "08월 26일(목)", "10월 15일(금)", "11월 25일(목)"))


def _pages(url, params=None):
    if url == BOK_URL:
        return BOK if params["pYear"] == 2027 else "<table></table>"
    return FED


def test_parse_fomc_skips_strategy_and_notation_vote():
    out = parse_fomc(FED)
    assert out == {2027: FOMC27}                 # 10-27 과 서면의결(8/22)은 없다


def test_parse_fomc_month_span():
    page = "<h4>2024 FOMC Meetings</h4>" + _row("Apr/May", "30-1")
    assert parse_fomc(page) == {2024: ["2024-05-01"]}


def test_parse_bok_uses_weekday_to_confirm_year():
    assert parse_bok(BOK, 2027)[0] == "2027-01-14" and len(parse_bok(BOK, 2027)) == 8
    assert parse_bok(BOK, 2026) == []            # 다른 해 표를 그 해로 읽지 않는다


def test_plausible_rejects_broken_tables():
    assert plausible(FOMC27)
    assert not plausible(FOMC27[:3])                              # 일부만 읽힘
    assert not plausible(FOMC27[:-1] + ["2027-11-20"])            # 토요일
    assert not plausible(sorted(FOMC27 + ["2027-01-28"]))         # 간격이 하루


def test_yaml_matches_official_2027_and_covers_every_required_id():
    cal = build_calendar(today=TODAY, official_fn=lambda t: fetch_official(t, _pages))
    assert cal["mismatch"] == []
    got = {i: [e["date"] for e in cal["events"] if e["id"] == i and e["date"] >= "2027"]
           for i in REQUIRED}
    assert got["fomc"] == FOMC27 and len(got["bok_mpc"]) == 8
    assert len(got["cpi_us"]) == len(got["nfp"]) == 12
    assert all(date.fromisoformat(d).weekday() == 4 for d in got["nfp"])      # 고용은 금요일
    assert calendar_reasons(cal, datetime(2027, 1, 4, 9, tzinfo=KST)) == []


def test_official_change_wins_and_is_reported():
    moved = FED.replace("26-27</div></div>", "26-27</div></div>", 1).replace("16-17*</div></div>",
                                                                            "23-24*</div></div>", 1)
    cal = build_calendar(today=TODAY, official_fn=lambda t: fetch_official(
        t, lambda u, p=None: BOK if u == BOK_URL and p["pYear"] == 2027 else "" if u == BOK_URL else moved))
    days = [e["date"] for e in cal["events"] if e["id"] == "fomc" and e["date"] >= "2027"]
    assert "2027-03-24" in days and "2027-03-17" not in days
    r = calendar_reasons(cal, datetime(2027, 1, 4, 9, tzinfo=KST))
    assert len(r) == 1 and "공식 페이지와 다름" in r[0] and "2027-03-24" in r[0]


def test_failed_fetch_keeps_last_official_then_falls_back_to_yaml():
    def boom(url, params=None):
        raise RuntimeError("down")
    # 어제 읽은 공식 일정이 있으면 그것을 잇는다
    prev = {"official": {"fomc": {"2027": ["2027-01-27", "2027-03-24"]}},
            "official_ok": {"fomc": "2027-01-01", "bok_mpc": "2027-01-01"}}
    cal = build_calendar(today=TODAY, prev=prev, official_fn=lambda t: fetch_official(t, boom))
    assert [e["date"] for e in cal["events"] if e["id"] == "fomc" and e["date"] >= "2027"] \
        == ["2027-01-27", "2027-03-24"]
    # 한 번도 못 읽었으면 yaml, 그리고 그 사실을 알린다
    cal = build_calendar(today=TODAY, official_fn=lambda t: fetch_official(t, boom))
    assert [e["date"] for e in cal["events"] if e["id"] == "fomc" and e["date"] >= "2027"] == FOMC27
    assert any("조회 안 됨" in r for r in calendar_reasons(cal, datetime(2027, 1, 4, 9, tzinfo=KST)))


def test_reasons_when_next_year_is_missing():
    """2026-12 에 실제로 있었던 상태 — 2027 일정 0건."""
    only26 = {"events": [e for e in load_curated() if e["date"] < "2027"],
              "official_ok": {"fomc": "2027-01-04", "bok_mpc": "2027-01-04"}}
    r = calendar_reasons(only26, datetime(2027, 1, 5, 9, tzinfo=KST))
    assert any("fomc 마지막 2026-12-10" in x for x in r) and any("bok_mpc" in x for x in r)
    assert calendar_reasons({}, datetime(2027, 1, 5, 9, tzinfo=KST)) == ["매크로 일정 파일이 없거나 비어 있음"]


def test_no_alarm_in_normal_year_end_gap():
    cal = build_calendar(today=TODAY, official_fn=lambda t: fetch_official(t, _pages))
    cal["official_ok"] = {"fomc": "2027-12-10", "bok_mpc": "2027-12-10"}
    assert calendar_reasons(cal, datetime(2027, 12, 11, 9, tzinfo=KST)) == []


@pytest.mark.parametrize("eid,day,kst", [
    ("fomc", "2027-01-27", "2027-01-28T04:00"),          # 겨울
    ("fomc", "2027-03-17", "2027-03-18T03:00"),          # 서머타임
    ("bok_mpc", "2027-01-14", "2027-01-14T10:00"),
    ("nfp", "2027-01-08", "2027-01-08T22:30"),
    ("cpi_us", "2027-04-13", "2027-04-13T21:30"),
])
def test_release_time_in_kst(eid, day, kst):
    assert release_at(eid, day).isoformat(timespec="minutes").startswith(kst)


def test_focus_reads_macro_calendar_file(tmp_path, monkeypatch):
    import src.focus as focus
    p = tmp_path / "macro_calendar.json"
    p.write_text(json.dumps({"events": [
        {"id": "bok_mpc", "label": "금통위", "date": "2026-08-03", "market": "KR"},
        {"id": "fomc", "label": "FOMC", "date": "2026-09-16", "market": "US"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(focus, "MACRO_CAL_PATH", p)
    out = build_focus({}, macro_events=None, now=datetime(2026, 8, 2, 9, tzinfo=KST))
    assert [ln["id"] for ln in out["lenses"]] == ["bok_mpc"]


def test_batch_keeps_previous_official(tmp_path, monkeypatch):
    import scripts.macro_cal as batch
    out = tmp_path / "macro_calendar.json"
    monkeypatch.setattr(batch, "OUT", out)
    monkeypatch.setattr("sys.argv", ["macro_cal.py"])
    real = build_calendar
    for pages in (_pages, lambda u, p=None: ""):          # 둘째 날은 빈 페이지
        monkeypatch.setattr(batch, "build_calendar", lambda prev=None, _p=pages: real(
            today=TODAY, prev=prev, official_fn=lambda t: fetch_official(t, _p)))
        assert batch.main() == 0
    cal = json.loads(out.read_text(encoding="utf-8"))
    assert cal["official"]["fomc"]["2027"] == FOMC27 and cal["official_ok"]["fomc"] == "2027-01-02"
