"""출처 응답 해석 — 2027-01-02 실제 응답 모양을 줄인 것."""
import json
from datetime import date, datetime, timezone

import pytest

from src.flow import sources as S
from src.flow.http import Blocked, Http
from src.flow.universe import Sym, load_universe, name_keys, names_company
from src.http_sanitize import redact_secrets

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc).timestamp()


def test_rss_keeps_every_item_and_unescapes_bok_markup():
    body = ("<rss><channel>" + "".join(
        f"<item><title>&lt;표&gt; 기사{i}</title><link>u{i}</link>"
        "<description>&lt;p style=\"a\"&gt;내용 &amp;amp; 요약&lt;/p&gt;</description>"
        "<pubDate>Sat, 02 Jan 2027 21:20:23 +09:00</pubDate></item>" for i in range(50))
        + "</channel></rss>").encode()
    got = S.parse_rss(body, "한국은행")
    assert len(got) == 50 and got[0]["summary"] == "내용 & 요약" and got[0]["title"] == "<표> 기사0"


def test_naver_stock_news_time_is_korean():
    got = S.parse_naver_stock_news([{"items": [
        {"titleFull": "삼성전자 &amp; 하이닉스", "datetime": "202701020905", "officeId": "1", "articleId": "2",
         "body": "<b>본문</b>", "officeName": "연합"}, {"title": "날짜 없음"}]}], "005930")
    assert len(got) == 1 and got[0]["published"] == "2027-01-02T09:05:00+09:00"
    assert got[0]["title"] == "삼성전자 & 하이닉스"


@pytest.mark.parametrize("title,expect", [
    ("주요사항보고서(유상증자결정)", True), ("단일판매ㆍ공급계약체결", True),
    ("타법인주식및출자증권취득결정", True), ("영업(잠정)실적(공정공시)", True),
    ("최대주주등소유주식변동신고서", True), ("금전대여결정", True), ("주식소각결정", True), ("신규시설투자등", True),
    ("동일인등출자계열회사와의상품ㆍ용역거래", False),
    ("임원ㆍ주요주주특정증권등소유상황보고서", False), ("주식등의대량보유상황보고서(일반)", False),
    ("기업설명회(IR)개최(안내공시)", False), ("주주총회소집공고", False)])
def test_important_disclosure(title, expect):
    assert S.important_disclosure(title) is expect


def test_dart_sweep_filters_symbols_and_walks_pages():
    class H:
        calls = []

        def get(self, url, params=None, **kw):
            self.calls.append((params["corp_cls"], params["page_no"]))
            if params["corp_cls"] == "K":
                body = {"status": "013"}
            else:
                body = {"status": "000", "total_page": 2, "list": [
                    {"stock_code": "005930", "corp_name": "삼성전자", "report_nm": "자기주식취득결정",
                     "rcept_no": str(params["page_no"]), "rcept_dt": "20261230"},
                    {"stock_code": "999999", "corp_name": "딴회사", "report_nm": "x", "rcept_dt": "20261230"}]}
            return type("R", (), {"json": lambda self: body})()
    got = S.fetch_dart(H(), "k", {"005930"}, start=date(2026, 12, 30), end=date(2027, 1, 2))
    assert H.calls == [("Y", 1), ("Y", 2), ("K", 1)]
    assert [g["url"][-1] for g in got] == ["1", "2"] and got[0]["important"]


def _yahoo():
    r = lambda v: {"raw": v}                                             # noqa: E731
    return {"earningsTrend": {"trend": [
        {"period": "+1y", "endDate": "2028-06-30",
         "epsTrend": {"current": r(12.16), "7daysAgo": r(12.21), "30daysAgo": r(12.27), "60daysAgo": r(12.12),
                      "90daysAgo": r(11.74), "epsTrendCurrency": "USD"},
         "epsRevisions": {"upLast30days": r(2), "downLast30days": r(2), "downLast7Days": r(1)},
         "earningsEstimate": {"numberOfAnalysts": r(28)}},
        {"period": "0y", "endDate": "2027-06-30", "epsTrend": {"current": {}}},
        {"period": "+5y", "epsTrend": {"current": r(1)}}]},
        "financialData": {"targetMeanPrice": r(327.2), "numberOfAnalystOpinions": r(30), "currentPrice": r(172.3)},
        "upgradeDowngradeHistory": {"history": [
            {"epochGradeDate": NOW - 3 * 86400, "firm": "Mizuho", "toGrade": "Outperform",
             "priceTargetAction": "Lowers", "currentPriceTarget": 275.0, "priorPriceTarget": 360.0},
            {"epochGradeDate": NOW - 90 * 86400, "firm": "UBS", "currentPriceTarget": 300.0, "priorPriceTarget": 0},
            {"epochGradeDate": NOW - 900 * 86400, "firm": "Old", "currentPriceTarget": 1.0},
            {"epochGradeDate": NOW, "firm": "NoTarget", "currentPriceTarget": 0.0}]}}


def test_yahoo_outlook():
    p = S.parse_yahoo_outlook(_yahoo(), "LRCX", "US", asof="2027-01-02", now=NOW)
    assert len(p["estimates"]) == 1                      # 값이 없거나 장기 성장률 줄은 뺀다
    e = p["estimates"][0]
    assert (e["eps"], e["eps_90d"], e["down_7d"], e["down_30d"], e["analysts"]) == (12.16, 11.74, 1, 2, 28)
    assert e["fiscal_end"] == "2028-06-30" and e["horizon"] == "Y"
    assert p["consensus"]["target_mean"] == 327.2 and p["consensus"]["target_n"] == 30
    assert [(t["firm"], t["prior"], t["current"], t["backfill"]) for t in p["targets"]] == [
        ("Mizuho", 360.0, 275.0, 0), ("UBS", None, 300.0, 1)]


def test_yahoo_chart_drops_todays_unfinished_bar():
    ts = [int(datetime(2026, 12, 31, 15, tzinfo=timezone.utc).timestamp()),
          int(datetime(2027, 1, 4, 15, tzinfo=timezone.utc).timestamp())]
    body = {"chart": {"result": [{"meta": {"exchangeTimezoneName": "America/New_York"}, "timestamp": ts,
                                  "indicators": {"quote": [{"close": [1.5, 9.9]}]}}]}}
    assert S.parse_yahoo_chart(body, now=datetime(2027, 1, 4, 18, tzinfo=timezone.utc)) == [("2026-12-31", 1.5)]


def test_wise_targets_table():
    row = ("<tr><td class='txt'>{}</td><td>{}</td><td>{}</td><td>{}</td><td><span>-1</span></td>"
           "<td title='매수'>매수</td><td>매수</td></tr>")
    page = ('<table id="cTB24"><thead><tr><th>제공처</th></tr></thead><tbody>'
            + row.format("신한투자", "26/12/30", "320,000", "450,000")
            + row.format("새증권", "26/10/01", "500,000", "")
            + row.format("목표가없음", "26/12/29", "", "") + "</tbody></table><table><tr><td>딴표</td></tr></table>")
    got = S.parse_wise_targets(page, "005930", now=NOW)
    assert [(g["firm"], g["date"], g["prior"], g["current"], g["action"], g["backfill"]) for g in got] == [
        ("신한투자", "2026-12-30", 450000.0, 320000.0, "Lowers", 0),
        ("새증권", "2026-10-01", None, 500000.0, None, 1)]
    assert S.parse_wise_targets("<html>목표가 없음</html>", "005930", now=NOW) == []


def test_wise_eps_uses_forecasts_only():
    body = {"JsonData": [{"YYMM": "2025.12(A)", "EPS": "1,000"},
                         {"YYMM": "2027.12(E)", "EPS": "71,669", "SALES": "9,932,704.9"},
                         {"YYMM": "2028.02(E)", "EPS": "", "SALES": ""}]}
    got = S.parse_wise_eps(body, "005930", asof="2027-01-02", now=NOW)
    assert [(g["fiscal_end"], g["eps"], g["revenue"]) for g in got] == [("2027-12-31", 71669.0, 993270490000000.0)]


def test_fred_and_ecos_dates():
    assert S.parse_fred({"observations": [{"date": "2026-12-30", "value": "5.06"},
                                          {"date": "2026-12-25", "value": "."}]}) == [("2026-12-30", 5.06)]
    assert S.parse_ecos({"StatisticSearch": {"row": [
        {"TIME": "20261231", "DATA_VALUE": "3.511"}, {"TIME": "202611", "DATA_VALUE": "121,673"}]}}) == [
        ("2026-12-31", 3.511), ("2026-11-01", 121673.0)]


def test_report_pages_stop_at_known(monkeypatch):
    pages = {1: [("a", "2027-01-02"), ("b", "2027-01-01")], 2: [("c", "2026-12-31"), ("d", "2026-12-20")],
             3: [("e", "2026-12-19")]}

    class H:
        seen = []

        def get(self, url, params=None, **kw):
            self.seen.append(params["page"])
            rows = [{"title": t, "writeDate": d, "endUrl": t, "researchId": 1, "brokerName": "B"}
                    for t, d in pages.get(params["page"], [])]
            return type("R", (), {"json": lambda self: {"result": rows}})()
    h = H()
    got = S.fetch_reports(h, "economy", since="2026-12-25", known={"b"})
    assert [g["url"] for g in got] == ["a", "c"] and h.seen == [1, 2]


# ── 회사 이름 확인 ──────────────────────────────────────────────────────
@pytest.mark.parametrize("sym,title,expect", [
    (Sym("086520", "KR", "에코프로"), "에코프로, 신용등급 하락", True),
    (Sym("086520", "KR", "에코프로"), "코스닥 2% 급락…2차전지 약세", False),
    (Sym("000660", "KR", "SK하이닉스"), "하이닉스 신고가", True),
    (Sym("00680K", "KR", "미래에셋증권2우B"), "미래에셋증권 자사주 소각", True),
    (Sym("LRCX", "US", "Lam Research Corporation"), "Lam Research Raises Outlook", True),
    (Sym("LRCX", "US", "Lam Research Corporation"), "Why LRCX Stock Fell", True),
    (Sym("SFM", "US", "Sprouts Farmers Market, Inc."), "Sprouts cuts guidance", True),
    (Sym("T", "US", "AT&T Inc."), "AT&T to buy spectrum", True),
    (Sym("T", "US", "AT&T Inc."), "T cells and a new drug", False),
    (Sym("IT", "US", "Gartner, Inc."), "IT spending to rise", False),
    (Sym("AAL", "US", "American Airlines Group Inc."), "American consumers pull back", False),
    (Sym("AAL", "US", "American Airlines Group Inc."), "American Airlines orders jets", True),
    (Sym("TSM", "US", "Taiwan Semiconductor Manufactur"), "KLA and the Taiwan risk", False),
    (Sym("TSM", "US", "Taiwan Semiconductor Manufactur"), "TSMC lifts capex", True),
    (Sym("GOOGL", "US", "Alphabet Inc."), "Google wins appeal", True)])
def test_name_filter(sym, title, expect):
    assert names_company(title, name_keys(sym)) is expect


def test_universe_merges_sources_and_skips_etf(tmp_path):
    (tmp_path / "value_watchlist.json").write_text(json.dumps({
        "SFM": {"market": "US", "name": "Sprouts", "stance": "undervalued"},
        "AAA": {"market": "US", "name": "Aaa", "stance": "fair"}}), encoding="utf-8")
    (tmp_path / "universe.yaml").write_text(
        "KR:\n- {symbol: '005930', name: 삼성전자}\n- {symbol: '229200', name: KODEX 코스닥150, sector: ETF}\n"
        "US:\n- {symbol: AAA, name: Aaa}\n", encoding="utf-8")
    got = {s.symbol: s for s in load_universe(tmp_path, db=tmp_path / "none.db")}
    assert set(got) == {"SFM", "AAA", "005930"}
    assert got["SFM"].core and got["AAA"].core and got["005930"].market == "KR"


# ── HTTP ────────────────────────────────────────────────────────────────
class _Session:
    def __init__(self, codes):
        self.codes, self.headers, self.n = list(codes), {}, 0

    def get(self, url, **kw):
        self.n += 1
        c = self.codes.pop(0)
        if isinstance(c, Exception):
            raise c
        return type("R", (), {"status_code": c})()


def _http(codes):
    return Http(session=_Session(codes), sleep=lambda s: None, clock=lambda: 0.0)


def test_blocked_source_is_not_called_again():
    h = _http([429])
    for _ in range(3):
        with pytest.raises(Blocked):
            h.get("https://query1.finance.yahoo.com/x")
    assert h.s.n == 1


def test_single_403_is_not_a_block_but_a_streak_is():
    h = _http([403, 200, 403, 403, 403])
    with pytest.raises(RuntimeError):
        h.get("https://finnhub.io/a")
    assert h.get("https://finnhub.io/b").status_code == 200
    for _ in range(2):
        with pytest.raises(RuntimeError) as e:
            h.get("https://finnhub.io/c")
        assert not isinstance(e.value, Blocked)
    with pytest.raises(Blocked):
        h.get("https://finnhub.io/d")


def test_connection_error_never_carries_the_key():
    import requests
    err = requests.ConnectionError("https://www.alphavantage.co/query?apikey=SECRETKEY123")
    with pytest.raises(RuntimeError) as e:
        _http([err, err]).get("https://www.alphavantage.co/query", params={"apikey": "SECRETKEY123"})
    assert "SECRETKEY123" not in str(e.value)


def test_redaction_covers_new_sources():
    s = redact_secrets("https://www.alphavantage.co/query?function=X&apikey=ABCDEF12 "
                       "https://ecos.bok.or.kr/api/StatisticSearch/KEYKEY99/json/kr")
    assert "ABCDEF12" not in s and "KEYKEY99" not in s


def test_todays_bar_is_taken_only_after_the_close():
    """06:30 회차가 간밤 미국장을 알아야 한다. 장중 값은 여전히 받지 않는다."""
    def body(tz, start, end):
        ts = lambda d: int(d.timestamp())          # noqa: E731
        return {"chart": {"result": [{"meta": {"exchangeTimezoneName": tz, "currentTradingPeriod": {"regular": {
            "start": ts(start), "end": ts(end)}}}, "timestamp": [ts(start)], "indicators": {"quote": [{"close": [1.5]}]}}]}}
    at = lambda h, m=0: datetime(2027, 1, 4, h, m, tzinfo=timezone.utc)      # noqa: E731
    us = body("America/New_York", at(14, 30), at(21))
    assert S.parse_yahoo_chart(us, now=at(20, 59)) == [] and S.parse_yahoo_chart(us, now=at(21, 10)) == []
    assert S.parse_yahoo_chart(us, now=at(21, 30)) == [("2027-01-04", 1.5)]           # 한국 06:30
    kr = body("Asia/Seoul", at(0), at(6))
    assert S.parse_yahoo_chart(kr, now=at(6, 29)) == []                                # 한국 15:29, 아직 장중
    assert S.parse_yahoo_chart(kr, now=at(11, 30)) == [("2027-01-04", 1.5)]           # 한국 20:30
    del us["chart"]["result"][0]["meta"]["currentTradingPeriod"]
    assert S.parse_yahoo_chart(us, now=at(23)) == []                                   # 마감을 모르면 받지 않는다
