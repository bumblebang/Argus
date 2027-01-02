"""flow.db 저장 규칙 — 날짜 두 개, 중복 제거, 고쳐진 값 보존."""
from datetime import datetime, timezone

from src.flow.store import FlowStore

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc).timestamp()


def _n(title, published="2027-01-02T09:00:00+09:00", **kw):
    return {"source": "연합뉴스", "title": title, "published": published, **kw}


def test_facts_keep_event_date_and_learned_time(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        st.add_facts([_n("금리 동결", url="u1", published="2026-12-31T23:30:00+09:00")], now=NOW)
        r = st.conn.execute("SELECT * FROM facts").fetchone()
    assert r["event_date"] == "2026-12-31" and r["learned_at"] == NOW and r["backfill"] == 0


def test_same_article_collected_every_hour_stays_one_row(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        assert st.add_facts([_n("A", url="u1")], now=NOW)["added"] == 1
        # 한 시간 뒤 제목이 다듬어진 같은 주소 — 처음 안 때를 지킨다
        assert st.add_facts([_n("A(종합)", url="u1")], now=NOW + 3600)["added"] == 0
        r = st.conn.execute("SELECT title, learned_at FROM facts").fetchall()
    assert [tuple(x) for x in r] == [("A", NOW)]


def test_undated_and_future_articles_are_dropped(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        got = st.add_facts([_n("x", published=""), _n("y", published="어제"),
                            _n("z", published="2027-02-01T00:00:00Z")], now=NOW)
        assert got == {"seen": 3, "added": 0, "undated": 3}


def test_reprinted_title_points_to_first_but_filings_do_not(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        st.add_facts([_n("같은 제목", url="u1"), {**_n("같은 제목", url="u2"), "source": "매일경제"}], now=NOW)
        f = {"kind": "disclosure", "symbol": "005930", "source": "DART공시", "title": "[삼성전자] 기업설명회",
             "published": "20270102"}
        st.add_facts([{**f, "url": "r1"}, {**f, "url": "r2"}], now=NOW)
        rows = st.conn.execute("SELECT id, kind, dup_of FROM facts ORDER BY id").fetchall()
    assert [r["dup_of"] for r in rows if r["kind"] == "news"] == [None, rows[0]["id"]]
    assert [r["dup_of"] for r in rows if r["kind"] == "disclosure"] == [None, None]


def test_old_event_learned_now_is_marked_backfill(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        st.add_facts([_n("의사록", url="u1", published="2026-09-12T12:00:00+09:00")], now=NOW)
        assert st.conn.execute("SELECT backfill FROM facts").fetchone()[0] == 1


def test_archived_article_keeps_original_learned_time(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        st.add_facts([_n("A", url="u1", learned_at=NOW - 5000)], now=NOW)
        assert st.conn.execute("SELECT learned_at FROM facts").fetchone()[0] == NOW - 5000


def test_revised_number_is_kept_next_to_the_old_one(tmp_path):
    with FlowStore(tmp_path / "f.db") as st:
        assert st.add_series("us_payrolls", [("2026-10-01", 100.0), ("2026-11-01", 110.0)], now=NOW) == 2
        assert st.add_series("us_payrolls", [("2026-10-01", 100.0), ("2026-11-01", 105.0)], now=NOW + 10) == 1
        assert st.series("us_payrolls") == {"2026-10-01": 100.0, "2026-11-01": 105.0}
        assert st.series("us_payrolls", known_at=NOW + 5)["2026-11-01"] == 110.0      # 그때 알던 값


def test_estimates_one_row_per_day(tmp_path):
    row = {"asof": "2027-01-02", "symbol": "LRCX", "source": "yahoo", "horizon": "Y",
           "fiscal_end": "2028-06-30", "market": "US", "eps": 12.0, "learned_at": NOW}
    with FlowStore(tmp_path / "f.db") as st:
        st.add_estimates([row])
        st.add_estimates([{**row, "eps": 12.1}])
        st.add_estimates([{**row, "asof": "2027-01-03"}])
        got = st.conn.execute("SELECT asof, eps FROM estimates ORDER BY asof").fetchall()
    assert [tuple(r) for r in got] == [("2027-01-02", 12.1), ("2027-01-03", 12.0)]


def test_two_writers_with_the_same_article_do_not_fail(tmp_path):
    """seed 와 news 가 동시에 같은 기사를 넣어 UNIQUE 충돌로 한 출처가 통째로 빠졌던 일."""
    a, b = FlowStore(tmp_path / "f.db"), FlowStore(tmp_path / "f.db")
    a.add_facts([_n("A", url="u1")], now=NOW)
    assert b.add_facts([_n("A", url="u1"), _n("B", url="u2")], now=NOW)["added"] == 1
    a.close()
    b.close()
