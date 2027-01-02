"""수집 경보 — 실행 시각이 아니라 들어온 내용으로 판정한다."""
from datetime import date, datetime, timedelta, timezone

import pytest

from src.flow import health as H
from src.flow.store import FlowStore

NOW = datetime(2027, 3, 3, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = date(2027, 3, 3)
ON = {"flow": {"enabled": True, "news_feeds": {"가신문": "a", "나신문": "b"}}}


def _est(asof, eps, market="US", source="yahoo", n=60):
    return [{"asof": asof, "symbol": f"S{i}", "source": source, "horizon": "Y", "fiscal_end": "2028-12-31",
             "market": market, "eps": eps + i, "learned_at": 0.0} for i in range(n)]


@pytest.fixture
def db(tmp_path):
    """모두 정상인 상태."""
    p = tmp_path / "flow.db"
    with FlowStore(p) as st:
        for j in H.JOB_LIMIT_H:
            detail = {"sources": {s: {"new": 1, "newest": NOW - 3600} for s in ("가신문", "나신문")}}
            st.log_run(j, NOW - 1800, ok=True, detail=detail if j == "news" else {})
        for i, (name, spec) in enumerate(H.SERIES.items()):
            last = DAY - timedelta(days=60 if spec[2] == "M" else 2)
            st.add_series(name, [((last - timedelta(days=k)).isoformat(), 1.0 + i + k / 100) for k in range(25)],
                          now=NOW)
        for k in range(10):
            st.add_estimates(_est((DAY - timedelta(days=k)).isoformat(), 5.0 - k / 100))
    return p


def _edit(db, sql, args=()):
    with FlowStore(db) as st, st.conn:
        st.conn.execute(sql, args)


def test_quiet_when_everything_is_fresh(db):
    assert H.health_reasons(ON, NOW, db=db) == []


def test_off_switch_and_missing_db(tmp_path, db):
    assert H.health_reasons({"flow": {"enabled": False}}, NOW, db=db) == []
    assert H.health_reasons({}, NOW, db=tmp_path / "none.db") == []
    assert H.health_reasons(ON, NOW, db=tmp_path / "none.db") == ["흐름 수집 기록 없음"]


def test_job_stopped_or_only_failing(db):
    _edit(db, "UPDATE runs SET started_at=? WHERE job='rates'", (NOW - 31 * 3600,))
    _edit(db, "INSERT INTO runs(job,started_at,ok) VALUES('rates',?,0)", (NOW,))      # 실패 실행은 세지 않는다
    assert H.health_reasons(ON, NOW, db=db) == ["흐름 수집 끊김: 금리·신용"]


def test_frozen_feed_is_caught_while_runs_look_fine(db):
    """피드 응답은 정상인데 기사가 그대로인 경우 — 9월 뉴스 고정과 같은 모양."""
    import json
    d = {"sources": {"가신문": {"new": 0, "newest": NOW - 30 * 3600}, "나신문": {"new": 3, "newest": NOW}}}
    _edit(db, "UPDATE runs SET detail=? WHERE job='news'", (json.dumps(d),))
    assert H.health_reasons(ON, NOW, db=db) == ["흐름 새 기사 없음(24시간): 가신문"]


def test_old_and_stuck_series(db):
    _edit(db, "DELETE FROM series WHERE name='us_10y' AND date>?", ((DAY - timedelta(days=9)).isoformat(),))
    _edit(db, "UPDATE series SET value=7 WHERE name='vix'")
    _edit(db, "UPDATE series SET value=3 WHERE name='kr_base'")                         # 정책금리는 정상
    _edit(db, "DELETE FROM series WHERE name='kr_3y' AND date>?", ((DAY - timedelta(days=11)).isoformat(),))
    old, same = H.health_reasons(ON, NOW, db=db)
    assert old == "흐름 지표 낡음: 미국 10년 금리(02-22까지)" and same == "흐름 지표 멈춤: 미국 공포지수"


def test_outlook_drop_and_freeze(db):
    _edit(db, "UPDATE estimates SET eps=1")
    _edit(db, "DELETE FROM estimates WHERE asof=? AND CAST(substr(symbol,2) AS INT)>=55", (DAY.isoformat(),))
    assert H.health_reasons(ON, NOW, db=db) == ["흐름 이익 전망 멈춤: 미국 2027-02-24부터 같은 값"]
    _edit(db, "DELETE FROM estimates WHERE asof=? AND CAST(substr(symbol,2) AS INT)>=30", (DAY.isoformat(),))
    assert H.health_reasons(ON, NOW, db=db) == ["흐름 이익 전망 급감: 미국"]


def test_wording_does_not_change_every_five_minutes(db):
    _edit(db, "UPDATE runs SET started_at=? WHERE job IN ('news','rates')", (NOW - 40 * 3600,))
    _edit(db, "UPDATE series SET value=7 WHERE name='vix'")
    first = H.health_reasons(ON, NOW, db=db)
    assert first and first == H.health_reasons(ON, NOW + 300, db=db)


def test_alert_check_uses_it_and_survives_errors(monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import alert_check as ac
    from src.ops_playbook import actions_for
    monkeypatch.setattr(H, "health_reasons", lambda raw, now: ["흐름 수집 끊김: 뉴스"])
    assert ac._flow_reasons(NOW, ON) == ["흐름 수집 끊김: 뉴스"]
    assert "flow-collect --status" in actions_for(["흐름 수집 끊김: 뉴스"])[0]
    monkeypatch.setattr(H, "health_reasons", lambda raw, now: 1 / 0)
    assert ac._flow_reasons(NOW, ON) == []
