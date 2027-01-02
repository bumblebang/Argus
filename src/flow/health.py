"""수집이 살아 있는지 — 실행 시각이 아니라 **들어온 내용**을 본다.

2026-09~12 에 배치는 매일 정상이었는데 안에 든 뉴스는 9월 초 기사로 고정돼 있었다. 그래서
작업이 돌았는지(1)에 더해, 새 기사가 실제로 들어오는지(2), 숫자가 실제로 변하는지(3·4)를 본다.
문구에는 매번 바뀌는 숫자를 넣지 않는다 — 같은 고장이 5분마다 새 경보로 울리지 않게.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from .issues import QUIET_DAYS, SYMBOL, load, must_cover
from .sources import KR_SERIES, NEWS_FEEDS, SERIES, STEP_SERIES
from .store import FlowStore, db_path

_KST = ZoneInfo("Asia/Seoul")

# 1. 마지막으로 성공한 지 이만큼 지나면 (시간)
JOB_LIMIT_H = {"news": 6, "symbols": 30, "outlook": 50, "outlook_kr": 50, "rates": 30,
               "reports": 30, "history": 80, "links": 24 * 10, "boards": 30, "issues": 30, "score": 30,
               "opinion": 54}            # 의견서는 일요일에 쉰다
JOB_KO = {"news": "뉴스", "symbols": "종목 뉴스·공시", "outlook": "이익 전망(야후)",
          "outlook_kr": "이익 전망(와이즈)", "rates": "금리·신용", "reports": "증권사 보고서",
          "history": "분기 전망 과거 기록", "links": "금리·유가 민감도", "boards": "환경판·전망판", "issues": "쟁점",
          "score": "채점표", "opinion": "투자 의견서"}
AI_JOBS = frozenset({"issues", "opinion"})   # flow.ai.enabled 를 켠 뒤에만 본다
ISSUE_OLD_D = 3                  # 5. 공통 쟁점의 가장 최근 사건 날짜
NEWS_LIMIT_H = 24                # 2. 출처별 가장 최근 기사
KR_HOLIDAY_D = 14                #    국내 공시·보고서·지표 — 지난 10년 연휴 최대 간격이 11일
# 3. 지표의 마지막 날짜. 지난 10년 최대 간격: 매일 4일(+발표 지연 3일), 매월 61일
SERIES_LIMIT_D = {"D": 8, "D2": 16, "W": 21, "M": 95}
SAME_LIMIT = 15                  #    매일 지표가 이만큼 연속 같은 값(지난 10년 정상 최대 11번)
OUTLOOK_DROP = 0.7               # 4. 받은 종목 수가 평소의 70% 아래
OUTLOOK_MIN = 50
OUTLOOK_FROZEN_D = {"US": 7, "KR": KR_HOLIDAY_D}     #    이 사이 전망이 바뀐 종목이 하나도 없음


def flow_enabled(raw: dict | None) -> bool:
    return bool(((raw or {}).get("flow") or {}).get("enabled"))


def ai_enabled(raw: dict | None) -> bool:
    return bool((((raw or {}).get("flow") or {}).get("ai") or {}).get("enabled"))


def _job_reasons(c: sqlite3.Connection, now: float, *, ai: bool = False) -> list[str]:
    first = c.execute("SELECT min(started_at) FROM runs").fetchone()[0]
    if first is None:
        return ["흐름 수집 기록 없음"]
    late = []
    for job, limit in JOB_LIMIT_H.items():
        if job in AI_JOBS and not ai:
            continue
        ok = c.execute("SELECT max(started_at) FROM runs WHERE job=? AND ok=1", (job,)).fetchone()[0]
        if ok is None and job in AI_JOBS:        # 나중에 켠 작업은 처음 시도한 때부터 센다
            first = c.execute("SELECT min(started_at) FROM runs WHERE job=?", (job,)).fetchone()[0] or now
        # 아직 한 번도 성공하지 못한 작업은 수집을 시작한 때부터 센다
        if now - (ok if ok is not None else first) > limit * 3600:
            late.append(JOB_KO[job])
    return ["흐름 수집 끊김: " + "·".join(late)] if late else []


def _news_reasons(c: sqlite3.Connection, now: float, feeds: list[str]) -> list[str]:
    # 피드마다 실행 기록의 '가장 최근 기사 시각'을 본다. 저장된 기사로 세면 다른 피드에도 실린
    # 기사가 먼저 들어온 쪽으로만 잡혀, 멀쩡한 피드가 멈춘 것처럼 보인다.
    newest: dict[str, float] = {}
    for r in c.execute("SELECT detail FROM runs WHERE job='news' AND started_at>=?",
                       (now - 2 * NEWS_LIMIT_H * 3600,)):
        for src, d in (json.loads(r["detail"] or "{}").get("sources") or {}).items():
            ts = d.get("newest") if isinstance(d, dict) else None
            if ts:
                newest[src] = max(newest.get(src, 0), ts)
    out = []
    # 수집 자체가 끊겼으면 _job_reasons 가 이미 알린다 → 여기서는 수집이 도는데 내용이 낡은 것만
    quiet = [s for s in feeds if now - newest.get(s, 0) > NEWS_LIMIT_H * 3600] if newest else []
    if quiet:
        out.append(f"흐름 새 기사 없음({NEWS_LIMIT_H}시간): " + "·".join(quiet))
    today = datetime.fromtimestamp(now, _KST).date()
    for kind, ko in (("disclosure", "공시"), ("report", "증권사 보고서")):
        last = c.execute("SELECT max(event_date) FROM facts WHERE kind=?", (kind,)).fetchone()[0]
        if last and last < (today - timedelta(days=KR_HOLIDAY_D)).isoformat():
            out.append(f"흐름 낡음: {ko} 마지막 날짜 {last}")
    return out


def _series_reasons(st: FlowStore, now: float) -> list[str]:
    today = datetime.fromtimestamp(now, _KST).date()
    old, same = [], []
    for name, (_src, _code, freq, label) in SERIES.items():
        last = st.last_series_date(name)
        if last is None:
            continue
        limit = KR_HOLIDAY_D if name in KR_SERIES else SERIES_LIMIT_D[freq]
        if last < (today - timedelta(days=limit)).isoformat():
            old.append(f"{label}({last[5:]}까지)")
        elif freq == "D" and name not in STEP_SERIES:
            vals = list(st.series(name, since=(today - timedelta(days=40)).isoformat()).values())[-SAME_LIMIT:]
            if len(vals) == SAME_LIMIT and len(set(vals)) == 1:
                same.append(label)
    out = []
    if old:
        out.append("흐름 지표 낡음: " + ", ".join(old[:4]) + (f" 외 {len(old) - 4}개" if len(old) > 4 else ""))
    if same:
        out.append("흐름 지표 멈춤: " + ", ".join(same[:4]))
    return out


def _outlook_reasons(c: sqlite3.Connection) -> list[str]:
    out = []
    for src, market, ko in (("yahoo", "US", "미국"), ("yahoo", "KR", "국내"), ("wise", "KR", "국내(와이즈)")):
        rows = c.execute(
            "SELECT asof, count(DISTINCT symbol) n FROM estimates WHERE source=? AND market=? AND horizon='Y'"
            " GROUP BY asof ORDER BY asof DESC LIMIT 6", (src, market)).fetchall()
        if len(rows) < 2:
            continue
        last, usual = rows[0], median(r["n"] for r in rows[1:])
        if usual >= OUTLOOK_MIN and last["n"] < OUTLOOK_DROP * usual:
            out.append(f"흐름 이익 전망 급감: {ko}")
        before = (datetime.fromisoformat(last["asof"]) - timedelta(days=OUTLOOK_FROZEN_D[market])).date().isoformat()
        ref = c.execute("SELECT max(asof) FROM estimates WHERE source=? AND market=? AND horizon='Y' AND asof<=?",
                        (src, market, before)).fetchone()[0]
        if ref is None:
            continue
        n, moved = c.execute(
            "SELECT count(*), coalesce(sum(a.eps<>b.eps),0) FROM estimates a JOIN estimates b"
            " ON b.symbol=a.symbol AND b.source=a.source AND b.horizon=a.horizon AND b.fiscal_end=a.fiscal_end"
            " WHERE a.source=? AND a.market=? AND a.horizon='Y' AND a.asof=? AND b.asof=?",
            (src, market, last["asof"], ref)).fetchone()
        if n >= OUTLOOK_MIN and moved == 0:
            out.append(f"흐름 이익 전망 멈춤: {ko} {ref}부터 같은 값")
    return out


def _issue_reasons(st: FlowStore, now: float) -> list[str]:
    """쟁점이 멈추거나 중요한 공시를 놓치지 않았는가."""
    out = []
    last = st.conn.execute("SELECT detail FROM runs WHERE job='issues' ORDER BY id DESC LIMIT 1").fetchone()
    if last and json.loads(last["detail"] or "{}").get("capped"):
        out.append("흐름 쟁점: 하루 AI 비용 상한에 걸림")
    today = datetime.fromtimestamp(now, _KST).date()
    newest = st.conn.execute("SELECT max(last_event) FROM issues WHERE layer='common'").fetchone()[0]
    if newest and newest < (today - timedelta(days=ISSUE_OLD_D)).isoformat():
        out.append(f"흐름 쟁점 낡음: 가장 최근 사건 {newest}")
    # 읽고 지나간 중요 공시가 있는데 그 종목에 열린 쟁점이 없다
    since = (today - timedelta(days=QUIET_DAYS[SYMBOL])).isoformat()
    opened = {r["subject"] for r in load(st, SYMBOL)}
    missed = {f["symbol"] for f in st.conn.execute(
        "SELECT f.symbol, f.kind, f.title FROM facts f JOIN cursors c ON c.key='symbol:'||f.symbol"
        " WHERE f.kind='disclosure' AND f.important=1 AND f.dup_of IS NULL AND f.event_date>=?"
        " AND f.learned_at<=c.learned_at", (since,)) if must_cover(f) and f["symbol"] not in opened}
    if missed:
        out.append("흐름 쟁점 누락: 중요 공시가 있는데 기록이 없음 " + "·".join(sorted(missed)[:5]))
    return out


def health_reasons(raw: dict | None, now: float, *, db: Path | None = None) -> list[str]:
    """경보 사유(없으면 []). 설정에서 꺼져 있으면 보지 않는다."""
    if not flow_enabled(raw):
        return []
    path = db or db_path()
    if not path.is_file():
        return ["흐름 수집 기록 없음"]
    feeds = list(((raw or {}).get("flow") or {}).get("news_feeds") or NEWS_FEEDS)
    with FlowStore(path, readonly=True) as st:
        return (_job_reasons(st.conn, now, ai=ai_enabled(raw)) + (_issue_reasons(st, now) if ai_enabled(raw) else []) + _news_reasons(st.conn, now, feeds)
                + _series_reasons(st, now) + _outlook_reasons(st.conn))
