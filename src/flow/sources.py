"""출처별 요청과 해석. 해석 함수(parse_*)는 네트워크 없이 시험할 수 있다."""
from __future__ import annotations

import calendar
import html
import re
import threading
from datetime import date, datetime, timedelta, timezone
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from .http import Http
from .store import clean

_TAG = re.compile(r"</?[a-zA-Z!][^>]*>")        # '<표>' 같은 한글 꺾쇠는 태그가 아니다
_KST = ZoneInfo("Asia/Seoul")

NEWS_FEEDS = {
    "한국경제": "https://www.hankyung.com/feed/finance",
    "한국경제/경제": "https://www.hankyung.com/feed/economy",
    "연합뉴스": "https://www.yna.co.kr/rss/economy.xml",
    "연합뉴스/증시": "https://www.yna.co.kr/rss/market.xml",
    "매일경제": "https://www.mk.co.kr/rss/30000001/",
    "investing": "https://kr.investing.com/rss/news_25.rss",
}
CENTRAL_BANK_FEEDS = {
    "연준/통화정책": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "연준/연설": "https://www.federalreserve.gov/feeds/speeches.xml",
    "한국은행/의사록": "https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690",
    "한국은행/보도자료": "https://www.bok.or.kr/portal/bbs/B0000552/news.rss?menuNo=201263",
}


def _text(s: object) -> str:
    """태그 제거. 한국은행 피드는 태그 자체가 이스케이프돼 있어 푼 뒤에 한 번 더 지운다."""
    return clean(html.unescape(_TAG.sub(" ", html.unescape(_TAG.sub(" ", str(s or ""))))))


# ── 뉴스·중앙은행 RSS ───────────────────────────────────────────────────
def parse_rss(content: bytes, source: str, kind: str = "news") -> list[dict]:
    """피드에 있는 기사를 모두(개수 제한 없음). 시황 배치는 앞의 15건만 가져간다."""
    out = []
    for it in ET.fromstring(content).iter("item"):
        title = _text(it.findtext("title"))
        if title:
            out.append({"kind": kind, "source": source, "title": title,
                        "url": clean(it.findtext("link")),
                        "summary": _text(it.findtext("description")),
                        "published": clean(it.findtext("pubDate"))})
    return out


def fetch_rss(http: Http, source: str, url: str, kind: str = "news") -> list[dict]:
    return parse_rss(http.get(url).content, source, kind)


def parse_finnhub(rows: list, symbol: str | None = None) -> list[dict]:
    out = []
    for d in rows if isinstance(rows, list) else []:
        ts = d.get("datetime")
        if d.get("headline") and ts:
            out.append({"kind": "news", "source": "Finnhub" + ("/종목" if symbol else ""),
                        "symbol": symbol, "market": "US", "title": _text(d["headline"]),
                        "url": clean(d.get("url")), "summary": _text(d.get("summary")),
                        "published": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                        "extra": {"publisher": d.get("source")}})
    return out


def fetch_finnhub_general(http: Http, key: str) -> list[dict]:
    return parse_finnhub(http.get("https://finnhub.io/api/v1/news",
                                  params={"category": "general", "token": key}).json())


def fetch_finnhub_company(http: Http, key: str, symbol: str, *, today: date, days: int) -> list[dict]:
    r = http.get("https://finnhub.io/api/v1/company-news",
                 params={"symbol": symbol, "from": (today - timedelta(days=days)).isoformat(),
                         "to": today.isoformat(), "token": key})
    return parse_finnhub(r.json(), symbol)


def parse_naver_stock_news(blocks: list, symbol: str) -> list[dict]:
    out = []
    for b in blocks if isinstance(blocks, list) else []:
        for it in (b or {}).get("items") or []:
            dt = str(it.get("datetime") or "")
            title = _text(it.get("titleFull") or it.get("title"))
            if not title or len(dt) < 12 or not dt[:12].isdigit():
                continue
            when = datetime.strptime(dt[:12], "%Y%m%d%H%M").replace(tzinfo=_KST)
            oid, aid = it.get("officeId"), it.get("articleId")
            out.append({"kind": "news", "source": "네이버/종목", "symbol": symbol, "market": "KR",
                        "title": title, "summary": _text(it.get("body")),
                        "url": f"https://n.news.naver.com/article/{oid}/{aid}" if oid and aid else "",
                        "published": when.isoformat(), "extra": {"publisher": it.get("officeName")}})
    return out


def fetch_naver_stock_news(http: Http, symbol: str) -> list[dict]:
    r = http.get(f"https://m.stock.naver.com/api/news/stock/{symbol}",
                 params={"pageSize": 20, "page": 1}, headers={"Referer": "https://m.stock.naver.com/"})
    return parse_naver_stock_news(r.json(), symbol)


# ── 공시(DART) ──────────────────────────────────────────────────────────
_IMPORTANT = re.compile(
    r"증자|사채|감자|합병|분할|주식교환|영업양|양수|양도|취득결정|처분결정|취득 ?신탁|자기주식|실적|잠정|"
    r"매출액또는손익구조|공급계약|소송|횡령|배임|거래정지|상장폐지|관리종목|불성실|영업정지|회생|파산|부도|"
    r"주요사항보고서|소각|중대재해|대표이사|장래사업|채무|담보|대여결정|시설투자|생산중단|풍문|조회공시|과징금|벌금|임상|품목허가|특허권|"
    r"최대주주|공개매수|신용등급|배당|투자판단|감사보고서|사업보고서|반기보고서|분기보고서")
_ROUTINE = re.compile(r"특정증권등소유상황|대량보유상황|의결권대리행사|증권발행실적|일괄신고|투자설명서|기업설명회")


def important_disclosure(title: str) -> bool:
    return bool(_IMPORTANT.search(title)) and not _ROUTINE.search(title)


def parse_dart(body: dict, symbols: set[str]) -> list[dict]:
    out = []
    for d in body.get("list") or []:
        code = str(d.get("stock_code") or "").strip()
        if code not in symbols:
            continue
        name = clean(d.get("report_nm"))
        out.append({"kind": "disclosure", "source": "DART공시", "symbol": code, "market": "KR",
                    "title": f"[{clean(d.get('corp_name'))}] {name}",
                    "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={d.get('rcept_no')}",
                    "published": d.get("rcept_dt"), "important": important_disclosure(name),
                    "extra": {"filer": clean(d.get("flr_nm"))}})
    return out


def fetch_dart(http: Http, key: str, symbols: set[str], *, start: date, end: date) -> list[dict]:
    """기간 안의 유가증권·코스닥 공시를 통째로 훑어 대상 종목만 남긴다(종목별 조회보다 훨씬 적은 호출)."""
    out: list[dict] = []
    for cls in ("Y", "K"):
        page, total = 1, 1
        while page <= total:
            body = http.get("https://opendart.fss.or.kr/api/list.json", params={
                "crtfc_key": key, "bgn_de": start.strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d"),
                "corp_cls": cls, "page_no": page, "page_count": 100}).json()
            if body.get("status") == "013":          # 자료 없음(휴일)
                break
            if body.get("status") != "000":
                raise RuntimeError(f"DART 응답 {body.get('status')}")
            total = int(body.get("total_page") or 1)
            out += parse_dart(body, symbols)
            page += 1
    return out


# ── 증권사 보고서(네이버 리서치) ────────────────────────────────────────
REPORT_CATEGORIES = {"company": "종목", "industry": "산업", "economy": "경제",
                     "invest": "투자전략", "debenture": "채권"}


def parse_report_list(body: dict, category: str) -> list[dict]:
    rows = body.get("result") or []
    rows = rows if isinstance(rows, list) else rows.get("list") or []
    out = []
    for r in rows:
        if not r.get("title") or not r.get("writeDate"):
            continue
        sym = str(r.get("itemCode") or "") or None
        out.append({"kind": "report", "source": f"보고서/{REPORT_CATEGORIES[category]}",
                    "symbol": sym, "market": "KR" if sym else None, "title": _text(r["title"]),
                    "url": clean(r.get("endUrl")), "published": r["writeDate"],
                    "extra": {"broker": r.get("brokerName"), "id": str(r.get("researchId") or ""),
                              **({"topic": r["category"]} if category == "industry" else {}),
                              **({"company": r["itemName"]} if r.get("itemName") else {})}})
    return out


def fetch_reports(http: Http, category: str, *, since: str, known: set[str],
                  max_pages: int = 10) -> list[dict]:
    """최신부터 넘기다 since 보다 오래됐거나 이미 아는 것만 나오는 쪽에서 멈춘다."""
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        rows = parse_report_list(http.get(
            "https://m.stock.naver.com/front-api/research/list",
            params={"category": category, "pageSize": 20, "page": page}).json(), category)
        fresh = [r for r in rows if r["published"] >= since and r["url"] not in known]
        out += fresh
        if not rows or not fresh or rows[-1]["published"] < since:
            break
    return out


def add_report_detail(http: Http, report: dict) -> dict:
    """종목 보고서의 목표가·의견·첫머리. 원문은 저장하지 않는다(저작권) — 요약 길이는 저장소가 자른다."""
    c = http.get("https://m.stock.naver.com/api/research/company/" + report["extra"]["id"]
                 ).json().get("researchContent") or {}
    report["summary"] = _text(c.get("content"))
    report["extra"].update({k: v for k, v in {
        "target": num(c.get("goalPrice")), "opinion": c.get("opinion"),
        "price": num(c.get("priceAtWriteDate"))}.items() if v})
    return report


# ── 이익 전망·목표가 ────────────────────────────────────────────────────
def num(v: object) -> float | None:
    if isinstance(v, dict):
        v = v.get("raw")
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _int(v: object) -> int | None:
    n = num(v)
    return None if n is None else int(n)


def parse_yahoo_outlook(q: dict, symbol: str, market: str, *, asof: str, now: float,
                        target_days: int = 400) -> dict:
    """quoteSummary 한 종목 → {estimates, consensus, targets}."""
    est, targets = [], []
    for t in (q.get("earningsTrend") or {}).get("trend") or []:
        rel, end = t.get("period"), t.get("endDate")
        trend, rev = t.get("epsTrend") or {}, t.get("epsRevisions") or {}
        eps = num(trend.get("current"))
        if rel not in ("0y", "+1y", "0q", "+1q") or not end or eps is None:
            continue
        est.append({
            "asof": asof, "symbol": symbol, "source": "yahoo",
            "horizon": "Y" if rel.endswith("y") else "Q", "fiscal_end": end, "market": market, "rel": rel,
            "eps": eps, "eps_7d": num(trend.get("7daysAgo")), "eps_30d": num(trend.get("30daysAgo")),
            "eps_60d": num(trend.get("60daysAgo")), "eps_90d": num(trend.get("90daysAgo")),
            "analysts": _int((t.get("earningsEstimate") or {}).get("numberOfAnalysts")),
            "up_7d": _int(rev.get("upLast7days")), "up_30d": _int(rev.get("upLast30days")),
            "down_7d": _int(rev.get("downLast7Days")), "down_30d": _int(rev.get("downLast30days")),
            "revenue": num((t.get("revenueEstimate") or {}).get("avg")),
            "currency": trend.get("epsTrendCurrency"), "learned_at": now})
    f = q.get("financialData") or {}
    mean = num(f.get("targetMeanPrice"))
    consensus = None if mean is None else {
        "asof": asof, "symbol": symbol, "source": "yahoo", "market": market, "target_mean": mean,
        "target_median": num(f.get("targetMedianPrice")), "target_high": num(f.get("targetHighPrice")),
        "target_low": num(f.get("targetLowPrice")), "target_n": _int(f.get("numberOfAnalystOpinions")),
        "rating": num(f.get("recommendationMean")), "price": num(f.get("currentPrice")), "learned_at": now}
    for h in (q.get("upgradeDowngradeHistory") or {}).get("history") or []:
        ts, cur = h.get("epochGradeDate"), num(h.get("currentPriceTarget"))
        if not ts or not cur or now - ts > target_days * 86400:
            continue
        targets.append({
            "symbol": symbol, "source": "yahoo", "firm": clean(h.get("firm")),
            "date": datetime.fromtimestamp(ts, ZoneInfo("America/New_York")).date().isoformat(),
            "market": market, "prior": num(h.get("priorPriceTarget")) or None, "current": cur,
            "grade": h.get("toGrade"), "action": h.get("priceTargetAction"), "learned_at": now,
            "backfill": int(now - ts > 7 * 86400)})
    return {"estimates": est, "consensus": consensus, "targets": targets}


class Yahoo:
    """quoteSummary 는 쿠키와 확인값(crumb)이 있어야 열린다."""
    URL = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/{}"
    MODULES = "earningsTrend,upgradeDowngradeHistory,financialData"

    def __init__(self, http: Http):
        self.http = http
        self.crumb = ""
        self._reopened = 0
        self._lock = threading.Lock()

    def open(self) -> None:
        self.http.get("https://fc.yahoo.com", allow=(404, 502, 503))     # 쿠키만 받는다
        self.crumb = self.http.get("https://query1.finance.yahoo.com/v1/test/getcrumb").text.strip()
        if not self.crumb or "<" in self.crumb:
            raise RuntimeError("야후 확인값을 받지 못함")

    def outlook(self, ticker: str) -> dict | None:
        """자료가 없는 종목이면 None."""
        def call(crumb: str):
            return self.http.get(self.URL.format(ticker), allow=(401, 404),
                                 params={"modules": self.MODULES, "crumb": crumb})
        used = self.crumb
        r = call(used)
        if r.status_code == 401:                 # 확인값 만료 — 한 번만 새로 받아 다시
            with self._lock:
                if self.crumb == used:
                    if self._reopened >= 2:
                        raise RuntimeError("야후 확인값 거절(401)")
                    self._reopened += 1
                    self.open()
            r = call(self.crumb)
            if r.status_code == 401:
                raise RuntimeError("야후 확인값 거절(401)")
        rows = (r.json().get("quoteSummary") or {}).get("result") if r.status_code == 200 else None
        return rows[0] if rows else None

    def closes(self, ticker: str, rng: str) -> list[tuple[str, float]]:
        return parse_yahoo_chart(self.http.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"range": rng, "interval": "1d"}).json())


# 마감 뒤 종가가 자리 잡을 때까지 기다리는 시간(분). 아침 06:30 회차는 미국 마감 30분 뒤다.
# 한국은 야후가 마감을 15:00 으로 적어 실제 마감(15:30)까지 더 둔다.
SETTLE_MIN = {"Asia/Seoul": 60}


def _session_over(meta: dict, tz: ZoneInfo, now: datetime) -> bool:
    """오늘 정규장이 끝났나. 마감 시각을 모르면 아니라고 본다."""
    end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end")
    if not end:
        return False
    wait = timedelta(minutes=SETTLE_MIN.get(str(tz), 25))
    return datetime.fromtimestamp(end, tz).date() == now.astimezone(tz).date() and now.timestamp() >= end + wait.total_seconds()


def parse_yahoo_chart(body: dict, *, now: datetime | None = None) -> list[tuple[str, float]]:
    """일별 종가. 장이 끝나지 않은 오늘 봉은 뺀다 — 장중 값이 종가로 굳지 않게."""
    res = ((body.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return []
    meta = res.get("meta") or {}
    tz = ZoneInfo(meta.get("exchangeTimezoneName") or "America/New_York")
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(tz).date()
    done = _session_over(meta, tz, now)
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out: dict[str, float] = {}
    for ts, c in zip(res.get("timestamp") or [], closes):
        d = datetime.fromtimestamp(ts, tz).date()
        if c is not None and (d < today or d == today and done):
            out[d.isoformat()] = round(float(c), 6)
    return sorted(out.items())


_WISE_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_WISE_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def parse_wise_targets(page: str, symbol: str, *, now: float) -> list[dict]:
    """증권사별 목표가 표(제공처·날짜·목표가·직전목표가·변동률·의견)."""
    i = page.find('id="cTB24"')
    if i < 0:
        return []
    out = []
    today = datetime.fromtimestamp(now, _KST).date()
    for row in _WISE_ROW.findall(page[i:page.find("</table>", i)]):
        c = [_text(x) for x in _WISE_CELL.findall(row)]
        if len(c) < 6:
            continue
        m, cur = re.fullmatch(r"(\d\d)/(\d\d)/(\d\d)", c[1]), num(c[2])
        if not c[0] or not m or not cur:
            continue
        d = date(2000 + int(m[1]), int(m[2]), int(m[3]))
        prior = num(c[3]) or None
        out.append({"symbol": symbol, "source": "wise", "firm": c[0], "date": d.isoformat(), "market": "KR",
                    "prior": prior, "current": cur, "grade": c[5] or None,
                    "action": None if not prior else
                    "Raises" if cur > prior else "Lowers" if cur < prior else "Maintains",
                    "learned_at": now, "backfill": int((today - d).days > 7)})
    return out


def parse_wise_eps(body: dict, symbol: str, *, asof: str, now: float) -> list[dict]:
    """연간 EPS 추정치. '2027.12(E)' 만 — 확정 실적(A)은 전망이 아니다."""
    out = []
    for r in body.get("JsonData") or []:
        m, eps = re.fullmatch(r"(\d{4})\.(\d\d)\(E\)", str(r.get("YYMM") or "")), num(r.get("EPS"))
        if not m or eps is None:
            continue
        y, mo = int(m[1]), int(m[2])
        sales = num(r.get("SALES"))
        out.append({"asof": asof, "symbol": symbol, "source": "wise", "horizon": "Y",
                    "fiscal_end": f"{y}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}", "market": "KR",
                    "eps": eps, "revenue": None if sales is None else sales * 1e8,   # 억원 → 원
                    "currency": "KRW", "learned_at": now})
    return out


def fetch_wise(http: Http, symbol: str, *, asof: str, now: float) -> dict:
    base, ref = "https://navercomp.wisereport.co.kr", {"Referer": "https://navercomp.wisereport.co.kr/"}
    page = http.get(f"{base}/v2/company/c1010001.aspx", params={"cmp_cd": symbol}, headers=ref).text
    targets = parse_wise_targets(page, symbol, now=now)
    body = http.get(f"{base}/company/ajax/c1050001_data.aspx", headers=ref, params={
        "flag": 2, "cmp_cd": symbol, "finGubun": "MAIN", "frq": 0,
        "sDT": asof.replace("-", ""), "chartType": "svg"})
    try:
        est = parse_wise_eps(body.json(), symbol, asof=asof, now=now)
    except ValueError:                           # 추정치가 없는 종목은 빈 본문이 온다
        est = []
    return {"estimates": est, "targets": targets}


# ── 금리·신용·환율 ──────────────────────────────────────────────────────
# 이름 → (출처, 코드, 주기, 한글 이름). 주기: D 매일, W 매주, M 매월
SERIES: dict[str, tuple[str, str, str, str]] = {
    "us_10y": ("fred", "DGS10", "D", "미국 10년 금리"),
    "us_2y": ("fred", "DGS2", "D", "미국 2년 금리"),
    "us_10y_2y": ("fred", "T10Y2Y", "D", "미국 장단기 금리차"),
    "us_real_10y": ("fred", "DFII10", "D", "미국 10년 실질금리"),
    "us_infl_10y": ("fred", "T10YIE", "D", "미국 기대물가(10년)"),
    "us_fed_funds": ("fred", "DFF", "D", "미국 기준금리(실효)"),
    "us_hy_spread": ("fred", "BAMLH0A0HYM2", "D", "미국 투기등급 회사채 금리차"),
    "us_ig_spread": ("fred", "BAMLC0A0CM", "D", "미국 투자등급 회사채 금리차"),
    "us_baa_spread": ("fred", "BAA10Y", "D", "미국 BAA 회사채 금리차"),
    "us_dollar_broad": ("fred", "DTWEXBGS", "D2", "달러지수(무역가중)"),
    "us_fin_cond": ("fred", "NFCI", "W", "미국 금융여건"),
    "us_jobless": ("fred", "ICSA", "W", "미국 신규 실업수당"),
    "us_cpi": ("fred", "CPIAUCSL", "M", "미국 소비자물가"),
    "us_unemployment": ("fred", "UNRATE", "M", "미국 실업률"),
    "us_payrolls": ("fred", "PAYEMS", "M", "미국 취업자 수"),
    "kr_3y": ("ecos", "817Y002/D/010200000", "D", "한국 국고채 3년"),
    "kr_10y": ("ecos", "817Y002/D/010210000", "D", "한국 국고채 10년"),
    "kr_aa_3y": ("ecos", "817Y002/D/010300000", "D", "한국 회사채 AA- 3년"),
    "kr_bbb_3y": ("ecos", "817Y002/D/010320000", "D", "한국 회사채 BBB- 3년"),
    "kr_base": ("ecos", "722Y001/D/0101000", "D", "한국 기준금리"),
    "usdkrw": ("ecos", "731Y001/D/0000001", "D", "원/달러"),
    "kr_exports": ("ecos", "901Y118/M/T002", "M", "한국 수출액"),
    "fed_futures": ("yahoo", "ZQ=F", "D", "미국 기준금리 선물"),
    "dollar_index": ("yahoo", "DX-Y.NYB", "D", "달러지수"),
    "bond_vol": ("yahoo", "^MOVE", "D", "미국 채권 변동성"),
    "vix": ("yahoo", "^VIX", "D", "미국 공포지수"),
    "vix_3m": ("yahoo", "^VIX3M", "D", "미국 공포지수(3개월)"),
    "hy_bond_etf": ("yahoo", "HYG", "D", "투기등급 채권 ETF"),
    "long_bond_etf": ("yahoo", "TLT", "D", "미국 장기채 ETF"),
    "copper": ("yahoo", "HG=F", "D", "구리"),
    "oil": ("yahoo", "CL=F", "D", "국제유가(WTI)"),
    "gold": ("yahoo", "GC=F", "D", "금"),
    "semis_etf": ("yahoo", "SOXX", "D", "반도체 ETF"),
    "sp500": ("yahoo", "^GSPC", "D", "S&P500"),
    "nasdaq": ("yahoo", "^IXIC", "D", "나스닥"),
    "kospi": ("yahoo", "^KS11", "D", "코스피"),
    "kosdaq": ("yahoo", "^KQ11", "D", "코스닥"),
}
# 업종 ETF — 의견서의 업종 예측을 채점하는 잣대. 코스피에는 통신·유틸리티·부동산을 대표할 ETF 가 마땅치 않다
_SECTOR_CODES = {
    "US": {"정보기술": "XLK", "금융": "XLF", "에너지": "XLE", "소재": "XLB", "산업재": "XLI", "유틸리티": "XLU",
           "경기소비재": "XLY", "필수소비재": "XLP", "헬스케어": "XLV", "부동산": "XLRE", "커뮤니케이션": "XLC"},
    "KR": {"정보기술": "139260.KS", "금융": "139270.KS", "에너지": "139250.KS", "소재": "139240.KS", "산업재": "227550.KS",
           "경기소비재": "139290.KS", "필수소비재": "227560.KS", "헬스케어": "227540.KS"}}
SECTOR_ETF = {m: {sec: f"etf_{code.split('.')[0].lower()}" for sec, code in by.items()} for m, by in _SECTOR_CODES.items()}
SERIES.update({SECTOR_ETF[m][sec]: ("yahoo", code, "D", f"{'미국' if m == 'US' else '한국'} {sec} ETF")
               for m, by in _SECTOR_CODES.items() for sec, code in by.items()})
# 정책이 바뀔 때만 움직이는 값 — '며칠째 같다'가 고장이 아니다
STEP_SERIES = frozenset({"us_fed_funds", "kr_base", "fed_futures"})
# 국내 지표 — 연휴가 길어 날짜 간격이 미국보다 크다
KR_SERIES = frozenset({"kr_3y", "kr_10y", "kr_aa_3y", "kr_bbb_3y", "kr_base", "usdkrw", "kospi", "kosdaq",
                       *SECTOR_ETF["KR"].values()})


def parse_fred(body: dict) -> list[tuple[str, float]]:
    return [(o["date"], float(o["value"])) for o in body.get("observations") or []
            if o.get("value") not in (".", "", None)]


def parse_ecos(body: dict) -> list[tuple[str, float]]:
    out = []
    for r in (body.get("StatisticSearch") or {}).get("row") or []:
        t, v = str(r.get("TIME") or ""), num(r.get("DATA_VALUE"))
        if v is not None and len(t) in (6, 8):
            out.append((f"{t[:4]}-{t[4:6]}-{t[6:8] or '01'}", v))
    return out


def fetch_fred(http: Http, key: str, code: str, *, start: date) -> list[tuple[str, float]]:
    return parse_fred(http.get("https://api.stlouisfed.org/fred/series/observations", params={
        "series_id": code, "api_key": key, "file_type": "json",
        "observation_start": start.isoformat()}, timeout=20).json())


def fetch_ecos(http: Http, key: str, code: str, *, start: date, end: date) -> list[tuple[str, float]]:
    table, cycle, item = code.split("/")
    fmt = "%Y%m" if cycle == "M" else "%Y%m%d"
    body = http.get(f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10000/"
                    f"{table}/{cycle}/{start.strftime(fmt)}/{end.strftime(fmt)}/{item}", timeout=20).json()
    if "StatisticSearch" not in body:
        raise RuntimeError("ECOS 응답에 자료 없음")
    return parse_ecos(body)
