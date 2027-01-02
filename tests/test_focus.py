"""주의층(focus) — 렌즈 생성·컨텍스트·프롬프트 회귀."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.focus import attach_macro_tags, build_focus, macro_tags_for_sector

KST = ZoneInfo("Asia/Seoul")


def _macro(eid, label, day, now):
    out = build_focus({}, macro_events=[{"id": eid, "label": label, "date": day}],
                      now=datetime.fromisoformat(now).replace(tzinfo=KST))
    return (out["lenses"] or [None])[0], out["summary"]


def test_build_focus_empty_without_signals():
    out = build_focus({}, candidates=[], positions=[], macro_events=[])
    assert out["lenses"] == []
    assert out["summary"] == ""
    assert "asof" in out


# 실제로 거꾸로 읽었던 시점들(2026-09~12). 부호 대신 문장과 status 로 준다.
@pytest.mark.parametrize("eid,label,day,now,status,say", [
    ("fomc", "FOMC", "2026-09-16", "2026-09-15T10:03", "upcoming", "2일 뒤 9월 17일(목) 03:00"),
    ("fomc", "FOMC", "2026-12-09", "2026-12-08T10:01", "upcoming", "2일 뒤 12월 10일(목) 04:00"),
    ("fomc", "FOMC", "2026-12-09", "2026-12-10T03:59", "upcoming", "오늘 12월 10일(목) 04:00"),
    ("fomc", "FOMC", "2026-12-09", "2026-12-10T04:00", "released", "오늘 12월 10일(목) 04:00"),
    ("fomc", "FOMC", "2026-12-09", "2026-12-10T23:31", "released", "앞둔 일정이 아니다"),
    ("bok_mpc", "금통위", "2026-11-26", "2026-11-25T18:00", "upcoming", "내일 11월 26일(목) 10:00"),
    ("bok_mpc", "금통위", "2026-11-26", "2026-11-27T10:00", "released", "어제 11월 26일(목) 10:00"),
])
def test_macro_lens_says_whether_result_is_out(eid, label, day, now, status, say):
    ln, summary = _macro(eid, label, day, now)
    assert ln["status"] == status and say in ln["when"]
    assert ln["when"] in summary
    assert "dday" not in ln and "D-" not in summary and "D+" not in summary
    assert ("미루지 마라" in ln["hint"]) == (status == "released")
    assert ln["priority"] == ("high" if "2일 뒤" not in ln["when"] else "medium")
    assert "macro" in ln["read"]


@pytest.mark.parametrize("eid,day,on,off", [
    # 목요일 새벽 발표: 월요일(평일 3일 전)부터 금요일까지(주말은 금요일과 같다)
    ("fomc", "2026-12-09", ["2026-12-07T09:00", "2026-12-11T09:00", "2026-12-13T09:00"],
     ["2026-12-04T09:00", "2026-12-14T10:01"]),
    # 금요일 밤 고용: 목요일부터 월요일까지 — 한국 증시가 처음 반응하는 날을 포함한다
    ("nfp", "2027-01-08", ["2027-01-07T09:00", "2027-01-11T09:00"],
     ["2027-01-06T09:00", "2027-01-12T09:00"]),
])
def test_macro_window_in_weekdays(eid, day, on, off):
    assert all(_macro(eid, eid, day, t)[0] for t in on)
    assert not any(_macro(eid, eid, day, t)[0] for t in off)


def test_macro_lens_ignores_broken_date():
    assert _macro("fomc", "FOMC", "미정", "2026-12-08T10:01") == (None, "")


def test_flows_regime_lens_p90():
    ms = {"flows_market": {
        "KOSPI": {"foreign_net": -5000, "foreign_net_p90": 4000,
                  "foreign_net_3d": -12000},
        "KOSDAQ": {"foreign_net": 100, "foreign_net_p90": 2000},
    }}
    out = build_focus(ms, macro_events=[])
    assert any(ln["id"] == "flows_regime" for ln in out["lenses"])
    assert "수급" in out["summary"]


def test_flows_regime_no_false_positive():
    ms = {"flows_market": {
        "KOSPI": {"foreign_net": 100, "foreign_net_p90": 4000, "foreign_net_3d": -50},
    }}
    out = build_focus(ms, macro_events=[])
    assert not any(ln["id"] == "flows_regime" for ln in out["lenses"])


def test_positioning_lens():
    cands = [{"symbol": "005930", "positioning": {"spike": True, "short_ratio": 5.0}}]
    out = build_focus({}, candidates=cands, macro_events=[])
    assert out["lenses"][0]["id"] == "positioning"
    assert "005930" in out["lenses"][0]["hint"]


def test_macro_tags():
    assert "rate_sensitive" in macro_tags_for_sector("은행")
    assert "export" in macro_tags_for_sector("반도체")
    cands = [{"symbol": "X", "sector": "증권"}]
    attach_macro_tags(cands)
    assert "rate_sensitive" in cands[0]["macro_tags"]


def test_build_context_includes_focus_and_flows_market():
    from src.agents.context import build_context
    ctx = json.loads(build_context(
        {"flows_market": {"KOSPI": {"foreign_net": 1}}, "macro": {}},
        [], {}, {},
        focus={"asof": "t", "lenses": [{"id": "fomc"}], "summary": "FOMC D-1"},
    ))
    assert ctx["focus"]["summary"] == "FOMC D-1"
    assert ctx["market"]["flows_market"]["KOSPI"]["foreign_net"] == 1
    # focus 없으면 키 자체 없음(소음 방지)
    ctx2 = json.loads(build_context({}, [], {}, {}))
    assert "focus" not in ctx2


def test_prompts_mention_focus():
    from src.agents.decision_agent import SYSTEM
    from src.agents.athena import ATHENA_SYSTEM
    from src.agents.validation_agent import SYSTEM as VAL
    assert "focus" in SYSTEM and "오늘의 렌즈" in SYSTEM
    assert "focus" in ATHENA_SYSTEM and "오늘의 렌즈" in ATHENA_SYSTEM
    assert "gap_rebound_scan" in VAL and "안정화 필수는 적용하지 마라" in VAL


def test_lens_priority_sorts_high_first():
    now = datetime(2026, 8, 3, 9, tzinfo=KST)
    out = build_focus(
        {"flows_market": {"KOSPI": {"foreign_net": -9000, "foreign_net_p90": 1000}}},
        macro_events=[{"id": "fomc", "label": "FOMC",
                       "date": "2026-08-03"}],      # 내일 새벽 발표
        now=now,
    )
    assert out["lenses"][0]["id"] == "fomc"
    assert out["lenses"][0]["priority"] == "high"


def test_gap_rebound_lens_on_wake(tmp_path, monkeypatch):
    wake = {"reason": "gap_rebound_scan", "at": "15:20", "market": "KR"}
    prior = {
        "asof": "2026-08-30",
        "conditions": [{"id": "gap_down_deep", "label": "gap<=-2%",
                        "n": 1000, "win_open_pct": 58.0, "avg_ret_open": 1.0}],
        "overall": {"win_open_pct": 54.0},
        "caveats": ["proxy"],
    }
    monkeypatch.setattr("src.focus.load_prior", lambda path=None: prior)
    out = build_focus({}, wake=wake)
    ids = [ln["id"] for ln in out["lenses"]]
    assert "gap_rebound" in ids
    gr = next(ln for ln in out["lenses"] if ln["id"] == "gap_rebound")
    assert gr["priority"] == "high"
    assert "-5%" in gr["hint"]
    assert "close_scan" in gr["hint"]
    assert "gap_shape" in gr["hint"]
    assert gr.get("prior", {}).get("asof") == "2026-08-30"
    assert "candidates.gap_shape" in gr["read"]
    assert "KR 갭반등" in out["summary"]


def test_no_gap_lens_on_extra_wake():
    out = build_focus({}, wake={"reason": "extra", "at": "08:00"})
    assert "gap_rebound" not in [ln["id"] for ln in out["lenses"]]
