"""뇌 결정 LLM 티어 — wake reason/slot 기준 opus vs sonnet.

검증 LLM 은 별도(val_llm_factory)로 항상 상위 티어 유지.
"""
from __future__ import annotations

_DEFAULT_OPUS_REASONS = frozenset({"athena_done", "gap_rebound_scan", "nxt_gap_scan"})
# extra_wakes 와 같은 시장 로컬 벽시계(KR=KST, US=ET·DST 자동). 구 KST 표기 US 22:30 은
# ET 슬롯(09:30)과 영영 안 맞아 미장 opus 슬롯이 한 번도 안 돌았다.
_DEFAULT_OPUS_EXTRA_SLOTS = {"KR": ("08:00", "09:00"), "US": ("09:30",)}


def brain_decision_cfg(agents_cfg: dict | None) -> dict:
    raw = (agents_cfg or {}).get("brain_decision") or {}
    opus_reasons = raw.get("opus_reasons")
    if opus_reasons is None:
        reasons = set(_DEFAULT_OPUS_REASONS)
    else:
        reasons = {str(x) for x in opus_reasons}
    slots = raw.get("opus_extra_slots")
    if slots is None:
        extra = {m: list(v) for m, v in _DEFAULT_OPUS_EXTRA_SLOTS.items()}
    else:
        extra = {str(m): [str(h) for h in (lst or [])]
                 for m, lst in slots.items()}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "opus_model": raw.get("opus_model"),
        "sonnet_model": raw.get("sonnet_model"),
        "opus_reasons": reasons,
        "opus_extra_slots": extra,
        "new_buys": new_buys_mode(raw.get("new_buys")),
        "challenger": _challenger(raw.get("challenger")),
    }


def _challenger(v) -> str | None:
    """1-B 도전자 프롬프트 id(b1) — 미지원·빈 값은 None(A/B 꺼짐)."""
    from .brain_challenger import challenger_id
    return challenger_id(v)


NEW_BUYS_MODES = ("live", "shadow")


def new_buys_mode(v) -> str:
    """뇌 신규 BUY 집행 모드. live=집행(기본), shadow=집행 없이 그림자 기록(1-A 동결).

    오타·미지원 값은 기본(live)으로 두되 기동 로그에 그대로 찍혀 눈에 띄게 한다.
    """
    s = str(v or "live").strip().lower()
    return s if s in NEW_BUYS_MODES else "live"


def _reason_parts(wake: dict | None) -> list[str]:
    reason = str((wake or {}).get("reason") or "").strip()
    if not reason:
        return []
    return [p.strip() for p in reason.replace("|", "+").split("+") if p.strip()]


def decision_tier(wake: dict | None, *, agents_cfg: dict | None = None) -> str:
    """'opus' | 'sonnet' — 결정 LLM 티어."""
    cfg = brain_decision_cfg(agents_cfg)
    if not cfg.get("enabled", True):
        return "opus"
    parts = _reason_parts(wake)
    if any(p in (cfg.get("opus_reasons") or set()) for p in parts):
        return "opus"
    reason = str((wake or {}).get("reason") or "")
    if reason == "extra" or "extra" in parts:
        at = str((wake or {}).get("at") or "").strip()
        market = str((wake or {}).get("market") or "KR").upper()
        if at and at in (cfg.get("opus_extra_slots") or {}).get(market, []):
            return "opus"
    return "sonnet"


def pick_decision_llm(wake: dict | None, opus_llm, sonnet_llm, *,
                      agents_cfg: dict | None = None):
    return opus_llm if decision_tier(wake, agents_cfg=agents_cfg) == "opus" else sonnet_llm
