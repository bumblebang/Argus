"""수집 작업 — 한 출처의 실패가 번지지 않고, 막히면 멈추고, 하루 한 번만 받는다."""
import json
from datetime import datetime, timezone

import pytest

from src.flow import collect as C
from src.flow.http import Blocked
from src.flow.store import FlowStore
from src.flow.universe import Sym

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc).timestamp()      # 한국시각 21시


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / "data").mkdir()
    c = C.Ctx(data_dir=tmp_path / "data", db=tmp_path / "flow.db", http=None, now=NOW,
              env={k: "k" for k in ("FINNHUB_API_KEY", "DART_API_KEY", "FRED_API_KEY", "ECOS_API_KEY",
                                    "ALPHAVANTAGE_API_KEY")})
    c._universe = [Sym("LRCX", "US", "Lam Research", True), Sym("005930", "KR", "삼성전자", True),
                   Sym("AAA", "US", "Aaa", False)]
    return c


def _run(ctx, job):
    with FlowStore(ctx.db) as st:
        last = st.conn.execute("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT 1", (job,)).fetchone()
        return dict(last), json.loads(last["detail"])


def _art(title, url, **kw):
    return {"source": "s", "title": title, "url": url, "published": "2027-01-02T10:00:00+09:00", **kw}


def test_one_dead_feed_does_not_stop_the_others(ctx, monkeypatch):
    ctx.feeds = {"좋은곳": "a", "죽은곳": "b", "빈곳": "c"}

    def rss(http, source, url, kind="news"):
        if url == "b":
            raise RuntimeError("오류(500)")
        return [] if url == "c" else [_art(source, source + url, source=source)]
    monkeypatch.setattr(C.S, "fetch_rss", rss)
    monkeypatch.setattr(C.S, "fetch_finnhub_general", lambda h, k: [_art("f", "f")])
    res = C.run_job("news", ctx)
    assert res.ok and res.added == 6                     # 좋은곳 + 중앙은행 4 + Finnhub
    src = _run(ctx, "news")[1]["sources"]
    assert src["좋은곳"]["new"] == 1 and src["좋은곳"]["newest"] and "error" in src["죽은곳"] and "error" in src["빈곳"]


def test_symbol_news_needs_company_name_and_filings_survive_news_failure(ctx, monkeypatch):
    monkeypatch.setattr(C.S, "fetch_dart", lambda *a, **k: [
        _art("[삼성전자] 유상증자결정", "r1", kind="disclosure", symbol="005930", important=True)])
    monkeypatch.setattr(C.S, "fetch_naver_stock_news", lambda h, s: [
        _art("삼성전자 신제품", "n1", symbol=s), _art("코스피 급락", "n2", symbol=s)])

    def boom(*a, **k):
        raise Blocked("finnhub.io 차단됨(429)")
    monkeypatch.setattr(C.S, "fetch_finnhub_company", boom)
    res = C.run_job("symbols", ctx)
    assert not res.ok and res.added == 2 and res.detail["unnamed"] == 1
    assert "차단" in res.detail["finnhub"]["stopped"]


def test_gap_after_downtime_is_refetched(ctx):
    with FlowStore(ctx.db) as st:
        assert (ctx.today - C._since(st, "symbols", ctx, default=3, cap=30)).days == 3
        st.log_run("symbols", NOW - 10 * 86400, ok=True)
        assert (ctx.today - C._since(st, "symbols", ctx, default=3, cap=30)).days == 11
        st.log_run("reports", NOW - 90 * 86400, ok=True)
        assert (ctx.today - C._since(st, "reports", ctx, default=7, cap=30)).days == 30


def test_each_stops_after_a_streak_and_keeps_what_it_got():
    saved = []

    def fn(x):
        if x >= 5:
            raise RuntimeError("x")
        return x
    st = C._each(fn, range(500), 2, lambda ch: saved.extend(r for _, r in ch))
    assert saved == [0, 1, 2, 3, 4] and st["tried"] == C.CHUNK and "연속 실패" in st["stopped"]
    assert not C._healthy(st)


def test_outlook_once_a_day_remembers_kr_ticker(ctx, monkeypatch):
    asked = []

    class Y:
        def __init__(self, http): ...
        def open(self): ...

        def outlook(self, t):
            asked.append(t)
            if t == "005930.KS":
                return None
            return {"earningsTrend": {"trend": [{"period": "+1y", "endDate": "2027-12-31",
                                                  "epsTrend": {"current": {"raw": 1.0}}}]}}
    monkeypatch.setattr(C.S, "Yahoo", Y)
    assert C.run_job("outlook", ctx).ok
    assert sorted(asked) == ["005930.KQ", "005930.KS", "AAA", "LRCX"]
    assert C.run_job("outlook", ctx) is None             # 같은 날은 건너뛴다
    asked.clear()
    ctx.now += 86400
    assert C.run_job("outlook", ctx).ok
    assert sorted(asked) == ["005930.KQ", "AAA", "LRCX"]
    with FlowStore(ctx.db) as st:
        assert st.conn.execute("SELECT count(*) FROM estimates").fetchone()[0] == 6


def test_rates_survive_a_few_failures_and_refetch_on_split(ctx, monkeypatch):
    monkeypatch.setattr(C.S, "SERIES", {"a": ("fred", "A", "D", "가"), "y": ("yahoo", "Y", "D", "나")})
    monkeypatch.setattr(C.S, "fetch_fred", lambda *a, **k: [("2026-12-30", 1.0)])
    asked = []

    class Y:
        def __init__(self, http): ...

        def closes(self, code, rng):
            asked.append(rng)
            return [("2026-12-30", 30.0 if len(asked) > 1 else 90.0), ("2026-12-31", 31.0)]
    monkeypatch.setattr(C.S, "Yahoo", Y)
    assert C.run_job("rates", ctx).ok and asked == ["10y"]
    assert C.run_job("rates", ctx).ok and asked == ["10y", "3mo", "10y"]   # 3:1 분할 → 전체 다시
    monkeypatch.setattr(C.S, "fetch_fred", lambda *a, **k: [])
    res = C.run_job("rates", ctx)
    assert not res.ok and "빈 응답" in res.detail["failed"]["a"]


def test_history_stops_at_daily_limit_without_leaking_key(ctx, monkeypatch):
    replies = [{"symbol": "x", "estimates": [{"date": "2026-09-30"}]},
               {"Information": "your API key SECRET ... 25 requests per day"}]

    class H:
        def get(self, *a, **k):
            return type("R", (), {"json": lambda self: replies.pop(0)})()
    ctx.http = H()
    res = C.run_job("history", ctx)
    assert res.ok and res.added == 1 and res.detail["left"] == 1
    assert "SECRET" not in _run(ctx, "history")[0]["detail"]


def test_report_without_detail_waits_for_next_run(ctx, monkeypatch):
    def reports(http, cat, **kw):
        return [_art("보고서", f"{cat}1", kind="report", extra={"id": "1"})]

    def detail(http, r):
        raise RuntimeError("오류(500)")
    monkeypatch.setattr(C.S, "fetch_reports", reports)
    monkeypatch.setattr(C.S, "add_report_detail", detail)
    res = C.run_job("reports", ctx)
    assert res.ok and res.added == 4 and res.detail["종목 상세 실패"] == 1


def test_seed_is_idempotent_and_marks_backfill(ctx):
    d = ctx.data_dir
    (d / "state").mkdir()
    (d / "archive" / "news").mkdir(parents=True)
    (d / "state" / "news_seed_20270101.json").write_text(json.dumps([
        {"source": "연합뉴스", "title": "금리", "url": "1", "published": "2026-09-02T09:00:00+09:00"},
        {"source": "Finnhub/LRCX", "symbol": "LRCX", "title": "Lam Research up", "url": "2",
         "published": "2026-09-02T00:00:00Z"},
        {"source": "Finnhub/LRCX", "symbol": "LRCX", "title": "Chip stocks fall", "url": "3",
         "published": "2026-09-02T00:00:00Z"},
        {"source": "DART공시", "symbol": "005930", "title": "[삼성전자] 유상증자결정", "url": "4",
         "published": "20260902"}]), encoding="utf-8")
    (d / "archive" / "news" / "2027-01.jsonl").write_text(
        json.dumps({"source": "연합뉴스", "title": "새 기사", "url": "5", "fetched_at": NOW - 100,
                    "published": "2027-01-02T09:00:00+09:00"}) + "\n{끊긴 줄", encoding="utf-8")
    assert C.run_job("seed", ctx).added == 4
    assert C.run_job("seed", ctx).added == 0
    with FlowStore(ctx.db) as st:
        rows = {r["url"]: r for r in st.conn.execute("SELECT * FROM facts")}
    assert rows["1"]["backfill"] == 1 and rows["5"]["backfill"] == 0 and rows["5"]["learned_at"] == NOW - 100
    assert rows["4"]["important"] == 1 and rows["2"]["source"] == "Finnhub/종목"


def test_crashing_job_is_recorded(ctx, monkeypatch):
    monkeypatch.setitem(C.JOBS, "rates", lambda c, s: 1 / 0)
    assert not C.run_job("rates", ctx).ok
    assert "ZeroDivisionError" in _run(ctx, "rates")[1]["error"]


def test_jobs_run_together_on_a_new_db(ctx, monkeypatch):
    for n in ("news", "rates", "reports"):
        monkeypatch.setitem(C.JOBS, n, lambda c, s, n=n: C.Result(True, 1, s.add_facts(
            [_art(f"{n}{i}", f"{n}{i}") for i in range(200)], now=NOW)["added"]))
    res = C.run_jobs(["news", "rates", "reports"], ctx)
    assert all(r.ok and r.added == 200 for r in res.values())
