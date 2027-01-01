"""뉴스 시점 — 9월 초 기사 고정 결함(2026-09~12) 회귀 방지."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src import news_time as NT
from src.agents.context import build_context, select_headlines
from src.market_state import MarketState

NOW = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)
TS = NOW.timestamp()


def _inv(dt: datetime, title: str) -> dict:
    """investing RSS 형식 — 시간대 표기 없는 '2027-01-01 02:18:53'."""
    return {"source": "investing", "title": title, "url": f"u/{title}",
            "published": dt.strftime("%Y-%m-%d %H:%M:%S")}


def _iso(dt: datetime, title: str, source="Finnhub", **kw) -> dict:
    return {"source": source, "title": title, "url": f"u/{title}", "published": dt.isoformat(), **kw}


@pytest.mark.parametrize("raw,expect", [
    ("2027-01-01 02:18:53", datetime(2027, 1, 1, 2, 18, 53)),            # investing(UTC)
    ("2026-12-31T20:33:00+00:00", datetime(2026, 12, 31, 20, 33)),       # Finnhub
    ("2026-12-31T20:33:00Z", datetime(2026, 12, 31, 20, 33)),
    ("Thu, 31 Dec 2026 15:30:00 +0900", datetime(2026, 12, 31, 6, 30)),  # 국내 RSS
    ("Fri, 01 Jan 2027 15:46:14 +09:00", datetime(2027, 1, 1, 6, 46, 14)),  # 매일경제(콜론)
    ("20261230", datetime(2026, 12, 30)),                                # DART
    ("2026-12-30", datetime(2026, 12, 30)),                              # 네이버·Finnhub 종목
])
def test_parse_known_formats(raw, expect):
    assert NT.parse_news_ts({"published": raw}) == expect.replace(tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("raw", ["", None, "방금 전", "2026-99-99", "n/a"])
def test_unreadable_date_is_not_recent(raw):
    """날짜를 모르면 최신으로 치지 않는다 — 결함의 직접 원인."""
    item = {"source": "x", "title": "t", "published": raw}
    assert NT.parse_news_ts(item) is None
    assert NT.recent_news([item], now_ts=TS) == []
    assert select_headlines([item], now_ts=TS) == []


def test_recent_news_sorts_dedupes_and_drops_old():
    rows = [_inv(NOW - timedelta(days=121), "9월"), _inv(NOW - timedelta(days=2), "이틀 전"),
            _inv(NOW - timedelta(hours=1), "방금"), _inv(NOW - timedelta(hours=5), "방금"),
            _iso(NOW + timedelta(days=3), "미래")]
    assert [n["title"] for n in NT.recent_news(rows, now_ts=TS)] == ["방금", "이틀 전"]


def test_with_date_uses_market_calendar():
    us = NT.with_date(_iso(datetime(2027, 1, 1, 2, 0, tzinfo=timezone.utc), "a", symbol="AAPL"), now_ts=TS)
    assert (us["date"], us["age_days"]) == ("2026-12-31", 1)             # 뉴욕은 아직 12-31
    kr = NT.with_date({"source": "네이버", "title": "b", "symbol": "005930", "date": "2026-12-25"}, now_ts=TS)
    assert (kr["date"], kr["age_days"]) == ("2026-12-25", 7)
    none = NT.with_date({"source": "x", "title": "c"}, now_ts=TS)
    assert none["date"] is None and none["age_days"] is None and "symbol" not in none


def test_merge_replaces_instead_of_accumulating(monkeypatch):
    """배치를 반복해도 쌓이지 않고, 새 기사가 앞에 온다. 뉴스를 못 받은 회차는 기존 기사를 유지."""
    monkeypatch.setattr(NT.time, "time", lambda: TS)
    st = MarketState(news=[_inv(NOW - timedelta(days=d), f"old{d}") for d in range(121, 2, -1)])
    for _ in range(3):
        st.merge({"news": [_inv(NOW - timedelta(hours=1), "new")]})
    assert [n["title"] for n in st.news] == ["new", "old3", "old4", "old5", "old6", "old7"]
    before = list(st.news)
    st.merge({"fx": {"USDKRW": 1300}})
    assert st.news == before


def test_one_source_cannot_take_every_headline():
    rows = [_inv(NOW - timedelta(minutes=i), f"inv{i}") for i in range(200)]
    rows += [_iso(NOW - timedelta(hours=10), f"fh{i}") for i in range(5)]
    rows += [_iso(NOW - timedelta(hours=11), f"yna{i}", source="연합뉴스") for i in range(5)]
    out = select_headlines(rows, tier="scan", now_ts=TS)
    got = [h["source"] for h in out]
    assert len(out) == 60 and got.count("Finnhub") == 5 and got.count("연합뉴스") == 5
    assert out[0]["title"] == "inv0"                                     # 최신순 유지


def test_focus_headlines_are_newest_and_dated():
    rows = [_inv(NOW - timedelta(days=110), "9월 기사")]
    rows += [_inv(NOW - timedelta(hours=h), f"h{h}") for h in (20, 3, 1)]
    out = select_headlines(rows, tier="focus", limit=2, focus_macro_pad=0, now_ts=TS,
                           wake={"market": "KR"})
    assert [(h["title"], h["age_days"]) for h in out] == [("h1", 0), ("h3", 0)]


def test_build_context_never_passes_old_news():
    """9월 기사만 있으면 헤드라인은 비어야 한다 — 낡은 뉴스보다 '없음'이 낫다."""
    now = datetime.now(timezone.utc)
    old = [_inv(now - timedelta(days=110, minutes=i), f"9월{i}") for i in range(300)]
    assert json.loads(build_context({"news": old}, [], {}, {}))["headlines"] == []


def test_candidate_news_is_newest_first(monkeypatch):
    from src.agents import features as F
    now = datetime.now(timezone.utc)
    news = [_iso(now - timedelta(days=d), f"d{d}", source="Finnhub/AAPL", symbol="AAPL")
            for d in (120, 90, 6, 5, 4, 3, 2, 1)]
    monkeypatch.setattr(F, "is_buy_ineligible", lambda *a, **k: (False, ""))
    cands, _ = F.assemble([{"symbol": "AAPL", "name": "Apple", "market": "US", "force_include": True}],
                          {"news": news}, None)
    got = cands[0]["news"]
    assert [n["title"] for n in got] == ["d1", "d2", "d3", "d4", "d5"]
    assert all(n["date"] and n["age_days"] is not None for n in got)


def test_ondemand_and_athena_keep_dates(monkeypatch):
    from src.agents import athena, serve_policy
    now = datetime.now(timezone.utc)
    rows = [{"title": "새 기사", "date": now.date().isoformat(), "source": "한경"},
            {"title": "두 달 전", "date": (now - timedelta(days=60)).date().isoformat(), "source": "한경"}]
    monkeypatch.setattr("src.datasources.news.fetch_kr_stock_news", lambda sym, per=3: rows)
    got = serve_policy.fetch_ondemand_news(["005930", "000660"], finnhub_key="")
    assert [n["title"] for n in got["005930"]] == ["새 기사"]              # 뇌: 7일 넘은 기사는 없음으로
    assert got["005930"][0]["date"] == rows[0]["date"]
    live = athena.fetch_symbol_news("005930", "KR")
    assert [n["date"] for n in live] == [r["date"] for r in rows]          # Athena: 날짜와 함께 전달
    assert live[1]["age_days"] >= 59
    ms = {"news": [_iso(now - timedelta(days=100), "9월", symbol="AAPL"),
                   _iso(now - timedelta(hours=2), "오늘", symbol="AAPL")]}
    assert [n["title"] for n in athena._batch_symbol_news(ms, "AAPL")] == ["오늘"]


def test_public_brief_uses_recent_titles():
    from src.public_brief import _headlines
    now = datetime.now(timezone.utc)
    rows = [_inv(now - timedelta(days=110), f"9월{i}") for i in range(20)]
    rows.append(_inv(now - timedelta(hours=2), "오늘"))
    assert _headlines({"news": rows}) == [{"title": "오늘", "source": "investing"}]


def test_archive_keeps_what_the_file_drops(tmp_path):
    known = [_inv(NOW - timedelta(hours=9), "이미 있음")]
    new = [_inv(NOW, "새것"), known[0], _inv(NOW, "새것"), {"source": "x", "title": "날짜없음"}]
    assert NT.append_archive(new, known, tmp_path / "news", now_ts=TS) == 2
    rows = [json.loads(x) for x in (tmp_path / "news" / "2027-01.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["title"] for r in rows] == ["새것", "날짜없음"] and rows[0]["fetched_at"] == round(TS)
    assert NT.undated_sources(new) == {"x": 1}


def test_alert_looks_at_article_dates_not_file_time(tmp_path, monkeypatch):
    """파일은 방금 갱신됐어도 기사가 전부 9월이면 경보."""
    from scripts import alert_check as A
    f = tmp_path / "market_state.json"
    monkeypatch.setattr(A, "MARKET_STATE", f)
    assert A._news_reasons(TS) == []                                      # 파일 없음은 다른 경보 몫
    f.write_text(json.dumps({"batch_asof": NOW.isoformat(),
                             "news": [_inv(NOW - timedelta(days=110), "9월")]}), encoding="utf-8")
    assert A._news_reasons(TS)[0].startswith("뉴스 낡음")
    f.write_text(json.dumps({"news": [_inv(NOW - timedelta(hours=30), "어제")]}), encoding="utf-8")
    assert A._news_reasons(TS) == []
