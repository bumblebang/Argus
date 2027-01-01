"""뉴스 시점 — 발행 시각 해석·최신순 정렬·보관 기간을 한곳에서 정한다.

2026-09~12 에 뉴스가 계속 덧붙고(앞쪽이 가장 오래됨) 소비처마다 앞에서 잘라 쓰는 바람에
뇌의 전체 헤드라인이 석 달 반 동안 9월 초 기사로 고정됐다. 날짜를 못 읽은 기사를 최신으로
친 것이 24시간 필터를 무력화했다. 그래서 규칙을 하나로 모은다.

- 날짜를 모르는 기사는 최신으로 치지 않고 **뺀다**.
- 꺼낼 때는 언제나 최신순이다. 파일에 어떤 순서로 있든 결과가 같다.
- 에이전트에 줄 때는 `date`·`age_days`(며칠 전)를 붙인다.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from .symbols import is_kr_code

KEEP_DAYS = 7.0                  # market_state.news 보관·종목 뉴스 전달 기간
FUTURE_SLACK_SEC = 24 * 3600     # 날짜만 있는 기사·시간대 오차 허용폭
_KST = ZoneInfo("Asia/Seoul")
_NY = ZoneInfo("America/New_York")
_DATE_KEYS = ("published", "pubDate", "date", "rcept_dt")
_TZ_COLON = re.compile(r"([+-]\d{2}):(\d{2})$")
_DATE_ONLY = ("%Y%m%d", "%Y-%m-%d", "%Y.%m.%d")


def _raw_date(item: dict) -> str | None:
    for key in _DATE_KEYS:
        raw = item.get(key)
        if raw not in (None, ""):
            return str(raw).strip()
    return None


def _date_only(s: str) -> date | None:
    for fmt in _DATE_ONLY:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_dt(s: str) -> datetime | None:
    """시각이 있는 문자열 → aware datetime. 시간대 표기가 없으면 UTC(investing RSS 가 UTC)."""
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))   # 'T'·공백 구분 모두
    except ValueError:
        try:
            # RFC 822. '+09:00'(매일경제)은 parsedate 가 시간대를 버려 9시간 미래가 된다 → '+0900'
            dt = parsedate_to_datetime(_TZ_COLON.sub(r"\1\2", s))
        except (TypeError, ValueError, IndexError):
            return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def parse_news_ts(item: dict) -> float | None:
    """발행 시각(epoch). 날짜만 있으면 UTC 자정. 못 읽으면 None."""
    s = _raw_date(item)
    if s is None:
        return None
    d = _date_only(s)
    if d is not None:
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
    dt = _parse_dt(s)
    return dt.timestamp() if dt is not None else None


def _tz(item: dict) -> ZoneInfo:
    """달력 날짜 기준 시간대 — 미국 종목·Finnhub 는 뉴욕, 나머지는 서울."""
    sym = str(item.get("symbol") or "").strip()
    if sym:
        return _KST if is_kr_code(sym) else _NY
    return _NY if "Finnhub" in str(item.get("source") or "") else _KST


def news_date(item: dict) -> date | None:
    s = _raw_date(item)
    if s is None:
        return None
    d = _date_only(s)
    if d is not None:
        return d
    dt = _parse_dt(s)
    return dt.astimezone(_tz(item)).date() if dt is not None else None


def with_date(item: dict, *, now_ts: float | None = None) -> dict:
    """에이전트 입력용 — source·title·symbol + date·age_days. 날짜를 모르면 둘 다 None."""
    now = time.time() if now_ts is None else float(now_ts)
    out = {"source": item.get("source"), "title": item.get("title")}
    if "symbol" in item:
        out["symbol"] = item.get("symbol")
    d = news_date(item)
    out["date"] = d.isoformat() if d else None
    today = datetime.fromtimestamp(now, _tz(item)).date()
    out["age_days"] = max(0, (today - d).days) if d else None
    return out


def _key(item: dict) -> tuple[str, str]:
    return (str(item.get("symbol") or ""), str(item.get("title") or ""))


def recent_news(news: Iterable[dict] | None, *, now_ts: float | None = None,
                max_age_sec: float = KEEP_DAYS * 86400, symbol: str | None = None,
                limit: int | None = None) -> list[dict]:
    """기간 안의 기사만 중복 없이 최신순으로. 날짜를 모르는 기사는 뺀다."""
    now = time.time() if now_ts is None else float(now_ts)
    rows: list[tuple[float, dict]] = []
    for n in news or []:
        if not isinstance(n, dict) or not n.get("title"):
            continue
        if symbol is not None and n.get("symbol") != symbol:
            continue
        ts = parse_news_ts(n)
        if ts is None or now - ts > max_age_sec or ts - now > FUTURE_SLACK_SEC:
            continue
        rows.append((ts, n))
    rows.sort(key=lambda r: r[0], reverse=True)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for _, n in rows:
        k = _key(n)
        if k in seen:
            continue
        seen.add(k)
        out.append(n)
        if limit is not None and len(out) >= limit:
            break
    return out


def _group(item: dict) -> str:
    """출처 묶음 — 'Finnhub/NVDA' 같은 종목별 출처는 하나로 본다."""
    src = str(item.get("source") or "")
    return src.split("/", 1)[0] + ("/종목" if "/" in src else "")


def balance_sources(items: list[dict], limit: int) -> list[dict]:
    """출처를 돌아가며 최신 것부터 limit 건 — 한 출처가 자리를 독차지하지 못하게. 결과는 입력 순서."""
    if limit <= 0:
        return []
    if len(items) <= limit:
        return list(items)
    groups: dict[str, list[int]] = {}
    for i, n in enumerate(items):
        groups.setdefault(_group(n), []).append(i)
    picked: list[int] = []
    depth = 0
    while len(picked) < limit:
        for idx in groups.values():
            if depth < len(idx) and len(picked) < limit:
                picked.append(idx[depth])
        depth += 1
    return [items[i] for i in sorted(picked)]


def undated_sources(news: Iterable[dict] | None) -> dict[str, int]:
    """날짜를 읽지 못한 기사 수(출처별) — 수집 로그용."""
    out: dict[str, int] = {}
    for n in news or []:
        if isinstance(n, dict) and n.get("title") and parse_news_ts(n) is None:
            g = _group(n)
            out[g] = out.get(g, 0) + 1
    return out


def append_archive(fetched: Iterable[dict], known: Iterable[dict], out_dir: Path, *,
                   now_ts: float | None = None) -> int:
    """새로 받은 기사를 월별 jsonl 에 덧붙인다 — 파일에서 7일 뒤 빠지는 기사를 잃지 않게. 추가 건수."""
    now = time.time() if now_ts is None else float(now_ts)
    def key(n: dict) -> tuple:                # 제목이 같은 정기 공시도 주소가 다르면 따로 남긴다
        return (*_key(n), str(n.get("url") or ""))

    seen = {key(n) for n in known if isinstance(n, dict)}
    lines: list[str] = []
    for n in fetched:
        if not isinstance(n, dict) or not n.get("title") or key(n) in seen:
            continue
        seen.add(key(n))
        lines.append(json.dumps({**n, "fetched_at": round(now)}, ensure_ascii=False))
    if lines:
        out_dir.mkdir(parents=True, exist_ok=True)
        month = datetime.fromtimestamp(now, _KST).strftime("%Y-%m")
        with (out_dir / f"{month}.jsonl").open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return len(lines)


def stale_reasons(news: Iterable[dict] | None, now: float, *, limit_h: float = 48.0) -> list[str]:
    """경보 사유 — 읽을 수 있는 최신 기사가 limit_h 보다 오래됐거나 하나도 없으면."""
    if recent_news(news, now_ts=now, max_age_sec=limit_h * 3600, limit=1):
        return []
    return [f"뉴스 낡음 — 최근 {limit_h:.0f}시간 기사가 없음 · 시황 배치(`argus market-state`) 로그 확인"]
