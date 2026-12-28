"""토스 market-calendar 세션표 조회·캐시 (프리마켓/정규장/애프터마켓 인지).

is_open(정규장 단일 구간)만으로는 NXT 애프터마켓/프리마켓을 못 잡는다. 토스
GET /api/v1/market-calendar/{country} 가 세션별 운영시간을 주므로 하루 1회 받아
data/market_sessions.json 에 epoch 구간으로 캐시한다. market_hours.current_session
이 이 캐시를 읽어 현재 세션명을 판정한다. 실패는 전부 무시(폴백은 is_open).

"날짜는 있고 세션은 전부 없음"은 실패가 아니라 휴장 통보다 — 세션 캐시는 건드리지 않고
날짜별 목록(data/market_holidays.json)에만 적는다. 미국 '오늘'은 현지보다 먼저 넘어가므로
세션 캐시를 덮으면 진행 중인 세션이 사라진다. market_hours.holidays 가 이 목록을 읽는다.

응답 스키마(openapi.json 확인):
- KR: today.integrated.{preMarket, regularMarket, afterMarket}  (integrated 가 null 이면 휴장)
- US: today.{dayMarket, preMarket, regularMarket, afterMarket}
- 각 세션의 startTime/endTime 은 ISO8601 date-time(+09:00 오프셋 포함).
"""
from __future__ import annotations

import json
import os
import time
from datetime import date as Date
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..logging_setup import get_logger

log = get_logger("src.market_calendar")

_KST = ZoneInfo("Asia/Seoul")
CACHE_PATH = Path("data/market_sessions.json")

# 토스 세션키 -> 표준 세션명(소문자). US 는 daymarket 추가.
_SESSION_MAP = [
    ("preMarket", "premarket"),
    ("dayMarket", "daymarket"),
    ("regularMarket", "regular"),
    ("afterMarket", "aftermarket"),
]


def _to_epoch(iso: str | None) -> float | None:
    """ISO8601 date-time(예: '2026-03-25T08:00:00+09:00') -> epoch(초). 실패 시 None."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (ValueError, TypeError):
        return None


def fetch_sessions(client, market: str) -> dict:
    """client.get_market_calendar(market) -> today 세션을 표준 dict 로 정규화.

    반환 예: {"market":"KR", "date":"2026-07-14",
             "sessions":[{"name":"premarket","start":<epoch>,"end":<epoch>}, ...]}.
    KR 은 세션이 today.integrated 아래, US 는 today 바로 아래에 있다. start/end 를
    epoch(초)로 변환하고, 시각 파싱에 실패한 세션은 건너뛴다.
    """
    m = market.upper()
    raw = client.get_market_calendar(m) or {}
    today = raw.get("today") or {}
    date = today.get("date")
    # KR: today.integrated 아래에 세션(휴장이면 integrated=null). US: today 바로 아래.
    container = (today.get("integrated") or {}) if m == "KR" else today
    # 세션 값이 하나도 없으면 휴장. 값은 있는데 시각을 못 읽은 것은 휴장이 아니다.
    closed = bool(date) and all(container.get(k) is None for k, _ in _SESSION_MAP)
    sessions: list[dict] = []
    for api_key, name in _SESSION_MAP:
        sess = container.get(api_key)
        if not isinstance(sess, dict):
            continue
        start = _to_epoch(sess.get("startTime"))
        end = _to_epoch(sess.get("endTime"))
        if start is None or end is None:
            continue
        sessions.append({"name": name, "start": start, "end": end})
    return {"market": m, "date": date, "sessions": sessions, "closed": closed}


def load_sessions() -> dict:
    """캐시 전체({"KR":{...}, "US":{...}})를 로드. 없거나 깨졌으면 {}."""
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_sessions(cache: dict) -> None:
    """원자적 쓰기(tmp+os.replace). 실패는 무시(폴백이 있으니 데몬을 막지 않는다)."""
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_name(CACHE_PATH.name + ".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
    except OSError as e:
        log.warning("세션 캐시 저장 실패(무시): %s", e)


def note_day(market: str, day: str | None, *, closed: bool) -> bool:
    """토스가 알려 준 그 날짜의 개·휴장을 남긴다. 목록이 바뀌었으면 True.

    주말은 적지 않는다(요일로 안다). 거래일은 정적 표나 이전 통보와 다를 때만 적는다 —
    잘못 적힌 휴장은 다음 정상 응답이 지운다.
    """
    from .. import market_hours as mh
    try:
        if Date.fromisoformat(str(day)).weekday() >= 5:
            return False
    except ValueError:
        return False
    declared = mh.load_declared()
    entry = declared.get(market)
    if entry is None:
        return False
    before = {k: set(v) for k, v in entry.items()}
    static_closed = day in mh.HOLIDAYS.get(market, set())
    if closed:
        entry["open"].discard(day)
        if not static_closed:
            entry["closed"].add(day)
    else:
        entry["closed"].discard(day)
        if static_closed:
            entry["open"].add(day)
    if entry == before:
        return False
    out = {m: {k: sorted(v) for k, v in e.items()} for m, e in declared.items()}
    path = mh._HOLIDAY_CACHE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        log.warning("휴장일 목록 저장 실패(무시): %s", e)
        return False
    return True


def _same_kst_day(epoch: float | None) -> bool:
    """epoch(초)가 오늘(KST)과 같은 날짜인지. 하루 1회 갱신 판정용."""
    if not epoch:
        return False
    try:
        return (datetime.fromtimestamp(float(epoch), _KST).date()
                == datetime.now(_KST).date())
    except (ValueError, TypeError, OSError, OverflowError):
        return False


def _needs_refresh(market: str, cached: dict | None) -> bool:
    """세션표 재조회 필요 여부 — KST fetched 하루 1회 대신 거래일·유효성 기준."""
    if not isinstance(cached, dict):
        return True
    from ..market_hours import _cache_valid
    return not _cache_valid(market, cached, time.time())


def refresh_sessions(client, markets=("KR", "US")) -> dict:
    """각 시장 세션표를 받아 캐시 갱신 후 전체 캐시를 반환.

    거래일(date)이 바뀌거나 캐시가 현재 시각에 유효하지 않으면 재호출한다(US 정규장
    22:30 KST 개장·KST 자정 경계 포함). 실패한 시장은 로깅 후 스킵하고 다른 시장은 계속.
    """
    cache = load_sessions()
    changed = False
    for market in markets:
        m = market.upper()
        cached = cache.get(m)
        if isinstance(cached, dict) and not _needs_refresh(m, cached):
            continue
        try:
            entry = fetch_sessions(client, m)
            names = [s["name"] for s in entry.get("sessions", [])]
            if entry.pop("closed", False):
                if note_day(m, entry["date"], closed=True):
                    log.warning("%s %s 휴장 — 토스 통보로 휴장일 목록에 추가", m, entry["date"])
                else:
                    log.info("%s %s 휴장(토스) — 세션 캐시 유지", m, entry["date"])
                continue
            if not names:
                log.warning("%s 세션표 빈 응답 — 기존 캐시 유지", m)
                continue
            if "regular" not in names:
                log.warning("%s regular 세션 누락 — 1회 재조회", m)
                try:
                    retry = fetch_sessions(client, m)
                    if retry.get("sessions"):
                        retry.pop("closed", None)
                        entry = retry
                except Exception as e:
                    log.warning("%s 세션표 재조회 실패: %s", m, e)
                if "regular" not in [s["name"] for s in entry.get("sessions", [])]:
                    # 정규장 빠진 표를 저장하면 그날 정규장 전체가 'closed' 로 판정된다
                    # (캐시가 유효하면 is_open 폴백도 안 탄다). 저장하지 않고 폴백에 맡긴다 —
                    # 다음 주기 갱신이 다시 받는다.
                    log.error("%s 세션표 regular 누락 지속 — 저장 안 함(is_open 폴백 유지)", m)
                    continue
        except Exception as e:
            log.warning("%s 세션표 조회 실패(스킵): %s", m, e)
            continue
        if note_day(m, entry.get("date"), closed=False):
            log.warning("%s %s 거래일 — 토스 통보로 휴장일 목록을 정정", m, entry.get("date"))
        entry["fetched"] = time.time()
        cache[m] = entry
        changed = True
        log.info("%s 세션표 갱신 — date=%s, 세션=%s", m, entry.get("date"),
                 [s["name"] for s in entry.get("sessions", [])])
    if changed:
        save_sessions(cache)
    return cache
