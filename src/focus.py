"""주의층(focus) — 사실층 숫자를 '오늘 무엇에 집중할지'로 압축한다.

뇌(LLM)는 평탄한 market_state 만으로는 이틀 뒤 FOMC·외국인 이상 수급을 스스로
렌즈로 승격하지 못한다. 이 모듈이 결정적으로 lenses[] 를 만들고, 프롬프트가
그 순서로 읽게 한다. 하드게이트는 만들지 않는다(실적 캘린더와 동일 철학).

호출: CycleRunner 가 build_context 직전 — 이벤트의 전·후가 매번 신선해야 하므로
배치 JSON 에 focus 를 고정 저장하지 않는다.

이벤트 시점은 D+1/D-1 같은 부호로 주지 않는다. 2026-08~12 에 부호를 반대로 읽어 끝난
FOMC 를 "앞두고" 매수를 미룬 판단이 반복됐다. 나왔는지 여부와 시각을 문장으로 준다.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from .datasources.macro_cal import release_at
from .gap_rebound_backtest import load_prior, prior_hint_block
from .logging_setup import get_logger

log = get_logger("src.focus")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MACRO_CAL_PATH = DATA_DIR / "macro_calendar.json"

# 매크로 이벤트 렌즈 창 — 발표 (평일 며칠 전, 며칠 후)까지 켜는가. 한국 날짜 기준.
MACRO_WINDOW = (3, 1)
# 매달 나오는 지표는 짧게 — 늘 켜져 있으면 렌즈가 아니다.
MACRO_WINDOW_BY_ID = {"cpi_us": (1, 1), "nfp": (1, 1), "cpi_kr": (1, 1)}

# 섹터 → 매크로 민감 태그(정적). LLM 이 만들지 않는다.
_SECTOR_TAGS: dict[str, tuple[str, ...]] = {
    "은행": ("rate_sensitive", "domestic"),
    "증권": ("rate_sensitive", "domestic"),
    "보험": ("rate_sensitive", "domestic"),
    "부동산": ("rate_sensitive", "domestic"),
    "건설": ("rate_sensitive", "domestic"),
    "유틸리티": ("rate_sensitive", "domestic"),
    "유틸": ("rate_sensitive", "domestic"),
    "반도체": ("export",),
    "IT": ("export",),
    "하드웨어": ("export",),
    "자동차": ("export",),
    "배터리": ("export",),
    "화학": ("export",),
    "철강": ("export",),
    "조선": ("export",),
    "내수": ("domestic",),
    "유통": ("domestic",),
    "음식료": ("domestic",),
    "통신": ("domestic",),
}

_MACRO_HINTS: dict[str, str] = {
    "fomc": "금리·달러·VIX·외국인 수급을 먼저 교차. 갭 추격 경계. 확신 상한 권고.",
    "bok_mpc": "한국 기준금리·국고채·원달러·국내 수급을 먼저 교차. 금리민감 업종 확신을 조절.",
    "cpi_us": "미국 물가→금리 경로 재가격. VIX·달러·성장주 민감도 점검.",
    "cpi_kr": "국내 물가→금통위 경로. macro_kr CPI·금리민감 업종을 교차.",
    "nfp": "고용→금리 경로. 미장 방향·VIX를 KR 배경으로 깔아라.",
}

_MACRO_READ = ["macro", "macro_kr", "sentiment.vix", "markets", "fx", "flows_market"]


def macro_tags_for_sector(sector: str | None) -> list[str]:
    """universe sector 문자열 → macro_tags. 매칭 없으면 []."""
    if not sector:
        return []
    s = str(sector).strip()
    if s in _SECTOR_TAGS:
        return list(_SECTOR_TAGS[s])
    for key, tags in _SECTOR_TAGS.items():
        if key in s:
            return list(tags)
    return []


def attach_macro_tags(candidates: list[dict],
                      sector_map: dict[str, str] | None = None) -> None:
    """후보에 macro_tags 를 in-place 부착(있으면). sector 는 후보 또는 sector_map."""
    sm = sector_map or {}
    for c in candidates or []:
        sector = c.get("sector") or sm.get(c.get("symbol") or "")
        tags = macro_tags_for_sector(sector)
        if tags:
            c["macro_tags"] = tags


_META_EXH = frozenset({"source", "asof", "note"})


def attach_krx_fields(candidates: list[dict],
                      market_state: dict | None = None) -> None:
    """market_state 의 positioning·foreign_exhaustion 을 후보에 in-place 부착.

    focus positioning 렌즈·athena 컨텍스트가 후보 dict 를 읽도록.
    """
    ms = market_state or {}
    pos = ms.get("positioning") or {}
    exh = ms.get("foreign_exhaustion") or {}
    for c in candidates or []:
        if not isinstance(c, dict):
            continue
        sym = c.get("symbol")
        if not sym:
            continue
        if "positioning" not in c and isinstance(pos.get(sym), dict):
            c["positioning"] = pos[sym]
        row = exh.get(sym)
        if isinstance(row, dict) and "foreign_exhaustion" not in c:
            c["foreign_exhaustion"] = {
                k: v for k, v in row.items() if k not in _META_EXH}


def _weekdays(a: date, b: date) -> int:
    """a 다음 날부터 b 까지의 평일 수(a <= b)."""
    return sum((a + timedelta(days=i)).weekday() < 5 for i in range(1, (b - a).days + 1))


def load_macro_events(path: Path | None = None) -> list[dict]:
    """data/macro_calendar.json → events[]. 없거나 깨지면 []."""
    p = path or MACRO_CAL_PATH
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as e:
        log.debug("macro_calendar 없음/실패: %s", e)
        return []
    ev = raw.get("events") if isinstance(raw, dict) else None
    return list(ev) if isinstance(ev, list) else []


def _macro_lens(ev: dict, now: datetime) -> dict | None:
    """발표 시각 기준 전·후를 가른 렌즈. 창 밖이면 None."""
    eid = str(ev.get("id") or "macro").lower()
    at = release_at(eid, ev.get("date") or "")
    if at is None:
        return None
    before, after = MACRO_WINDOW_BY_ID.get(eid, MACRO_WINDOW)
    today, day = now.date(), at.date()
    label = ev.get("label") or eid.upper()
    stamp = f"{day.month}월 {day.day}일({'월화수목금토일'[day.weekday()]}) {at:%H:%M}"
    gap = abs((day - today).days)
    if now < at:
        if _weekdays(today, day) > before:
            return None
        rel = {0: "오늘", 1: "내일"}.get(gap, f"{gap}일 뒤")
        status = "upcoming"
        when = f"{label} 결과는 아직 나오지 않았다. {rel} {stamp} 한국시간 발표 예정."
        hint = _MACRO_HINTS.get(eid) or (
            f"{label} 임박. 금리·환율·수급·VIX를 먼저 교차하고 갭 추격을 경계하라.")
    else:
        if _weekdays(day, today) > after:
            return None
        rel = {0: "오늘", 1: "어제"}.get(gap, f"{gap}일 전")
        status = "released"
        when = (f"{label} 결과는 이미 나왔다. {rel} {stamp} 한국시간에 발표됐다. "
                "앞둔 일정이 아니다.")
        hint = ("결과와 그 뒤의 금리·환율·수급·주가 반응으로 읽어라. "
                "발표 대기·임박을 이유로 판단을 미루지 마라.")
    return {
        "id": eid,
        "kind": "macro_event",
        "label": label,
        "status": status,
        "when": when,
        "release_kst": at.isoformat(timespec="minutes"),
        "priority": "high" if gap <= 1 and eid not in MACRO_WINDOW_BY_ID else "medium",
        "read": list(_MACRO_READ),
        "hint": hint,
    }


def _flows_regime_lens(flows_market: dict) -> dict | None:
    """외국인 이상 수급 / 3일 동방향이면 flows_regime 렌즈.

    신호: (a) 한 시장의 |foreign_net| 이 foreign_net_p90 이상
         (b) foreign_net_3d 가 0이 아니고 당일과 동부호(3일 동방향)
    """
    if not isinstance(flows_market, dict):
        return None
    hits: list[str] = []
    for mkt in ("KOSPI", "KOSDAQ"):
        row = flows_market.get(mkt)
        if not isinstance(row, dict):
            continue
        fn = row.get("foreign_net")
        if not isinstance(fn, (int, float)):
            continue
        p90 = row.get("foreign_net_p90")
        if isinstance(p90, (int, float)) and p90 > 0 and abs(fn) >= p90:
            hits.append(f"{mkt} 외국인 순매수 {fn:+.0f}(≥p90 {p90:.0f})")
        fn3 = row.get("foreign_net_3d")
        if isinstance(fn3, (int, float)) and fn3 != 0 and fn != 0 and (fn3 > 0) == (fn > 0):
            hits.append(f"{mkt} 외국인 3일 동방향({fn3:+.0f})")
    if not hits:
        return None
    return {
        "id": "flows_regime",
        "kind": "flows",
        "label": "시장 수급 이상",
        "priority": "medium",
        "read": ["flows_market", "fx", "candidates.flows"],
        "hint": "시장 전체 수급→종목 수급으로 전달 여부 확인. " + " · ".join(hits[:4]),
        "detail": hits,
    }


def _program_flows_lens(program_flows: dict) -> dict | None:
    """프로그램매매 순매수 절댓값이 크면 렌즈(시장 방향 수급)."""
    if not isinstance(program_flows, dict):
        return None
    hits: list[str] = []
    for mkt in ("KOSPI", "KOSDAQ"):
        row = program_flows.get(mkt)
        if not isinstance(row, dict):
            continue
        total = row.get("total_net")
        if not isinstance(total, (int, float)) or abs(total) < 1e9:  # 10억 미만 무시
            continue
        arb = row.get("arb_net")
        bits = [f"{mkt} 프로그램 순매수 {total:+.0f}"]
        if isinstance(arb, (int, float)):
            bits.append(f"차익 {arb:+.0f}")
        hits.append(" ".join(bits))
    if not hits:
        return None
    return {
        "id": "program_flows",
        "kind": "program",
        "label": "프로그램매매",
        "priority": "medium",
        "read": ["program_flows", "flows_market"],
        "hint": "차익/비차익 프로그램 수급→지수·대형주 방향. " + " · ".join(hits[:4]),
        "detail": hits,
    }


def _short_market_lens(short_market: dict) -> dict | None:
    """시장 공매도 대금이 두드러지면 렌즈."""
    if not isinstance(short_market, dict):
        return None
    hits = []
    for mkt in ("KOSPI", "KOSDAQ"):
        row = short_market.get(mkt)
        if not isinstance(row, dict):
            continue
        total = row.get("total")
        if isinstance(total, (int, float)) and total >= 1e10:
            hits.append(f"{mkt} 공매도대금 {total:,.0f}")
    if not hits:
        return None
    return {
        "id": "short_market",
        "kind": "positioning",
        "label": "시장 공매도",
        "priority": "low",
        "read": ["short_market", "candidates.positioning"],
        "hint": "시장 전체 공매도 대금 주목. " + " · ".join(hits[:3]),
        "detail": hits,
    }


def _positioning_lens(symbols: Iterable[dict]) -> dict | None:
    """후보/보유 중 positioning.spike 가 켜진 종목이 있으면 렌즈."""
    spiked = []
    for row in symbols or []:
        if not isinstance(row, dict):
            continue
        pos = row.get("positioning")
        if isinstance(pos, dict) and pos.get("spike"):
            spiked.append(row.get("symbol") or "?")
    if not spiked:
        return None
    return {
        "id": "positioning",
        "kind": "positioning",
        "label": "신용·공매도 급변",
        "priority": "medium",
        "read": ["candidates.positioning"],
        "hint": ("신용잔고·공매도잔고 급변 종목 — 숏커버/반대매매 리스크를 thesis에 수치로 "
                 f"인용하라: {', '.join(spiked[:8])}"),
        "symbols": spiked[:12],
    }


def _priority_rank(p: str) -> int:
    return {"high": 0, "medium": 1, "low": 2}.get(p, 9)


def _gap_rebound_lens(wake: dict | None) -> dict | None:
    """gap_rebound_scan / nxt_gap_scan 각성 시 KR 갭반등 렌즈."""
    if not isinstance(wake, dict):
        return None
    reason = str(wake.get("reason") or "")
    if reason not in ("gap_rebound_scan", "nxt_gap_scan"):
        return None
    at = wake.get("at") or ""
    hint = (
        "KR 갭반등 close_scan. 당일 intraday_ret_pct<=-5% 과매도 overnight 후보. "
        "이 수치 단독 BUY 금지 — dossier·fundamentals·공시 shock 없음·bear_case 필수. "
        "horizon=close_scan(1박). stabilizing.ok 필수 아님. "
        "day+19:55 청산과 혼동 금지."
    )
    if reason == "nxt_gap_scan":
        hint += " NXT 애프터 유동성·스프레드·체결 확인."
    else:
        hint += " 정규-only 마감 전 창(15:20)."
    hint += (
        " candidates.gap_shape(close_loc·gap_down_deep·vol_spike) 참고 — "
        "단독 BUY 금지, prior·dossier와 교차."
    )
    prior = load_prior()
    prior_hint = prior_hint_block(prior)
    if prior_hint:
        hint += prior_hint
    lens = {
        "id": "gap_rebound",
        "kind": "close_scan",
        "label": "KR 갭반등(NXT)" if reason == "nxt_gap_scan" else "KR 갭반등",
        "priority": "high",
        "read": ["regime.KR", "sentiment.fear_kr", "flows_market",
                 "candidates.intraday_ret_pct", "candidates.gap_shape",
                 "candidates.dossier", "candidates.flows", "candidates.news"],
        "hint": hint,
        "at": at,
    }
    if prior:
        lens["prior"] = {
            "asof": prior.get("asof"),
            "overall": prior.get("overall"),
            "conditions": prior.get("conditions"),
            "caveats": prior.get("caveats"),
        }
    return lens


def build_focus(market_state: dict | None = None, *,
                candidates: list[dict] | None = None,
                positions: list[dict] | None = None,
                macro_events: list[dict] | None = None,
                wake: dict | None = None,
                now: datetime | None = None) -> dict:
    """사실층 → focus{asof,lenses,summary}.

    macro_events 가 None 이면 data/macro_calendar.json 을 읽는다.
    """
    now = now or datetime.now(ZoneInfo("Asia/Seoul"))
    ms = market_state or {}
    lenses: list[dict] = []

    gr = _gap_rebound_lens(wake)
    if gr:
        lenses.append(gr)

    events = macro_events if macro_events is not None else load_macro_events()
    for ev in events:
        ln = _macro_lens(ev, now) if isinstance(ev, dict) else None
        if ln:
            lenses.append(ln)

    fl = _flows_regime_lens(ms.get("flows_market") or {})
    if fl:
        lenses.append(fl)

    pf = _program_flows_lens(ms.get("program_flows") or {})
    if pf:
        lenses.append(pf)

    sm = _short_market_lens(ms.get("short_market") or {})
    if sm:
        lenses.append(sm)

    # 후보+보유에서 positioning spike
    bag: list[dict] = []
    bag.extend(candidates or [])
    # portfolio.positions 형태 또는 리스트
    if isinstance(positions, list):
        bag.extend(positions)
    elif isinstance(positions, dict):
        bag.extend(positions.get("positions") or [])
    pl = _positioning_lens(bag)
    if pl:
        lenses.append(pl)

    def _order(x: dict) -> tuple:                # 같은 우선순위면 발표가 가까운 이벤트부터
        at = x.get("release_kst")
        far = abs((datetime.fromisoformat(at) - now).total_seconds()) if at else float("inf")
        return _priority_rank(x.get("priority") or ""), far, x.get("id") or ""

    lenses.sort(key=_order)

    parts = []
    for ln in lenses:
        if ln.get("kind") == "macro_event":
            parts.append(ln["when"])
        elif ln.get("id") == "flows_regime":
            parts.append("외국인 수급 이상")
        elif ln.get("id") == "program_flows":
            parts.append("프로그램매매")
        elif ln.get("id") == "short_market":
            parts.append("시장 공매도")
        elif ln.get("id") == "positioning":
            parts.append("신용·공매도 급변")
        elif ln.get("id") == "gap_rebound":
            parts.append(str(ln.get("label") or "KR 갭반등"))
        else:
            parts.append(str(ln.get("label") or ln.get("id")))

    return {
        "asof": now.isoformat(),
        "lenses": lenses,
        "summary": " · ".join(parts) if parts else "",
    }


__all__ = ["build_focus", "macro_tags_for_sector", "attach_macro_tags",
           "attach_krx_fields", "load_macro_events"]
