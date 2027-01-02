"""수집 작업 — 출처에서 받아 flow.db 에 쌓는다. 매매 파일은 읽기만 한다. AI 는 쟁점과 의견서 작업에서만 부른다.

작업(job)마다 실행 기록(runs)을 남긴다. 한 출처가 실패해도 나머지는 계속한다.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from ..logging_setup import get_logger
from ..news_time import parse_news_ts
from . import board as B
from . import daily as D
from . import links as L
from . import opinion as P
from . import score as K
from . import sources as S
from . import story as T
from .http import Blocked, Http
from .llm import DAILY_CAP_USD, Caller, brain_ok, client_factory
from .store import FlowStore
from .universe import Sym, load_universe, name_keys, names_company, roles, sectors

log = get_logger("src.flow")
_KST = ZoneInfo("Asia/Seoul")
ERROR_STREAK = 20               # 연달아 이만큼 실패하면 그 출처는 이번 회차를 포기
SERIES_YEARS = 11               # '최근 10년 중 위치'를 셀 만큼
REVISION_DAYS = 400             # 나중에 고쳐지는 지표(고용·물가)를 다시 훑는 기간
HISTORY_PER_DAY = 25            # Alpha Vantage 무료 한도
CHUNK = 80
CLOSE_KEEP = 130                # 채점용으로 남기는 종가(거래일) — 가장 긴 비교가 60거래일


@dataclass
class Ctx:
    data_dir: Path
    db: Path
    http: Http
    env: dict = field(default_factory=lambda: dict(os.environ))
    now: float = field(default_factory=time.time)
    feeds: dict | None = None
    raw: dict = field(default_factory=dict)      # config.yaml
    workers: int = 4
    _universe: list[Sym] | None = None

    @property
    def today(self) -> date:
        return datetime.fromtimestamp(self.now, _KST).date()

    @property
    def universe(self) -> list[Sym]:
        if self._universe is None:
            self._universe = load_universe(self.data_dir)
        return self._universe

    def key(self, name: str) -> str:
        v = (self.env.get(name) or "").strip()
        if not v:
            raise RuntimeError(f"{name} 없음")
        return v


@dataclass
class Result:
    ok: bool
    seen: int = 0
    added: int = 0
    detail: dict = field(default_factory=dict)


def _why(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"[:160]


def _each(fn: Callable, items: Iterable, workers: int, on_chunk: Callable[[list], None]) -> dict:
    """items 를 나눠 병렬로 받고, 묶음마다 on_chunk(결과)로 저장한다(중간에 끊겨도 받은 만큼 남는다).

    차단되거나 연달아 실패하면 멈춘다. 반환: {tried, ok, failed, stopped, error}.
    """
    items = list(items)
    out = {"tried": 0, "ok": 0, "failed": 0, "stopped": "", "error": ""}
    streak = 0

    def run(x):
        try:
            return x, fn(x), None
        except Exception as e:
            return x, None, e

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i in range(0, len(items), CHUNK):
            good = []
            for x, res, err in ex.map(run, items[i:i + CHUNK]):
                out["tried"] += 1
                if err is None:
                    out["ok"] += 1
                    streak = 0
                    good.append((x, res))
                    continue
                out["failed"] += 1
                streak += 1
                out["error"] = _why(err)
                if isinstance(err, Blocked):
                    out["stopped"] = str(err)
            on_chunk(good)
            if not out["stopped"] and streak >= ERROR_STREAK:
                out["stopped"] = f"연속 실패 {streak}건"
            if out["stopped"]:
                break
    out["total"] = len(items)
    return {k: v for k, v in out.items() if v != ""}


def _healthy(stat: dict, ratio: float = 0.5) -> bool:
    """대상의 절반 이상을 받았고 중간에 멈추지 않았는가."""
    return not stat.get("stopped") and stat.get("ok", 0) >= ratio * max(1, stat.get("total", 0))


def _since(st: FlowStore, job: str, ctx: Ctx, *, default: int, cap: int) -> date:
    """며칠 꺼져 있었으면 그만큼 거슬러 받는다."""
    last = st.last_ok(job)
    if last is None:
        return ctx.today - timedelta(days=default)
    gap = (ctx.today - datetime.fromtimestamp(last, _KST).date()).days + 1
    return ctx.today - timedelta(days=min(cap, max(default, gap)))


def _add(total: dict, got: dict) -> None:
    for k, v in got.items():
        total[k] = total.get(k, 0) + v


# ── 뉴스 ────────────────────────────────────────────────────────────────
def job_news(ctx: Ctx, st: FlowStore) -> Result:
    """언론·중앙은행 피드를 통째로. 매시간 — 매일경제·investing 은 반나절이면 피드에서 밀려난다."""
    feeds = [(n, u, "news") for n, u in (ctx.feeds or S.NEWS_FEEDS).items()]
    feeds += [(n, u, "central_bank") for n, u in S.CENTRAL_BANK_FEEDS.items()]
    total: dict = {}
    per: dict = {}
    fails = 0
    jobs: list[tuple[str, Callable[[], list[dict]]]] = [
        (n, lambda n=n, u=u, k=k: S.fetch_rss(ctx.http, n, u, k)) for n, u, k in feeds]
    jobs.append(("Finnhub", lambda: S.fetch_finnhub_general(ctx.http, ctx.key("FINNHUB_API_KEY"))))
    for name, get in jobs:
        try:
            items = get()
            got = st.add_facts(items, now=ctx.now)
            _add(total, got)
            # 가장 최근 기사 시각을 남긴다 — 피드가 멈춰도 응답은 정상이라 경보가 이 값을 본다
            stamps = [t for t in map(parse_news_ts, items) if t is not None and t <= ctx.now + 86400]
            per[name] = {"new": got["added"], "newest": round(max(stamps)) if stamps else None}
            if not items:
                per[name] = {"error": "빈 응답"}
                fails += 1
            elif got["undated"]:
                log.warning("[%s] 날짜를 읽지 못해 제외 %d건", name, got["undated"])
        except Exception as e:
            fails += 1
            per[name] = {"error": _why(e)}
            log.warning("[%s] 수집 실패: %s", name, _why(e))
    return Result(fails * 2 < len(jobs), total.get("seen", 0), total.get("added", 0), {"sources": per})


# ── 종목 뉴스·공시 ──────────────────────────────────────────────────────
def job_symbols(ctx: Ctx, st: FlowStore) -> Result:
    total: dict = {"seen": 0, "added": 0, "unnamed": 0}
    detail: dict = {}
    oks = []
    start = _since(st, "symbols", ctx, default=3, cap=30)
    kr = {s.symbol for s in ctx.universe if s.market == "KR"}
    try:
        got = st.add_facts(S.fetch_dart(ctx.http, ctx.key("DART_API_KEY"), kr, start=start, end=ctx.today),
                           now=ctx.now)
        _add(total, got)
        detail["dart"] = got
        oks.append(True)
    except Exception as e:
        detail["dart"] = _why(e)
        oks.append(False)
        log.warning("DART 공시 수집 실패: %s", _why(e))

    core = [s for s in ctx.universe if s.core]
    keys = {s.symbol: name_keys(s) for s in core}

    def save(chunk: list) -> None:
        for s, items in chunk:
            named = [i for i in items if names_company(i["title"], keys[s.symbol])]
            total["unnamed"] += len(items) - len(named)
            _add(total, st.add_facts(named, now=ctx.now))

    days = min(7, (ctx.today - start).days)
    us = [s for s in core if s.market == "US"]
    if us:
        def company(s: Sym) -> list[dict]:
            return S.fetch_finnhub_company(ctx.http, ctx.key("FINNHUB_API_KEY"), s.symbol,
                                           today=ctx.today, days=days)
        detail["finnhub"] = _each(company, us, 2, save)
        oks.append(_healthy(detail["finnhub"]))
    krc = [s for s in core if s.market == "KR"]
    if krc:
        detail["naver"] = _each(lambda s: S.fetch_naver_stock_news(ctx.http, s.symbol), krc, ctx.workers, save)
        oks.append(_healthy(detail["naver"]))
    detail["unnamed"] = total["unnamed"]
    return Result(all(oks), total["seen"], total["added"], detail)


# ── 이익 전망·목표가 ────────────────────────────────────────────────────
def job_outlook(ctx: Ctx, st: FlowStore) -> Result:
    """야후 — 미국 전체와 국내 대형주의 EPS 전망(7·30·60·90일 전 값 포함)과 증권사별 목표가."""
    y = S.Yahoo(ctx.http)
    y.open()
    known = st.yahoo_symbols()
    asof = ctx.today.isoformat()
    cnt = {"estimates": 0, "consensus": 0, "targets": 0, "US": 0, "KR": 0}

    def fetch(s: Sym):
        if s.market == "US":
            tickers = [s.symbol.replace(".", "-")]
        else:
            tickers = [known[s.symbol]] if s.symbol in known else [s.symbol + ".KS", s.symbol + ".KQ"]
        for t in tickers:
            q = y.outlook(t)
            if q and (q.get("earningsTrend") or q.get("financialData")):
                return t, S.parse_yahoo_outlook(q, s.symbol, s.market, asof=asof, now=ctx.now)
        return None

    def save(chunk: list) -> None:
        hit = [(s, r[0], r[1]) for s, r in chunk if r]
        ests = [e for _, _, p in hit for e in p["estimates"]]
        cnt["estimates"] += st.add_estimates(ests)
        cnt["consensus"] += st.add_consensus([p["consensus"] for _, _, p in hit if p["consensus"]])
        cnt["targets"] += st.add_targets([t for _, _, p in hit for t in p["targets"]])
        st.upsert_symbols([{"symbol": s.symbol, "market": s.market, "name": s.name or None, "yahoo": t}
                           for s, t, _ in hit], now=ctx.now)
        for s, _, p in hit:
            cnt[s.market] += bool(p["estimates"])

    stat = _each(fetch, ctx.universe, ctx.workers, save)
    return Result(_healthy(stat) and cnt["US"] > 0, stat["ok"], cnt["estimates"], {**stat, **cnt})


def job_outlook_kr(ctx: Ctx, st: FlowStore) -> Result:
    """와이즈리포트 — 국내 종목의 연간 EPS 추정치와 증권사별 목표가."""
    asof = ctx.today.isoformat()
    cnt = {"estimates": 0, "targets": 0, "KR": 0}

    def save(chunk: list) -> None:
        cnt["estimates"] += st.add_estimates([e for _, r in chunk for e in r["estimates"]])
        cnt["targets"] += st.add_targets([t for _, r in chunk for t in r["targets"]])
        cnt["KR"] += sum(1 for _, r in chunk if r["estimates"])

    stat = _each(lambda s: S.fetch_wise(ctx.http, s.symbol, asof=asof, now=ctx.now),
                 [s for s in ctx.universe if s.market == "KR"], ctx.workers, save)
    return Result(_healthy(stat) and cnt["KR"] > 0, stat["ok"], cnt["estimates"], {**stat, **cnt})


# ── 금리·신용·환율 ──────────────────────────────────────────────────────
def _yahoo_points(y: S.Yahoo, st: FlowStore, name: str, code: str, today: date) -> list[tuple[str, float]]:
    last = st.last_series_date(name)
    if last is None or (today - date.fromisoformat(last)).days > 80:
        return y.closes(code, "10y")
    pts = y.closes(code, "3mo")
    old = st.series(name, since=pts[0][0]) if pts else {}
    both = [(old[d], v) for d, v in pts if d in old and old[d]]
    if both and abs(both[0][1] / both[0][0] - 1) > 0.2:   # 주식 분할로 과거 값이 통째로 바뀜
        return y.closes(code, "10y")
    return pts


def job_rates(ctx: Ctx, st: FlowStore) -> Result:
    first = ctx.today - timedelta(days=365 * SERIES_YEARS)
    y = S.Yahoo(ctx.http)
    per: dict = {}
    added = fails = 0
    for name, (src, code, _freq, _label) in S.SERIES.items():
        try:
            last = st.last_series_date(name)
            start = first if last is None else max(first, date.fromisoformat(last) - timedelta(days=REVISION_DAYS))
            if src == "fred":
                pts = S.fetch_fred(ctx.http, ctx.key("FRED_API_KEY"), code, start=start)
            elif src == "ecos":
                pts = S.fetch_ecos(ctx.http, ctx.key("ECOS_API_KEY"), code, start=start, end=ctx.today)
            else:
                pts = _yahoo_points(y, st, name, code, ctx.today)
            if not pts:
                raise RuntimeError("빈 응답")
            added += st.add_series(name, pts, now=ctx.now)
        except Exception as e:
            fails += 1
            per[name] = _why(e)
            log.warning("[%s] 지표 수집 실패: %s", name, _why(e))
    n = len(S.SERIES)
    return Result(fails <= n * 0.2, n - fails, added, {"failed": per} if per else {})


# ── 증권사 보고서 ───────────────────────────────────────────────────────
def job_reports(ctx: Ctx, st: FlowStore) -> Result:
    since = _since(st, "reports", ctx, default=7, cap=30).isoformat()
    known = st.known_urls("report", since)
    total: dict = {"seen": 0, "added": 0}
    per: dict = {}
    fails = 0
    for cat, label in S.REPORT_CATEGORIES.items():
        try:
            items = S.fetch_reports(ctx.http, cat, since=since, known=known, max_pages=20)
            if cat == "company":
                done: list[dict] = []
                stat = _each(lambda r: S.add_report_detail(ctx.http, r), items, ctx.workers,
                             lambda chunk: done.extend(r for _, r in chunk))
                # 목표가를 못 읽은 보고서는 이번에 넣지 않는다 — 다음 회차가 다시 읽는다
                items = done
                if stat["failed"]:
                    per["종목 상세 실패"] = stat["failed"]
            got = st.add_facts(items, now=ctx.now)
            _add(total, got)
            per[label] = got["added"]
        except Exception as e:
            fails += 1
            per[label] = _why(e)
            log.warning("[보고서/%s] 수집 실패: %s", label, _why(e))
    return Result(fails <= 1, total["seen"], total["added"], per)


# ── 분기 이익 전망의 과거 기록(검증 재료) ───────────────────────────────
def job_history(ctx: Ctx, st: FlowStore) -> Result:
    """Alpha Vantage 원본을 하루 25종목씩. 다 받으면 아무것도 하지 않는다."""
    out = ctx.data_dir / "archive" / "av_estimates"
    out.mkdir(parents=True, exist_ok=True)
    # 이름순으로 받으면 중간에 분석할 때 표본이 치우친다 → 코드 해시순(늘 같은 순서)
    us = sorted((s.symbol for s in ctx.universe if s.market == "US"),
                key=lambda s: hashlib.sha1(s.encode()).hexdigest())
    todo = [s for s in us if not (out / f"{s}.json").exists()]
    detail = {"total": len(us), "before": len(us) - len(todo)}
    added = 0
    for s in todo[:HISTORY_PER_DAY]:
        body = ctx.http.get("https://www.alphavantage.co/query", params={
            "function": "EARNINGS_ESTIMATES", "symbol": s, "apikey": ctx.key("ALPHAVANTAGE_API_KEY")},
            timeout=30).json()
        if "Information" in body or "Note" in body:          # 하루 한도(문구에 키가 들어 있어 남기지 않는다)
            detail["stopped"] = "하루 한도"
            break
        # 전망이 없는 종목도 빈 기록을 남겨 다시 묻지 않는다
        tmp = out / f"{s}.json.tmp"
        tmp.write_text(json.dumps({"symbol": s, "estimates": body.get("estimates") or [],
                                   "fetched_at": round(ctx.now)}), encoding="utf-8")
        os.replace(tmp, out / f"{s}.json")
        added += 1
    detail["left"] = len(todo) - added
    return Result(added > 0 or not todo, added, added, detail)


# ── 과거분 한 번 넣기 ───────────────────────────────────────────────────
def job_seed(ctx: Ctx, st: FlowStore) -> Result:
    """9월 이후 쌓여 있던 뉴스와 월별 보관 파일. 여러 번 돌려도 한 번만 들어간다."""
    names = {s.symbol: name_keys(s) for s in ctx.universe}
    total: dict = {"seen": 0, "added": 0, "undated": 0}
    unnamed = 0

    def convert(rows: Iterable[dict]) -> list[dict]:
        nonlocal unnamed
        out = []
        for n in rows:
            if not isinstance(n, dict) or not n.get("title"):
                continue
            sym, src = n.get("symbol") or None, str(n.get("source") or "?")
            it = {"source": src, "title": n["title"], "url": n.get("url"), "published": n.get("published"),
                  "symbol": sym, "learned_at": n.get("fetched_at")}
            if src == "DART공시":
                report = str(n["title"]).split("] ", 1)[-1]
                it.update(kind="disclosure", market="KR", important=S.important_disclosure(report))
            elif src.startswith("Finnhub"):
                it.update(source="Finnhub/종목" if sym else "Finnhub", market="US")
                if sym and not names_company(str(n["title"]), names.get(sym) or name_keys(Sym(sym, "US"))):
                    unnamed += 1
                    continue
            out.append(it)
        return out

    seeds = sorted((ctx.data_dir / "state").glob("news_seed_*.json"))
    for p in seeds:
        _add(total, st.add_facts(convert(json.loads(p.read_text(encoding="utf-8"))),
                                 now=ctx.now, backfill=True))
    months = sorted((ctx.data_dir / "archive" / "news").glob("*.jsonl"))
    for p in months:
        rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:                   # 쓰다 끊긴 줄
                continue
        _add(total, st.add_facts(convert(rows), now=ctx.now))
    return Result(bool(seeds or months), total["seen"], total["added"],
                  {"files": len(seeds) + len(months), "unnamed": unnamed, "undated": total["undated"]})


# ── 연결(민감도) ────────────────────────────────────────────────────────
def job_links(ctx: Ctx, st: FlowStore) -> Result:
    """최근 2년 주가로 시장·금리·유가·신용 민감도를 다시 잰다(한 주에 한 번)."""
    y, known = S.Yahoo(ctx.http), st.yahoo_symbols()
    sector_of = sectors(ctx.data_dir)
    closes: dict[str, dict[str, list]] = {"US": {}, "KR": {}}

    def fetch(s: Sym):
        return y.closes(known.get(s.symbol) or s.symbol.replace(".", "-"), "2y")

    def save(chunk: list) -> None:
        for s, pts in chunk:
            if pts:
                closes[s.market][s.symbol] = pts
                st.put_closes(s.symbol, pts[-CLOSE_KEEP:])

    # 국내 종목은 전망을 받을 때 알아낸 야후 기호(.KS/.KQ)가 있는 것만
    stat = _each(fetch, [s for s in ctx.universe if s.market == "US" or s.symbol in known], ctx.workers, save)
    rows: list[dict] = []
    for market, pts in closes.items():
        series = {key: st.series(key) for key, *_ in L.FACTORS[market].values()}
        rows += L.sensitivities(pts, L.factor_returns(series, market, today=ctx.today), sector_of,
                                market=market, today=ctx.today)
    asof = ctx.today.isoformat()
    added = st.add_links([{"asof": asof, "learned_at": ctx.now, **r} for r in rows])
    n = {m: sum(r["market"] == m and r["symbol"].startswith(L.SECTOR_MARK) for r in rows) for m in closes}
    return Result(_healthy(stat) and all(n.values()), stat["ok"], added, {**stat, "sectors": n})


# ── 환경판·전망판 ───────────────────────────────────────────────────────
def job_boards(ctx: Ctx, st: FlowStore) -> Result:
    """받아 둔 자료로 화면용 한 장을 만든다. 통신 없음."""
    held, under = roles(ctx.data_dir)
    board, fresh = B.build(st, today=ctx.today, now=ctx.now, held=held, undervalued=under,
                           sector_of=sectors(ctx.data_dir), names={s.symbol: s.name for s in ctx.universe})
    B.write(board, ctx.db.with_name(B.FILE))
    n_env, n_rows = len(board["env"]), len(board["outlook"]["rows"])
    return Result(n_env >= len(B.macro.BOARD) * 0.8 and n_rows > 0, n_env + n_rows, len(fresh["cuts"]),
                  {"env": n_env, "rows": n_rows, "first": fresh["first"], "message": B.message(fresh)})


# ── 쟁점 ────────────────────────────────────────────────────────────────
def ai_config(raw: dict) -> dict:
    return (raw.get("flow") or {}).get("ai") or {}


def _caller(ctx: Ctx) -> Caller | None:
    """AI 호출 창구. 뇌가 정상이 아니면 없음 — 구독 사용량을 뇌에 남긴다."""
    gate = lambda: brain_ok(ctx.data_dir / "state")          # noqa: E731 — 호출마다 다시 본다
    return Caller(ctx.db, client_factory(ctx.raw, ctx.data_dir), gate=gate, now=ctx.now,
                  cap=float(ai_config(ctx.raw).get("daily_cap_usd", DAILY_CAP_USD))) if gate() else None


def job_issues(ctx: Ctx, st: FlowStore) -> Result:
    """새 사건을 AI 에게 읽혀 쟁점을 이어 쓴다. 뇌가 정상이 아니면 이번 회차는 쉰다."""
    call = _caller(ctx)
    if call is None:
        return Result(False, detail={"error": "뇌가 정상 상태가 아니라 쉼"})
    held, under = roles(ctx.data_dir)
    got = D.run(ctx.db, call, now=ctx.now, syms=ctx.universe, held=held, sector_of=sectors(ctx.data_dir))
    T.write(T.build(st, now=ctx.now, held=held, undervalued=under, names={s.symbol: s.name for s in ctx.universe}),
            ctx.db.with_name(T.DIR))
    return Result(got.pop("ok"), got["symbols"], got["kept"], got)


# ── 채점표·투자 의견서 ──────────────────────────────────────────────────
def _write_opinion_page(ctx: Ctx, st: FlowStore) -> None:
    if (page := K.page(st, now=ctx.now)) is not None:
        B.write(page, ctx.db.with_name(K.FILE))


def job_score(ctx: Ctx, st: FlowStore) -> Result:
    """기한이 된 예측과 신호를 채점한다. 통신·AI 없음."""
    a, b = K.score_opinions(st, now=ctx.now), K.score_signals(st, now=ctx.now)
    _write_opinion_page(ctx, st)
    return Result(True, a + b, a + b, {"opinions": a, "signals": b})


def job_opinion(ctx: Ctx, st: FlowStore) -> Result:
    """오늘의 투자 의견서 한 장."""
    call = _caller(ctx)
    if call is None:
        return Result(False, detail={"error": "뇌가 정상 상태가 아니라 쉼"})
    op = P.write(st, call, now=ctx.now, sector_of=sectors(ctx.data_dir), track=K.track(st))
    _write_opinion_page(ctx, st)
    return Result(True, 1, 1, {"id": op["id"], "capped": call.capped})


JOBS: dict[str, Callable[[Ctx, FlowStore], Result]] = {
    "news": job_news, "symbols": job_symbols, "outlook": job_outlook, "outlook_kr": job_outlook_kr,
    "rates": job_rates, "reports": job_reports, "history": job_history, "seed": job_seed,
    "links": job_links, "boards": job_boards, "issues": job_issues,
    "score": job_score, "opinion": job_opinion}
DAILY = ("symbols", "outlook", "outlook_kr", "rates", "reports", "history", "links", "boards", "issues",
         "score", "opinion")
AFTER = ("links", "boards", "issues", "score", "opinion")        # 앞 작업들이 받은 자료를 쓰므로 차례대로 마지막에
ONCE_A_DAY = frozenset({"outlook", "outlook_kr", "history", "opinion"})
AI_JOBS = frozenset({"issues", "opinion"})       # 비용이 들어 flow.ai.enabled 를 따로 켜야 돈다


def run_job(name: str, ctx: Ctx, *, force: bool = False) -> Result | None:
    """작업 하나를 돌리고 기록한다. 오늘 이미 끝난 하루 한 번짜리는 건너뛴다(None)."""
    with FlowStore(ctx.db) as st:
        if name in ONCE_A_DAY and not force:
            last = st.last_ok(name)
            if last is not None and datetime.fromtimestamp(last, _KST).date() == ctx.today:
                log.info("[flow:%s] 오늘 이미 받음 — 건너뜀", name)
                return None
        if name == "links" and not force and not L.stale(st.last_ok(name), ctx.now):
            return None
        if name in AI_JOBS and not ai_config(ctx.raw).get("enabled"):
            return None
        if name == "opinion" and not force and ctx.today.weekday() == 6:     # 일요일엔 새로 닫힌 장이 없다
            return None
        t0 = time.time()
        try:
            res = JOBS[name](ctx, st)
        except Exception as e:
            res = Result(False, detail={"error": _why(e)})
        st.log_run(name, ctx.now, ok=res.ok, seen=res.seen, added=res.added, detail=res.detail)
    (log.info if res.ok else log.warning)(
        "[flow:%s] %s · 확인 %d · 새로 %d · %.0f초 · %s", name, "완료" if res.ok else "실패",
        res.seen, res.added, time.time() - t0, json.dumps(res.detail, ensure_ascii=False))
    return res


def run_jobs(names: Iterable[str], ctx: Ctx, *, force: bool = False) -> dict[str, Result | None]:
    """서로 다른 출처를 쓰는 작업들이라 함께 돌린다. 출처별 속도 제한은 ctx.http 가 공유한다."""
    names = list(names)
    ctx.universe                                 # 작업들이 나눠 쓰기 전에 한 번만 읽는다
    with FlowStore(ctx.db):                      # 표를 먼저 만들어 동시 생성 충돌을 피한다
        pass
    first = [n for n in names if n not in AFTER]
    out: dict[str, Result | None] = {}
    if first:
        with ThreadPoolExecutor(max_workers=len(first)) as ex:
            futs = {n: ex.submit(run_job, n, ctx, force=force) for n in first}
            out = {n: f.result() for n, f in futs.items()}
    for n in AFTER:
        if n in names:
            out[n] = run_job(n, ctx, force=force)
    return out
