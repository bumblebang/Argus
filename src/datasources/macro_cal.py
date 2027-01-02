"""매크로 이벤트 캘린더 — FOMC·금통위·미국 CPI·고용. data/macro_calendar.json 산출.

배치가 하루 한 번 파일을 쓰고, focus.build_focus 가 사이클마다 **발표 시각**으로 전·후를
가른다. 하드게이트 없음.

소스:
  1) 연준·한국은행 공식 페이지(매일) — 일정이 도중에 바뀌어도 따라간다
     (연준은 2026-11-12 에 2027 일정을 고쳤다).
  2) data/macro_events.yaml — 공식 페이지를 못 읽었을 때의 값이자, CPI·고용의 정본
     (노동통계국은 스크립트 접속을 막는다).
공식 페이지와 yaml 이 다르거나 남은 일정이 없으면 calendar_reasons 가 경보 문구를 낸다.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import requests
import yaml

from ..logging_setup import get_logger

log = get_logger("src.macro_cal")

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
EVENTS_YAML = DATA_DIR / "macro_events.yaml"
KST = ZoneInfo("Asia/Seoul")
_ET = ZoneInfo("America/New_York")

FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BOK_URL = "https://www.bok.or.kr/portal/singl/crncyPolicyDrcMtg/listYear.do"
_UA = {"User-Agent": "Mozilla/5.0"}

# 발표 시각(현지). date 는 현지 날짜라 한국 날짜와 하루 다를 수 있다.
_RELEASE: dict[str, tuple[ZoneInfo, time]] = {
    "fomc": (_ET, time(14, 0)),
    "bok_mpc": (KST, time(10, 0)),
    "cpi_us": (_ET, time(8, 30)),
    "nfp": (_ET, time(8, 30)),
    "cpi_kr": (KST, time(8, 0)),
}
_OFFICIAL_LABEL = {"fomc": ("FOMC", "US"), "bok_mpc": ("금통위", "KR")}
REQUIRED = ("fomc", "bok_mpc", "cpi_us", "nfp")
_MONTHS = {m: i + 1 for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split())}

EMPTY_AFTER_DAYS = 25       # 마지막 일정 뒤 이만큼 지나도 다음이 없으면 경보(다음 일정까지 최소 일주일 남는다)
OFFICIAL_STALE_DAYS = 14    # 공식 페이지를 이만큼 못 읽으면 경보(하루 이틀 접속 실패는 정상)


def release_at(event_id: str, day: str | date) -> datetime | None:
    """발표 시각(KST). 날짜가 깨졌으면 None."""
    try:
        d = day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    tz, at = _RELEASE.get(str(event_id).lower(), (KST, time(10, 0)))
    return datetime.combine(d, at, tz).astimezone(KST)


def load_curated(path: Path | None = None) -> list[dict]:
    """YAML events[] → 표준형 리스트."""
    p = path or EVENTS_YAML
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        log.warning("macro_events.yaml 로드 실패: %s", e)
        return []
    out: list[dict] = []
    for ev in raw.get("events") or []:
        if not isinstance(ev, dict) or not ev.get("date") or not ev.get("id"):
            continue
        out.append({
            "id": str(ev["id"]),
            "label": ev.get("label") or str(ev["id"]).upper(),
            "date": str(ev["date"])[:10],
            "market": ev.get("market") or "US",
            "source": "curated",
        })
    return out


# ── 공식 페이지 ─────────────────────────────────────────────────────
def parse_fomc(page: str) -> dict[int, list[str]]:
    """연준 일정표 → {연도: [성명 발표일]}. 전략 회의·임시회의·서면의결은 뺀다."""
    out: dict[int, list[str]] = {}
    for year, body in re.findall(r"(\d{4}) FOMC Meetings(.*?)(?=\d{4} FOMC Meetings|\Z)",
                                 page, re.S):
        for month, days, rest in re.findall(
                r"fomc-meeting__month[^>]*>(.*?)</div>.*?fomc-meeting__date[^>]*>(.*?)</div>"
                r"(.*?)(?=fomc-meeting__month|\Z)", body, re.S):
            if "Strategy Meeting" in rest or "Strategy Meeting" in days:
                continue                         # 금리를 정하지 않는 회의(2027-10)
            m = re.fullmatch(r"(\d{1,2})-(\d{1,2})\*?", _text(days))
            mon = _MONTHS.get(_text(month).split("/")[-1].strip()[:3].lower())
            if not m or not mon:
                continue
            try:
                out.setdefault(int(year), []).append(
                    date(int(year), mon, int(m.group(2))).isoformat())
            except ValueError:
                continue
    return {y: sorted(ds) for y, ds in out.items()}


def parse_bok(page: str, year: int) -> list[str]:
    """한국은행 통화정책방향 회의 일정 → [날짜]. 적힌 요일이 그 해와 맞는 행만 쓴다."""
    out = set()
    for mon, day, wd in re.findall(r"(\d{1,2})월\s*(\d{1,2})일\s*\(([월화수목금토일])\)", page):
        try:
            d = date(year, int(mon), int(day))
        except ValueError:
            continue
        if "월화수목금토일"[d.weekday()] == wd:
            out.add(d.isoformat())
    return sorted(out)


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def plausible(days: list[str]) -> bool:
    """한 해 회의 일정으로 말이 되나 — 횟수·요일·간격. 페이지 서식이 바뀌면 여기서 걸린다."""
    ds = [date.fromisoformat(d) for d in days]
    return (6 <= len(ds) <= 9 and all(d.weekday() < 5 for d in ds)
            and all((b - a).days >= 20 for a, b in zip(ds, ds[1:])))


def _get(url: str, params: dict | None = None) -> str:
    r = requests.get(url, params=params, headers=_UA, timeout=20)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def fetch_official(today: date, get: Callable[..., str] = _get) -> dict[str, dict[str, list[str]]]:
    """{id: {연도: [날짜]}} — 올해·내년. 못 읽었거나 이상한 연도는 빠진다."""
    out: dict[str, dict[str, list[str]]] = {"fomc": {}, "bok_mpc": {}}
    years = (today.year, today.year + 1)
    try:
        fed = parse_fomc(get(FED_URL))
        out["fomc"] = {str(y): fed[y] for y in years if plausible(fed.get(y) or [])}
    except Exception as e:
        log.warning("연준 일정 조회 실패: %s", e)
    for y in years:
        try:
            days = parse_bok(get(BOK_URL, {"mtgSe": "A", "menuNo": "200755", "pYear": y}), y)
        except Exception as e:
            log.warning("한국은행 %d 일정 조회 실패: %s", y, e)
            continue
        if plausible(days):
            out["bok_mpc"][str(y)] = days
    for eid, by_year in out.items():
        if str(today.year) not in by_year:
            log.warning("%s %d년 공식 일정을 읽지 못함 — 직전 값 또는 yaml 사용", eid, today.year)
    return out


# ── 병합 ────────────────────────────────────────────────────────────
def build_calendar(*, today: date | None = None, curated_path: Path | None = None,
                   prev: dict | None = None,
                   official_fn: Callable[[date], dict] | None = fetch_official) -> dict:
    """→ {asof, events, official, official_ok, mismatch}.

    official 은 마지막으로 제대로 읽은 공식 일정이다. 오늘 접속이 안 되면 prev(어제 파일)의
    값을 잇는다. 그 연도에 공식 일정이 있으면 yaml 대신 쓴다.
    """
    now = datetime.now(KST)
    today = today or now.date()
    prev = prev if isinstance(prev, dict) else {}
    curated = load_curated(curated_path)
    fresh = official_fn(today) if official_fn else {}
    official: dict[str, dict] = {}
    ok: dict[str, str] = {}
    for eid in _OFFICIAL_LABEL:
        got = fresh.get(eid) or {}
        official[eid] = {**((prev.get("official") or {}).get(eid) or {}), **got}
        seen = today.isoformat() if str(today.year) in got else (
            (prev.get("official_ok") or {}).get(eid))
        if seen:
            ok[eid] = seen

    events, mismatch = [], []
    for ev in curated:
        if ev["date"][:4] not in official.get(ev["id"], {}):
            events.append(ev)
    for eid, by_year in official.items():
        label, market = _OFFICIAL_LABEL[eid]
        for year, days in by_year.items():
            events += [{"id": eid, "label": label, "date": d, "market": market,
                        "source": "official"} for d in days]
            mine = {e["date"] for e in curated if e["id"] == eid and e["date"][:4] == year}
            if mine and int(year) >= today.year and mine != set(days):
                mismatch.append({"id": eid, "year": year, "official_only": sorted(set(days) - mine),
                                 "yaml_only": sorted(mine - set(days))})
    for ev in events:
        at = release_at(ev["id"], ev["date"])
        ev["release_kst"] = at.isoformat() if at else None
    events.sort(key=lambda e: (e["date"], e["id"]))
    return {"asof": datetime.now(timezone.utc).isoformat(), "events": events,
            "official": official, "official_ok": ok, "mismatch": mismatch}


def calendar_reasons(cal: dict, now: datetime) -> list[str]:
    """경보 문구 — 비어 가는 일정, 공식 페이지와 다른 yaml, 오래 못 읽은 공식 페이지."""
    if not cal.get("events"):
        return ["매크로 일정 파일이 없거나 비어 있음"]
    out: list[str] = []
    by_id: dict[str, list[datetime]] = {}
    for ev in cal.get("events") or []:
        at = release_at(ev.get("id") or "", ev.get("date") or "")
        if at:
            by_id.setdefault(ev["id"], []).append(at)
    for eid in REQUIRED:
        ats = by_id.get(eid) or []
        last = max(ats, default=None)
        if last is None:
            out.append(f"매크로 일정 없음: {eid} 0건")
        elif last + timedelta(days=EMPTY_AFTER_DAYS) < now:
            out.append(f"매크로 일정 없음: {eid} 마지막 {last:%Y-%m-%d} 이후가 비어 있음")
    for m in cal.get("mismatch") or []:
        out.append(f"매크로 일정이 공식 페이지와 다름: {m.get('id')} {m.get('year')} "
                   f"공식만 {m.get('official_only')} · 파일만 {m.get('yaml_only')}")
    for eid in _OFFICIAL_LABEL:
        seen = (cal.get("official_ok") or {}).get(eid)
        if not seen or date.fromisoformat(seen) + timedelta(days=OFFICIAL_STALE_DAYS) < now.date():
            out.append(f"매크로 공식 일정 조회 안 됨: {eid} 마지막 성공 {seen or '없음'}")
    return out


def read_calendar(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}
