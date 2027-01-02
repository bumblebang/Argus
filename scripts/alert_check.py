"""Argus 경보 훅 — 데몬 죽음·뇌 모드 전이를 감지해 data/ALERT.json + alerts.jsonl 로 남긴다.

작업스케줄러가 5분마다 호출한다.

감지:
  A. 데몬 하트비트 끊김(age>300s 또는 없음)     -> 데몬 죽음/행
  B. brain_mode.json 모드 전이
       bridge        -> 클코 한도, Cursor 브릿지 운용
       circuit_open  -> 뇌 회로차단(브릿지 미준비/실패)
       auth_needed   -> 인증 만료(재로그인 필요)
  B2. bridge 모드 + bridge.heartbeat 미무장     -> circuit 위험(조기 경보)
  B3. 장 상태 교차검증(정규장) — 토스 캐시 vs US Finnhub/Yahoo, KR 정규장 달력
  B4. LLM 정지 — 모드가 ok 인 채 조용히 실패(CLI 경로 오류 등, 2026-10 일주일 무음 사고)
  B5. claude 인증 만료 임박(D-3~) — `claude auth status` 의 loginExpiresAt(6h 캐시)
       뇌: 마지막 brain_done 이후 에러 N건 / Athena·밸류 스캔: 마지막 실행이 done 0·failed>0
       시간 창이 아니라 '성공 기록'으로만 풀린다(재기동·휴장으로 꺼지지 않음).
  B7. 휴장일 캘린더 미갱신 — 올해(12월에는 다음 해까지) 날짜가 비어 있음
  B6. bot.db 백업 낡음/없음 — config db_backup.dir 최신 bot_*.db 가 max_age_hours(36) 초과
  B9. 투자 지도 수집 — 끊김·새 기사 없음·멈춘 지표·이익 전망 급감(config flow.enabled 일 때만)
  B8. 밸류 실행 실패 — 그날 재시도까지 모두 실패했거나 주문 단계에서 중단(다음 성공이 푼다)
  C. (레거시 폴백) DB 최근 인증 에러 — mode 파일 없을 때

푸시/대시보드 '다음:' 액션은 src.ops_playbook.

제거된 플리핑 경보(2026-08):
  - 최근 20분 brain 에러 N건
  - 장중 40분 무완주
  → 슬라이딩 창이 '정상 복구' 거짓 신호를 만들던 원인.

휴장 시에도 뇌 모드 경보는 유지한다(장 마감 ≠ 복구). CLEARED 푸시는
모든 사유가 사라졌을 때만 보내고, 무엇이 풀렸는지 적는다('뇌 정상 재개' 는 뇌 문제였을 때만).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from src.agents.llm import is_bridge_armed  # noqa: E402
from src.engine import brain_mode as bm  # noqa: E402
from src.exit_reasons import exit_reason_ko  # noqa: E402
from src.market_hours import calendar_missing_years  # noqa: E402
from src.market_status_crosscheck import crosscheck_reasons  # noqa: E402
from src.session_policy import any_market_tradable, trading_sessions_from_raw  # noqa: E402
from src.ops_playbook import actions_for, format_push_body  # noqa: E402
from src import paths as _paths  # noqa: E402

DB = _paths.resolve("db", configured="data/bot.db")
HEARTBEAT = _paths.resolve("watch_hb", configured="data/watch.heartbeat")
BRAIN_MODE = _paths.resolve("brain_mode", configured="data/brain_mode.json")
MARKET_STATE = ROOT / "data" / "market_state.json"
VALUE_WATCHLIST = ROOT / "data" / "value_watchlist.json"
FROZEN_STATE = ROOT / "data" / "state" / "frozen_inputs.json"
MACRO_CALENDAR = ROOT / "data" / "macro_calendar.json"
ALERT = ROOT / "data" / "ALERT.json"
ALERTS_LOG = ROOT / "data" / "alerts.jsonl"
_PUSH_STATE = ROOT / "data" / "alert_push_state.json"

HB_STALE_SEC = 300
# 미해소(미확인·pause/HALT·sync) 재푸시. 격리는 잔존 스팸이 커서 별도 텀.
UNRESOLVED_RENOTIFY_SEC = 300
QUARANTINE_RENOTIFY_SEC = 3 * 3600  # 격리(QUARANTINED) 잔존 재통지 3시간
BRAIN_STALL_MIN_FAILS = 3           # 마지막 성공 이후 뇌 에러 N건부터 LLM 정지
LLM_RENOTIFY_SEC = 12 * 3600        # LLM 정지 잔존 재통지 12시간
LLM_STALL_TAG = "LLM 정지"
# 공통 원인 판정 창 — 다른 LLM 소비자도 이 안에서 실패했다가 그 뒤 성공했으면 복구로 본다.
SHARED_OUTAGE_WINDOW_SEC = 6 * 3600
_SEOUL = ZoneInfo("Asia/Seoul")


def _is_quarantine_reason(r: str) -> bool:
    return "격리" in r


def _is_other_unresolved_reason(r: str) -> bool:
    if _is_quarantine_reason(r):
        return False
    return (("미확인" in r) or ("등록실패" in r) or ("pause" in r)
            or ("HALT" in r) or ("sync 불량" in r))


def unresolved_renotify_due(
        reasons: list[str], now: float, *,
        last_unresolved_push: float = 0.0,
        last_quarantine_push: float = 0.0,
        unresolved_sec: float = UNRESOLVED_RENOTIFY_SEC,
        quarantine_sec: float = QUARANTINE_RENOTIFY_SEC,
) -> tuple[bool, bool, bool]:
    """(due, has_quarantine, has_other_unresolved). 격리는 3h, 그 외 미해소는 300s."""
    has_q = any(_is_quarantine_reason(r) for r in reasons)
    has_o = any(_is_other_unresolved_reason(r) for r in reasons)
    q_due = has_q and (now - float(last_quarantine_push or 0) >= quarantine_sec)
    o_due = has_o and (now - float(last_unresolved_push or 0) >= unresolved_sec)
    return (q_due or o_due), has_q, has_o

# 인증 만료 마커(DB 폴백용). 세션/주간 한도와 구분.
_AUTH_MARKERS = bm.AUTH_MARKERS  # 뇌 모드 판정과 같은 목록(이중 관리 금지)


def _fmt_reset(reset_at: float | None) -> str:
    if reset_at is None:
        return "?"
    try:
        return datetime.fromtimestamp(float(reset_at), tz=_SEOUL).strftime("%m/%d %H:%M KST")
    except (ValueError, OSError, TypeError):
        return "?"


def mode_reasons(brain_mode: str, *, reset_at: float | None = None,
                 reason: str = "",
                 quota_kind: str | None = None) -> list[str]:
    """뇌 모드 → 경보 문구. ok 면 빈 리스트."""
    from src.ops_budget import KIND_LABEL, format_countdown, format_reset_clock
    mode = brain_mode or "ok"
    if mode == "ok":
        return []
    kind_l = KIND_LABEL.get(quota_kind or "", "")
    kind_bit = f"{kind_l} · " if kind_l else ""
    cd = format_countdown(reset_at)
    clock = format_reset_clock(reset_at)
    if mode == "bridge":
        return [f"클코 {kind_bit}Cursor 브릿지 운용 중 (리셋까지 {cd}, {clock})"]
    if mode == "circuit_open":
        detail = reason or "브릿지 미준비/실패"
        return [f"뇌 회로차단 — {kind_bit}{detail}, 리셋까지 {cd} ({clock})"]
    if mode == "auth_needed":
        return ["claude 인증 만료 — 뇌 전면 정지. scripts\\claude_login.bat 로 재로그인 필요"]
    return [f"뇌 모드 이상: {mode}"]


def evaluate(now: float, hb_age: float | None, market_open: bool = True,
             brain_errors_recent: int = 0, last_brain_done_age: float | None = None,
             auth_expired: bool = False, *,
             brain_mode: str = "ok", reset_at: float | None = None,
             mode_reason: str = "",
             bridge_armed: bool | None = None,
             quota_kind: str | None = None,
             hb_ok: bool | None = None,
             hb_polled: int | None = None,
             hb_markets_open: list | None = None,
             hb_should_be_open: list | None = None,
             expects_polling: bool = False,
             trading_health: dict | None = None,
             llm_health: dict | None = None) -> list[str]:
    """순수 판정 — 경보 사유 리스트(빈 리스트=정상).

    brain_errors_recent / last_brain_done_age 는 하위호환으로 받지만 **무시**한다
    (슬라이딩 창 플리핑 제거). market_open 도 뇌 모드 경보를 막지 않는다.
    bridge_armed=False 이고 mode=bridge 이면 미무장 조기 경보.

    hb_ok/hb_polled/hb_should_be_open: 하트비트 JSON. should_be_open 비어있지 않은데
    polled=0·markets_open 비어있음·ok=False 면 가짜 초록을 경보로 올린다.
    expects_polling 은 구 하트비트(should_be_open 없음) 폴백용.

    trading_health: 장 개폐와 무관 — HALT/pause/sync/미확인·격리 주문.
    llm_health: _llm_health() — 모드 ok 인 채 실패 중인 뇌·Athena·밸류 스캔.
    """
    del brain_errors_recent, last_brain_done_age, market_open  # 명시적 미사용
    reasons: list[str] = []
    if hb_age is None:
        reasons.append("데몬 하트비트 없음 — 감시 루프 미가동")
    elif hb_age > HB_STALE_SEC:
        reasons.append(f"데몬 하트비트 끊김 {hb_age:.0f}s (>{HB_STALE_SEC}s) — 죽음/행 의심")
    else:
        mkts = list(hb_markets_open or [])
        should = list(hb_should_be_open or [])
        poll_fail = (
            hb_ok is False
            or (should and ((hb_polled or 0) <= 0 or not mkts))
            or (mkts and (hb_polled or 0) <= 0)
        )
        if poll_fail:
            reasons.append(
                f"장중 시세 폴링 실패(should={','.join(should) or '?'}"
                f", polled={hb_polled if hb_polled is not None else '?'}"
                f", markets={','.join(mkts) or '?'}) — 하트비트만 살아 있음")
        elif expects_polling and not should and not mkts:
            reasons.append(
                "거래 세션인데 markets_open 비어 있음 — 감시 루프 미동작 의심")

    mode = brain_mode or "ok"
    if auth_expired and mode == "ok":
        mode = "auth_needed"
    reasons.extend(mode_reasons(mode, reset_at=reset_at, reason=mode_reason,
                                quota_kind=quota_kind))
    if mode == "bridge" and bridge_armed is False:
        reasons.append(
            "브릿지 모드인데 미무장 — bridge.heartbeat 만료/없음 → circuit 위험")

    reasons.extend(_trading_health_reasons(trading_health))
    reasons.extend(_llm_stall_reasons(llm_health, brain_mode=mode))
    return reasons


def _llm_stall_reasons(h: dict | None, *, brain_mode: str = "ok") -> list[str]:
    """LLM 정지 경보. 문구는 실패 건수가 늘어도 그대로 — 사이클마다 재푸시되지 않게."""
    if not h:
        return []
    out: list[str] = []
    since = h.get("brain_fail_since")
    # 모드가 이미 경보 중이면(인증·한도·회로) 뇌 사유는 mode_reasons 로 충분하다.
    if brain_mode == "ok" and int(h.get("brain_fails") or 0) >= BRAIN_STALL_MIN_FAILS and since:
        out.append(f"{LLM_STALL_TAG}: 뇌 — {_fmt_reset(since)} 부터 성공 없음")
    for label, run in (h.get("batches") or {}).items():
        out.append(f"{LLM_STALL_TAG}: {label} — {_fmt_reset(run['ts'])} 실행 "
                   f"{run['failed']}건 전부 실패")
    return out


def _is_all_failed(run: dict) -> bool:
    return not run.get("done") and bool(run.get("failed"))


def _llm_health() -> dict:
    """events 로 본 LLM 소비자 상태. 조회 실패는 {}(경보 훅이 죽지 않게)."""
    if not DB.exists():
        return {}
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2.0)
    try:
        last_ok = con.execute(
            "select max(ts) from events where kind='brain_done'").fetchone()[0] or 0
        fails, since = con.execute(
            "select count(*), min(ts) from events where kind='error' and ts>? "
            "and payload like '%\"where\": \"brain\"%'", (last_ok,)).fetchone()
        athena_rows = con.execute(
            "select ts, payload from events where kind='athena_done' "
            "order by ts desc limit 20").fetchall()
        value_rows = con.execute(
            "select ts, payload from events where kind='value_scan_done' "
            "order by ts desc limit 10").fetchall()
        brain_err_ts = [r[0] for r in con.execute(
            "select ts from events where kind='error' "
            "and payload like '%\"where\": \"brain\"%' "
            "order by ts desc limit 300").fetchall()]
    except sqlite3.Error:
        return {}
    finally:
        con.close()

    def _run(ts, payload) -> dict:
        try:
            d = json.loads(payload) if payload else {}
        except (ValueError, TypeError):
            d = {}
        return {**d, "ts": ts} if isinstance(d, dict) else {"ts": ts}

    # 소비자별 (전부 실패한 시각들, 마지막 성공 시각) — 공통 원인 복구 판정용.
    signals: dict[str, tuple[list[float], float]] = {
        "뇌": (_brain_outage_ts(brain_err_ts), float(last_ok or 0))}
    batches: dict[str, dict] = {}
    for label, run in _batch_runs(athena_rows, value_rows, _run, signals):
        if _is_all_failed(run):            # 소비자별 최신 1건만 — 다음 성공 창이 지운다
            batches[label] = run
    recovered = [lb for lb, run in batches.items()
                 if _shared_outage_recovered(lb, float(run["ts"]), signals)]
    for lb in recovered:                   # 공통 원인(CLI 등)이 이미 복구 — 휴장 시장도 해제
        batches.pop(lb)
    return {"brain_fails": int(fails or 0), "brain_fail_since": since,
            "batches": batches, "recovered": recovered}


def _batch_runs(athena_rows, value_rows, run_of, signals: dict):
    """(라벨, 최신 실행) 을 내면서 signals 에 소비자별 실패·성공 시각을 채운다."""
    groups: dict[str, list[dict]] = {}
    for ts, payload in athena_rows:
        run = run_of(ts, payload)
        groups.setdefault(f"Athena {run.get('market')}", []).append(run)
    for ts, payload in value_rows:
        groups.setdefault("밸류 스캔", []).append(run_of(ts, payload))
    for label, runs in groups.items():     # 각 runs 는 ts 내림차순
        fails = [float(r["ts"]) for r in runs if _is_all_failed(r)]
        last_ok = max((float(r["ts"]) for r in runs if r.get("done")), default=0.0)
        signals[label] = (fails, last_ok)
        yield label, runs[0]


def _brain_outage_ts(err_ts: list[float]) -> list[float]:
    """뇌 에러 중 '정지'로 볼 만한 시각 — 창 안에 BRAIN_STALL_MIN_FAILS 건 이상 몰린 것만.

    뇌 에러 1~2건(파싱 실패 등)은 흔하다. 그것까지 공통 장애로 치면 시장 단독 장애를 가린다.
    """
    ts = sorted(err_ts)
    out: list[float] = []
    j = 0
    for i, t in enumerate(ts):
        while ts[j] < t - SHARED_OUTAGE_WINDOW_SEC:
            j += 1
        if i - j + 1 >= BRAIN_STALL_MIN_FAILS:
            out.append(t)
    return out


def _shared_outage_recovered(label: str, t: float,
                             signals: dict[str, tuple[list[float], float]]) -> bool:
    """`label` 의 전부 실패(t)가 공통 장애의 일부였고 그 장애가 이미 복구됐는가.

    다른 소비자가 t±창 안에서도 실패했고, 그 소비자가 두 실패 이후 성공했으면 True.
    시장 단독 장애(데이터 원천 등)는 다른 소비자의 동시 실패가 없어 그대로 남는다.
    """
    for name, (fails, last_ok) in signals.items():
        if name == label or not last_ok:
            continue
        for tc in fails:
            if abs(tc - t) <= SHARED_OUTAGE_WINDOW_SEC and last_ok > max(t, tc):
                return True
    return False


_MAINTENANCE_CODE_RE = re.compile(r"""["']code["']\s*:\s*["']maintenance["']""")


def _sync_failure_is_maintenance(sh: dict) -> bool:
    """sync 실패가 전부 토스 정기점검(500 code=maintenance) 때문인가.

    점검은 토스가 예고하고 끝나면 스스로 복구된다 — 봇은 마지막 성공 스냅샷으로
    계속 돌고, 사람이 할 일이 없으니 경보하지 않는다. 실패 사유가 하나라도
    점검이 아니면(네트워크·인증·파싱 등) 기존대로 경보한다.
    """
    errors = sh.get("errors") or {}
    if not errors:
        return False
    return all(_MAINTENANCE_CODE_RE.search(str(v or "")) for v in errors.values())


def _trading_health_reasons(th: dict | None) -> list[str]:
    """장 개폐와 무관한 거래 건강도 경보."""
    if not th:
        return []
    out: list[str] = []
    if th.get("halted"):
        out.append("전역 HALT 활성 — BUY/SELL 전부 차단")
    paused = th.get("paused") or []
    if paused:
        out.append(f"시장 pause 활성({'+'.join(paused)}) — 해당 시장 BUY 차단")
    sh = th.get("sync_health") or {}
    if ((sh.get("cash_ok") is False or sh.get("holdings_ok") is False)
            and not _sync_failure_is_maintenance(sh)):
        failed = ",".join(sh.get("failed_markets") or []) or "?"
        out.append(f"실계좌 sync 불량(failed={failed})")
    unk = th.get("unknown_symbols") or []
    if unk:
        out.append(f"미확인 주문 심볼: {','.join(unk)}")
    q = th.get("quarantined_symbols") or []
    if q:
        out.append(f"격리(QUARANTINED) 주문 심볼: {','.join(q)}")
    rf = th.get("register_failed_symbols") or []
    if rf:
        out.append(f"등록실패 심볼(메모리 격리): {','.join(rf)}")
    if th.get("store_error"):
        out.append(f"Store 오류: {th['store_error']}")
    return out


def _bridge_inbox_and_max_age() -> tuple[Path, float]:
    """config agents.cursor_bridge → inbox · armed_max_age_sec."""
    max_age = 90.0
    configured = "data/llm_inbox"
    try:
        from src.config import load_config
        cb = (load_config().raw.get("agents") or {}).get("cursor_bridge") or {}
        max_age = float(cb.get("armed_max_age_sec", 90) or 90)
        configured = str(cb.get("inbox_dir") or configured)
    except Exception:
        pass
    inbox = _paths.resolve("inbox", configured=configured)
    return Path(inbox), max_age


def _read_heartbeat(now: float) -> tuple[float | None, dict]:
    """(age, payload). 파일이 없으면 (None, {})."""
    try:
        hb = _paths.resolve("watch_hb", configured="data/watch.heartbeat")
        d = json.loads(hb.read_text(encoding="utf-8"))
        return now - float(d.get("ts", 0)), d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return None, {}


def _read_heartbeat_age(now: float) -> float | None:
    age, _ = _read_heartbeat(now)
    return age

def _load_brain_mode() -> dict:
    return bm.load_mode(_paths.resolve("brain_mode", configured="data/brain_mode.json"))

def _auth_expired_recent(now: float, window: float = 3600.0) -> bool:
    """mode 파일 없을 때 DB 인증 에러 폴백. 세션 한도는 False."""
    return _auth_error_last_ts(now, window) is not None


def _auth_error_last_ts(now: float, window: float = 3600.0) -> float | None:
    """창 안 가장 최근 뇌 인증 에러 시각(없으면 None). 세션 한도는 제외."""
    if not DB.exists():
        return None
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2.0)
    try:
        rows = con.execute(
            "select ts, payload from events where kind='error' and ts>? "
            "and payload like '%\"where\": \"brain\"%' order by ts desc limit 5",
            (now - window,)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    for ts, payload in rows:
        low = (payload or "").lower()
        if any(m in low for m in _AUTH_MARKERS):
            # 한도 메시지는 제외
            if "limit" in low and "expired" not in low and "oauth" not in low:
                continue
            if "session limit" in low or "weekly limit" in low:
                continue
            return float(ts)
    return None


def auth_expired_decision(*, mode: str, status: dict | None, status_expired: bool,
                          status_fetched_at: float | None,
                          error_ts: list[float | None]) -> bool:
    """인증 만료 판정(순수). 최근 인증 에러(뇌 이벤트·공유 덤프)는 재로그인 뒤에도 최대 1시간
    남는다 → 그보다 **나중에** 조회한 auth status 가 정상이면 지난 에러로 보고 무시한다.
    (2026-12-01 #110 배포 직후 재로그인 상태에서 09:00 뇌 에러로 '인증 만료' 오탐.)
    에러가 조회보다 나중이면(서버 측 폐기 등 로컬 status 가 모르는 만료) 그대로 만료로 본다."""
    if mode == "auth_needed" or status_expired:
        return True
    errs = [t for t in error_ts if t is not None]
    if not errs:
        return False
    if status and status_fetched_at is not None and status_fetched_at > max(errs):
        return False
    return True


CLI_ERROR_DUMP = ROOT / "data" / "claude_cli_error.json"
AUTH_STATUS_CACHE = ROOT / "data" / "claude_auth_status.json"
AUTH_STATUS_TTL_SEC = 6 * 3600       # `claude auth status` 재조회 주기(평시)
AUTH_STATUS_TTL_NEAR_SEC = 1800      # 만료 임박·만료·조회 실패 땐 30분마다
AUTH_EXPIRY_WARN_DAYS = 3            # 만료 N일 전부터 사전 경보
TOKEN_EXPIRES_ENV = "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES"  # 장기 토큰 만료일(YYYY-MM-DD, 선택)


def _cli_auth_dump_recent(now: float, window: float = 3600.0,
                          path: Path | None = None) -> float | None:
    """모든 claude CLI 소비자(뇌·Athena·밸류)가 공유하는 마지막 실패 덤프가 창 안의 인증
    오류면 그 시각, 아니면 None. 뇌 이벤트만 보던 `_auth_expired_recent` 의 사각(밸류·Athena
    만 먼저 실패하는 아침 배치)을 메운다."""
    try:
        d = json.loads((path or CLI_ERROR_DUMP).read_text(encoding="utf-8"))
        ts = float(d.get("ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if now - ts > window:
        return None
    text = f"{d.get('stdout') or ''} {d.get('stderr') or ''}"
    low = text.lower()
    if "session limit" in low or "weekly limit" in low:
        return None
    return ts if bm.is_auth_error(text) else None


def _parse_iso(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def auth_expiry_reasons(status: dict | None, now: float, *,
                        warn_days: int = AUTH_EXPIRY_WARN_DAYS,
                        token_expires: str | None = None) -> tuple[list[str], bool]:
    """`claude auth status` 결과 → (사전 경보 문구, 이미 만료/미로그인 여부). 순수 함수.

    claude.ai 로그인은 약 30일 수명(`loginExpiresAt`)이라 실패가 쌓이기 전에 알린다.
    장기 토큰(`authMethod=oauth_token`, `claude setup-token`)은 만료일을 CLI 가 모르므로
    `.env` 의 CLAUDE_CODE_OAUTH_TOKEN_EXPIRES 로 받는다(없으면 사전 경보 생략).
    """
    if not isinstance(status, dict) or not status:
        return [], False
    if status.get("loggedIn") is False:
        return [], True
    if status.get("authMethod") == "oauth_token":
        exp = _parse_iso(f"{token_expires}T00:00:00+09:00") if token_expires else None
        what = "장기 토큰"
    else:
        exp = _parse_iso(status.get("loginExpiresAt"))
        what = "로그인"
    if exp is None:
        return [], False
    if exp <= now:
        return [], True
    left = exp - now
    if left > warn_days * 86400:
        return [], False
    days = int(left // 86400)
    when = datetime.fromtimestamp(exp, _SEOUL).strftime("%m/%d %H:%M")
    fix = ("claude setup-token 으로 재발급 후 .env 갱신" if what == "장기 토큰"
           else "scripts\\claude_login.bat 로 미리 재로그인(또는 claude_setup_token.bat 로 1년 토큰)")
    return [f"claude 인증 만료 임박 D-{days} — {what} {when} KST 만료. {fix}"], False


def _claude_auth_status(now: float, *, cache: Path | None = None,
                        runner=None) -> dict | None:
    """봇이 쓰는 claude.exe 의 `auth status` JSON(캐시). 실패하면 None — 경보 판정을 막지 않는다."""
    cache = cache or AUTH_STATUS_CACHE
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        age = now - float(c.get("fetched_at") or 0)
        st = c.get("status")
        near = (not isinstance(st, dict)
                or auth_expiry_reasons(st, now, token_expires=os.getenv(TOKEN_EXPIRES_ENV))
                != ([], False))
        if age < (AUTH_STATUS_TTL_NEAR_SEC if near else AUTH_STATUS_TTL_SEC):
            return st if isinstance(st, dict) else None
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    st: dict | None = None
    try:
        if runner is None:
            import subprocess
            from src.agents.llm import resolve_claude_command
            from src.config import load_config
            try:
                configured = (load_config().raw.get("agents") or {}).get(
                    "claude_command", "claude")
            except Exception:
                configured = "claude"   # 설정 없음 → PATH/앱 내장 CLI 자동 탐색
            exe = resolve_claude_command(configured)
            kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            p = subprocess.run([exe, "auth", "status"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=45, **kw)
            out = p.stdout
        else:
            out = runner()
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            st = {k: parsed.get(k) for k in
                  ("loggedIn", "authMethod", "loginExpiresAt", "subscriptionType")}
    except Exception:
        st = None
    try:
        cache.write_text(json.dumps({"fetched_at": now, "status": st}, ensure_ascii=False),
                         encoding="utf-8")
    except OSError:
        pass
    return st


@lru_cache(maxsize=1)
def _ntfy_topic() -> str:
    try:
        from src.config import load_config
        cfg_topic = str((load_config().raw.get("alerts") or {}).get("ntfy_topic") or "").strip()
    except Exception:
        cfg_topic = ""
    env_topic = (os.getenv("NTFY_TOPIC") or "").strip()
    return env_topic or cfg_topic


def _header_safe_title(title: str) -> str:
    """HTTP 헤더는 latin-1 만 — 한글 제목은 RFC 2047(=?UTF-8?B?…?=)로 싼다.

    ntfy 가 RFC 2047 인코딩 헤더를 풀어 준다. 예전엔 비ASCII 를 '?' 로 치환해
    'Argus 체결' 이 'Argus ??' 로 보였다. 순수 ASCII 는 그대로 둔다.
    """
    t = str(title or "")
    try:
        t.encode("ascii")
        return t
    except UnicodeEncodeError:
        import base64
        return "=?UTF-8?B?" + base64.b64encode(t.encode("utf-8")).decode("ascii") + "?="


def _push(title: str, message: str) -> bool:
    """ntfy POST. 2xx 만 성공. 4xx/5xx·예외는 False — 호출측이 dedupe 를 밀면 영구무음."""
    topic = _ntfy_topic()
    if not topic:
        return False
    try:
        r = requests.post(f"https://ntfy.sh/{topic}",
                          data=message.encode("utf-8"),
                          headers={"Title": _header_safe_title(title)}, timeout=5)
        if 200 <= int(r.status_code) < 300:
            return True
        return False
    except Exception:
        return False


def _push_title_for(reasons: list[str], mode: str) -> str:
    if mode == "bridge":
        return "Argus brain bridge"
    if mode == "circuit_open":
        return "Argus brain circuit"
    if mode == "auth_needed" or any("인증" in r for r in reasons):
        return "Argus auth"
    if (any("하트비트" in r for r in reasons)
            or any("폴링 실패" in r for r in reasons)
            or any("장 상태 불일치" in r or "세션 캐시" in r for r in reasons)):
        return "Argus daemon"
    if any(LLM_STALL_TAG in r for r in reasons):
        return "Argus LLM"
    return "Argus alert"


def _load_push_state() -> dict:
    try:
        return json.loads(_PUSH_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_push_state(state: dict) -> None:
    try:
        _PUSH_STATE.parent.mkdir(parents=True, exist_ok=True)
        _PUSH_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


_SIDE_KO = {"BUY": "매수", "SELL": "매도"}
_REJECT_PUSH_COOLDOWN_SEC = 1800.0


def _load_symbol_names() -> dict[str, str]:
    """대시보드와 같은 캐시 소스 — 심볼→종목명. 실패해도 빈 dict."""
    m: dict[str, str] = {}

    def _put(sym, name, *, overwrite: bool = False) -> None:
        s = str(sym or "").strip()
        n = str(name or "").strip()
        if not s or not n:
            return
        if overwrite or s not in m:
            m[s] = n

    for fn in ("base_universe_KR.txt", "base_universe_US.txt"):
        try:
            for line in (ROOT / "data" / fn).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(",", 1)
                if len(parts) == 2:
                    _put(parts[0], parts[1])
        except OSError:
            pass
    try:
        info = json.loads((ROOT / "data" / "stock_info_cache.json").read_text(encoding="utf-8")) or {}
        for sym, v in info.items() if isinstance(info, dict) else []:
            row = (v or {}).get("info") if isinstance(v, dict) else None
            if isinstance(row, dict):
                _put(sym, row.get("name"), overwrite=True)
    except (OSError, ValueError, TypeError):
        pass
    try:
        import yaml
        u = yaml.safe_load((ROOT / "data" / "universe.yaml").read_text(encoding="utf-8")) or {}
        for lst in u.values():
            for it in (lst or []):
                if isinstance(it, dict) and it.get("symbol"):
                    _put(it["symbol"], it.get("name"), overwrite=True)
    except Exception:
        pass
    return m


def _display_name(symbol: str, names: dict[str, str]) -> str:
    s = str(symbol or "").strip()
    return names.get(s) or s or "?"


def _order_why(p: dict) -> str:
    """exit_reason·broker reason → 사람이 읽는 근거 한 줄.

    라벨 정의는 src.exit_reasons 하나뿐 — 대시보드와 푸시가 갈라지지 않게.
    """
    er = str(p.get("exit_reason") or "").strip()
    raw = str(p.get("reason") or "").strip()
    if er:
        label = exit_reason_ko(er)
        if raw and raw not in (er, f"[exit] {er}") and not raw.startswith(f"[exit] {er}"):
            extra = raw[7:].strip() if raw.startswith("[exit] ") else raw
            if extra and extra != er:
                return f"{label} — {extra}"
        return label
    if not raw:
        return ""
    if raw.startswith("[exit] "):
        return exit_reason_ko(raw[7:].strip())
    return raw


def _fnum(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None          # NaN 거름


def _is_us(p: dict) -> bool:
    return str(p.get("market") or "").upper() == "US"


def _fmt_qty(v) -> str:
    f = _fnum(v)
    if f is None:
        return "?"
    return f"{f:,.0f}" if abs(f - round(f)) < 1e-9 else f"{f:,.4f}".rstrip("0").rstrip(".")


def _fmt_price(v, us: bool) -> str:
    f = _fnum(v)
    if f is None:
        return "?"
    if us:
        return f"${f:,.2f}"
    return f"{f:,.0f}" if abs(f - round(f)) < 1e-9 else f"{f:,.2f}"


def _fmt_money(v, us: bool, *, signed: bool = True) -> str:
    f = _fnum(v) or 0.0
    sign = ("+" if f > 0 else "-" if f < 0 else "") if signed else ""
    a = abs(f)
    return f"{sign}${a:,.2f}" if us else f"{sign}{a:,.0f}원"


def _sell_pnl(p: dict) -> tuple[float, float] | None:
    """매도 payload 의 (차익, 차익%) — 브로커가 실은 값만 신뢰. 없으면 None."""
    if str(p.get("side") or "").upper() != "SELL":
        return None
    pnl, pct = _fnum(p.get("pnl")), _fnum(p.get("pnl_pct"))
    if pnl is None or pct is None or _fnum(p.get("avg_price")) in (None, 0.0):
        return None
    return pnl, pct


def _live_order_title(kind: str, p: dict) -> str:
    if kind == "live_order":
        sp = _sell_pnl(p)
        if sp is not None:
            return f"Argus 매도 {_fmt_money(sp[0], _is_us(p))} ({sp[1]:+.1f}%)"
        return "Argus 체결"
    return "Argus 주문거부" if kind == "live_order_rejected" else "Argus 주문실패"


def _sell_pnl_lines(p: dict, ts: float | None) -> list[str]:
    sp = _sell_pnl(p)
    if sp is None:
        return []
    us = _is_us(p)
    pnl, pct = sp
    lines = [f"평단 {_fmt_price(p.get('avg_price'), us)} → 차익 "
             f"{_fmt_money(pnl, us)} ({pct:+.1f}%)"]
    fee = _fnum(p.get("pnl_fee"))
    if fee and fee > 0:
        lines.append(f"  (수수료·세금 {_fmt_money(fee, us, signed=False)} 차감)")
    tail = []
    opened = _fnum(p.get("opened_at"))
    if opened and ts and ts >= opened:
        days = int((ts - opened) // 86400)
        tail.append(f"보유 {days}일" if days >= 1 else "보유 당일")
    rem = _fnum(p.get("remaining_qty"))
    if rem is not None:
        tail.append("전량 청산" if rem <= 1e-9 else f"부분 매도 · 잔여 {_fmt_qty(rem)}주")
    if tail:
        lines.append(" · ".join(tail))
    today = _fnum(p.get("realized_today"))
    if today is not None:
        lines.append(f"오늘 실현 {_fmt_money(today, us)}")
    return lines


def _format_live_order_msg(kind: str, symbol: str, p: dict, names: dict[str, str],
                           ts: float | None = None) -> str:
    name = _display_name(symbol, names)
    why = _order_why(p)
    if kind == "live_order":
        side = str(p.get("side") or "?").upper()
        side_ko = _SIDE_KO.get(side, side)
        body = (f"[LIVE] {side_ko} {name} x{_fmt_qty(p.get('qty'))} "
                f"@ {_fmt_price(p.get('price'), _is_us(p))}")
        for line in _sell_pnl_lines(p, ts):
            body += "\n" + line
    elif kind == "live_order_rejected":
        side = str(p.get("side") or "?").upper()
        side_ko = _SIDE_KO.get(side, side)
        code = p.get("code") or p.get("status") or "?"
        body = f"[LIVE-REJ] {side_ko} {name} 거부: {code}"
    else:
        body = f"[LIVE-ERR] {name}: {p.get('error', '?')}"
    if why:
        body += f"\n근거: {why}"
    return body


def _push_live_orders(now: float) -> None:
    if not _ntfy_topic() or not DB.exists():
        return
    since = float(_load_push_state().get("last_order_ts", now - 3600))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2.0)
    try:
        rows = con.execute(
            "select ts, kind, symbol, payload from events "
            "where kind in ('live_order','live_order_error','live_order_rejected')"
            " and ts>? order by ts",
            (since,)).fetchall()
    finally:
        con.close()
    if not rows:
        return
    names = _load_symbol_names()
    # 확정 거부는 청산 백오프마다 반복될 수 있다 — (종목, 방향, 코드)당 30분 1회만 푸시.
    rej_seen = dict(_load_push_state().get("rejected_seen") or {})
    rej_seen = {k: v for k, v in rej_seen.items()
                if now - float(v or 0) < _REJECT_PUSH_COOLDOWN_SEC}
    # 성공한 이벤트만 커서로 전진 — 실패분을 성공으로 찍어 영구 스킵하지 않는다.
    advanced_to = since
    for ts, kind, symbol, payload in rows:
        try:
            p = json.loads(payload) if payload else {}
        except (ValueError, TypeError):
            p = {}
        if kind == "live_order_rejected":
            rkey = f"{symbol}|{p.get('side')}|{p.get('code') or p.get('status')}"
            if float(ts) - float(rej_seen.get(rkey, 0) or 0) < _REJECT_PUSH_COOLDOWN_SEC:
                advanced_to = max(advanced_to, float(ts))
                continue
        msg = _format_live_order_msg(kind, symbol, p, names, ts=float(ts))
        title = _live_order_title(kind, p)
        ok = _push(title, msg)
        if not ok:
            break
        if kind == "live_order_rejected":
            rej_seen[rkey] = float(ts)
        advanced_to = max(advanced_to, float(ts))
    if advanced_to > since:
        st = _load_push_state()
        st["last_order_ts"] = advanced_to
        st["rejected_seen"] = rej_seen
        _save_push_state(st)

def _load_prev() -> dict:
    try:
        return json.loads(ALERT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _log(event: str, reasons: list[str], **extra) -> None:
    rec = {"ts": time.time(), "event": event, "reasons": reasons, **extra}
    with ALERTS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _value_run_reasons() -> list[str]:
    """시장별 마지막 밸류 실행이 실패로 끝났는가. 다음 성공(value_market_done)이 지운다."""
    if not DB.exists():
        return []
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2.0)
    try:
        rows = con.execute(
            "select kind, payload from events where kind in "
            "('value_market_done','value_gave_up','value_error') order by ts desc limit 60").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    last: dict[str, str | None] = {}
    for kind, payload in rows:
        try:
            p = json.loads(payload or "{}")
        except (ValueError, TypeError):
            continue
        m = p.get("market")
        if not m or m in last:
            continue
        if kind == "value_market_done":
            last[m] = None
        elif kind == "value_gave_up":
            last[m] = f"밸류 실행 실패: {m} {p.get('day')} — {p.get('tries')}회 시도 모두 실패"
        elif p.get("retry") is False:
            last[m] = f"밸류 실행 중단: {m} {p.get('day')} — 주문 단계 오류, 재시도 안 함"
    return [last[m] for m in sorted(last) if last[m]]


def cleared_message(prev_reasons: list[str], prev_mode: str) -> tuple[str, str]:
    """경보 해제 푸시 — 실제로 풀린 내용을 적는다."""
    brain = prev_mode != "ok" or any(f"{LLM_STALL_TAG}: 뇌" in r for r in prev_reasons)
    body = "해제: " + (" | ".join(prev_reasons) or "(사유 기록 없음)")
    return (("Argus brain OK", f"뇌 정상 재개\n{body}") if brain
            else ("Argus alert cleared", body))


def _db_backup_reasons(now: float, cfg_raw: dict | None) -> list[str]:
    """B6. bot.db 일일 백업 신선도(0-A 이후 유일한 외부 사본). 설정 없으면 끔. 점검 실패는 삼킨다."""
    try:
        from src.ops_db_backup import backup_cfg, freshness_reasons
        return freshness_reasons(backup_cfg(cfg_raw), now)
    except Exception:
        return []


def _calendar_reasons(now: float) -> list[str]:
    """휴장일 표가 비어 있으면 휴장일에도 장이 열린 것으로 판정한다 — 해가 바뀌기 전에 알린다."""
    dt = datetime.fromtimestamp(now, ZoneInfo("Asia/Seoul"))
    gaps = {m: calendar_missing_years(m, dt) for m in ("KR", "US")}
    return [f"휴장일 캘린더 미갱신: {m} {'·'.join(ys)}년" for m, ys in gaps.items() if ys]


def _macro_calendar_reasons(now: float) -> list[str]:
    """FOMC·금통위·CPI·고용 일정이 비어 가거나 공식 페이지와 다른지(2027 일정이 0건이었다)."""
    try:
        from src.datasources.macro_cal import calendar_reasons, read_calendar
        return calendar_reasons(read_calendar(MACRO_CALENDAR),
                                datetime.fromtimestamp(now, ZoneInfo("Asia/Seoul")))
    except Exception:
        return []


def _news_reasons(now: float) -> list[str]:
    """뇌에 전달될 뉴스가 살아 있는지 — 파일 갱신 시각이 아니라 **기사 날짜**를 본다.

    2026-09~12 에 배치는 매일 정상이었는데 내용은 9월 초 기사로 고정돼 있었다.
    """
    try:
        ms = json.loads(MARKET_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []                                # 파일 부재·손상은 배치·뇌 경보의 몫
    from src.news_time import stale_reasons
    return stale_reasons(ms.get("news"), now)


def _flow_reasons(now: float, cfg_raw: dict | None) -> list[str]:
    """B9. 투자 지도(flow.db) 수집 상태. 매매와 무관한 수집이라 점검 실패는 삼킨다."""
    try:
        from src.flow.health import health_reasons
        return health_reasons(cfg_raw, now)
    except Exception:
        return []


def _frozen_reasons(now: float) -> list[str]:
    """며칠째 변하지 않는 시황 값·재계산이 끊긴 밸류 배수(src/frozen_inputs.py)."""
    from src.frozen_inputs import frozen_reasons, multiples_reasons, observe

    def _read(p: Path) -> dict:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    out: list[str] = []
    ms = _read(MARKET_STATE)
    if ms:
        prev = _read(FROZEN_STATE)
        state = observe(prev, ms, now)
        if state != prev:
            try:
                FROZEN_STATE.parent.mkdir(parents=True, exist_ok=True)
                tmp = FROZEN_STATE.with_name(FROZEN_STATE.name + ".tmp")
                tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, FROZEN_STATE)
            except OSError:
                pass                             # 다음 실행이 다시 센다
        out += frozen_reasons(state)
    return out + multiples_reasons(_read(VALUE_WATCHLIST), now)


def main() -> int:
    now = time.time()
    hb_age, hb = _read_heartbeat(now)
    tsess: dict[str, tuple[str, ...]] = {}
    try:
        from src.config import load_config
        from src.session_policy import any_market_tradable, trading_sessions_from_raw
        tsess = trading_sessions_from_raw(load_config().raw)
    except Exception:
        from src.session_policy import DEFAULT_TRADING_SESSIONS
        tsess = dict(DEFAULT_TRADING_SESSIONS)
    expects_polling = any_market_tradable(["KR", "US"], tsess)
    market_open = expects_polling
    mode_state = _load_brain_mode()
    mode = str(mode_state.get("mode") or "ok")
    reset_at = mode_state.get("reset_at")
    auth_status = _claude_auth_status(now)
    expiry_reasons, auth_status_expired = auth_expiry_reasons(
        auth_status, now, token_expires=os.getenv(TOKEN_EXPIRES_ENV))
    try:
        fetched_at: float | None = float(json.loads(
            AUTH_STATUS_CACHE.read_text(encoding="utf-8")).get("fetched_at") or 0) or None
    except (OSError, ValueError, TypeError, AttributeError):
        fetched_at = None
    auth_expired = auth_expired_decision(
        mode=mode, status=auth_status, status_expired=auth_status_expired,
        status_fetched_at=fetched_at,
        error_ts=[_auth_error_last_ts(now), _cli_auth_dump_recent(now)])
    inbox, max_age = _bridge_inbox_and_max_age()
    armed = is_bridge_armed(inbox, max_age_sec=max_age, now=now)
    from src.ops_budget import budget_gauge, format_budget_push_line
    cfg_raw = None
    try:
        from src.config import load_config
        cfg_raw = load_config().raw
    except Exception:
        cfg_raw = None
    gauge = budget_gauge(mode_state, now=now, cfg=cfg_raw)
    qk = gauge.get("quota_kind") or mode_state.get("quota_kind")
    hb_ok = hb.get("ok") if hb else None
    if isinstance(hb_ok, bool) or hb_ok is None:
        pass
    else:
        hb_ok = bool(hb_ok)
    reasons = evaluate(
        now, hb_age, market_open,
        auth_expired=auth_expired,
        brain_mode=mode,
        reset_at=reset_at if isinstance(reset_at, (int, float)) else None,
        mode_reason=str(mode_state.get("reason") or ""),
        bridge_armed=armed,
        quota_kind=qk if isinstance(qk, str) else None,
        hb_ok=hb_ok,
        hb_polled=int(hb["polled"]) if hb.get("polled") is not None else None,
        hb_markets_open=list(hb.get("markets_open") or []) if hb else None,
        hb_should_be_open=list(hb.get("should_be_open") or []) if hb else None,
        expects_polling=expects_polling if not hb.get("should_be_open") else False,
        trading_health=hb.get("trading_health") if isinstance(hb.get("trading_health"), dict) else None,
        llm_health=_llm_health(),
    )
    reasons.extend(_value_run_reasons())
    reasons.extend(crosscheck_reasons(now))
    reasons.extend(_db_backup_reasons(now, cfg_raw))
    reasons.extend(_calendar_reasons(now))
    reasons.extend(_macro_calendar_reasons(now))
    reasons.extend(_news_reasons(now))
    reasons.extend(_frozen_reasons(now))
    reasons.extend(_flow_reasons(now, cfg_raw))
    if not auth_expired:
        reasons.extend(expiry_reasons)
    next_actions = actions_for(reasons, brain_mode=mode)
    budget_line = format_budget_push_line(gauge)

    prev = _load_prev()
    was_active = bool(prev.get("active"))
    prev_mode = prev.get("brain_mode") or "ok"
    prev_reasons = list(prev.get("reasons") or [])
    prev_push_ok = prev.get("push_ok", True)
    last_unresolved_push = float(prev.get("last_unresolved_push") or 0)
    last_quarantine_push = float(prev.get("last_quarantine_push") or 0)
    last_llm_push = float(prev.get("last_llm_push") or 0)
    unresolved_due, has_quarantine, has_other_unresolved = unresolved_renotify_due(
        reasons, now,
        last_unresolved_push=last_unresolved_push,
        last_quarantine_push=last_quarantine_push)
    has_llm_stall = any(LLM_STALL_TAG in r for r in reasons)
    llm_due = has_llm_stall and (now - last_llm_push >= LLM_RENOTIFY_SEC)

    if reasons:
        since = prev.get("since") if was_active else now
        should_fire = ((not was_active) or (prev_mode != mode)
                       or (prev_reasons != reasons) or (not prev_push_ok)
                       or unresolved_due or llm_due)
        push_ok = True
        if should_fire:
            _log("FIRED", reasons, brain_mode=mode, actions=next_actions,
                 budget=gauge)
            if _ntfy_topic():
                push_ok = _push(
                    _push_title_for(reasons, mode),
                    format_push_body(reasons, next_actions, budget_line=budget_line))
            else:
                push_ok = False
            if push_ok:
                if has_other_unresolved:
                    last_unresolved_push = now
                if has_quarantine:
                    last_quarantine_push = now
                if has_llm_stall:
                    last_llm_push = now
        else:
            push_ok = bool(prev_push_ok)
        payload = {
            "active": True, "since": since, "reasons": reasons, "ts": now,
            "brain_mode": mode, "reset_at": reset_at,
            "market_open": market_open,
            "bridge_armed": armed,
            "actions": next_actions,
            "budget": gauge,
            "push_ok": push_ok,
            "last_unresolved_push": last_unresolved_push,
            "last_quarantine_push": last_quarantine_push,
            "last_llm_push": last_llm_push,
        }
        ALERT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        print("[alert] ACTIVE:", " | ".join(reasons))
        if gauge.get("line"):
            print("[alert] 예산:", gauge["line"])
        if next_actions:
            print("[alert] 다음:", " / ".join(next_actions))
        if not _ntfy_topic():
            print("[alert] ⚠ 푸시 통로 없음(NTFY_TOPIC 미설정) — 이 경보는 무음입니다. "
                  ".env 에 NTFY_TOPIC=<임의문자열> 를 넣고 폰 ntfy 앱에서 같은 토픽을 구독하세요.")
        elif should_fire and not push_ok:
            print("[alert] ⚠ 푸시 실패 — 다음 주기에 재시도(dedupe 보류)")
    else:
        ALERT.write_text(json.dumps({
            "active": False, "ts": now, "brain_mode": mode,
            "market_open": market_open,
            "bridge_armed": armed,
            "budget": gauge,
            "push_ok": True,
        }, ensure_ascii=False), encoding="utf-8")
        if was_active:
            _log("CLEARED", [], brain_mode=mode)
            if _ntfy_topic():
                _push(*cleared_message(prev_reasons, prev_mode))
        print("[alert] ok" + (" (휴장)" if not market_open else ""))
        if gauge.get("line"):
            print("[alert] 예산:", gauge["line"])

    _push_live_orders(now)
    return 0

if __name__ == "__main__":
    from src.cli.legacy import warn_legacy_script
    warn_legacy_script("argus alert-check")
    raise SystemExit(main())
