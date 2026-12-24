"""Argus 야간 대시보드 — bot.db 를 읽어 예쁜 HTML 로 보여주고 30초마다 자동 갱신.

브라우저로 http://127.0.0.1:8787 접속. 5탭(오늘·리서치·성과·밸류·시스템)으로 구성되며,
meta-refresh 로 30초마다 새로고침되고 매 요청마다 bot.db(읽기전용)·heartbeat·ALERT.json·
paper_account.json·base_rates.json·value_watchlist.json·value_decisions.jsonl 을 실시간으로
읽는다. 자동 갱신 후에도 보던 탭이 유지된다(localStorage).

watch 프로세스 안 데몬 스레드로도(start_background), 단독 프로세스로도(main) 뜬다. 상태 무관
읽기전용(WAL + mode=ro)이라 데몬의 SQLite 쓰기를 방해하지 않는다.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.market_hours import is_open, current_session, is_tradable  # noqa: E402
from src.engine.singleton import _pid_alive  # noqa: E402
from src.agents.value_trade import compute_sleeve  # noqa: E402
from src.exit_reasons import exit_reason_ko, refine_exit_reason  # noqa: E402
from src import paths as _paths  # noqa: E402

# configured=레거시 문자열 유지 → G0 경로 계약 + dual-resolve(컷오버 후 state/)
DB = _paths.resolve("db", configured="data/bot.db")
HEARTBEAT = _paths.resolve("watch_hb", configured="data/watch.heartbeat")
ALERT = ROOT / "data" / "ALERT.json"
PAPER = _paths.resolve("paper", configured="data/paper_account.json")
WATCHPID = _paths.resolve("watch_pid", configured="data/watch.pid")
MARKET_STATE = ROOT / "data" / "market_state.json"
FEAR_HISTORY = ROOT / "data" / "fear_history.json"
BASE_RATES = ROOT / "data" / "base_rates.json"
SNAPSHOT = ROOT / "data" / "account_snapshot.json"
VALUE_WATCHLIST = ROOT / "data" / "value_watchlist.json"
VALUE_DECISIONS = ROOT / "data" / "value_decisions.jsonl"
CONFIG = ROOT / "config.yaml"

_KST = ZoneInfo("Asia/Seoul")

PORT = 8787
REFRESH_SEC = 30
WINDOW_SEC = 12 * 3600  # "최근 12시간" 집계 창
# 사용자가 대시보드에 직접 적는 총 입금액(원). 누적수익률의 분모 — 페이퍼 미러 원금
# (start_cash)은 환전·US 원금 환산 때문에 '내가 넣은 돈'과 어긋난다. data/state 라 gitignore.
DEPOSITS = PAPER.parent / "deposits.json"
_DEPOSIT_MAX = 1e12
_DEPOSIT_BODY_MAX = 1024


def load_deposits(path: Path | None = None) -> dict | None:
    """{"total_krw": float, "updated_at": epoch} 또는 None(미입력·손상)."""
    p = path or DEPOSITS
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        total = float(raw.get("total_krw"))
    except (TypeError, ValueError, AttributeError):
        return None
    if not (0 < total < _DEPOSIT_MAX):
        return None
    return {"total_krw": total, "updated_at": raw.get("updated_at")}


def parse_deposit(text) -> float | None:
    """폼 입력 → 원. 쉼표·공백·₩·'원' 허용. 빈 값은 0(=지우기), 잘못된 값은 None."""
    t = str(text or "").strip()
    for ch in (",", " ", "₩", "원", "\u00a0"):
        t = t.replace(ch, "")
    if t == "":
        return 0.0
    try:
        v = float(t)
    except ValueError:
        return None
    if v != v or v < 0 or v >= _DEPOSIT_MAX:
        return None
    return round(v)


def save_deposits(total_krw: float, path: Path | None = None) -> None:
    """총 입금액 저장. 0 이면 파일 삭제(미입력 상태로)."""
    p = path or DEPOSITS
    if total_krw <= 0:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"total_krw": total_krw, "updated_at": time.time()}),
                   encoding="utf-8")
    os.replace(tmp, p)


def deposit_return(equity_krw, deposits: dict | None) -> tuple[float | None, float | None]:
    """(입금액 대비 수익률, 손익 원). 총자산·입금액 둘 다 있어야 계산."""
    if equity_krw is None or not deposits:
        return None, None
    try:
        dep = float(deposits["total_krw"])
        eq = float(equity_krw)
    except (KeyError, TypeError, ValueError):
        return None, None
    if dep <= 0:
        return None, None
    return eq / dep - 1.0, eq - dep
DISCLOSURE_SEC = 24 * 3600  # 오늘 공시 표시 창
SNAP_STALE_SEC = 900  # 자산 스냅샷이 이보다 오래되면 경고색(기본 갱신 300s의 3배)

# 알파·차트 공통 벤치마크: 시장별 지수 B&H. "같은 돈을 그냥 지수에 넣었다면?"
BENCH = {"KR": ("^KS11", "코스피"), "US": ("SPY", "S&P500")}
_BENCH_TTL = 1800.0          # 지수 히스토리 갱신 주기(초) — 30분마다만 네트워크
_bench_cache: dict = {}      # market -> (fetch_ts, df)
_chart_cache: dict = {}      # "KR" -> (fetch_ts, payload)
_CHART_TTL = 300.0           # 메인 수익률 차트 캐시(초) — 가격·스냅샷이 자주 바뀜

KIND_COLORS = {
    "brain_done": "#3ddc84", "cycle": "#5aa9ff", "entry": "#3ddc84",
    "exit": "#ffb454", "trigger": "#c9a3ff", "wake": "#7fd1ff",
    "error": "#ff5c63", "brain_start": "#9aa4b2", "brain_skip": "#6b7280",
    "loop_start": "#6b7280", "loop_stop": "#6b7280", "arm": "#c9a3ff",
    "disarm": "#9aa4b2", "strategy_exit": "#ffb454",
    "dossier": "#5aa9ff", "disclosure": "#c9a3ff", "athena_done": "#7fd1ff",
}


def _ro_conn() -> sqlite3.Connection | None:
    if not DB.exists():
        return None
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    return con


def _hms(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _read_heartbeat() -> dict | None:
    try:
        return json.loads(HEARTBEAT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_alert() -> dict | None:
    try:
        d = json.loads(ALERT.read_text(encoding="utf-8"))
        return d if d.get("active") else None
    except (OSError, ValueError):
        return None


def _read_pidfile() -> int | None:
    try:
        return int(WATCHPID.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_base_rates() -> dict | None:
    try:
        return json.loads(BASE_RATES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_fear_history() -> dict:
    """공포지수 시계열(src/datasources/fear_greed.record_history 가 적재). 스파크라인용.

    없거나 깨졌으면 {} — 패널은 시계열 없이도 그려진다.
    """
    try:
        d = json.loads(FEAR_HISTORY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _read_snapshot(fx: float | None = None) -> dict | None:
    """실계좌 자산 스냅샷(데몬이 캐시). 없거나 깨졌으면 None('스냅샷 대기중').

    구 캐시에 books/totals 없으면 FX 로 즉시 파생(대시 폴백).
    """
    try:
        snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(snap, dict):
        return None
    if snap.get("books") and snap.get("totals"):
        return snap
    try:
        from src.portfolio_books import apply_books
        fx_rate = fx
        fx_ts = None
        if fx_rate is None:
            fx_blob = snap.get("fx") or {}
            if isinstance(fx_blob, dict) and fx_blob.get("USDKRW"):
                fx_rate = float(fx_blob["USDKRW"])
                fx_ts = fx_blob.get("ts")
        apply_books(snap, fx_usdkrw=fx_rate, fx_ts=fx_ts,
                    ensure_markets=("KR", "US"))
    except Exception:
        pass
    return snap


def _risk_control_meta(paper: dict | None = None) -> dict:
    """슬롯·pause 배지용 메타(대시 표시 전용, 게이트와 동일 규칙)."""
    try:
        from src.config import load_config
        from src.risk_gate import RiskGate, _normalize_max_positions
        from src.agents.wiring import sector_map_from_universe
        cfg = load_config()
        # risk 블록만 넘기면 sector_map 이 비어 RiskGate 가 매 갱신(30s)마다
        # "섹터 집중도 사실상 비활성" 경고를 스팸한다 — 라이브 게이트와 같이 유니버스 맵을 싣는다.
        risk = dict(cfg.raw.get("risk") or {})
        risk["sector_map"] = sector_map_from_universe(cfg)
        gate = RiskGate(risk)
        max_pos = dict(gate.max_positions)
        pause = gate.pause_status()
    except Exception:
        max_pos = {"KR": 5, "US": 5}
        pause = "none"
        try:
            from src.risk_gate import _normalize_max_positions
            max_pos = _normalize_max_positions(None)
        except Exception:
            pass
    open_n = {"KR": 0, "US": 0}
    if isinstance(paper, dict):
        sm = paper.get("symbol_market") or {}
        positions = paper.get("positions") or {}
        for sym, pos in positions.items():
            if not isinstance(pos, dict):
                continue
            qty = float(pos.get("qty") or 0)
            if qty <= 0:
                continue
            mk = str(sm.get(sym) or "KR").upper()
            if mk not in open_n:
                open_n[mk] = 0
            open_n[mk] += 1
    return {"max_positions": max_pos, "open": open_n, "pause": pause}

def _conv(v) -> float:
    """확신도 등 정렬용 수치 캐스팅 — 값이 없거나 깨졌으면 0."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# 도셔 표시 정렬: 강세 → 중립 → 약세 → 기타. 같은 stance 안에서는 최신·고확신 우선.
_STANCE_SORT_RANK = {"bullish": 0, "neutral": 1, "bearish": 2}


def _dossier_stance(row: dict) -> str:
    """도셔 행에서 stance 추출 — 공개판(이미 펼침) / 대시보드(evidence JSON) 둘 다."""
    st = row.get("stance")
    if st:
        return str(st).lower()
    ev = row.get("evidence")
    if isinstance(ev, str):
        try:
            ev = json.loads(ev) if ev else {}
        except (ValueError, TypeError):
            ev = {}
    if isinstance(ev, dict):
        return str(ev.get("stance") or "").lower()
    return ""


def sort_dossiers(rows: list) -> list:
    """도셔 목록을 강세→중립→약세, 같은 stance 안에서는 최신순·확신도 높은 순으로 정렬.

    원본 리스트는 건드리지 않고 새 리스트를 반환한다. row 가 dict 가 아니면 맨 뒤로.
    """
    def key(r):
        if not isinstance(r, dict):
            return (9, 0.0, 0.0)
        rank = _STANCE_SORT_RANK.get(_dossier_stance(r), 3)
        try:
            created = -float(r.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0.0
        return (rank, created, -_conv(r.get("conviction")))
    return sorted(rows or [], key=key)


# 리서치 탭: 손익비(RR)·진입존·집행 흐름. cycle.executed.status → 사람말.
_RR_HELP = ("손익비(RR) = (목표가 − 진입존 중앙) ÷ (진입존 중앙 − 무효화가). "
            "예: 2.0이면 계획상 이익 여지가 위험(손절폭)의 약 2배.")

_ZONE_LABEL = {
    "in": ("zx-in", "진입존 안"),
    "above": ("zx-above", "진입존 위"),
    "below": ("zx-below", "진입존 아래"),
    "invalidated": ("zx-inval", "무효화 하회"),
}

_EXEC_FLOW = {
    "filled": ("fl-ok", "매수 체결"),
    "pending": ("fl-wait", "주문 접수 · 체결 대기"),
    "armed": ("fl-wait", "진입대기 등록"),
    "gap_armed": ("fl-wait", "존 재진입 대기"),
    "vetoed": ("fl-cut", "매수 제안 → 검증 거부"),
    "gap_rejected": ("fl-cut", "무효화로 진입 거부"),
    "gate_rejected": ("fl-cut", "리스크게이트 거부"),
    "no_dossier": ("fl-cut", "도씨에 없어 차단"),
    "frozen": ("fl-wait", "뇌 동결 · 그림자 기록"),
    "arm_skipped": ("fl-cut", "대기 등록 실패"),
    "no_price": ("fl-cut", "가격 없어 스킵"),
}


def zone_status(price, entry_low, entry_high, invalidation=None,
                tol: float = 0.005) -> str | None:
    """현재가 대비 도씨에 진입존 위치. in/above/below/invalidated, 판단 불가면 None."""
    try:
        px, lo, hi = float(price), float(entry_low), float(entry_high)
    except (TypeError, ValueError):
        return None
    hi_tol = hi * (1 + tol)
    try:
        inval = float(invalidation) if invalidation is not None else None
    except (TypeError, ValueError):
        inval = None
    if inval is not None and px < inval:
        return "invalidated"
    if lo <= px <= hi_tol:
        return "in"
    if px > hi_tol:
        return "above"
    if px < lo:
        return "below"
    return None


_HORIZON_KO = {"day": "데이", "swing": "스윙", "position": "장투"}
_STRATEGY_MODE_KO = {
    "volatility_breakout": "돌파",
    "rsi_reversion": "반등 신호",
    "breakout_pullback": "풀백 신호",
    "pullback_reversal": "눌림 반전",
    "golden_cross": "골든크로스",
}


def _price_dp(market) -> int:
    return 2 if str(market or "").upper() == "US" else 0


def _breakout_target(symbol: str, market: str, params: dict) -> float | None:
    """변동성 돌파 목표가 — 로컬 일봉 캐시만 읽는다(네트워크 없음)."""
    try:
        import pandas as pd
        from src.datasources.history import CACHE, to_yahoo

        ysym = to_yahoo(str(symbol), str(market or "KR"))
        files = sorted(CACHE.glob(f"{ysym}_1d_*.csv"))
        if not files:
            files = sorted(CACHE.glob(f"{symbol}_1d_*.csv"))
        if not files:
            return None
        df = pd.read_csv(files[-1])
        df.columns = [str(c).lower() for c in df.columns]
        if len(df) < 2:
            return None
        prev, today = df.iloc[-2], df.iloc[-1]
        k = float((params or {}).get("k", 0.5))
        rng = float(prev["high"]) - float(prev["low"])
        return float(today["open"]) + rng * k
    except Exception:
        return None


def _condense_armed_thesis(text: str, *, max_len: int = 56) -> tuple[str, str]:
    """진입근거 요약 — (한 줄, 원문). 도시에 보일러플레이트·중복 존 표현 제거."""
    import re

    full = str(text or "").strip()
    if not full:
        return "–", ""
    s = full
    for prefix in ("[CURSOR_FALLBACK]", "[agent]", "[DRY]"):
        if s.upper().startswith(prefix.upper()):
            s = s[len(prefix):].strip()
    s = s.splitlines()[0].strip()
    s = re.sub(
        r"신선한\s+bullish\s+도시에\([^)]*\)\s*(?:가\s*)?",
        "", s, flags=re.IGNORECASE)
    s = re.sub(r"\(id\s*[=:]?\s*\d+[^)]*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bage\s*[\d.]+h\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\brr\s*[\d.]+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bconviction\s*[\d.]+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"진입존\s*[\d,]+[~\-–]\s*[\d,]+[^.]*\.?\s*", "", s)
    s = re.sub(r"돌파선\s*[\d,]+", "", s)
    s = re.sub(r"^[\d,~\-–\s]+을?\s*제시[.]?\s*", "", s)
    s = re.sub(r"^[,.·\s]+", "", s)
    for sep in (". ", " — ", " - ", ", "):
        if sep in s:
            part = s.split(sep, 1)[0].strip()
            if len(part) >= 12:
                s = part + ("." if sep == ". " else "")
                break
    s = " ".join(s.split())
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return (s or "–"), full


def _armed_row(label: str, value: str) -> dict:
    return {"label": label, "value": value or "–"}


def build_armed_plan(position: dict, *, price=None, dossier: dict | None = None) -> dict:
    """진입대기 1건 요약 — 트랙·진입방식·조건·현재가·갭.

    반환: track, mode, entry_kind, entry_rows, entry_line, current_line, gap_line,
          status_label, status_cls, rationale, rationale_full, zone(optional).
    """
    meta_raw = position.get("meta")
    meta = _safe_json(meta_raw) if isinstance(meta_raw, str) else (meta_raw or {})
    if not isinstance(meta, dict):
        meta = {}
    if position.get("horizon"):
        meta["horizon"] = position["horizon"]
    if position.get("source"):
        meta["source"] = position["source"]
    if position.get("entry_zone"):
        meta["entry_zone"] = position["entry_zone"]
    if position.get("strategy_params"):
        meta["params"] = position["strategy_params"]
    market = str(position.get("market") or "KR")
    dp = _price_dp(market)
    horizon = str(meta.get("horizon") or "day")
    strategy = str(position.get("strategy") or "")
    source = str(meta.get("source") or "")

    track_bits: list[str] = []
    if source == "value" or strategy in ("value", "value_trade"):
        track_bits.append("밸류")
    track_bits.append(_HORIZON_KO.get(horizon, horizon))
    track = " · ".join(track_bits)

    try:
        px = float(price) if price is not None else None
    except (TypeError, ValueError):
        px = None

    zone_key = None
    entry_kind = "signal"
    mode = "전략 신호"
    entry_line = "–"
    entry_rows: list[dict] = []
    gap_line = ""
    status_label = "신호 대기"
    status_cls = "fl-wait"

    zone_meta = meta.get("entry_zone")
    if isinstance(zone_meta, dict) and zone_meta.get("low") is not None:
        entry_kind = "zone"
        lo, hi = zone_meta.get("low"), zone_meta.get("high")
        inv = zone_meta.get("invalidation")
        tgt = zone_meta.get("target")
        mode = "존 진입"
        entry_line = f"{_fmt(lo, dp)}~{_fmt(hi, dp)}"
        entry_rows.append(_armed_row("진입", f"{_fmt(lo, dp)} ~ {_fmt(hi, dp)}"))
        if inv is not None:
            entry_line += f" · 무효 {_fmt(inv, dp)}"
            entry_rows.append(_armed_row("무효", _fmt(inv, dp)))
        if tgt is not None:
            entry_line += f" · 목표 {_fmt(tgt, dp)}"
            entry_rows.append(_armed_row("목표", _fmt(tgt, dp)))
        zone_key = zone_status(px, lo, hi, inv) if px is not None else None
        if zone_key == "in":
            status_label, status_cls = "존 안", "fl-ok"
            gap_line = "체결 조건 충족"
        elif zone_key == "above":
            status_label, status_cls = "존 위", "fl-wait"
            mode = "존 재진입"
            if px is not None and hi is not None:
                gap_line = f"+{_fmt((float(px) - float(hi)) / float(hi) * 100, 1)}% 위"
        elif zone_key == "below":
            status_label, status_cls = "존 아래", "fl-wait"
            if px is not None and lo is not None:
                gap_line = f"진입존까지 {_fmt(float(lo) - float(px), dp)}"
        elif zone_key == "invalidated":
            status_label, status_cls = "무효화", "fl-cut"
    elif strategy == "volatility_breakout":
        entry_kind = "breakout"
        mode = "돌파"
        params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
        target = _breakout_target(str(position.get("symbol") or ""), market, params)
        if target is not None:
            entry_line = f"돌파선 {_fmt(target, dp)}"
            entry_rows.append(_armed_row("돌파선", _fmt(target, dp)))
            if px is not None:
                gap = px - target
                gap_pct = gap / target * 100 if target else 0
                gap_line = f"{_fmt(gap, dp)} ({gap_pct:+.1f}%)"
                if px >= target:
                    status_label, status_cls = "돌파 충족", "fl-ok"
                else:
                    status_label = "돌파 대기"
        else:
            entry_line = "돌파선(일봉 캐시 없음)"
            entry_rows.append(_armed_row("돌파선", "캐시 없음"))
    else:
        mode = _STRATEGY_MODE_KO.get(strategy, "전략 신호")
        dos = dossier if isinstance(dossier, dict) else None
        if dos and dos.get("entry_low") is not None and dos.get("entry_high") is not None:
            entry_kind = "zone"
            lo, hi = dos.get("entry_low"), dos.get("entry_high")
            inv, tgt = dos.get("invalidation"), dos.get("target")
            entry_line = f"도시에 존 {_fmt(lo, dp)}~{_fmt(hi, dp)}"
            entry_rows.append(_armed_row("진입", f"{_fmt(lo, dp)} ~ {_fmt(hi, dp)}"))
            if inv is not None:
                entry_rows.append(_armed_row("무효", _fmt(inv, dp)))
            if tgt is not None:
                entry_rows.append(_armed_row("목표", _fmt(tgt, dp)))
            zone_key = zone_status(px, lo, hi, inv) if px else None
            if zone_key == "in":
                status_label, status_cls = "존 안", "fl-ok"
            elif zone_key == "above":
                status_label, mode = "존 위", "존 재진입"
            elif zone_key == "below":
                status_label = "존 아래"

    current_line = _fmt(px, dp) if px is not None else "–"
    rationale, rationale_full = _condense_armed_thesis(position.get("thesis"))
    mode_chip = "armed-chip-zone" if entry_kind == "zone" else (
        "armed-chip-breakout" if entry_kind == "breakout" else "armed-chip-signal")
    track_chip = "armed-chip-day" if horizon == "day" else (
        "armed-chip-swing" if horizon == "swing" else (
            "armed-chip-position" if horizon == "position" else "chip"))
    if source == "value" or strategy in ("value", "value_trade"):
        track_chip = "armed-chip-value"
    return {
        "track": track,
        "mode": mode,
        "entry_kind": entry_kind,
        "entry_rows": entry_rows,
        "entry_line": entry_line,
        "current_line": current_line,
        "gap_line": gap_line,
        "status_label": status_label,
        "status_cls": status_cls,
        "rationale": rationale,
        "rationale_full": rationale_full,
        "thesis_short": rationale,
        "track_chip": track_chip,
        "mode_chip": mode_chip,
        "zone": zone_key,
    }


def _armed_grid_rows(rows: list[dict]) -> str:
    if not rows:
        return ""
    parts = []
    for row in rows:
        parts.append(
            f"<div class='armed-kv'><span class=k>{escape(str(row.get('label') or ''))}</span>"
            f"<span class='mono v'>{escape(str(row.get('value') or '–'))}</span></div>")
    return "".join(parts)


_TRACK_CHIP_MAP = {"데이": "armed-chip-day", "스윙": "armed-chip-swing",
                   "장투": "armed-chip-position", "밸류": "armed-chip-value"}


def _armed_card_html(x: dict, plan: dict, names: dict) -> str:
    """진입대기 카드 1장."""
    track_parts = [p.strip() for p in str(plan.get("track") or "").split("·") if p.strip()]
    chips = []
    for tp in track_parts:
        cls = _TRACK_CHIP_MAP.get(tp, "chip")
        chips.append(f"<span class='{cls} armed-chip'>{escape(tp)}</span>")
    mode_cls = escape(str(plan.get("mode_chip") or "chip"))
    chips.append(f"<span class='{mode_cls} armed-chip'>{escape(str(plan.get('mode') or '–'))}</span>")
    st_cls = escape(str(plan.get("status_cls") or "fl-wait"))
    chips.append(f"<span class='{st_cls} armed-chip'>{escape(str(plan.get('status_label') or '–'))}</span>")

    left_rows = list(plan.get("entry_rows") or [])
    if not left_rows and plan.get("entry_line") and plan.get("entry_line") != "–":
        left_rows = [_armed_row("조건", str(plan.get("entry_line")))]
    right_rows = [_armed_row("현재", str(plan.get("current_line") or "–"))]
    gap = str(plan.get("gap_line") or "").strip()
    if gap:
        right_rows.append(_armed_row("갭", gap))

    rat = escape(str(plan.get("rationale") or "–"))
    rat_full = escape(str(plan.get("rationale_full") or ""))
    tip = f" title=\"{rat_full}\"" if rat_full and rat_full != rat else ""

    return (
        f"<div class=armed-card>"
        f"<div class=armed-hd>"
        f"<span class=armed-nm>{_pos_name(x, names)}</span>"
        f"<span class=armed-chips>{''.join(chips)}</span>"
        f"<span class='armed-ts mono'>{_fmt_ts(x.get('opened_at'))}</span>"
        f"</div>"
        f"<div class=armed-body>"
        f"<div class=armed-col>{_armed_grid_rows(left_rows)}</div>"
        f"<div class=armed-col>{_armed_grid_rows(right_rows)}</div>"
        f"</div>"
        f"<div class=armed-rationale><span class=k>근거</span>"
        f"<span class=armed-rat{tip}>{rat}</span></div>"
        f"</div>"
    )


def _armed_panel_html(d: dict) -> str:
    """진입대기 패널 — 종목별 카드."""
    names = d.get("names", {})
    px = d.get("pos_px") or {}
    dos_by_sym = {str(x.get("symbol") or ""): x for x in (d.get("dossiers") or [])}
    armed = [x for x in (d.get("positions") or []) if x.get("state") == "armed"]
    p = ["<div class=sec>진입대기</div><div class=panel>"]
    if not armed:
        p.append("<span class=muted>대기 없음.</span></div>")
        return "".join(p)
    p.append("<div class=armed-list>")
    for x in armed:
        sym = str(x.get("symbol") or "")
        plan = build_armed_plan(x, price=px.get(sym), dossier=dos_by_sym.get(sym))
        p.append(_armed_card_html(x, plan, names))
    p.append("</div></div>")
    return "".join(p)


def _after_dossier(ts, dossier: dict) -> bool:
    """이벤트/판단이 이 도씨에 생성 이후인지. created_at 없으면 True(보수적으로 표시)."""
    try:
        created = float(dossier.get("created_at"))
    except (TypeError, ValueError):
        return True
    try:
        return float(ts) >= created
    except (TypeError, ValueError):
        return False


def build_dossier_flow(dossier: dict, *, price=None, position: dict | None = None,
                       last_exec: dict | None = None,
                       last_buy: dict | None = None) -> dict:
    """도씨에 이후 매수 플로우 요약. {key, cls, label, detail, zone}.

    우선순위: 보유 → 진입대기 → (도씨에 이후) cycle 집행결과 → BUY 판단 → 존 위치 → 스탠스.
    """
    d = dossier if isinstance(dossier, dict) else {}
    stance = _dossier_stance(d)
    zone = zone_status(price, d.get("entry_low"), d.get("entry_high"),
                       d.get("invalidation"))
    pos = position if isinstance(position, dict) else None
    if pos and pos.get("state") == "open":
        return {"key": "holding", "cls": "fl-ok", "label": "보유 중",
                "detail": "도씨에 계획으로 진입한 포지션(또는 동기화 보유).", "zone": zone}
    if pos and pos.get("state") == "armed":
        return {"key": "armed", "cls": "fl-wait", "label": "진입대기",
                "detail": "존 재진입·데이트레 대기 등록됨. 감시 루프가 체결을 잡는다.",
                "zone": zone}

    ex = last_exec if isinstance(last_exec, dict) else None
    if ex and _after_dossier(ex.get("ts"), d):
        st = str(ex.get("status") or "")
        cls, lab = _EXEC_FLOW.get(st, ("fl-mute", st or "집행 기록"))
        detail = str(ex.get("reason") or "").strip() or lab
        return {"key": st or "exec", "cls": cls, "label": lab, "detail": detail, "zone": zone}

    buy = last_buy if isinstance(last_buy, dict) else None
    if buy and _after_dossier(buy.get("ts"), d):
        vd = str(buy.get("verdict") or "").lower()
        if vd == "vetoed":
            detail = str(buy.get("thesis") or "").strip() or "검증기가 매수 제안을 거부."
            return {"key": "vetoed", "cls": "fl-cut", "label": "매수 제안 → 검증 거부",
                    "detail": detail, "zone": zone}
        if vd == "approved":
            return {"key": "buy_approved", "cls": "fl-wait", "label": "매수 승인 · 집행 대기/진행",
                    "detail": str(buy.get("thesis") or "").strip() or "검증 통과.",
                    "zone": zone}
        return {"key": "buy_proposed", "cls": "fl-wait", "label": "매수 제안 있음",
                "detail": str(buy.get("thesis") or "").strip() or vd or "BUY 기록.",
                "zone": zone}

    if stance == "bullish" and zone == "above":
        return {"key": "zone_above", "cls": "fl-skip", "label": "진입존 위 · 추격 매수 안 함",
                "detail": "현재가가 진입존 상단을 넘김. 존 재진입 전엔 시장가 추격을 하지 않는다.",
                "zone": zone}
    if stance == "bullish" and zone == "below":
        return {"key": "zone_below", "cls": "fl-wait", "label": "진입존 아래 · 회복 대기",
                "detail": "현재가가 진입존 하단 아래. 존 회복 시에만 진입 후보.",
                "zone": zone}
    if stance == "bullish" and zone == "invalidated":
        return {"key": "zone_inval", "cls": "fl-cut", "label": "무효화가 하회 · 계획 깨짐",
                "detail": "현재가가 무효화가 아래 — 이 도씨에로는 신규 매수하지 않는다.",
                "zone": zone}
    if stance == "bullish" and zone == "in":
        return {"key": "zone_in", "cls": "fl-ready", "label": "진입존 안 · 아직 매수 플로우 없음",
                "detail": "가격은 계획 구간 안이지만, 이 도씨에 이후 BUY 집행 기록이 없다.",
                "zone": zone}
    if stance == "bearish":
        return {"key": "bear_plan", "cls": "fl-mute", "label": "약세 계획 · 신규매수 비대상",
                "detail": "약세 스탠스 — 스윙/장투 신규매수 게이트 대상이 아님.", "zone": zone}
    if stance == "neutral":
        return {"key": "neutral_plan", "cls": "fl-mute", "label": "관망 계획",
                "detail": "중립 스탠스 — 매수 근거로 쓰지 않음.", "zone": zone}
    return {"key": "idle", "cls": "fl-mute", "label": "아직 매수 플로우 없음",
            "detail": "도씨에만 있고 BUY 제안·집행 기록이 없다.", "zone": zone}


def index_latest_exec(cycle_events: list) -> dict:
    """cycle 이벤트(최신순)의 executed[] 를 symbol → {status,reason,ts} 로 접는다."""
    out: dict = {}
    for ev in cycle_events or []:
        if not isinstance(ev, dict):
            continue
        try:
            ts = float(ev.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        pl = ev.get("payload")
        if isinstance(pl, str):
            try:
                pl = json.loads(pl) if pl else {}
            except (ValueError, TypeError):
                pl = {}
        if not isinstance(pl, dict):
            pl = {}
        for e in pl.get("executed") or []:
            if not isinstance(e, dict):
                continue
            sym = e.get("symbol")
            if not sym or sym in out:
                continue
            out[str(sym)] = {"status": e.get("status"), "reason": e.get("reason"),
                             "action": e.get("action"), "ts": ts}
    return out


def index_latest_by_symbol(rows: list, *, ts_key: str = "ts") -> dict:
    """이미 최신순인 행 리스트를 symbol → 첫 행으로."""
    out: dict = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        sym = r.get("symbol")
        if sym and sym not in out:
            out[str(sym)] = r
    return out


def _fair_band(e: dict) -> tuple:
    """워치리스트 항목의 절대 적정가 밴드(스캔 시점가 × (1+pct/100)).

    src.agents.value_trade.fair_price_low/high 와 같은 식(대시보드는 외부 호출 없이 계산).
    """
    try:
        base = float((e.get("metrics") or {}).get("price") or 0)
    except (TypeError, ValueError, AttributeError):
        return None, None
    if base <= 0:
        return None, None
    out = []
    for k in ("fair_low_pct", "fair_high_pct"):
        pct = e.get(k)
        try:
            out.append(round(base * (1 + float(pct) / 100.0), 2) if pct is not None else None)
        except (TypeError, ValueError):
            out.append(None)
    return out[0], out[1]


def _read_value_cfg() -> dict:
    """config 의 밸류 트랙 파라미터(슬리브·시간손절·시장) + 슬리브 계산에 필요한 risk 값.

    슬리브 예산은 뇌 사용량에 반응하는 동적 값이라(src.agents.value_trade.compute_sleeve)
    capital 뿐 아니라 max_gross_exposure·exposure_base 까지 필요하다.
    """
    out = {"time_stop_days": 120,
           "markets": ["KR", "US"], "capital": {}, "tranches": [1.0],
           "max_gross_exposure": None, "exposure_base": "capital"}
    try:
        import yaml
        raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        v = raw.get("value_trade", {}) or {}
        out["time_stop_days"] = int(v.get("time_stop_days", 120))
        out["markets"] = list(v.get("markets", ["KR", "US"]))
        out["tranches"] = list(v.get("tranches", [1.0]))
        rk = raw.get("risk", {}) or {}
        out["capital"] = dict(rk.get("capital", {}) or {})
        gross = rk.get("max_gross_exposure")
        out["max_gross_exposure"] = float(gross) if gross is not None else None
        out["exposure_base"] = str(rk.get("exposure_base", "capital")).lower()
    except Exception:
        pass
    return out


def _read_value_watchlist(limit: int = 15) -> list[dict]:
    """저평가 워치리스트 상위 N — 확신도 내림차순, 동점이면 스캔 시각(ts) 최신 우선.

    파일 없거나 깨졌으면 빈 목록.
    """
    try:
        wl = json.loads(VALUE_WATCHLIST.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return []
    if not isinstance(wl, dict):
        return []
    out = [{"symbol": s, **e} for s, e in wl.items()
           if isinstance(e, dict) and e.get("stance") == "undervalued"]
    # 확신도 우선, 같으면 최근 스캔이 위로(7월 고확신 동점에 8월 분이 가려지지 않게).
    out.sort(key=lambda c: (_conv(c.get("conviction")), _conv(c.get("ts"))),
             reverse=True)
    return out[:limit]


def _read_value_decisions(limit: int = 15) -> list[dict]:
    """밸류 결정 저널(jsonl) 최근 N행 — 제안 1건 = 1행(시각·종목·액션·승인여부).

    깨진 줄은 그 줄만 건너뛴다(대시보드는 read-only, 절대 예외를 올리지 않는다).
    """
    try:
        lines = VALUE_DECISIONS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines[-200:]:
        rec = _safe_json(line)
        if not isinstance(rec, dict):
            continue
        verd = {v.get("symbol"): v.get("approved") for v in (rec.get("verdicts") or [])
                if isinstance(v, dict)}
        for pr in (rec.get("proposals") or []):
            if not isinstance(pr, dict):
                continue
            out.append({"ts": rec.get("ts"), "symbol": pr.get("symbol"),
                        "action": pr.get("side"), "approved": verd.get(pr.get("symbol"))})
    return out[-limit:][::-1]


def _read_live_mode() -> bool:
    """라이브 여부: config broker.mode==live AND run.dry_run==false AND .env DRY_RUN!=true.
    브로커 라이브 게이트(3중 조건)와 동일. 어떤 값이든 못 읽으면 안전하게 페이퍼로 본다."""
    try:
        import yaml
        raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        mode = str((raw.get("broker", {}) or {}).get("mode", "paper")).lower()
        yaml_dry = bool((raw.get("run", {}) or {}).get("dry_run", True))
        env_dry = os.getenv("DRY_RUN", "true").lower() != "false"
        return mode == "live" and not yaml_dry and not env_dry
    except Exception:
        return False


def _read_gate_postmortem() -> dict | None:
    """data/gate_postmortem.json — 게이트 사후분석(J10). actual vs CF 직접 비교 금지."""
    path = ROOT / "data" / "gate_postmortem.json"
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _trade_stats(paper: dict | None, fx: float | None = None) -> dict | None:
    """페이퍼 저널 FIFO 매칭(레거시). 라이브에선 BUY 누락 시 0원 청산이 생겨
    성과 탭은 `_store_trade_stats` 를 쓴다. 알파·테스트용으로 유지."""
    if not paper:
        return None
    market_of = paper.get("symbol_market", {})
    lots: dict[str, deque] = defaultdict(deque)
    closed: list[dict] = []
    entries = 0
    for j in paper.get("journal", []):
        s = j["symbol"]; q = float(j["qty"]); p = float(j["price"]); f = float(j.get("fee", 0))
        if j["side"] == "BUY":
            entries += 1
            lots[s].append([q, p])
        else:  # SELL
            remain = q; realized = 0.0; cost = 0.0
            while remain > 1e-9 and lots[s]:
                lq, lp = lots[s][0]
                take = min(remain, lq)
                realized += take * (p - lp); cost += take * lp
                lq -= take; remain -= take
                if lq <= 1e-9:
                    lots[s].popleft()
                else:
                    lots[s][0][0] = lq
            matched = q - remain
            sell_fee = f * (matched / q) if q else 0.0
            net = realized - sell_fee
            closed.append({"symbol": s, "market": j.get("market") or market_of.get(s),
                           "qty": matched, "net": net, "cost": cost, "ts": j.get("ts"),
                           "ret_pct": (net / cost * 100) if cost else None})
    n = len(closed)
    wins = sum(1 for t in closed if t["net"] > 0)
    rbm = paper.get("realized_pnl", {}); sc = paper.get("start_cash", {})
    realized_krw = seed_krw = ret_total = None
    has_us = any(m == "US" for m in rbm) or any(m == "US" for m in sc)
    fx_ok = fx is not None and float(fx) > 0
    if has_us and not fx_ok:
        pass
    elif fx_ok or not has_us:
        fx_v = float(fx) if fx_ok else 1.0
        realized_krw = sum(v * (fx_v if m == "US" else 1) for m, v in rbm.items())
        seed_krw = sum(v * (fx_v if m == "US" else 1) for m, v in sc.items())
        ret_total = (realized_krw / seed_krw * 100) if seed_krw else None
    return {
        "closed": closed, "n": n, "wins": wins, "losses": n - wins, "entries": entries,
        "win_rate": (wins / n) if n else None,
        "realized_by_market": rbm, "start_cash": sc,
        "realized_krw": realized_krw, "seed_krw": seed_krw, "ret_total": ret_total, "fx": fx,
    }


def _store_trade_stats(closed_pos: list[dict] | None, *,
                       paper: dict | None = None,
                       open_positions: list[dict] | None = None,
                       fx: float | None = None) -> dict:
    """store 청산 포지션 기준 성과 — 거래별 실현손익·승률·합계.

    paper 저널 FIFO 는 라이브에서 BUY 미기록 시 net=0 고아 SELL 이 생긴다.
    원금대비 수익률만 start_cash(페이퍼 미러)를 쓴다.
    """
    closed_rows: list[dict] = []
    realized_by_m: dict[str, float] = defaultdict(float)
    for c in closed_pos or []:
        try:
            pnl = float(c["pnl"]) if c.get("pnl") is not None else None
        except (TypeError, ValueError):
            pnl = None
        if pnl is None:
            continue
        try:
            qty = float(c.get("qty") or 0)
            avg = float(c.get("avg_price") or 0)
        except (TypeError, ValueError):
            qty, avg = 0.0, 0.0
        cost = qty * avg
        mk = str(c.get("market") or "KR")
        realized_by_m[mk] += pnl
        try:
            exit_px = float(c["exit_price"]) if c.get("exit_price") is not None else None
        except (TypeError, ValueError):
            exit_px = None
        closed_rows.append({
            "symbol": c.get("symbol"),
            "market": mk,
            "qty": qty,
            "avg_price": avg if avg > 0 else None,
            "exit_price": exit_px,
            "net": pnl,
            "cost": cost,
            "ts": c.get("closed_at"),
            "ret_pct": (pnl / cost * 100) if cost > 0 else None,
            "strategy": c.get("strategy"),
            "exit_reason": refine_exit_reason(c.get("exit_reason"), c.get("meta")),
            "name": c.get("name"),
        })
    # 표시는 오래된→최신(테이블에서 reversed 로 최신 우선이던 기존과 맞춤)
    closed_rows.sort(key=lambda r: float(r["ts"] or 0))
    n = len(closed_rows)
    wins = sum(1 for r in closed_rows if r["net"] > 0)
    open_n = sum(1 for x in (open_positions or [])
                 if x.get("state") == "open" and float(x.get("qty") or 0) > 0)
    sc = (paper or {}).get("start_cash") or {}
    realized_krw = seed_krw = ret_total = None
    has_us = any(m == "US" for m in realized_by_m) or any(m == "US" for m in sc)
    fx_ok = fx is not None and float(fx) > 0
    if has_us and not fx_ok:
        pass  # portfolio_books 와 동일 — US+FX 없으면 합산/수익률 거부
    else:
        fx_v = float(fx) if fx_ok else 1.0
        realized_krw = sum(v * (fx_v if m == "US" else 1.0) for m, v in realized_by_m.items())
        if sc:
            seed_krw = sum(float(v or 0) * (fx_v if m == "US" else 1.0) for m, v in sc.items())
            ret_total = (realized_krw / seed_krw * 100) if seed_krw else None
    return {
        "closed": closed_rows, "n": n, "wins": wins, "losses": n - wins,
        "entries": n + open_n,
        "win_rate": (wins / n) if n else None,
        "realized_by_market": dict(realized_by_m), "start_cash": sc,
        "realized_krw": realized_krw, "seed_krw": seed_krw, "ret_total": ret_total, "fx": fx,
        "source": "store",
    }


def _bench_history(market: str):
    """벤치마크 지수 일봉(30분 TTL). 네트워크 실패 시 디스크 캐시→기존 값→None 순 폴백."""
    now = time.time()
    hit = _bench_cache.get(market)
    if hit and now - hit[0] < _BENCH_TTL:
        return hit[1]
    from src.datasources.history import fetch_history
    sym = BENCH[market][0]
    df = None
    try:
        df = fetch_history(sym, interval="1d", range_="1y", market=market, refresh=True)
    except Exception:
        try:
            df = fetch_history(sym, interval="1d", range_="1y", market=market)
        except Exception:
            df = hit[1] if hit else None
    if df is not None and len(df):
        _bench_cache[market] = (now, df)
        return df
    return hit[1] if hit else None


def _bench_ret_pct(df, since_dt: datetime) -> float | None:
    """since_dt 시점(직전 종가) 대비 지수 최근 종가 수익률(%). 데이터 없으면 None."""
    if df is None or not len(df):
        return None
    try:
        import pandas as pd
        t = pd.to_datetime(df["time"])
        if t.dt.tz is not None:
            t = t.dt.tz_localize(None)
        base = df.loc[t <= pd.Timestamp(since_dt.replace(tzinfo=None)), "close"]
        start = float(base.iloc[-1]) if len(base) else float(df["close"].iloc[0])
        last = float(df["close"].iloc[-1])
        return (last / start - 1) * 100 if start else None
    except Exception:
        return None


def _alpha_rows(paper: dict | None, latest_px: dict,
                bench_fn=_bench_history) -> list[dict]:
    """시장별 [포트폴리오 평가수익률 vs 지수 B&H → 알파]. 거래 없던 시장은 제외.

    포트 수익률 = (현금+보유평가) / 시작현금 - 1 (평가 기준, 미실현 포함).
    지수 수익률 = 첫 체결일 이후 벤치마크 B&H. 알파 = 포트 - 지수.
    """
    if not paper or not paper.get("journal"):
        return []
    first_ts: dict[str, datetime] = {}
    for j in paper["journal"]:
        m = j.get("market")
        try:
            dt = datetime.fromisoformat(str(j["ts"]))
            dt = dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
        except (ValueError, TypeError, KeyError):
            continue
        if m and (m not in first_ts or dt < first_ts[m]):
            first_ts[m] = dt
    market_of = paper.get("symbol_market", {})
    rows = []
    for m, since in sorted(first_ts.items()):
        start_cash = float((paper.get("start_cash") or {}).get(m, 0) or 0)
        if start_cash <= 0:
            continue
        equity = float((paper.get("cash") or {}).get(m, 0) or 0)
        for sym, p in (paper.get("positions") or {}).items():
            if market_of.get(sym) != m:
                continue
            px = latest_px.get(sym) or p.get("avg_price") or 0
            equity += float(p.get("qty", 0)) * float(px)
        port_ret = (equity / start_cash - 1) * 100
        bench_ret = _bench_ret_pct(bench_fn(m), since) if m in BENCH else None
        rows.append({
            "market": m, "since": since.strftime("%m-%d"),
            "port_ret": port_ret, "bench": BENCH.get(m, ("?", "?"))[1],
            "bench_ret": bench_ret,
            "alpha": (port_ret - bench_ret) if bench_ret is not None else None,
        })
    return rows


def _parse_jts(ts) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts))
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    except (ValueError, TypeError):
        return None


def _hist_closes(symbol: str, market: str = "KR", *,
                 refresh: bool = False,
                 max_age_hours: float | None = None) -> dict[str, float]:
    """일봉 종가 {YYYY-MM-DD: close}. 실패 시 빈 dict.

    refresh/max_age_hours 는 fetch_history 에 그대로 전달 — 벤치(S&P)처럼
    캐시가 낡으면 차트가 평평해지는 것을 막는다.
    """
    try:
        from src.datasources.history import fetch_history
        df = fetch_history(symbol, interval="1d", range_="1y", market=market,
                           refresh=refresh, max_age_hours=max_age_hours)
    except Exception:
        return {}
    if df is None or not len(df):
        return {}
    out: dict[str, float] = {}
    for _, row in df.iterrows():
        try:
            t = row["time"]
            d = t.strftime("%Y-%m-%d") if hasattr(t, "strftime") else str(t)[:10]
            out[d] = float(row["close"])
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _journal_fills(paper: dict, store_rows: list | None = None,
                   markets: tuple[str, ...] = ("KR", "US")) -> list[dict]:
    """시장별 체결 타임라인. 저널 누락 보유는 store 진입시각·평단으로 보강."""
    fills = []
    allowed = {str(m).upper() for m in markets}
    symbol_market = paper.get("symbol_market") or {}
    for j in paper.get("journal") or []:
        market = str(j.get("market") or symbol_market.get(str(j.get("symbol"))) or "KR").upper()
        if market not in allowed:
            continue
        dt = _parse_jts(j.get("ts"))
        if not dt:
            continue
        fills.append({
            "dt": dt, "symbol": str(j["symbol"]), "market": market, "side": j["side"],
            "qty": float(j["qty"]), "price": float(j["price"]),
            "fee": float(j.get("fee") or 0),
        })
    seen = {(f["market"], f["symbol"]) for f in fills if f["side"] == "BUY"}
    # 저널에 매수가 없는 현재 보유 → store 평단·진입시각으로 보강
    paper_pos = paper.get("positions") or {}
    for row in store_rows or []:
        market = str(row.get("market") or symbol_market.get(str(row.get("symbol"))) or "KR").upper()
        if market not in allowed:
            continue
        if row.get("state") != "open":
            continue
        sym = str(row.get("symbol") or "")
        if not sym or (market, sym) in seen or sym not in paper_pos:
            continue
        qty = float((paper_pos.get(sym) or {}).get("qty") or row.get("qty") or 0)
        px = float((paper_pos.get(sym) or {}).get("avg_price") or row.get("avg_price") or 0)
        if qty <= 0 or px <= 0:
            continue
        dt = None
        oa = row.get("opened_at")
        if isinstance(oa, (int, float)) and oa > 0:
            dt = datetime.fromtimestamp(float(oa))
        if dt is None and paper.get("journal"):
            dt = _parse_jts(paper["journal"][0].get("ts"))
        if dt is None:
            continue
        fills.append({"dt": dt, "symbol": sym, "market": market, "side": "BUY", "qty": qty,
                      "price": px, "fee": 0.0})
        seen.add((market, sym))
    fills.sort(key=lambda f: f["dt"])
    return fills


def _kr_journal_fills(paper: dict, store_rows: list | None = None) -> list[dict]:
    """하위 호환용 KR 체결 타임라인."""
    return _journal_fills(paper, store_rows, markets=("KR",))


def _equity_vs_kospi(paper: dict | None, snap: dict | None,
                     store_rows: list | None = None,
                     latest_px: dict | None = None) -> dict | None:
    """KR+US 통산 평가수익률 vs 코스피(+S&P) 누적 수익률 시계열.

    반환: {dates, port, bench, bench2?, port_now, bench_now, bench2_now?,
           alpha_now, since, bench_name, bench2_name?}
    US 원장과 원금은 현재 USDKRW 로 정규화한다(환율 손익 제외). 포인트는 일별(%).
    """
    now = time.time()
    hit = _chart_cache.get("KR")
    # 스냅샷 ts 가 바뀌면 캐시 무효 — 당일 평가 반영
    snap_ts = float((snap or {}).get("ts") or 0)
    if hit and now - hit[0] < _CHART_TTL and hit[1].get("snap_ts") == snap_ts:
        return hit[1]

    if not paper:
        return None
    starts = paper.get("start_cash") or {}
    start_kr = float(starts.get("KR") or 0)
    start_us = float(starts.get("US") or 0)
    fx_blob = (snap or {}).get("fx") or {}
    fx_rate = float(fx_blob.get("USDKRW") or 0) if isinstance(fx_blob, dict) else 0.0
    if start_us > 0 and fx_rate <= 0:
        return None
    start_cash = start_kr + start_us * fx_rate
    if start_cash <= 0:
        return None
    fills = _journal_fills(paper, store_rows)
    if not fills and not (paper.get("positions") or {}):
        return None

    # 심볼별 일봉
    symbol_market = paper.get("symbol_market") or {}
    sym_markets = {(f["symbol"], f["market"]) for f in fills}
    for sym in (paper.get("positions") or {}):
        sym_markets.add((str(sym), str(symbol_market.get(sym) or "KR").upper()))
    closes = {(s, m): _hist_closes(s, m, max_age_hours=24) for s, m in sym_markets}
    bsym, bname = BENCH["KR"]
    bcloses = _hist_closes(bsym, "KR", max_age_hours=24)
    if not bcloses:
        return None
    # S&P(SPY) — KR 캘린더에 ffill 정렬. 캐시가 since 이전이면 강제 갱신
    # (낡은 SPY면 전 구간 동일 종가 → 수익률 0% 평평선).
    usym, uname = BENCH.get("US", ("SPY", "S&P500"))
    ucloses = _hist_closes(usym, "US", max_age_hours=24)
    first_dt = fills[0]["dt"] if fills else datetime.now()
    since = first_dt.strftime("%Y-%m-%d")
    if ucloses:
        last_u = max(ucloses)
        if last_u < since:
            ucloses = _hist_closes(usym, "US", refresh=True)
    if not ucloses or (ucloses and max(ucloses) < since):
        # SPY 실패 시 ^GSPC 폴백
        ucloses = _hist_closes("^GSPC", "US", refresh=True)
        if ucloses and max(ucloses) >= since:
            uname = "S&P500"
            usym = "^GSPC"
    # 벤치 캘린더 중 since 이후
    days = sorted(d for d in bcloses if d >= since)
    if not days:
        return None

    def _px(sym: str, market: str, day: str, holdings_px: dict) -> float | None:
        c = closes.get((sym, market)) or {}
        if day in c:
            return c[day]
        # ffill: day 이전 마지막 종가
        prev = [c[d] for d in sorted(c) if d <= day]
        if prev:
            return prev[-1]
        return holdings_px.get((market, sym))

    def _ffill_close(closes_map: dict[str, float], day: str) -> float | None:
        if not closes_map:
            return None
        if day in closes_map:
            return closes_map[day]
        prev = [closes_map[d] for d in sorted(closes_map) if d <= day]
        return prev[-1] if prev else None

    cash = {"KR": start_kr, "US": start_us}
    hold: dict[tuple[str, str], float] = {}
    hold_px: dict[tuple[str, str], float] = {}
    fi = 0
    dates: list[str] = []
    port: list[float] = []
    bench: list[float] = []
    bench2: list[float] = []
    b0 = None
    u0 = None
    have_spy = bool(ucloses)

    for day in days:
        # 당일 체결 반영(그날 종가 평가 전에)
        while fi < len(fills) and fills[fi]["dt"].strftime("%Y-%m-%d") <= day:
            f = fills[fi]; fi += 1
            q, px, fee, market = f["qty"], f["price"], f["fee"], f["market"]
            key = (market, f["symbol"])
            if f["side"] == "BUY":
                cash[market] = cash.get(market, 0.0) - q * px - fee
                hold[key] = hold.get(key, 0.0) + q
                hold_px[key] = px
            else:
                take = min(q, hold.get(key, 0.0))
                cash[market] = cash.get(market, 0.0) + take * px - fee
                hold[key] = hold.get(key, 0.0) - take
                if hold.get(key, 0) <= 1e-9:
                    hold.pop(key, None)
        eq_by_market = dict(cash)
        for (market, s), q in hold.items():
            px = _px(s, market, day, hold_px)
            if px is None:
                px = hold_px.get((market, s), 0)
            eq_by_market[market] = eq_by_market.get(market, 0.0) + q * float(px)
        eq = eq_by_market.get("KR", 0.0) + eq_by_market.get("US", 0.0) * fx_rate
        pret = (eq / start_cash - 1.0) * 100.0
        bc = bcloses.get(day)
        if bc is None:
            continue
        if b0 is None:
            b0 = bc
        Bret = (bc / b0 - 1.0) * 100.0
        dates.append(day)
        port.append(pret)
        bench.append(Bret)
        if have_spy:
            uc = _ffill_close(ucloses, day)
            if uc is not None:
                if u0 is None:
                    u0 = uc
                bench2.append((uc / u0 - 1.0) * 100.0)
            elif bench2:
                bench2.append(bench2[-1])
            else:
                # S&P 아직 시작 전 — 0으로 맞춤(축 정렬)
                bench2.append(0.0)

    # 오늘 실계좌 스냅샷으로 종점 보정(저널 누락·미실현 반영)
    if snap and dates:
        try:
            live_eq = (float(((snap.get("totals") or {}).get("equity_krw") or 0)))
            if live_eq <= 0:
                live_eq = (
                    float((snap.get("cash") or {}).get("KR") or 0)
                    + float((snap.get("market_value") or {}).get("KR") or 0)
                    + (float((snap.get("cash") or {}).get("US") or 0)
                       + float((snap.get("market_value") or {}).get("US") or 0)) * fx_rate
                )
            if live_eq > 0:
                today = datetime.now().strftime("%Y-%m-%d")
                live_ret = (live_eq / start_cash - 1.0) * 100.0
                if dates[-1] == today:
                    port[-1] = live_ret
                else:
                    # 장중: 벤치는 전일 종가 유지, 포트만 오늘 점 추가
                    dates.append(today)
                    port.append(live_ret)
                    bench.append(bench[-1])
                    if bench2:
                        bench2.append(bench2[-1])
        except (TypeError, ValueError):
            pass
    # latest_px 로도 종점 보강(스냅 없을 때)
    elif latest_px and dates:
        eq_by_market = {
            "KR": float((paper.get("cash") or {}).get("KR") or 0),
            "US": float((paper.get("cash") or {}).get("US") or 0),
        }
        for s, p in (paper.get("positions") or {}).items():
            px = latest_px.get(s) or p.get("avg_price") or 0
            market = str(symbol_market.get(s) or "KR").upper()
            eq_by_market[market] = (
                eq_by_market.get(market, 0.0)
                + float(p.get("qty") or 0) * float(px)
            )
        eq = eq_by_market.get("KR", 0.0) + eq_by_market.get("US", 0.0) * fx_rate
        port[-1] = (eq / start_cash - 1.0) * 100.0

    if len(dates) < 2:
        return None
    # bench2 길이 어긋나면 버림(부분 실패)
    if bench2 and len(bench2) != len(dates):
        bench2 = []
    payload = {
        "dates": dates, "port": port, "bench": bench,
        "port_now": port[-1], "bench_now": bench[-1],
        "alpha_now": port[-1] - bench[-1],
        "since": since, "bench_name": bname, "snap_ts": snap_ts,
        "portfolio_name": "Argus 통산", "fx_note": "현재환율 고정 환산",
    }
    if bench2:
        payload["bench2"] = bench2
        payload["bench2_now"] = bench2[-1]
        payload["bench2_name"] = uname
        payload["alpha2_now"] = port[-1] - bench2[-1]
    _chart_cache["KR"] = (now, payload)
    return payload


def _ret_chart_svg(series: dict, w: int = 960, h: int = 240) -> str:
    """수익률(%) 다중선 SVG — Argus vs 코스피(+S&P). 컨테이너 가로 풀폭."""
    dates = series.get("dates") or []
    port = series.get("port") or []
    bench = series.get("bench") or []
    bench2 = series.get("bench2") or []
    if len(dates) < 2 or len(port) != len(dates) or len(bench) != len(dates):
        return ""
    if bench2 and len(bench2) != len(dates):
        bench2 = []
    pad_l, pad_r, pad_t, pad_b = 48.0, 8.0, 16.0, 28.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    vals = list(port) + list(bench) + list(bench2) + [0.0]
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-6:
        hi, lo = hi + 1.0, lo - 1.0
    margin = (hi - lo) * 0.08
    lo -= margin; hi += margin

    def _x(i: int) -> float:
        return pad_l + i * plot_w / (len(dates) - 1)

    def _y(v: float) -> float:
        return pad_t + (hi - v) / (hi - lo) * plot_h

    def _poly(arr, color: str, width: str = "2") -> str:
        pts = " ".join(f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(arr))
        return (f"<polyline fill=none stroke='{color}' stroke-width='{width}' "
                f"stroke-linejoin=round points='{pts}'/>")

    # 0% 기준선
    y0 = _y(0.0)
    grid = []
    for t in (lo, 0.0, hi):
        if t == 0.0 or abs(t - lo) < 1e-9 or abs(t - hi) < 1e-9:
            yy = _y(t)
            grid.append(f"<line x1='{pad_l}' y1='{yy:.1f}' x2='{w-pad_r}' y2='{yy:.1f}' "
                        f"stroke='#2a3344' stroke-dasharray='{'3 3' if abs(t)>1e-9 else '0'}'/>")
            grid.append(f"<text x='{pad_l-6}' y='{yy+3:.1f}' text-anchor='end' "
                        f"fill='#8b94a3' font-size='10'>{t:+.1f}%</text>")

    # x 라벨: 첫·중간·끝
    xlab = [0, len(dates) // 2, len(dates) - 1]
    labs = []
    for i in xlab:
        labs.append(f"<text x='{_x(i):.1f}' y='{h-8}' text-anchor='middle' "
                    f"fill='#8b94a3' font-size='10'>{escape(dates[i][5:])}</text>")

    pcol, bcol, ucol = "#5aa9ff", "#ffb454", "#7ee787"
    hover_dots = (
        f"<circle class='bc-dot bc-dot-port' r='4' fill='{pcol}' stroke='#0b0e14' "
        f"stroke-width='1.5' visibility='hidden'/>"
        f"<circle class='bc-dot bc-dot-bench' r='4' fill='{bcol}' stroke='#0b0e14' "
        f"stroke-width='1.5' visibility='hidden'/>"
    )
    if bench2:
        hover_dots += (
            f"<circle class='bc-dot bc-dot-bench2' r='4' fill='{ucol}' stroke='#0b0e14' "
            f"stroke-width='1.5' visibility='hidden'/>"
        )
    hover = (
        f"<g class=bc-hover-layer>"
        f"<line class=bc-vline x1='0' y1='{pad_t:.1f}' x2='0' y2='{pad_t + plot_h:.1f}' "
        f"stroke='#5a6373' stroke-width='1' stroke-dasharray='4 3' visibility='hidden'/>"
        f"{hover_dots}"
        f"<rect class=bc-overlay x='{pad_l:.1f}' y='{pad_t:.1f}' width='{plot_w:.1f}' "
        f"height='{plot_h:.1f}' fill='transparent' cursor='crosshair'/>"
        f"</g>"
    )
    lines = _poly(bench, bcol)
    if bench2:
        lines += _poly(bench2, ucol, "1.75")
    lines += _poly(port, pcol)
    ends = (
        f"<circle cx='{_x(len(dates)-1):.1f}' cy='{_y(port[-1]):.1f}' r='3' fill='{pcol}'/>"
        f"<circle cx='{_x(len(dates)-1):.1f}' cy='{_y(bench[-1]):.1f}' r='3' fill='{bcol}'/>"
    )
    if bench2:
        ends += (
            f"<circle cx='{_x(len(dates)-1):.1f}' cy='{_y(bench2[-1]):.1f}' "
            f"r='3' fill='{ucol}'/>"
        )
    return (
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}' "
        f"preserveAspectRatio='none' style='display:block;width:100%;max-width:none'>"
        f"<rect x='{pad_l}' y='{pad_t}' width='{plot_w}' height='{plot_h}' "
        f"fill='#0d1320' stroke='#1c2433'/>"
        f"{''.join(grid)}"
        f"<line x1='{pad_l}' y1='{y0:.1f}' x2='{w-pad_r}' y2='{y0:.1f}' "
        f"stroke='#3a4558' stroke-width='1'/>"
        f"{lines}{ends}"
        f"{''.join(labs)}"
        f"{hover}"
        f"</svg>"
    )


def _bench_chart_points(series: dict, w: int = 960, h: int = 240) -> list[dict]:
    """툴팁용 날짜별 좌표·수익률."""
    dates = series.get("dates") or []
    port = series.get("port") or []
    bench = series.get("bench") or []
    bench2 = series.get("bench2") or []
    if len(dates) < 2:
        return []
    if bench2 and len(bench2) != len(dates):
        bench2 = []
    pad_l, pad_r, pad_t, pad_b = 48.0, 8.0, 16.0, 28.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    vals = list(port) + list(bench) + list(bench2) + [0.0]
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-6:
        hi, lo = hi + 1.0, lo - 1.0
    margin = (hi - lo) * 0.08
    lo -= margin
    hi += margin

    def _x(i: int) -> float:
        return pad_l + i * plot_w / (len(dates) - 1)

    def _y(v: float) -> float:
        return pad_t + (hi - v) / (hi - lo) * plot_h

    out = []
    for i, d in enumerate(dates):
        pv, bv = float(port[i]), float(bench[i])
        row = {
            "date": d, "port": pv, "bench": bv, "alpha": pv - bv,
            "x": round(_x(i), 1), "yp": round(_y(pv), 1), "yb": round(_y(bv), 1),
        }
        if bench2:
            uv = float(bench2[i])
            row["bench2"] = uv
            row["alpha2"] = pv - uv
            row["yb2"] = round(_y(uv), 1)
        out.append(row)
    return out


def _latest_prices(cur, symbols: list[str]) -> dict:
    """종목의 최신 스냅샷 가격(감시 루프가 매 틱 기록 → 장중엔 사실상 실시간)."""
    out = {}
    for s in symbols:
        r = cur.execute("select price from snapshots where symbol=? and price is not null"
                        " order by ts desc limit 1", (s,)).fetchone()
        if r:
            out[s] = r["price"]
    return out


def _gather() -> dict:
    now = time.time()
    cut = now - WINDOW_SEC
    tsess = _load_trading_sessions()
    kr_tradable = is_tradable("KR", tsess.get("KR"))
    us_tradable = is_tradable("US", tsess.get("US"))
    data: dict = {"now": now, "kr_session": current_session("KR"),
                  "us_session": current_session("US"),
                  "kr_tradable": kr_tradable, "us_tradable": us_tradable,
                  "expects_polling": kr_tradable or us_tradable,
                  "trading_sessions": tsess}
    data["deposits"] = load_deposits()
    hb = _read_heartbeat()
    data["hb"] = hb
    data["hb_age"] = (now - hb["ts"]) if hb else None
    data["alert"] = _read_alert()
    # 프로세스/데몬 정보(시스템 탭)
    pid = _read_pidfile()
    data["pid"] = pid
    data["pid_alive"] = _pid_alive(pid) if pid else False

    con = _ro_conn()
    if con is None:
        data["db"] = False
        return data
    data["db"] = True
    cur = con.cursor()
    tally: dict[str, int] = {}
    for r in cur.execute("select kind, count(*) n from events where ts>? group by kind", (cut,)):
        tally[r["kind"]] = r["n"]
    data["tally"] = tally
    data["events"] = [dict(r) for r in cur.execute(
        "select ts,kind,symbol,payload from events order by ts desc limit 30")]
    row = cur.execute("select ts,payload from events where kind='cycle' order by ts desc limit 1").fetchone()
    data["last_cycle"] = (row["ts"], _safe_json(row["payload"])) if row else None
    bd = cur.execute("select ts,payload from events where kind='brain_done' order by ts desc limit 1").fetchone()
    data["last_brain_done"] = bd["ts"] if bd else None
    data["brain_summary"] = _safe_json(bd["payload"]).get("summary") if bd else None
    # 뇌 가용성(연속 실패) — 세션 한도 등으로 루프(하트비트)는 멀쩡한데 판단만 멈추는
    # '무음 실패'를 보이게 한다. 워치독은 하트비트만 보므로 이 상태를 못 잡는다.
    health: dict = {}
    for pref in ("brain", "value"):
        hr = cur.execute("select ts,payload from events where kind=? "
                         "order by ts desc limit 1", (f"{pref}_health",)).fetchone()
        if hr:
            health[pref] = dict(_safe_json(hr["payload"]) or {}, ts=hr["ts"])
    data["brain_health"] = health
    # 영속 뇌 모드(회로차단/브릿지) — health 이벤트보다 SSOT.
    try:
        from src.engine.brain_mode import load_mode
        from src.agents.llm import is_bridge_armed
        from src.ops_playbook import actions_for
        from src.ops_budget import budget_gauge
        bm = load_mode(_paths.resolve("brain_mode", configured="data/brain_mode.json"))
        data["brain_mode"] = bm.get("mode", "ok")
        data["brain_mode_state"] = bm
        # 라이브 armed (mode 파일의 bridge_armed 스냅샷보다 heartbeat 실측 우선)
        inbox_cfg = "data/llm_inbox"
        max_age = 90.0
        raw: dict = {}
        try:
            import yaml
            raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
            cb = ((raw.get("agents") or {}).get("cursor_bridge") or {})
            inbox_cfg = str(cb.get("inbox_dir") or inbox_cfg)
            max_age = float(cb.get("armed_max_age_sec", 90) or 90)
        except Exception:
            raw = {}
        inbox = _paths.resolve("inbox", configured=inbox_cfg)
        armed_now = is_bridge_armed(inbox, max_age_sec=max_age)
        data["bridge_armed"] = armed_now
        base = health.get("brain") or {"consecutive_failures": 0, "last_ok_ts": 0}
        health["brain"] = {**base, "mode": bm.get("mode"),
                           "reset_at": bm.get("reset_at"),
                           "bridge_armed": armed_now,
                           "quota_kind": bm.get("quota_kind")}
        data["brain_health"] = health
        data["budget"] = budget_gauge(
            bm, consecutive_failures=base.get("consecutive_failures"), cfg=raw)
        alert = data.get("alert") or {}
        reasons = list(alert.get("reasons") or []) if alert.get("active") else []
        if (bm.get("mode") == "bridge" and not armed_now
                and not any("미무장" in r for r in reasons)):
            reasons = reasons + [
                "브릿지 모드인데 미무장 — bridge.heartbeat 만료/없음 → circuit 위험"]
        data["ops_actions"] = actions_for(
            reasons, brain_mode=str(bm.get("mode") or "ok"))
        data["ops_reasons"] = reasons
    except Exception:
        data["brain_mode"] = "ok"
        data["bridge_armed"] = None
        data["ops_actions"] = []
        data["ops_reasons"] = []
        data["budget"] = None
    data["positions"] = [dict(r) for r in cur.execute(
        "select symbol,market,strategy,state,qty,avg_price,thesis,stop_price,target_price,"
        "opened_at,meta from positions where state not in ('closed') order by opened_at desc")]
    # 최근 판단(decisions) 5건
    data["decisions"] = [dict(r) for r in cur.execute(
        "select ts,symbol,action,conviction,verdict from decisions order by ts desc limit 5")]
    # 도시에(신선한 것만, 심볼별 최신 1건) — 표시는 강세→중립→약세, 동순위 최신순
    data["dossiers"] = sort_dossiers([dict(r) for r in cur.execute(
        "select * from dossiers d where expires_at > :now and created_at = "
        "(select max(created_at) from dossiers where symbol = d.symbol)",
        {"now": now})])
    # 리서치 탭 흐름: 최근 cycle 집행·BUY 판단(심볼별 최신 1건)
    data["research_cycles"] = [dict(r) for r in cur.execute(
        "select ts,payload from events where kind='cycle' order by ts desc limit 120")]
    data["research_buys"] = [dict(r) for r in cur.execute(
        "select ts,symbol,action,conviction,thesis,verdict,payload from decisions "
        "where action='BUY' order by ts desc limit 120")]
    # 오늘 공시(최근 24h)
    data["disclosures"] = [dict(r) for r in cur.execute(
        "select ts,symbol,payload from events where kind='disclosure' and ts>? "
        "order by ts desc", (now - DISCLOSURE_SEC,))]
    # 오늘(KST) 봇 라이브 거래: 체결(live_order)·전송실패(live_order_error)·
    # 확정거부(live_order_rejected)·매수차단(buy_blocked)
    kst_midnight = datetime.now(_KST).replace(hour=0, minute=0, second=0,
                                              microsecond=0).timestamp()
    data["live_trades"] = [dict(r) for r in cur.execute(
        "select ts,kind,symbol,payload from events where kind in "
        "('live_order','live_order_error','live_order_rejected','buy_blocked') and ts>=? "
        "order by ts desc limit 10", (kst_midnight,))]
    # 지정가·재대사·프리/애프터 실측 (오늘 KST)
    data["exec_events"] = [dict(r) for r in cur.execute(
        "select ts,kind,symbol,payload from events where kind in "
        "('live_order','live_order_pending','live_order_error','live_order_rejected',"
        "'reconcile','wide_spread_skip','sell_skipped') and ts>=? "
        "order by ts desc limit 400", (kst_midnight,))]
    try:
        from src.ops_exec import summarize_exec
        data["exec_ops"] = summarize_exec(data["exec_events"], market="KR")
    except Exception:
        data["exec_ops"] = None
    # 오늘 봇 거래 근거 보강용(뇌 thesis — 구 이벤트에 reason 없을 때)
    data["trade_theses"] = [dict(r) for r in cur.execute(
        "select ts,symbol,action,thesis from decisions "
        "where ts>=? and action in ('BUY','SELL') and thesis is not null "
        "order by ts desc limit 40", (kst_midnight,))]
    # Athena 실행 로그(최근 5건)
    data["athena_runs"] = [dict(r) for r in cur.execute(
        "select ts,payload from events where kind='athena_done' order by ts desc limit 5")]
    # 청산 포지션(성과귀속: 전략별 / 도시에 A·B)
    data["closed_pos"] = [dict(r) for r in cur.execute(
        "select symbol,market,strategy,qty,avg_price,exit_price,pnl,exit_reason,meta,closed_at "
        "from positions where state='closed' and pnl is not null order by closed_at desc")]
    # snapshots 는 틱마다 쌓여 억 단위가 될 수 있다. count(*)/전표 max 스캔은
    # 대시보드 요청을 수십 초 동안 멈추게 해서(체감=죽음) 여기서 돌리지 않는다.
    # snap_count/snap_last 는 렌더에서도 미사용.
    try:
        data["paper"] = json.loads(PAPER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data["paper"] = None
    # 보유·도씨에·밸류 워치리스트 최신가(평가손익·존 위치·저평가 표 현재가)
    # 워치리스트는 파일 기반이라 여기서 한 번 읽어 심볼만 합치고, 본문은 아래에서 재사용.
    try:
        data["value_watchlist"] = _read_value_watchlist()
    except Exception:
        data["value_watchlist"] = []
    try:
        held_syms = [x["symbol"] for x in data["positions"]]
        dos_syms = [x["symbol"] for x in data["dossiers"] if x.get("symbol")]
        wl_syms = [x["symbol"] for x in data["value_watchlist"] if x.get("symbol")]
        data["pos_px"] = _latest_prices(
            cur, list(dict.fromkeys(held_syms + dos_syms + wl_syms)))
    except Exception:
        data["pos_px"] = {}
    try:                                     # 알파: 포트폴리오 평가수익률 vs 지수 B&H
        held = list(((data["paper"] or {}).get("positions") or {}).keys())
        data["alpha"] = _alpha_rows(data["paper"], _latest_prices(cur, held))
    except Exception:                        # 알파 실패가 대시보드를 막지 않게
        data["alpha"] = []
    # 차트용 open 행은 close 전에 복사(스냅샷은 아래에서 읽음)
    data["_open_for_chart"] = [x for x in (data.get("positions") or [])
                               if x.get("state") == "open"]
    try:
        con.close()
    except Exception:
        pass
    # market_state 는 한 번만 읽어 fx·sentiment 를 함께 뽑는다.
    try:
        ms = json.loads(MARKET_STATE.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        ms = {}
    try:
        fx = float(ms["fx"]["USDKRW"])
    except (KeyError, ValueError, TypeError):
        fx = None
    data["fx"] = fx
    sent = ms.get("sentiment")
    data["sentiment"] = sent if isinstance(sent, dict) else {}
    data["fear_history"] = _read_fear_history()
    data["trades"] = _store_trade_stats(
        data.get("closed_pos"),
        paper=data.get("paper"),
        open_positions=data.get("positions"),
        fx=fx,
    )
    data["names"] = _load_names()
    data["base_rates"] = _read_base_rates()
    data["snapshot"] = _read_snapshot(fx=fx)
    data["live_mode"] = _read_live_mode()
    data["perf"] = _read_perf()
    data["risk_control"] = _risk_control_meta(data.get("paper"))
    try:
        data["bench_chart"] = _equity_vs_kospi(
            data.get("paper"), data.get("snapshot"),
            store_rows=data.pop("_open_for_chart", []),
            latest_px=data.get("pos_px") or {})
    except Exception:
        data["bench_chart"] = None
        data.pop("_open_for_chart", None)
    # 밸류 탭 재료(전부 read-only 파일 — 없으면 빈 값)
    data["value_cfg"] = _read_value_cfg()
    if "value_watchlist" not in data:
        data["value_watchlist"] = _read_value_watchlist()
    data["value_decisions"] = _read_value_decisions()
    data["gate_postmortem"] = _read_gate_postmortem()
    # 측정층(그림자·캘리브레이션·매니저) — 실패해도 대시보드는 계속.
    # Store 는 readonly — migrate/open-dedupe 쓰기로 라이브 DB 를 건드리지 않는다.
    # working BUY 명목은 instrumentation 과 **분리** — 측정 실패로 room 표시가
    # 비지 않게 한다.
    _st = None
    try:
        from src.engine.store import Store
        _st = Store(DB, readonly=True)
    except Exception:
        _st = None
    if _st is not None:
        try:
            from src.shadow_ledger import shadow_stats
            from src.calibration import conviction_calibration
            from src.attribution import manager_epochs
            data["instrumentation"] = {
                "shadow": shadow_stats(_st, since_days=90),
                "calibration": conviction_calibration(_st, since_days=90),
                "manager_epochs": manager_epochs(_st, since_days=30),
                "recent_pending": [dict(r) for r in _st.get_pending_shadow_positions()[:8]],
            }
        except Exception:
            data["instrumentation"] = None
        try:
            from src.agents.value_trade import working_buy_reserved_notional
            vcfg = data.get("value_cfg") or {}
            data["working_buy_notional"] = {
                m: working_buy_reserved_notional(_st, m)
                for m in (vcfg.get("markets") or ["KR", "US"])
            }
        except Exception:
            data["working_buy_notional"] = {}
        try:
            _st.close()
        except Exception:
            pass
    else:
        data["instrumentation"] = None
        data["working_buy_notional"] = {}
    return data

def _safe_json(s) -> dict:
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return {}


def _reason_label(exit_reason: str | None, reason: str | None, meta=None) -> str:
    """exit_reason·broker reason 을 사람이 읽게. 둘 다 없으면 빈 문자열.

    meta(청산 포지션 행) 를 주면 라벨을 보정한다 — 트레일 활성 중 닫힌 stop_hit 은
    손절이 아니라 트레일링 스톱(이익 확정)이다. 원문 대조는 보정 전 값으로 해야
    "[exit] stop_hit" 이 군더더기로 붙지 않는다.
    """
    er = (exit_reason or "").strip()
    raw = (reason or "").strip()
    if er:
        label = exit_reason_ko(er, meta)
        # reason 이 exit 태그 이상이면 같이 붙임
        if raw and raw not in (er, f"[exit] {er}") and not raw.startswith(f"[exit] {er}"):
            extra = raw
            if raw.startswith("[exit] "):
                extra = raw[7:].strip()
            if extra and extra != er:
                return f"{label} — {extra}"
        return label
    if not raw:
        return ""
    # "[exit] stop_hit" / "[strategy:rsi] …" / "brain" 등
    if raw.startswith("[exit] "):
        return exit_reason_ko(raw[7:].strip(), meta)
    if raw.startswith("[strategy:"):
        return f"전략신호 — {raw}"
    if raw.startswith("[entry"):
        return f"진입 — {raw}"
    return raw


def _lookup_closed_row(d: dict, symbol: str | None, ts: float) -> dict:
    """체결 시각에 가장 가까운(10분 이내) 청산 원장 행. 없으면 빈 dict.

    exit_reason 보강(구 live_order 에 reason 없음)과 meta 기반 라벨 보정
    (trail_active) 둘 다 이 행이 필요하다.
    """
    if not symbol or not ts:
        return {}
    best, best_dt = {}, 1e18
    for row in d.get("closed_pos") or []:
        if str(row.get("symbol") or "") != str(symbol):
            continue
        try:
            ct = float(row.get("closed_at"))
        except (TypeError, ValueError):
            continue
        dt = abs(ct - float(ts))
        if dt < best_dt and dt <= 600:  # 10분 이내
            best_dt = dt
            best = row
    return best


def _lookup_thesis(d: dict, symbol: str | None, side: str | None, ts: float,
                   *, max_before_sec: float = 1800) -> str:
    """뇌 판단 thesis — 체결 직전 같은 종목·방향 결정."""
    if not symbol or not side or not ts:
        return ""
    want = "SELL" if str(side).upper() == "SELL" else "BUY"
    best, best_dt = "", 1e18
    for row in d.get("trade_theses") or []:
        if str(row.get("symbol") or "") != str(symbol):
            continue
        if str(row.get("action") or "").upper() != want:
            continue
        try:
            rt = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        # 판단이 체결보다 조금 앞선 경우가 정상
        dt = float(ts) - rt
        if dt < -60 or dt > float(max_before_sec):
            continue
        if abs(dt) < best_dt:
            best_dt = abs(dt)
            best = str(row.get("thesis") or "").strip()
    return best


def _live_trade_chip(kind: str, pl: dict) -> str:
    side = str(pl.get("side") or "").upper()
    if kind == "buy_blocked":
        return "<span class=r-queue>매수차단</span>"
    if kind == "live_order_rejected":
        if side == "SELL":
            return "<span class=veto>매도거부</span>"
        if side == "BUY":
            return "<span class=veto>매수거부</span>"
        return "<span class=veto>주문거부</span>"
    if kind == "live_order_error":
        if side == "SELL":
            return "<span class=veto>매도실패</span>"
        if side == "BUY":
            return "<span class=veto>매수실패</span>"
        return "<span class=veto>전송실패</span>"
    # live_order 체결
    if side == "SELL":
        return "<span class=side-sell>매도</span>"
    if side == "BUY":
        return "<span class=side-buy>매수</span>"
    return "<span class=fill>체결</span>"


def _live_trade_qty_price(kind: str, pl: dict) -> tuple[str, str]:
    """(수량 HTML, 체결가 HTML). 비체결은 –."""
    if kind != "live_order":
        return "–", "–"
    try:
        px = float(pl.get("price") or 0)
    except (TypeError, ValueError):
        px = 0.0
    dp = 0 if px >= 100 else 2
    qty = pl.get("qty")
    if qty is None:
        return "–", "–"
    return _fmt(qty, 0), _fmt(pl.get("price"), dp)


def _live_trade_why_thesis(e: dict, pl: dict, d: dict) -> tuple[str, str]:
    """(근거 라벨, thesis 전문)."""
    kind = e.get("kind")
    if kind in ("live_order_error", "live_order_rejected"):
        return _reason_label(pl.get("exit_reason"), pl.get("reason")), ""
    if kind == "buy_blocked":
        return str(pl.get("reason") or "").strip(), ""

    side = str(pl.get("side") or "").upper()
    exit_raw = str(pl.get("exit_reason") or "").strip()
    # 매도는 청산 원장 행을 붙여 본다 — reason 보강 + trail_active 라벨 보정.
    closed = _lookup_closed_row(d, e.get("symbol"), e.get("ts")) if side == "SELL" else {}
    if not exit_raw and side == "SELL":
        exit_raw = str(closed.get("exit_reason") or "").strip()
        why = _reason_label(exit_raw, None, closed.get("meta"))
    else:
        why = _reason_label(exit_raw, pl.get("reason"), closed.get("meta"))

    thesis = ""
    want_thesis = (not why) or why in ("뇌 판단", "brain", "시간손절") or exit_raw == "time_stop"
    if want_thesis or (side in ("BUY", "SELL") and why):
        # 시간손절은 체결이 각성보다 늦을 수 있어 창을 넓힘. 그 외도 설명은 있으면 붙임.
        max_before = 6 * 3600 if (why == "시간손절" or exit_raw == "time_stop") else 1800
        if why == "시간손절" or exit_raw == "time_stop" or why in ("뇌 판단", "brain") or not why:
            thesis = _lookup_thesis(
                d, e.get("symbol"), side, e.get("ts"), max_before_sec=max_before)
    return why, thesis


def _summarize_trade_note(text: str, *, max_len: int = 96) -> str:
    """뇌 thesis 한두 문장으로 줄임. 문장 끝에서 자르고, 넘치면 …."""
    s = " ".join((text or "").split())
    if not s:
        return ""
    if len(s) <= max_len:
        return s
    # 첫 문장(또는 ① 앞)만 우선
    cut_at = None
    for i, ch in enumerate(s):
        if i < 24:
            continue
        if ch in ".!?。":
            cut_at = i + 1
            break
        if ch == "①":
            cut_at = i
            break
    if cut_at and 24 <= cut_at <= max_len + 20:
        out = s[:cut_at].rstrip(" ·,，")
        return out if len(out) <= max_len + 8 else out[:max_len].rstrip() + "…"
    # soft cut near max_len (공백/구두점 선호)
    window = s[: max_len + 1]
    for sep in (" ", "·", ",", "，", "—", "-"):
        pos = window.rfind(sep)
        if pos >= max_len // 2:
            return s[:pos].rstrip(" ·,，—-") + "…"
    return s[:max_len].rstrip() + "…"


def _live_trade_detail(e: dict, pl: dict, d: dict) -> str:
    """내용 칸 — 근거 뱃지 + 요약 설명(호버 시 전문)."""
    kind = e.get("kind")
    if kind == "live_order_rejected":
        code = pl.get("code") or pl.get("status") or ""
        err = escape(f"거부 {code}".strip())
        why, _ = _live_trade_why_thesis(e, pl, d)
        bits = [f"<div class=tr-err>{err}</div>"]
        if why:
            bits.append(f"<span class=tr-why>{escape(why[:60])}</span>")
        return "".join(bits)
    if kind == "live_order_error":
        err = escape(str(pl.get("error") or "")[:120])
        why, _ = _live_trade_why_thesis(e, pl, d)
        bits = [f"<div class=tr-err>{err}</div>"]
        if why:
            bits.append(f"<span class=tr-why>{escape(why[:60])}</span>")
        return "".join(bits)
    if kind == "buy_blocked":
        why, _ = _live_trade_why_thesis(e, pl, d)
        return f"<span class=tr-why>{escape(why[:80] or '–')}</span>"

    why, thesis = _live_trade_why_thesis(e, pl, d)
    bits: list[str] = []
    if why:
        bits.append(f"<span class=tr-why>{escape(why[:80])}</span>")
    if thesis:
        brief = _summarize_trade_note(thesis)
        # 네이티브 title 은 긴 한글에서 안 뜨는 경우가 많아 CSS 호버 툴팁 사용
        tip = escape(" ".join(thesis.split()))
        bits.append(
            "<div class=tr-thesis>"
            f"<span class=tr-brief>{escape(brief)}</span>"
            f"<span class=tr-tip>{tip}</span>"
            "</div>"
        )
    if not bits:
        return "<span class=muted>–</span>"
    return "".join(bits)


# ───────────────────────── HTML 렌더 ─────────────────────────

CSS = """
:root{color-scheme:dark;}
*{box-sizing:border-box;}
body{margin:0;background:#0b0e14;color:#e6e9ef;font:14px/1.5 -apple-system,Segoe UI,Roboto,'Malgun Gothic',sans-serif;}
.wrap{max-width:1040px;margin:0 auto;padding:22px 18px 60px;}
h1{font-size:20px;margin:0;letter-spacing:.5px;}
h1 .eye{color:#5aa9ff;}
.sub{color:#8b94a3;font-size:12px;margin-top:3px;}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:18px 0;}
.card{background:#141925;border:1px solid #222a3a;border-radius:12px;padding:14px 16px;}
.card .k{color:#8b94a3;font-size:11px;text-transform:uppercase;letter-spacing:.6px;}
.card .v{font-size:22px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums;}
.card .v small{font-size:12px;color:#8b94a3;font-weight:400;}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;vertical-align:middle;}
.ok{background:#3ddc84;} .warn{background:#ffb454;} .bad{background:#ff5c63;}
.sec{margin:22px 0 8px;font-size:13px;color:#8b94a3;text-transform:uppercase;letter-spacing:.6px;}
.panel{background:#141925;border:1px solid #222a3a;border-radius:12px;padding:16px 18px;}
.alert{background:linear-gradient(90deg,#3a0d10,#2a0a0c);border:1px solid #ff5c63;border-radius:12px;padding:14px 18px;margin-bottom:6px;}
.alert b{color:#ff8c91;}
.alert ul{margin:8px 0 0;padding-left:20px;}
.mv{color:#cdd4e0;line-height:1.65;}
table{width:100%;border-collapse:collapse;font-size:13px;}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #1c2433;}
th{color:#8b94a3;font-weight:500;font-size:11px;text-transform:uppercase;letter-spacing:.4px;}
td.mono,.mono{font-variant-numeric:tabular-nums;font-family:ui-monospace,Consolas,monospace;}
.chip{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#1c2433;}
.veto{color:#ff8c91;} .fill{color:#3ddc84;}
.side-buy{display:inline-block;padding:2px 10px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;white-space:nowrap;}
.side-sell{display:inline-block;padding:2px 10px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff8c91;white-space:nowrap;}
/* 오늘 봇 거래 표 — 짧은 칸 고정, 내용은 근거+설명 */
table.trades{table-layout:fixed;width:100%;}
table.trades th:nth-child(1),table.trades td:nth-child(1){width:68px;white-space:nowrap;}
table.trades th:nth-child(2),table.trades td:nth-child(2){width:58px;white-space:nowrap;}
table.trades th:nth-child(3),table.trades td:nth-child(3){width:88px;white-space:nowrap;}
table.trades th:nth-child(4),table.trades td:nth-child(4){width:52px;white-space:nowrap;text-align:right;}
table.trades th:nth-child(5),table.trades td:nth-child(5){width:88px;white-space:nowrap;text-align:right;}
table.trades th:nth-child(6),table.trades td:nth-child(6){width:auto;}
table.trades td{overflow:visible;vertical-align:top;}
table.trades td.nm{font-weight:600;color:#e6e9ef;}
table.trades td.num{font-variant-numeric:tabular-nums;font-family:ui-monospace,Consolas,monospace;color:#cdd4e0;}
.tr-err{color:#ff8c91;font-size:12px;}
.tr-why{display:inline-block;padding:2px 10px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#ffcf6b;}
.tr-thesis{position:relative;margin-top:8px;display:inline-block;max-width:100%;cursor:help;}
.tr-brief{color:#9aa4b2;font-size:12px;line-height:1.6;border-bottom:1px dotted #5a6373;}
.tr-tip{
  display:none;position:absolute;left:0;top:calc(100% + 8px);z-index:80;
  width:min(440px,70vw);max-height:260px;overflow:auto;
  padding:10px 12px;border-radius:10px;border:1px solid #2a3548;
  background:#0f1522;color:#cdd4e0;font-size:12px;line-height:1.55;
  box-shadow:0 8px 24px rgba(0,0,0,.45);white-space:pre-wrap;word-break:keep-all;
}
.tr-thesis:hover .tr-tip{display:block;}
/* 진입대기 카드 */
.armed-list{display:flex;flex-direction:column;gap:10px;}
.armed-card{background:#0b1220;border:1px solid #243349;border-radius:10px;padding:12px 14px;}
.armed-hd{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;}
.armed-nm{font-weight:700;font-size:14px;color:#e6e9ef;flex:0 0 auto;}
.armed-chips{display:flex;flex-wrap:wrap;gap:6px;flex:1 1 auto;align-items:center;}
.armed-chip{white-space:nowrap;}
.armed-chip-day{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#1a2740;color:#5aa9ff;}
.armed-chip-swing{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#2a2240;color:#c9a3ff;}
.armed-chip-position{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#1c2a33;color:#7fd1ff;}
.armed-chip-value{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#7bd88f;}
.armed-chip-zone{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.armed-chip-breakout{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#332a10;color:#ffcf6b;}
.armed-chip-signal{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
.armed-ts{margin-left:auto;font-size:11px;color:#8b94a3;white-space:nowrap;}
.armed-body{display:grid;grid-template-columns:1fr 1fr;gap:10px 18px;}
@media(max-width:640px){.armed-body{grid-template-columns:1fr;}}
.armed-col{display:flex;flex-direction:column;gap:4px;}
.armed-kv{display:flex;justify-content:space-between;gap:10px;font-size:12px;line-height:1.5;}
.armed-kv .k{color:#8b94a3;flex:0 0 auto;}
.armed-kv .v{color:#cdd4e0;text-align:right;}
.armed-rationale{margin-top:10px;padding-top:8px;border-top:1px solid #1c2433;display:flex;gap:10px;font-size:11px;line-height:1.45;}
.armed-rationale .k{color:#8b94a3;flex:0 0 auto;}
.armed-rat{color:#9aa4b2;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:default;}
.pos{color:#3ddc84;} .neg{color:#ff5c63;}
.muted{color:#6b7280;}
.foot{margin-top:26px;color:#5a6373;font-size:11px;text-align:center;}
/* stance 뱃지 / route 칩 */
.b-bull{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.b-neut{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
.b-bear{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff5c63;}
/* 자산 관제 패널 */
.asset{background:linear-gradient(120deg,#101a2a,#0d1320);border:1px solid #243349;border-radius:14px;padding:18px 20px 16px;margin:14px 0 6px;}
.asset .hd{display:flex;align-items:center;gap:10px;margin-bottom:14px;flex-wrap:wrap;}
.asset .hd .ttl{font-size:14px;font-weight:600;letter-spacing:.4px;}
.asset .hd .fresh{margin-left:auto;font-size:11px;color:#8b94a3;}
.dep{margin:10px 0 0;font-size:12px;color:#8b94a3;}
.dep summary{cursor:pointer;}
.dep form{margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;}
.dep input{background:#0b0e14;border:1px solid #2a3140;color:#e6e9ef;padding:4px 8px;border-radius:6px;width:160px;font-variant-numeric:tabular-nums;}
.dep button{background:#1f6feb;border:0;color:#fff;padding:4px 12px;border-radius:6px;cursor:pointer;}
.asset-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;}
.asset-grid .k{color:#8b94a3;font-size:11px;text-transform:uppercase;letter-spacing:.6px;}
.asset-grid .big{font-size:28px;font-weight:700;margin-top:5px;font-variant-numeric:tabular-nums;line-height:1.15;}
.asset-grid .big small{font-size:13px;font-weight:500;}
.asset-grid .sub2{font-size:12px;margin-top:3px;font-variant-numeric:tabular-nums;}
.asset-books{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:14px;}
.asset-book{background:#0b1220;border:1px solid #243349;border-radius:10px;padding:12px 14px;}
.asset-book .bk-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;}
.asset-book .bk-title{font-size:13px;font-weight:700;letter-spacing:.3px;}
.asset-book .bk-slot{font-size:11px;color:#8b94a3;font-variant-numeric:tabular-nums;}
.asset-book .bk-row{display:flex;justify-content:space-between;gap:8px;font-size:12px;margin-top:4px;font-variant-numeric:tabular-nums;}
.asset-book .bk-row .k{color:#8b94a3;}
.b-pause{padding:2px 10px;border-radius:20px;font-size:11px;font-weight:700;background:#332a10;color:#ffcf6b;border:1px solid #ffb454;}
.b-pause-ok{padding:2px 10px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.b-live{padding:2px 10px;border-radius:20px;font-size:12px;font-weight:700;background:#3a1013;color:#ff8c91;border:1px solid #ff5c63;}
.b-paper{padding:2px 10px;border-radius:20px;font-size:12px;font-weight:700;background:#12341f;color:#3ddc84;}
.freshwarn{color:#ffb454;}
.r-queue{display:inline-block;padding:2px 10px;border-radius:20px;font-size:11px;font-weight:600;background:#332a10;color:#ffcf6b;white-space:nowrap;}
.r-wake{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff8c91;}
.vd-approved{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.vd-vetoed{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff8c91;}
.vd-other{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
/* 시장 심리(공포·탐욕) 패널 */
.fg-ef{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff5c63;}
.fg-f{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a2410;color:#ff8c4b;}
.fg-n{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
.fg-g{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#7bd88f;}
.fg-eg{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#0d3b1e;color:#3ddc84;}
.fg-wrap+.fg-wrap{border-top:1px solid #1c2433;margin-top:16px;padding-top:16px;}
.fg-row{display:flex;gap:18px;align-items:flex-start;flex-wrap:wrap;}
.fg-main{flex:1;min-width:280px;}
.fg-spark{flex:0 0 auto;}
.fg-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.fg-lab{font-size:11px;color:#8b94a3;text-transform:uppercase;letter-spacing:.6px;}
.fg-score{font-size:30px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.1;}
.fg-gauge{position:relative;height:10px;border-radius:6px;margin-top:10px;background:linear-gradient(90deg,#ff5c63 0%,#ff8c4b 25%,#9aa4b2 50%,#7bd88f 75%,#3ddc84 100%);}
.fg-mark{position:absolute;top:-4px;width:3px;height:18px;border-radius:2px;background:#fff;box-shadow:0 0 6px rgba(0,0,0,.8);transform:translateX(-50%);}
.fg-ticks{display:flex;justify-content:space-between;font-size:10px;color:#5a6373;margin-top:6px;}
.fg-foot{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:baseline;margin-top:12px;}
.fg-comps{display:flex;flex-wrap:wrap;gap:10px 16px;}
.fg-c{display:flex;align-items:center;gap:6px;font-size:11px;color:#8b94a3;}
.fg-clab{font-size:10px;color:#5a6373;text-transform:uppercase;letter-spacing:.5px;align-self:center;}
.fg-cb{display:inline-block;width:60px;height:5px;border-radius:3px;background:#1c2433;overflow:hidden;}
.fg-cb i{display:block;height:100%;border-radius:3px;}
.fg-cv{font-variant-numeric:tabular-nums;color:#cdd4e0;}
.fg-note{font-size:12px;color:#8b94a3;margin-left:auto;}
.fg-cap{font-size:10px;color:#5a6373;margin-top:3px;text-align:right;}
.fg-src{font-size:11px;color:#5a6373;margin-top:8px;}
/* Argus vs 코스피·S&P 수익률 차트 */
.bench-chart{margin-top:16px;padding-top:14px;border-top:1px solid #1c2433;width:100%;}
.bench-chart .bc-hd{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:10px;}
.bench-chart .bc-ttl{font-size:12px;color:#8b94a3;text-transform:uppercase;letter-spacing:.6px;}
.bench-chart .bc-leg{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;margin-left:auto;}
.bench-chart .bc-leg i{display:inline-block;width:10px;height:3px;border-radius:2px;margin-right:5px;vertical-align:middle;}
.bench-chart .bc-stats{display:flex;gap:16px;flex-wrap:wrap;margin-top:8px;font-size:13px;font-variant-numeric:tabular-nums;}
.bench-chart .bc-stats .k{color:#8b94a3;font-size:11px;margin-right:4px;}
.bench-chart .bc-wrap{position:relative;width:100%;}
.bench-chart .bc-wrap svg{display:block;width:100%;max-width:none;height:240px;}
.bench-chart .bc-tip{position:absolute;z-index:5;min-width:168px;padding:10px 12px;border-radius:10px;
  background:#141925;border:1px solid #2a3344;box-shadow:0 8px 24px rgba(0,0,0,.45);
  font-size:12px;line-height:1.55;pointer-events:none;}
.bench-chart .bc-tip[hidden]{display:none;}
.bench-chart .bc-tip .bc-tip-dt{font-weight:600;color:#e6e9ef;margin-bottom:6px;font-size:13px;}
.bench-chart .bc-tip .bc-tip-row{display:flex;justify-content:space-between;gap:12px;}
.bench-chart .bc-tip .bc-tip-lab{color:#8b94a3;}
.bench-chart .bc-tip .bc-tip-val{font-variant-numeric:tabular-nums;font-family:ui-monospace,Consolas,monospace;}
/* 탭 */
.tabs>input[type=radio]{position:absolute;opacity:0;pointer-events:none;}
.tabbar{display:flex;gap:6px;margin:18px 0 4px;border-bottom:1px solid #222a3a;flex-wrap:wrap;}
.tabbar label{padding:9px 16px;font-size:13px;color:#8b94a3;cursor:pointer;border:1px solid transparent;border-bottom:none;border-radius:9px 9px 0 0;user-select:none;}
.tabbar label:hover{color:#cdd4e0;}
.tabpage{display:none;}
#t-today:checked~.tabbar label[for=t-today],
#t-research:checked~.tabbar label[for=t-research],
#t-perf:checked~.tabbar label[for=t-perf],
#t-value:checked~.tabbar label[for=t-value],
#t-system:checked~.tabbar label[for=t-system]{color:#e6e9ef;background:#141925;border-color:#222a3a;}
#t-today:checked~.page-today,
#t-research:checked~.page-research,
#t-perf:checked~.page-perf,
#t-value:checked~.page-value,
#t-system:checked~.page-system{display:block;}
/* 리서치 도씨에 카드 */
.dos-help{font-size:12px;color:#8b94a3;line-height:1.55;margin:0 0 12px;}
.dos-list{display:flex;flex-direction:column;gap:8px;}
.dos-card{background:#101622;border:1px solid #222a3a;border-radius:10px;overflow:hidden;}
.dos-card>summary{list-style:none;cursor:pointer;display:flex;flex-wrap:wrap;gap:8px 12px;
  align-items:center;padding:10px 12px;user-select:none;}
.dos-card>summary::-webkit-details-marker{display:none;}
.dos-card>summary:hover{background:#141925;}
.dos-card[open]>summary{border-bottom:1px solid #1c2433;}
.dos-card .dos-name{font-weight:600;min-width:4.5em;}
.dos-card .dos-meta{margin-left:auto;display:flex;flex-wrap:wrap;gap:8px;align-items:center;
  font-size:12px;color:#8b94a3;}
.dos-body{padding:12px 14px 14px;}
.dos-levels{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;
  margin-bottom:12px;}
.dos-levels .k{font-size:10px;color:#5a6373;text-transform:uppercase;letter-spacing:.5px;}
.dos-levels .v{font-size:13px;margin-top:2px;font-variant-numeric:tabular-nums;
  font-family:ui-monospace,Consolas,monospace;}
.dos-thesis{font-size:13px;line-height:1.65;color:#cdd4e0;white-space:pre-wrap;word-break:break-word;}
.dos-flow{margin-top:12px;padding-top:12px;border-top:1px solid #1c2433;font-size:12px;line-height:1.55;}
.dos-flow .fl-detail{color:#8b94a3;margin-top:4px;white-space:pre-wrap;word-break:break-word;}
.zx-in{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.zx-above{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#332a10;color:#ffcf6b;}
.zx-below{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
.zx-inval{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff8c91;}
.fl-ok{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#3ddc84;}
.fl-wait{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#1a2740;color:#5aa9ff;}
.fl-ready{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#12341f;color:#7bd88f;}
.fl-cut{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#3a1013;color:#ff8c91;}
.fl-skip{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#332a10;color:#ffcf6b;}
.fl-mute{padding:1px 8px;border-radius:20px;font-size:11px;font-weight:600;background:#232a36;color:#9aa4b2;}
"""


def _load_trading_sessions() -> dict[str, tuple[str, ...]]:
    """config trading_sessions — session_policy SSOT."""
    try:
        import yaml
        from src.session_policy import trading_sessions_from_raw
        raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        return trading_sessions_from_raw(raw)
    except Exception:
        from src.session_policy import DEFAULT_TRADING_SESSIONS
        return dict(DEFAULT_TRADING_SESSIONS)


def _status_dot(age, market_open, *, hb: dict | None = None,
                expects_polling: bool = False) -> str:
    """하트비트 점. age 뿐 아니라 장중 polled/ok 도 본다(가짜 초록 방지)."""
    if age is None or age > 300:
        return '<span class="dot bad"></span>'
    hb = hb or {}
    should = hb.get("should_be_open")
    should_poll = bool(should) if should is not None else expects_polling
    mkts = list(hb.get("markets_open") or [])
    polled = hb.get("polled")
    ok = hb.get("ok")
    poll_bad = (ok is False) or (bool(mkts) and polled is not None and int(polled) <= 0)
    # should_be_open(하트비트 SSOT) 또는 구 hb 폴백(expects_polling).
    if should_poll and not mkts and age <= 120:
        poll_bad = True
    if should_poll and polled is not None and int(polled) <= 0 and age <= 120:
        poll_bad = True
    if poll_bad:
        return '<span class="dot bad"></span>'
    if age > 90 and market_open:
        return '<span class="dot warn"></span>'
    return '<span class="dot ok"></span>'

def _fmt(n, dp=0) -> str:
    try:
        return f"{float(n):,.{dp}f}"
    except (TypeError, ValueError):
        return "–"


def _fmt_ts(v) -> str:
    """ISO 문자열(저널) 또는 epoch(스토어) 둘 다 'MM-DD HH:MM' 로."""
    try:
        if v is None:
            return "–"
        if isinstance(v, (int, float)):
            dt = datetime.fromtimestamp(float(v))
        else:
            dt = datetime.fromisoformat(str(v))
            if dt.tzinfo:
                dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%m-%d %H:%M")
    except (ValueError, TypeError, OSError):
        return "–"


def _load_names() -> dict:
    """종목코드→이름 매핑. 여러 로컬 소스를 병합(뒤에 올수록 우선).

    소스: base_universe → ranking_cache → value_watchlist → stock_info_cache → universe.yaml
    롤링 유니버스 밖 도셔/보유 종목도 코드로만 뜨지 않게 한다.
    """
    m: dict[str, str] = {}

    def _put(sym, name, *, overwrite: bool = False) -> None:
        s = str(sym or "").strip()
        n = str(name or "").strip()
        if not s or not n or n == s:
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

    # 장중 랭킹 캐시(시총/거래대금 상위 — 이름 포함)
    try:
        rc = json.loads((ROOT / "data" / "ranking_cache.json").read_text(encoding="utf-8")) or {}
        for blk in rc.values() if isinstance(rc, dict) else []:
            rows = (blk or {}).get("rows") if isinstance(blk, dict) else None
            for r in rows or []:
                if isinstance(r, dict):
                    _put(r.get("symbol"), r.get("name"))
    except (OSError, ValueError, TypeError):
        pass

    # 밸류 워치리스트(저평가 지도 — 유니버스 밖 종목명)
    try:
        wl = json.loads((ROOT / "data" / "value_watchlist.json").read_text(encoding="utf-8")) or {}
        for sym, v in wl.items() if isinstance(wl, dict) else []:
            if isinstance(v, dict):
                _put(sym, v.get("name"))
    except (OSError, ValueError, TypeError):
        pass

    # 토스 종목정보 캐시
    try:
        info = json.loads((ROOT / "data" / "stock_info_cache.json").read_text(encoding="utf-8")) or {}
        for sym, v in info.items() if isinstance(info, dict) else []:
            row = (v or {}).get("info") if isinstance(v, dict) else None
            if isinstance(row, dict):
                _put(sym, row.get("name"), overwrite=True)
    except (OSError, ValueError, TypeError):
        pass

    # 활성 유니버스(스크리너 최신 — 최우선)
    try:
        import yaml
        u = yaml.safe_load((ROOT / "data" / "universe.yaml").read_text(encoding="utf-8")) or {}
        for lst in u.values():
            for it in (lst or []):
                if isinstance(it, dict) and it.get("symbol"):
                    _put(it["symbol"], it.get("name"), overwrite=True)
    except Exception:  # yaml 없거나 파싱 실패 → 위 소스만으로 진행
        pass
    return m


def _name(sym: str, names: dict) -> str:
    """심볼→종목명만. 이름을 못 찾으면 코드(폴백)."""
    sym = str(sym or "")
    nm = names.get(sym) or sym
    return escape(str(nm))


def _pos_name(x: dict, names: dict) -> str:
    return _name(x.get("symbol", ""), names)


_STANCE_BADGE = {"bullish": ("b-bull", "강세"), "bearish": ("b-bear", "약세"),
                 "neutral": ("b-neut", "중립")}


def _stance_badge(stance: str) -> str:
    cls, lab = _STANCE_BADGE.get(str(stance or "").lower(), ("b-neut", stance or "?"))
    return f"<span class={cls}>{escape(str(lab))}</span>"


_SESSION_LABEL = {"premarket": "프리마켓", "regular": "정규장", "aftermarket": "애프터마켓",
                  "daymarket": "데이마켓", "closed": "휴장"}


def _session_badge(sess: str, *, tradable: bool | None = None) -> str:
    """세션 배지: 거래 허용 세션이면 초록, 비거래 세션(데이마켓 등)은 주황, 휴장은 회색."""
    s = str(sess or "closed").lower()
    lab = _SESSION_LABEL.get(s, s or "?")
    if s == "closed":
        cls = "b-neut"
    elif tradable is False:
        cls = "b-warn"
        lab = f"{lab}(미거래)"
    else:
        cls = "b-bull"
    return f"<span class={cls}>{escape(lab)}</span>"


def _trail_badge(meta: dict) -> str:
    """트레일링 활성 포지션이면 '▲트레일' 배지(초록 b-bull), 아니면 빈 문자열.

    meta.trail_active 는 감시 루프가 목표가 돌파 시 세운다 — 이 포지션은 목표가 청산 대신
    이익을 잠근 트레일링 스톱(stop_price)으로 관리 중이라는 표식. peak 은 tooltip 으로.
    """
    if not (isinstance(meta, dict) and meta.get("trail_active")):
        return ""
    peak = meta.get("trail_peak")
    tip = f" title='트레일 최고가 {peak}'" if peak is not None else ""
    return f" <span class=b-bull{tip}>&#9650;트레일</span>"


def _money(v, market: str = "KR") -> str:
    """금액 표시: KR 은 ₩정수, US 는 $소수2. None/파싱실패면 –."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "–"
    return f"${v:,.2f}" if market == "US" else f"₩{v:,.0f}"


def _open_ledger(d: dict) -> dict:
    """봇 원장(store positions)의 보유분을 {symbol: row} 로. 실계좌 표에 전략·손절·목표를
    얹기 위한 조인 테이블이다(원장에만 있는 종목 검출에도 쓴다)."""
    out = {}
    for x in (d.get("positions") or []):
        if x.get("state") == "open" and x.get("symbol"):
            out[str(x["symbol"])] = x
    return out


def _plan_cells(row: dict | None, dp: int) -> str:
    """손절/목표 = '코드가 이 포지션을 어떻게 지키는가'.

    손절이 비어 있으면 **가격 기반 자동 청산이 안 걸린 상태**다(계좌 동기화로 채택된 고아
    보유 등). 조용한 '–' 로 두면 안 보이므로 경고색으로 드러낸다. 임시 손절
    (provisional_stop)은 뇌 재평가 전 하방만 막는 값 — '미설정'과 구분해 표기한다.
    """
    if not row:
        return "<td class=freshwarn>원장 없음</td><td class=muted>–</td>"
    meta = _safe_json(row.get("meta"))
    trail = _trail_badge(meta)
    stop = row.get("stop_price")
    provisional = bool(meta.get("provisional_stop")) if isinstance(meta, dict) else False
    if stop and provisional:
        stop_s = (f"<span class=freshwarn title='뇌 재평가 전 임시 손절(코드 기본)'>"
                  f"임시 {_fmt(stop, dp)}</span>{trail}")
    elif stop:
        stop_s = f"<span class=mono>{_fmt(stop, dp)}</span>{trail}"
    else:
        stop_s = "<span class=freshwarn title='가격 기반 자동 손절 미설정'>미설정</span>"
    return f"<td>{stop_s}</td><td class=mono>{_fmt(row.get('target_price'), dp)}</td>"


def _strategy_label(row: dict | None) -> str:
    """종목명 아래 작은 줄 — 봇이 이걸 어떤 전략으로 들고 있는지."""
    if not row:
        return "<div class=freshwarn style='font-size:11px'>봇 원장에 없음</div>"
    strat = row.get("strategy")
    if strat:
        return f"<div class=muted style='font-size:11px'>{escape(str(strat))}</div>"
    # 원장엔 있지만 전략 미배정 = 계좌 동기화로 채택된 보유. 뇌는 재평가하지만 코드 청산은 없다.
    return "<div class=muted style='font-size:11px'>전략 미배정 (동기화 채택)</div>"


def _snap_name(it: dict, names: dict) -> str:
    """스냅샷 종목명: 응답에 name 이 있으면 그걸(코드 tail 병기), 없으면 universe 매핑."""
    if it.get("name"):
        sym = str(it.get("symbol") or "")
        tail = (f" <span class='muted mono' style='font-size:11px'>{escape(sym)}</span>"
                if sym else "")
        return f"{escape(str(it['name']))}{tail}"
    return _name(it.get("symbol"), names)


# ───────────────────────── 자산 관제 패널(탭 위) ─────────────────────────

def _bench_chart_html(d: dict) -> str:
    """메인 상단: Argus 통산 vs 코스피·S&P 누적 수익률 차트."""
    s = d.get("bench_chart")
    if not s:
        return ("<div class=bench-chart><div class=bc-hd>"
                "<span class=bc-ttl>수익률 · Argus 통산 vs 코스피 · S&P</span></div>"
                "<span class=muted>차트 데이터 준비중(체결·지수 히스토리 부족).</span></div>")
    svg = _ret_chart_svg(s)
    if not svg:
        return ""
    pn, bn, an = s["port_now"], s["bench_now"], s["alpha_now"]
    pc = "pos" if pn >= 0 else "neg"
    bc = "pos" if bn >= 0 else "neg"
    ac = "pos" if an >= 0 else "neg"
    bname_raw = str(s.get("bench_name") or "코스피")
    bname = escape(bname_raw)
    pname_raw = str(s.get("portfolio_name") or "Argus 통산")
    pname = escape(pname_raw)
    u2_raw = s.get("bench2_name")
    u2 = escape(str(u2_raw)) if u2_raw else ""
    has2 = bool(s.get("bench2")) and u2_raw
    pts = _bench_chart_points(s)
    tip_meta = {"bench": bname_raw, "points": pts}
    if has2:
        tip_meta["bench2"] = str(u2_raw)
    tip_data = json.dumps(tip_meta, ensure_ascii=False)
    leg = (
        "<span class=bc-leg>"
        f"<span><i style='background:#5aa9ff'></i>{pname}</span>"
        f"<span><i style='background:#ffb454'></i>{bname}</span>"
    )
    if has2:
        leg += f"<span><i style='background:#7ee787'></i>{u2}</span>"
    leg += "</span>"
    stats = (
        f"<span><span class=k>{pname}</span><span class='mono {pc}'>{pn:+.2f}%</span></span>"
        f"<span><span class=k>{bname}</span><span class='mono {bc}'>{bn:+.2f}%</span></span>"
    )
    if has2:
        un = float(s.get("bench2_now") or 0)
        a2 = float(s.get("alpha2_now") or (pn - un))
        uc = "pos" if un >= 0 else "neg"
        a2c = "pos" if a2 >= 0 else "neg"
        stats += (
            f"<span><span class=k>{u2}</span><span class='mono {uc}'>{un:+.2f}%</span></span>"
            f"<span><span class=k>알파({bname})</span>"
            f"<span class='mono {ac}'><b>{an:+.2f}%p</b></span></span>"
            f"<span><span class=k>알파({u2})</span>"
            f"<span class='mono {a2c}'><b>{a2:+.2f}%p</b></span></span>"
        )
    else:
        stats += (
            f"<span><span class=k>알파</span>"
            f"<span class='mono {ac}'><b>{an:+.2f}%p</b></span></span>"
        )
    title = f"수익률 · {pname} vs {bname}" + (f" · {u2}" if has2 else "")
    fx_note = escape(str(s.get("fx_note") or ""))
    period_note = f"첫 체결 {escape(s.get('since') or '')}~ · 평가 기준"
    if fx_note:
        period_note += f" · {fx_note}"
    return (
        "<div class=bench-chart>"
        "<div class=bc-hd>"
        f"<span class=bc-ttl>{title}</span>"
        f"<span class=muted>{period_note}</span>"
        f"{leg}</div>"
        "<div class=bc-wrap>"
        f"<script type='application/json' class=bc-data>{tip_data}</script>"
        "<div class=bc-tip hidden></div>"
        f"{svg}"
        "</div>"
        f"<div class=bc-stats>{stats}</div></div>"
    )


def _deposit_form_html(deposits: dict | None) -> str:
    """총 입금액 입력 폼(접힘). POST /deposits → 저장 후 / 로 되돌아온다."""
    cur = f"{deposits['total_krw']:,.0f}" if deposits else ""
    label = f"총 입금액 ₩{cur} · 수정" if deposits else "총 입금액 입력 (누적수익률 기준)"
    return ("<details class=dep><summary>" + escape(label) + "</summary>"
            "<form method=post action=/deposits>"
            f"<input name=total_krw inputmode=numeric autocomplete=off placeholder='예: 3,000,000' "
            f"value='{escape(cur)}'>"
            "<button type=submit>저장</button>"
            "<span class=muted> 원 단위 · 비우고 저장하면 삭제 · 추가 입금 시 합계로 고쳐 적기</span>"
            "</form></details>")


def _asset_html(d: dict) -> str:
    """실계좌 자산 종합/보유/오늘거래 — 탭 위 상단 관제 패널. 스냅샷 없으면 대기 안내."""
    snap = d.get("snapshot")
    names = d.get("names", {})
    now = d["now"]
    badge = ("<span class=b-live>LIVE 실계좌</span>" if d.get("live_mode")
             else "<span class=b-paper>PAPER</span>")
    p = ['<div class=asset><div class=hd><span class=ttl>&#128176; 실계좌 자산 관제</span>', badge]
    if not snap:
        p.append("<span class=fresh>스냅샷 대기중…</span></div>"
                 "<div class=muted style='margin-top:4px'>아직 실계좌 스냅샷이 없습니다. "
                 "데몬이 조회하면 표시됩니다.</div></div>")
        # 스냅샷이 없어도 보유는 보여야 한다 — 봇 원장으로 폴백(평가금액·손익은 스냅샷 전용).
        ledger = _open_ledger(d)
        p.append("<div class=sec>보유 종목 (봇 원장 — 실계좌 스냅샷 대기중)</div><div class=panel>")
        if ledger:
            p.append("<table><tr><th>종목명</th><th>시장</th><th>수량</th><th>평단</th>"
                     "<th>손절</th><th>목표</th></tr>")
            for x in ledger.values():
                mk = str(x.get("market") or "KR")
                dp = 0 if mk == "KR" else 2
                p.append(f"<tr><td>{_pos_name(x, names)}{_strategy_label(x)}</td>"
                         f"<td>{escape(mk)}</td>"
                         f"<td class=mono>{_fmt(x.get('qty'),0)}</td>"
                         f"<td class=mono>{_fmt(x.get('avg_price'),dp)}</td>"
                         f"{_plan_cells(x, dp)}</tr>")
            p.append("</table>")
        else:
            p.append("<span class=muted>보유 없음.</span>")
        p.append("</div>")
        p.append(_bench_chart_html(d))
        return "".join(p)
    # 신선도
    ts = snap.get("ts")
    age = (now - float(ts)) if ts else None
    if age is None:
        fresh, fcls = "갱신시각 미상", "freshwarn"
    else:
        mins = age / 60
        fresh = f"{mins:.0f}분 전 갱신" if mins >= 1 else "방금 갱신"
        fcls = "freshwarn" if age > SNAP_STALE_SEC else ""
    p.append(f"<span class='fresh {fcls}'>{escape(fresh)}</span></div>")

    # books/totals 보장(구 스냅샷·테스트 직접 주입 대비)
    books = snap.get("books")
    totals = snap.get("totals")
    if not books or not totals:
        try:
            from src.portfolio_books import apply_books
            fx_rate = d.get("fx")
            fx_blob = snap.get("fx") or {}
            if fx_rate is None and isinstance(fx_blob, dict):
                fx_rate = fx_blob.get("USDKRW")
            apply_books(snap, fx_usdkrw=fx_rate, ensure_markets=("KR", "US"))
            books = snap.get("books") or {}
            totals = snap.get("totals") or {}
        except Exception:
            books, totals = {}, {}

    rc = d.get("risk_control") or {}
    pause = str(rc.get("pause") or "none")
    max_pos = rc.get("max_positions") or {}
    open_n = rc.get("open") or {}
    if pause == "none":
        p.append("<div style='margin:0 0 10px'><span class=b-pause-ok>pause none</span></div>")
    else:
        p.append(f"<div style='margin:0 0 10px'><span class=b-pause>pause {escape(pause)}</span></div>")

    # 히어로: 원화 환산 총자산
    eq_krw = totals.get("equity_krw")
    pnl_krw = totals.get("pnl_krw")
    daily_krw = totals.get("daily_pnl_krw")
    fx_note = totals.get("fx_note") or ""
    fx_blob = snap.get("fx") or {}
    fx_rate = None
    if isinstance(fx_blob, dict) and fx_blob.get("USDKRW"):
        fx_rate = float(fx_blob["USDKRW"])
    elif d.get("fx"):
        fx_rate = float(d["fx"])

    # 실계좌 전체 누적수익률. account_snapshot.profit 은 현재 보유분의 평가손익뿐이라
    # 실현손익을 놓친다. 라이브와 함께 움직이는 paper 미러의 최초 원금을 분모로 삼고,
    # 현재 총자산과 같은 기준이 되도록 US 원금도 현재 USDKRW 로 환산한다.
    start_cash = ((d.get("paper") or {}).get("start_cash") or {})
    seed_krw = None
    total_ret = None
    try:
        seed_kr = float(start_cash.get("KR") or 0)
        seed_us = float(start_cash.get("US") or 0)
        if seed_us > 0 and not fx_rate:
            seed_krw = None
        else:
            seed_krw = seed_kr + seed_us * (fx_rate or 0)
            if seed_krw <= 0:
                seed_krw = None
        if eq_krw is not None and seed_krw is not None:
            total_ret = float(eq_krw) / seed_krw - 1.0
    except (TypeError, ValueError):
        seed_krw = total_ret = None

    p.append("<div class=asset-grid>")
    if eq_krw is not None:
        fx_bit = f" · USDKRW {fx_rate:,.2f}" if fx_rate else ""
        p.append(f"<div><div class=k>총자산 <small>₩환산</small></div>"
                 f"<div class=big>₩{float(eq_krw):,.0f}</div>"
                 f"<div class='sub2 muted'>{escape(fx_note)}{fx_bit}</div></div>")
    else:
        p.append("<div><div class=k>총자산 <small>₩환산</small></div>"
                 "<div class=big>–</div>"
                 f"<div class='sub2 muted'>{escape(fx_note or 'FX 없음 — 원장만 표시')}</div></div>")
    deposits = d.get("deposits")
    dep_ret, dep_pnl = deposit_return(eq_krw, deposits)
    if deposits:
        # 사용자가 적은 총 입금액이 있으면 그걸 분모로(내가 넣은 돈 대비). 총자산은 현재환율 환산.
        rcls = "pos" if (dep_ret or 0) >= 0 else "neg"
        ret_disp = f"{dep_ret:+.2%}" if dep_ret is not None else "–"
        pnl_bit = f" · 손익 ₩{dep_pnl:+,.0f}" if dep_pnl is not None else ""
        p.append(f"<div><div class=k>누적수익률 <small>입금액 대비</small></div>"
                 f"<div class='big {rcls}'>{ret_disp}</div>"
                 f"<div class='sub2 muted'>입금 ₩{deposits['total_krw']:,.0f}{pnl_bit}</div></div>")
    else:
        rcls = "pos" if (total_ret or 0) >= 0 else "neg"
        ret_disp = f"{total_ret:+.2%}" if total_ret is not None else "–"
        seed_disp = (f"원금 ₩{seed_krw:,.0f} · 현재환율 환산" if seed_krw is not None
                     else "원금 또는 FX 없음")
        p.append(f"<div><div class=k>누적수익률 <small>원금대비</small></div>"
                 f"<div class='big {rcls}'>{ret_disp}</div>"
                 f"<div class='sub2 muted'>{seed_disp} · 입금액 미입력</div></div>")
    pcls = "pos" if (pnl_krw or 0) >= 0 else "neg"
    dcls = "pos" if (daily_krw or 0) >= 0 else "neg"
    pnl_disp = f"₩{float(pnl_krw):+,.0f}" if pnl_krw is not None else "–"
    daily_disp = f"₩{float(daily_krw):+,.0f}" if daily_krw is not None else "–"
    p.append(f"<div><div class=k>평가손익 <small>₩환산</small></div>"
             f"<div class='big {pcls}'>{pnl_disp}</div></div>")
    p.append(f"<div><div class=k>일손익 <small>₩환산</small></div>"
             f"<div class='big {dcls}'>{daily_disp}</div></div>")
    p.append("</div>")  # asset-grid
    p.append(_deposit_form_html(deposits))

    # KR | US 원장 카드
    p.append("<div class=asset-books>")
    for mk in ("KR", "US"):
        b = (books or {}).get(mk)
        if not b:
            continue
        ccy = b.get("ccy") or ("KRW" if mk == "KR" else "USD")
        cash_v = float(b.get("cash") or 0)
        mv_v = float(b.get("mv") or 0)
        pu_v = float(b.get("purchase") or 0)
        eq_v = float(b.get("equity") or 0)
        pnl_v = b.get("pnl")
        pr = b.get("pnl_rate")
        dpnl = b.get("daily_pnl")
        dpr = b.get("daily_pnl_rate")
        if mk == "KR":
            def _m(v):
                return f"₩{float(v):,.0f}"
            def _ms(v):
                return f"₩{float(v):+,.0f}"
        else:
            def _m(v):
                return f"${float(v):,.2f}"
            def _ms(v):
                return f"${float(v):+,.2f}"
        _sm = max_pos.get(mk)                      # None = 무제한(자본이 개수를 정한다)
        slot_max = int(_sm) if _sm else None
        slot_open = int(open_n.get(mk, 0) or 0)
        pcls_b = "pos" if (pnl_v or 0) >= 0 else "neg"
        dcls_b = "pos" if (dpnl or 0) >= 0 else "neg"
        pr_s = f" ({pr*100:+.2f}%)" if pr is not None else ""
        dpr_s = f" ({dpr*100:+.2f}%)" if dpr is not None else ""
        pnl_s = _ms(pnl_v) if pnl_v is not None else "–"
        dpnl_s = _ms(dpnl) if dpnl is not None else "–"
        p.append("<div class=asset-book>")
        p.append(f"<div class=bk-hd><span class=bk-title>{mk} · {escape(ccy)}</span>"
                 f"<span class=bk-slot>보유 {slot_open}"
                 f"{'' if slot_max is None else '/' + str(slot_max)}</span></div>")
        p.append(f"<div class=bk-row><span class=k>자산</span><span>{_m(eq_v)}</span></div>")
        p.append(f"<div class=bk-row><span class=k>현금</span><span>{_m(cash_v)}</span></div>")
        p.append(f"<div class=bk-row><span class=k>평가</span><span>{_m(mv_v)}</span></div>")
        p.append(f"<div class=bk-row><span class=k>매입</span><span>{_m(pu_v)}</span></div>")
        p.append(f"<div class=bk-row><span class=k>평가손익</span>"
                 f"<span class='{pcls_b}'>{pnl_s}{pr_s}</span></div>")
        p.append(f"<div class=bk-row><span class=k>일손익</span>"
                 f"<span class='{dcls_b}'>{dpnl_s}{dpr_s}</span></div>")
        if mk == "US" and b.get("equity_krw") is not None:
            p.append(f"<div class=bk-row><span class=k>₩환산</span>"
                     f"<span>₩{float(b['equity_krw']):,.0f}</span></div>")
        p.append("</div>")
    p.append("</div>")  # asset-books

    # Argus vs 코스피 누적 수익률
    p.append(_bench_chart_html(d))
    p.append("</div>")  # .asset

    # 보유 종목 — 실계좌 스냅샷(수량·평단·평가)에 봇 원장의 운용계획(전략·손절·목표)을 조인.
    #   예전엔 '오늘' 탭에 원장 기반 표가 따로 있었는데, 같은 보유를 두 번 보여주면서 정작
    #   운용계획은 아래에만 있었다 → 한 표로 합친다. 두 출처가 어긋나는 경우만 아래에 남긴다.
    items = snap.get("items") or []
    ledger = _open_ledger(d)
    p.append("<div class=sec>보유 종목 (실계좌 + 봇 운용계획)</div><div class=panel>")
    if items:
        p.append("<table><tr><th>종목명</th><th>시장</th><th>수량</th><th>평단</th>"
                 "<th>현재가</th><th>평가금액</th><th>평가손익</th><th>손절</th><th>목표</th></tr>")
        sub = {"KR": {"n": 0, "value": 0.0, "pnl": 0.0},
               "US": {"n": 0, "value": 0.0, "pnl": 0.0}}
        for it in items:
            mk = str(it.get("market") or "KR")
            dp = 0 if mk == "KR" else 2
            rate = it.get("pnl_rate")
            rcls = "pos" if (rate or 0) >= 0 else "neg"
            rate_s = f"{rate*100:+.2f}%" if rate is not None else "–"
            pnl_v = it.get("pnl")
            pnl_v_s = _money(pnl_v, mk) if pnl_v is not None else "–"
            row = ledger.pop(str(it.get("symbol") or ""), None)
            p.append(f"<tr><td>{_snap_name(it, names)}{_strategy_label(row)}</td>"
                     f"<td>{escape(mk)}</td>"
                     f"<td class=mono>{_fmt(it.get('qty'),0)}</td>"
                     f"<td class=mono>{_fmt(it.get('avg'),dp)}</td>"
                     f"<td class=mono>{_fmt(it.get('last'),dp)}</td>"
                     f"<td class=mono>{_money(it.get('value'), mk)}</td>"
                     f"<td class='mono {rcls}'>{pnl_v_s} ({rate_s})</td>"
                     f"{_plan_cells(row, dp)}</tr>")
            bucket = sub.setdefault(mk, {"n": 0, "value": 0.0, "pnl": 0.0})
            bucket["n"] += 1
            try:
                bucket["value"] += float(it.get("value") or 0)
            except (TypeError, ValueError):
                pass
            try:
                if pnl_v is not None:
                    bucket["pnl"] += float(pnl_v)
            except (TypeError, ValueError):
                pass
        # 시장별 소계
        for mk in ("KR", "US"):
            b = sub.get(mk) or {}
            if not b.get("n"):
                continue
            pcls_s = "pos" if (b.get("pnl") or 0) >= 0 else "neg"
            p.append(f"<tr><td colspan=5 class=muted><b>{escape(mk)} 소계</b> · {b['n']}종목</td>"
                     f"<td class=mono>{_money(b.get('value'), mk)}</td>"
                     f"<td class='mono {pcls_s}'>{_money(b.get('pnl'), mk)}</td>"
                     f"<td></td><td></td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>보유 없음.</span>")
    # 원장엔 열려 있는데 실계좌 스냅샷엔 없는 종목 — 조용히 숨기면 안 된다(스냅샷 지연이거나
    # 유령 포지션이고, 후자면 주기 재대사가 정리한다). 어긋남 자체가 신호이므로 드러낸다.
    if ledger:
        p.append("<div class=freshwarn style='margin-top:10px;font-size:12px'>"
                 "&#9888; 봇 원장에만 있는 보유(실계좌 스냅샷 미반영): "
                 + ", ".join(f"{_pos_name(x, names)}"
                             f"<span class=muted> x{_fmt(x.get('qty'),0)}</span>"
                             for x in ledger.values())
                 + " <span class=muted>— 스냅샷 지연이거나 유령 포지션(재대사가 정리).</span></div>")
    p.append("</div>")

    # 오늘 봇 거래(라이브)
    trades = d.get("live_trades") or []
    p.append("<div class=sec>오늘 봇 거래 (라이브)</div><div class=panel>")
    if trades:
        p.append("<table class=trades><tr>"
                 "<th>시각</th><th>구분</th><th>종목</th>"
                 "<th>수량</th><th>체결가</th><th>내용</th></tr>")
        for e in trades:
            pl = _safe_json(e.get("payload"))
            kind = e.get("kind") or ""
            chip = _live_trade_chip(kind, pl)
            qty_s, px_s = _live_trade_qty_price(kind, pl)
            detail = _live_trade_detail(e, pl, d)
            nm = _name(e.get("symbol"), names) if e.get("symbol") else "–"
            p.append(f"<tr><td class=mono>{_hms(e['ts'])}</td><td>{chip}</td>"
                     f"<td class=nm>{nm}</td>"
                     f"<td class=num>{qty_s}</td><td class=num>{px_s}</td>"
                     f"<td>{detail}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>오늘 라이브 거래 없음.</span>")
    p.append("</div>")
    return "".join(p)


def _brain_health_card(d: dict, prefix: str = "brain", label: str = "뇌 연속실패") -> str:
    """뇌 사이클 연속 실패 + 가용성 모드 카드.

    하트비트(루프 생존)만으로는 '루프는 도는데 판단은 100% 실패'(세션 한도 등)를 못 본다.
    mode=ok|bridge|circuit_open|auth_needed 를 함께 표시한다.
    """
    bh = (d.get("brain_health") or {}).get(prefix) or {}
    cf = int(bh.get("consecutive_failures") or 0)
    mode = str(bh.get("mode") or d.get("brain_mode") or "ok")
    mode_col = {
        "ok": "#3ddc84", "bridge": "#ffb454",
        "circuit_open": "#ff5c63", "auth_needed": "#ff5c63",
    }.get(mode, "#9aa4b2")
    col = "#ff5c63" if cf >= 3 else ("#ffb454" if cf >= 1 else "#3ddc84")
    lok = bh.get("last_ok_ts") or 0
    sub = f"{mode} · 성공 {_hms(lok)}" if lok else f"{mode} · 성공 기록 없음"
    err = escape(str(bh.get("last_error") or ""))[:80]
    tip = f' title="{err}"' if err else ""
    return (f"<div class=card{tip}><div class=k>{label}</div>"
            f"<div class='v mono' style='color:{col}'>{cf}</div>"
            f"<small class=muted style='color:{mode_col}'>{escape(sub)}</small></div>")


# ───────────────────────── 시장 심리(공포·탐욕) ─────────────────────────

# rating → (뱃지 클래스, 한글, 색). 색은 게이지 그라디언트 구간색과 맞춘다.
_FG_RATING = {
    "extreme_fear": ("fg-ef", "극단적 공포", "#ff5c63"),
    "fear": ("fg-f", "공포", "#ff8c4b"),
    "neutral": ("fg-n", "중립", "#9aa4b2"),
    "greed": ("fg-g", "탐욕", "#7bd88f"),
    "extreme_greed": ("fg-eg", "극단적 탐욕", "#3ddc84"),
}

# 성분 코드 → 한글. 앞 7개는 CNN(US), 뒤 3개는 KR 대리지표.
_FG_COMP_KO = {
    "market_momentum_sp500": "모멘텀", "stock_price_strength": "주가강도",
    "stock_price_breadth": "브레드스", "put_call_options": "풋콜비율",
    "market_volatility_vix": "변동성", "junk_bond_demand": "정크본드",
    "safe_haven_demand": "안전자산선호",
    "breadth": "브레드스", "drawdown": "지수낙폭", "ret_5d": "5일수익률",
}


def _fnum(v):
    """수치 캐스팅 — 못 하면 None(0 으로 뭉개지 않는다: 게이지 위치가 거짓말한다)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fg_rating(score) -> str:
    """점수 → 등급 키. src.datasources.fear_greed.rating_of 와 같은 경계.

    (대시보드는 무거운 임포트 없이 도는 읽기전용 프로세스라 경계표만 로컬에 둔다.)
    """
    s = _fnum(score)
    if s is None:
        return "neutral"
    if s < 25:
        return "extreme_fear"
    if s < 45:
        return "fear"
    if s < 55:
        return "neutral"
    if s < 75:
        return "greed"
    return "extreme_greed"


def _sparkline(points, color: str, w: int = 240, h: int = 44) -> str:
    """0~100 고정 스케일 스파크라인(인라인 SVG, 라이브러리 없음).

    공포지수는 절대 스케일이라 자동 y스케일은 오해를 부른다 — 늘 0~100 으로 그리고
    중립선 50 과 극단 구간(0~25 / 75~100)을 옅게 깔아 위치를 읽히게 한다.
    포인트가 2개 미만이면 빈 문자열.
    """
    try:
        vals = []
        for pt in (points or []):
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                continue
            v = _fnum(pt[1])
            if v is not None:
                vals.append(max(0.0, min(100.0, v)))
        if len(vals) < 2:
            return ""
        pad = 2.0
        span = h - pad * 2
        n = len(vals)

        def _y(v):
            return pad + (100.0 - v) / 100.0 * span

        xs = [i * (w - 1) / (n - 1) for i in range(n)]
        poly = " ".join(f"{x:.1f},{_y(v):.1f}" for x, v in zip(xs, vals))
        q = span * 0.25
        return (f"<svg viewBox='0 0 {w} {h}' width={w} height={h} style='display:block'>"
                f"<rect x=0 y='{pad:.1f}' width={w} height='{q:.1f}' fill='#3ddc84' opacity='.05'/>"
                f"<rect x=0 y='{_y(25.0):.1f}' width={w} height='{q:.1f}' fill='#ff5c63' opacity='.05'/>"
                f"<line x1=0 y1='{_y(50.0):.1f}' x2={w} y2='{_y(50.0):.1f}' "
                f"stroke='#2a3344' stroke-dasharray='3 3'/>"
                f"<polyline fill=none stroke='{color}' stroke-width='1.8' "
                f"stroke-linejoin=round points='{poly}'/>"
                f"<circle cx='{xs[-1]:.1f}' cy='{_y(vals[-1]):.1f}' r='2.6' fill='{color}'/>"
                f"</svg>")
    except Exception:
        return ""


def _fg_comps_html(comps) -> str:
    """성분 미니바들 — 성분마다 '자기 점수의 등급색'으로 칠한다.

    ("정크본드는 탐욕인데 브레드스는 극공포"가 한눈에 보이게 — 이게 성분을 보는 이유다.)
    """
    if not isinstance(comps, dict) or not comps:
        return ""
    out = []
    for k, v in comps.items():
        s = _fnum(v)
        if s is None:
            continue
        col = _FG_RATING[_fg_rating(s)][2]
        nm = _FG_COMP_KO.get(str(k), str(k))
        pct = max(0.0, min(100.0, s))
        out.append(f"<span class=fg-c><span>{escape(nm)}</span>"
                   f"<span class=fg-cb><i style='width:{pct:.0f}%;background:{col}'></i></span>"
                   f"<span class=fg-cv>{_fmt(s,1)}</span></span>")
    # "지수낙폭 0.0" 을 '낙폭이 없다'로 오독하지 않게 — 이 숫자들은 전부 0~100 성분 점수다
    # (0=최악의 공포). 원재료 수치는 옆의 fg-note 에 따로 적힌다.
    return (f"<div class=fg-comps><span class=fg-clab>성분점수</span>{''.join(out)}</div>"
            if out else "")


def _fg_us_note(info: dict) -> str:
    """US 부가정보: 과거 비교값(있는 것만) + 갱신 실패 표시."""
    bits = []
    for key, lab in (("prev_1y", "1년"), ("prev_1m", "1개월"),
                     ("prev_1w", "1주"), ("prev_close", "전일")):
        v = _fnum(info.get(key))
        if v is not None:
            bits.append(f"{lab} {_fmt(v,1)}")
    txt = " · ".join(bits)
    if info.get("stale"):
        txt += " <span class=freshwarn>(갱신 실패 — 마지막 값)</span>"
    return txt.strip()


def _fg_kr_note(info: dict) -> str:
    """KR 부가정보: 등급 기준·원재료·성분 결측."""
    inp = info.get("inputs")
    inp = inp if isinstance(inp, dict) else {}
    bits = []
    if info.get("incomplete"):
        bits.append("<span class=freshwarn>불완전</span>")
    basis = str(info.get("rating_basis") or "")
    pct = _fnum(info.get("score_pct"))
    if basis == "percentile" and pct is not None:
        bits.append(f"이력대비 {pct:.0f}백분위 (50=평년)")
    elif basis == "absolute":
        bits.append("등급=합성 원점수 (이력 부족)")
    dd = _fnum(inp.get("index_drawdown_pct"))
    if dd is not None:
        bits.append(f"KOSPI 20일 고점 대비 {dd:+.1f}%")
    r5 = _fnum(inp.get("index_ret_5d_pct"))
    if r5 is not None:
        bits.append(f"5일 {r5:+.1f}%")
    br = _fnum(inp.get("breadth_above_ma20"))
    missing = [str(m) for m in info.get("missing") or []
               if isinstance(info.get("missing"), list)]
    if br is not None:
        n = inp.get("n")
        n_s = f" (n={escape(str(n))})" if n is not None else ""
        bits.append(f"20일선 상회 {br*100:.0f}%{n_s}")
    if br is None:
        bits.append("<span class=muted>브레드스 성분 없음(장전 배치 경로)</span>")
    elif missing:
        ko = {"breadth": "브레드스", "drawdown": "낙폭", "ret_5d": "5일"}
        bits.append("결측 " + "·".join(ko.get(m, m) for m in missing))
    vk = _fnum(inp.get("vkospi"))
    if vk is not None:
        bits.append(f"VKOSPI {vk:.2f} (전일)")
    pcr = _fnum(inp.get("put_call_ratio"))
    if pcr is not None:
        bits.append(f"풋콜 {pcr:.2f}")
    return " · ".join(bits)


def _fg_kr_tail(info: dict) -> str:
    """국내 공포 행 하단 출처 문구."""
    inp = info.get("inputs") if isinstance(info.get("inputs"), dict) else {}
    if _fnum(inp.get("vkospi")) is not None or _fnum(inp.get("put_call_ratio")) is not None:
        return "브레드스·낙폭·5일 합성 + KRX 전일(VKOSPI·풋콜은 점수 외 부가)"
    return "VKOSPI 미제공 → 브레드스·낙폭·5일수익률 합성 대리지표"


def _fear_row(info: dict, series, label: str, code: str, caption: str,
              note: str, tail: str = "") -> str:
    """공포지수 한 행(라벨·점수·등급·게이지·스파크라인·성분·부가정보)."""
    score = _fnum(info.get("score"))
    if score is None:
        return ""
    rk = str(info.get("rating") or "") or _fg_rating(score)
    if rk not in _FG_RATING:
        rk = _fg_rating(score)
    cls, ko, col = _FG_RATING[rk]
    pos = max(0.0, min(100.0, score))
    spark = _sparkline(series, col)
    if spark:
        side = f"<div class=fg-spark>{spark}<div class=fg-cap>{escape(caption)}</div></div>"
    else:
        side = ("<div class=fg-spark><span class=muted style='font-size:11px'>"
                "추이 누적 중</span></div>")
    p = ["<div class=fg-wrap><div class=fg-row><div class=fg-main>"]
    p.append(f"<div class=fg-head><span class=fg-lab>{escape(label)} · {escape(code)}</span>"
             f"<span class=fg-score style='color:{col}'>{_fmt(score,1)}</span>"
             f"<span class={cls}>{escape(ko)}</span></div>")
    p.append(f"<div class=fg-gauge><div class=fg-mark style='left:{pos:.1f}%'></div></div>")
    p.append("<div class=fg-ticks><span>0</span><span>25</span><span>50</span>"
             "<span>75</span><span>100</span></div>")
    comps = _fg_comps_html(info.get("components"))
    if comps or note:
        p.append("<div class=fg-foot>")
        p.append(comps)
        if note:
            p.append(f"<div class=fg-note>{note}</div>")
        p.append("</div>")
    if tail:
        p.append(f"<div class=fg-src>{escape(tail)}</div>")
    p.append(f"</div>{side}</div></div>")
    return "".join(p)


def _fear_html(d: dict) -> str:
    """시장 심리 패널(국내 위 / 미국 아래). 데이터가 하나도 없으면 빈 문자열.

    대시보드는 라이브 운영자의 유일한 관제창이라 이 패널의 버그로 페이지 전체가
    죽으면 안 된다 — 전체를 try 로 감싸 실패 시 조용히 빠진다.
    """
    try:
        sent = d.get("sentiment") or {}
        hist = d.get("fear_history") or {}
        if not isinstance(sent, dict):
            return ""
        if not isinstance(hist, dict):
            hist = {}
        rows = []
        kr = sent.get("fear_kr")
        if isinstance(kr, dict):
            kr_series = hist.get("kr") or []
            n_kr = len(kr_series) if isinstance(kr_series, list) else 0
            rows.append(_fear_row(
                kr, kr_series, "국내", "KR", f"누적 {n_kr}포인트", _fg_kr_note(kr),
                tail=_fg_kr_tail(kr)))
        us = sent.get("fear_greed")
        if isinstance(us, dict):
            rows.append(_fear_row(us, hist.get("us") or [], "미국", "US",
                                  "최근 1년", _fg_us_note(us)))
        rows = [r for r in rows if r]
        if not rows:
            return ""
        return ("<div class=sec>시장 심리 (공포 · 탐욕)</div>"
                f"<div class=panel>{''.join(rows)}</div>")
    except Exception:
        return ""


# ───────────────────────── 탭1: 오늘 ─────────────────────────

def _today_html(d: dict) -> str:
    now = d["now"]
    ksess = d.get("kr_session", "closed")
    ussess = d.get("us_session", "closed")
    kr_tradable = bool(d.get("kr_tradable"))
    us_tradable = bool(d.get("us_tradable"))
    expects_polling = bool(d.get("expects_polling"))
    market_open = kr_tradable or us_tradable
    age = d["hb_age"]; hb = d["hb"] or {}
    should = hb.get("should_be_open")
    should_poll = bool(should) if should is not None else expects_polling
    mkts = list(hb.get("markets_open") or [])
    polled = hb.get("polled")
    poll_bad = (hb.get("ok") is False) or (
        bool(mkts) and polled is not None and int(polled) <= 0)
    if should_poll and not mkts and age is not None and age <= 120:
        poll_bad = True
    if should_poll and polled is not None and int(polled) <= 0 and age is not None and age <= 120:
        poll_bad = True
    if age is None or age > 300:
        daemon_txt = "응답없음"
    elif poll_bad:
        daemon_txt = "폴링실패"
    else:
        daemon_txt = "정상"
    lbd = d.get("last_brain_done")
    names = d.get("names", {})
    p = ['<div class="tabpage page-today">', "<div class=grid>"]
    p.append(f"<div class=card><div class=k>데몬</div><div class=v>{_status_dot(age, market_open, hb=hb, expects_polling=expects_polling)}{daemon_txt} "
             f"<small>{'%.0fs'%age if age is not None else '–'}"
             f"{'' if polled is None else f' · polled={polled}'}</small></div></div>")
    p.append("<div class=card><div class=k>장</div>"
             f"<div class=v style='font-size:14px;line-height:1.9'>"
             f"국내 {_session_badge(ksess, tradable=kr_tradable)}<br>"
             f"해외 {_session_badge(ussess, tradable=us_tradable)}</div></div>")
    p.append(f"<div class=card><div class=k>틱</div><div class='v mono'>{hb.get('ticks','–')}</div></div>")
    p.append(f"<div class=card><div class=k>마지막 완주</div><div class='v mono'>{_hms(lbd) if lbd else '–'}</div></div>")
    p.append(_brain_health_card(d))
    p.append("</div>")

    # 시장 심리(공포·탐욕) — 데이터 없으면 통째로 생략
    p.append(_fear_html(d))

    # 진입대기 — 브레인 판단보다 위(무엇을 기다리는지 먼저 보이게)
    p.append(_armed_panel_html(d))

    # 마지막 브레인 판단
    lc = d.get("last_cycle")
    s = d.get("brain_summary") or {}
    p.append("<div class=sec>마지막 브레인 판단</div><div class=panel>")
    if lc:
        cts, cp = lc
        p.append(f"<div class=sub style='margin-bottom:8px'>{_hms(cts)} · "
                 f"제안 {s.get('executed','?')} / 체결 <span class=fill>{s.get('filled','?')}</span> / "
                 f"거부 <span class=veto>{s.get('vetoed','?')}</span></div>")
        p.append(f"<div class=mv>{escape(str(cp.get('market_view','')))}</div>")
    else:
        p.append("<span class=muted>아직 완주한 사이클 없음.</span>")
    # 최근 판단 5건
    decisions = d.get("decisions") or []
    if decisions:
        p.append("<table style='margin-top:12px'><tr><th>시각</th><th>종목명</th><th>액션</th>"
                 "<th>확신도</th><th>판정</th></tr>")
        for dc in decisions:
            vd = str(dc.get("verdict") or "")
            vcls = {"approved": "vd-approved", "vetoed": "vd-vetoed"}.get(vd, "vd-other")
            conv = dc.get("conviction")
            conv_s = f"{float(conv):.2f}" if conv is not None else "–"
            p.append(f"<tr><td class=mono>{_hms(dc['ts'])}</td><td>{_name(dc.get('symbol'), names)}</td>"
                     f"<td class=mono>{escape(str(dc.get('action') or '–'))}</td>"
                     f"<td class=mono>{conv_s}</td>"
                     f"<td><span class={vcls}>{escape(vd or '–')}</span></td></tr>")
        p.append("</table>")
    p.append("</div>")

    # 오늘 공시
    disc = d.get("disclosures") or []
    p.append("<div class=sec>오늘 공시</div><div class=panel>")
    if disc:
        p.append("<table><tr><th>시각</th><th>종목명</th><th>공시명</th><th>경로</th></tr>")
        for e in disc:
            pl = _safe_json(e.get("payload"))
            corp = pl.get("corp_name") or ""
            nm = _name(e.get("symbol"), names) if e.get("symbol") else escape(str(corp))
            route = pl.get("route")
            if route == "wake":
                rchip = "<span class=r-wake>각성</span>"
            elif route == "queue":
                rchip = "<span class=r-queue>큐</span>"
            else:
                rchip = "<span class=chip>–</span>"
            p.append(f"<tr><td class=mono>{_hms(e['ts'])}</td><td>{nm}</td>"
                     f"<td>{escape(str(pl.get('report_nm') or '–'))}</td><td>{rchip}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>오늘 잡힌 중대 공시 없음.</span>")
    p.append("</div></div>")
    return "".join(p)


# ───────────────────────── 탭2: 리서치 ─────────────────────────

def _flow_chip(flow: dict) -> str:
    cls = escape(str(flow.get("cls") or "fl-mute"))
    lab = escape(str(flow.get("label") or "–"))
    return f"<span class={cls}>{lab}</span>"


def _zone_chip(zone: str | None) -> str:
    if not zone:
        return "<span class=muted>–</span>"
    cls, lab = _ZONE_LABEL.get(zone, ("fl-mute", zone))
    return f"<span class={cls}>{escape(lab)}</span>"


def _rr_label(rr) -> str:
    try:
        v = float(rr)
    except (TypeError, ValueError):
        return "–"
    tip = escape(_RR_HELP)
    return f"<span class=mono title=\"{tip}\">손익비 {v:.2f}×</span>"


def _research_html(d: dict) -> str:
    now = d["now"]
    names = d.get("names", {})
    dossiers = d.get("dossiers") or []
    br = d.get("base_rates") or {}
    px = d.get("pos_px") or {}
    pos_by = {str(x["symbol"]): x for x in (d.get("positions") or [])
              if x.get("symbol") and x.get("state") in ("open", "armed")}
    exec_by = index_latest_exec(d.get("research_cycles") or [])
    buy_by = index_latest_by_symbol(d.get("research_buys") or [])
    # 유니버스 종목수: universe.yaml 심볼 기준 → 없으면 base_rates 종목수
    univ_syms = set()
    try:
        import yaml
        u = yaml.safe_load((ROOT / "data" / "universe.yaml").read_text(encoding="utf-8")) or {}
        for lst in u.values():
            for it in (lst or []):
                if it.get("symbol"):
                    univ_syms.add(it["symbol"])
    except Exception:
        pass
    if not univ_syms:
        univ_syms = set((br.get("symbols") or {}).keys())
    univ_n = len(univ_syms)
    fresh_syms = {x["symbol"] for x in dossiers}
    stance_ct = {"bullish": 0, "neutral": 0, "bearish": 0}
    for x in dossiers:
        st = _dossier_stance(x)
        if st in stance_ct:
            stance_ct[st] += 1
    uncovered = max(0, univ_n - len(fresh_syms & univ_syms)) if univ_n else 0

    p = ['<div class="tabpage page-research">', "<div class=grid>"]
    p.append(f"<div class=card><div class=k>유니버스</div><div class='v mono'>{univ_n}</div></div>")
    p.append(f"<div class=card><div class=k>신선 도시에</div><div class='v mono'>{len(dossiers)}</div></div>")
    p.append(f"<div class=card><div class=k>stance 분포</div><div class=v style='font-size:15px'>"
             f"<span class=pos>{stance_ct['bullish']}</span> / "
             f"<span class=muted>{stance_ct['neutral']}</span> / "
             f"<span class=neg>{stance_ct['bearish']}</span></div></div>")
    p.append(f"<div class=card><div class=k>미커버</div><div class='v mono'>{uncovered}</div></div>")
    p.append("</div>")

    p.append("<div class=sec>도시에 (강세→중립→약세 · 클릭해 가설·흐름)</div><div class=panel>")
    p.append(f"<div class=dos-help>{escape(_RR_HELP)} "
             "행을 열면 가설 전문과, 이 도시에 이후 매수 제안이 어디서 끊겼는지가 보인다.</div>")
    if dossiers:
        p.append("<div class=dos-list>")
        for x in dossiers:
            sym = str(x.get("symbol") or "")
            stance = _dossier_stance(x)
            price = px.get(sym)
            flow = build_dossier_flow(
                x, price=price, position=pos_by.get(sym),
                last_exec=exec_by.get(sym), last_buy=buy_by.get(sym))
            zone = flow.get("zone")
            conv = x.get("conviction")
            conv_s = f"{float(conv):.2f}" if conv is not None else "–"
            age_h = (now - float(x["created_at"])) / 3600 if x.get("created_at") else None
            age_s = f"{age_h:.0f}h" if age_h is not None else "–"
            thesis = (x.get("thesis") or "").strip()
            zone_s = "–"
            if x.get("entry_low") is not None and x.get("entry_high") is not None:
                zone_s = f"{_fmt(x['entry_low'],2)}~{_fmt(x['entry_high'],2)}"
            inval_s = _fmt(x.get("invalidation"), 2) if x.get("invalidation") is not None else "–"
            tgt_s = _fmt(x.get("target"), 2) if x.get("target") is not None else "–"
            px_s = _fmt(price, 2) if price is not None else "–"
            # 펼침 여부는 클라 localStorage 가 복원(서버 open 강제 금지 — 리프레시마다 다시 열림 방지).
            p.append(f'<details class=dos-card data-sym="{escape(sym)}">')
            p.append("<summary>")
            p.append(f"<span class=dos-name>{_name(sym, names)}</span>")
            p.append(_stance_badge(stance))
            p.append(_flow_chip(flow))
            p.append(_zone_chip(zone))
            p.append("<span class=dos-meta>")
            p.append(_rr_label(x.get("rr")))
            p.append(f"<span class=mono>확신 {conv_s}</span>")
            p.append(f"<span class=mono>{age_s}</span>")
            p.append("</span></summary>")
            p.append("<div class=dos-body>")
            p.append("<div class=dos-levels>")
            p.append(f"<div><div class=k>현재가</div><div class=v>{px_s}</div></div>")
            p.append(f"<div><div class=k>진입존</div><div class=v>{zone_s}</div></div>")
            p.append(f"<div><div class=k>무효화(손절)</div><div class=v>{inval_s}</div></div>")
            p.append(f"<div><div class=k>목표</div><div class=v>{tgt_s}</div></div>")
            p.append(f"<div><div class=k title=\"{escape(_RR_HELP)}\">손익비</div>"
                     f"<div class=v>{_rr_label(x.get('rr'))}</div></div>")
            p.append(f"<div><div class=k>시장</div><div class=v>"
                     f"{escape(str(x.get('market') or '–'))}</div></div>")
            p.append("</div>")
            if thesis:
                p.append(f"<div class=dos-thesis>{escape(thesis)}</div>")
            else:
                p.append("<div class='dos-thesis muted'>가설 없음.</div>")
            detail = str(flow.get("detail") or "").strip()
            p.append("<div class=dos-flow>")
            p.append(f"<div>흐름 {_flow_chip(flow)} · 존 {_zone_chip(zone)}</div>")
            if detail:
                # 검증 거부 사유는 길 수 있어 800자까지
                p.append(f"<div class=fl-detail>{escape(detail[:800])}</div>")
            p.append("</div></div></details>")
        p.append("</div>")
    else:
        p.append("<span class=muted>신선한 도시에 없음.</span>")
    p.append("</div>")

    # 활성 베이스레이트
    p.append("<div class=sec>활성 베이스레이트</div><div class=panel>")
    active_rows = []
    for sym, v in (br.get("symbols") or {}).items():
        for name in (v.get("active_now") or []):
            setup = (v.get("setups") or {}).get(name) or {}
            active_rows.append((sym, name, setup))
    if active_rows:
        p.append("<table><tr><th>종목명</th><th>셋업</th><th>10봉 승률</th><th>평균수익</th><th>표본</th></tr>")
        for sym, name, setup in active_rows:
            st10 = (setup.get("stats") or {}).get("10") or {}
            wr = st10.get("win_rate"); ar = st10.get("avg_ret_pct"); nn = st10.get("n")
            wr_s = f"{wr*100:.0f}%" if wr is not None else "–"
            ar_s = f"{ar:+.2f}%" if ar is not None else "–"
            acls = "pos" if (ar or 0) >= 0 else "neg"
            n_s = str(nn) if nn is not None else "–"
            if setup.get("small_sample"):
                n_s += " <span class=warn>&#9888; 표본부족</span>"
            p.append(f"<tr><td>{_name(sym, names)}</td><td>{escape(str(name))}</td>"
                     f"<td class=mono>{wr_s}</td><td class='mono {acls}'>{ar_s}</td>"
                     f"<td class=mono>{n_s}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>지금 활성 셋업 없음.</span>")
    p.append("</div>")

    # Athena 실행 로그
    p.append("<div class=sec>Athena 실행 로그</div><div class=panel>")
    runs = d.get("athena_runs") or []
    if runs:
        p.append("<table><tr><th>시각</th><th>시장</th><th>완료</th><th>실패</th><th>데드라인 중단</th></tr>")
        for e in runs:
            pl = _safe_json(e.get("payload"))
            dl = "예" if pl.get("stopped_by_deadline") else "–"
            p.append(f"<tr><td class=mono>{_hms(e['ts'])}</td><td>{escape(str(pl.get('market') or '–'))}</td>"
                     f"<td class=mono>{pl.get('done','–')}</td>"
                     f"<td class=mono>{pl.get('failed','–')}</td><td class=mono>{dl}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>Athena 실행 기록 없음.</span>")
    p.append("</div></div>")
    return "".join(p)


# ───────────────────────── 탭3: 성과 ─────────────────────────

def _closed_ret_pct(c: dict) -> float | None:
    """청산 포지션 행별 수익률(%): pnl / (avg_price*qty). 원가<=0 이면 None."""
    try:
        cost = float(c.get("avg_price") or 0) * float(c.get("qty") or 0)
        if cost > 0 and c.get("pnl") is not None:
            return float(c["pnl"]) / cost * 100
    except (TypeError, ValueError):
        pass
    return None


def _fmt_manager_epoch(ep: str) -> dict:
    """에포크 문자열 → 대시보드용 {label, prompt, badges}."""
    s = str(ep or "?").strip()
    badges: list[str] = []
    if s.endswith(":fallback"):
        s = s[:-9]
        badges.append("폴백")
    legacy = s.startswith("legacy@") or s == "unknown"
    model, _, ph = s.partition("@")
    ph = ph or "?"
    short = f"{ph[:6]}…" if len(ph) > 8 else ph
    if legacy:
        return {"label": "레거시", "prompt": "도입 전 기록", "badges": badges or ["역채우기"]}
    if model == "unknown" or not model:
        return {"label": "미기록", "prompt": short, "badges": badges}
    return {"label": model, "prompt": short, "badges": badges}


def _sleeve_ko(sleeve: str | None) -> str:
    m = {"brain": "뇌", "value": "밸류"}
    return m.get(str(sleeve or "").lower(), sleeve or "–")


def _shadow_status_ko(st: str | None) -> str:
    m = {"armed": "진입대기", "gap_armed": "갭 진입대기",
         "vetoed": "검증거부", "gate_rejected": "게이트", "gap_rejected": "갭거부",
         "buy_blocked": "매수차단", "no_dossier": "무도시에", "frozen": "뇌동결"}
    return m.get(str(st or ""), st or "–")


def _sym_display(sym: str, names: dict, *, show_code: bool = False) -> str:
    """종목명 우선. show_code=True 면 이름 아래 코드(작게)."""
    sym = str(sym or "")
    nm = names.get(sym) or sym
    if show_code and nm != sym:
        return (f"{escape(str(nm))}<br><span class=muted><small class=mono>"
                f"{escape(sym)}</small></span>")
    return escape(str(nm))


def _epoch_badges_html(badges: list[str]) -> str:
    if not badges:
        return "–"
    return " ".join(f"<span class=chip>{escape(b)}</span>" for b in badges)


def _gate_postmortem_html(pm: dict | None) -> str:
    """성과 탭 — actual_closed / counterfactual 분리 (J10). 나란히 비교 금지."""
    if not pm:
        return ("<div class=sec>게이트 사후분석</div><div class=panel>"
                "<span class=muted>data/gate_postmortem.json 없음 — "
                "<code class=mono>python scripts/_gate_postmortem.py</code></span></div>")
    p: list[str] = []
    p.append("<div class=sec>게이트 사후분석 <span class=muted>(분리 표시)</span></div>"
             "<div class=panel>")
    note = pm.get("comparison_note") or ""
    if pm.get("comparison_forbidden"):
        p.append(f"<div class=sub style='margin:-4px 0 10px;color:#ffb454'>"
                 f"&#9888; <b>비교 금지</b> — {escape(note)}</div>")
    actual = pm.get("actual_closed") or {}
    cf = pm.get("counterfactual") or {}
    cf_d5 = (cf.get("overall") or {}).get("d5") or {}
    wr_a = actual.get("win_rate")
    wr_cf = cf_d5.get("win_rate")
    wr_a_s = f"{wr_a * 100:.0f}%" if wr_a is not None else "–"
    wr_cf_s = f"{wr_cf * 100:.0f}%" if wr_cf is not None else "–"
    p.append("<div class=grid>")
    p.append(f"<div class=card><div class=k>실제 체결 (actual_closed)</div>"
             f"<div class='v mono'>{actual.get('n', 0)}건 · 승률 {wr_a_s}</div>"
             f"<div class=sub style='margin-top:6px'>{escape(actual.get('definition') or '')}</div></div>")
    p.append(f"<div class=card><div class=k>막힌 BUY 반사실 (d5)</div>"
             f"<div class='v mono'>{cf_d5.get('n', 0)}건 · 승률 {wr_cf_s}</div>"
             f"<div class=sub style='margin-top:6px'>{escape(cf.get('definition') or '')}</div>"
             f"<div class=sub>{escape(cf.get('cost_model') or '')}<br>"
             f"{escape(cf.get('stop_model') or '')}</div></div>")
    p.append("</div>")
    buckets = pm.get("blocked_buckets") or {}
    if buckets:
        p.append("<div class=sub>차단 사유 버킷</div><table>"
                 "<tr><th>사유</th><th>건수</th></tr>")
        for bk, cnt in list(buckets.items())[:10]:
            p.append(f"<tr><td>{escape(str(bk))}</td><td class=mono>{cnt}</td></tr>")
        p.append("</table>")
    asof = pm.get("asof")
    if asof:
        p.append(f"<div class=sub style='margin-top:8px'>기준 {escape(str(asof))}</div>")
    p.append("</div>")
    return "".join(p)


def _read_perf() -> dict | None:
    """0-F 성과(NAV·슬리브·신호). 실패해도 대시보드는 그대로."""
    try:
        import yaml
        from src.dashboard_perf import gather_perf
        from src.engine.store import Store
        raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        return gather_perf(Store(DB, readonly=True), ROOT / "data", raw)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def _pp(v, nd: int = 2) -> str:
    """비율 → 부호 있는 % 문자열 + 색 클래스."""
    if v is None:
        return "<span class=muted>–</span>"
    cls = "pos" if v >= 0 else "neg"
    return f"<span class={cls}>{v * 100:+.{nd}f}%</span>"


def _curve_svg(curve: list[dict], w: int = 460, h: int = 120) -> str:
    pts = [c for c in curve if c.get("twr") is not None]
    if len(pts) < 2:
        return "<span class=muted>곡선 데이터 부족</span>"
    vals = [c["twr"] for c in pts] + [c["bench"] for c in pts if c.get("bench") is not None] + [0.0]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1e-9
    def x(i): return 4 + i * (w - 8) / (len(pts) - 1)
    def y(v): return 6 + (hi - v) * (h - 12) / span
    def poly(key, color, width):
        seg = [f"{x(i):.1f},{y(c[key]):.1f}" for i, c in enumerate(pts) if c.get(key) is not None]
        return (f"<polyline fill=none stroke='{color}' stroke-width='{width}' points='{' '.join(seg)}'/>"
                if len(seg) >= 2 else "")
    zero = f"<line x1=0 x2={w} y1={y(0):.1f} y2={y(0):.1f} stroke='#2a3242' stroke-dasharray='3 3'/>"
    return (f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}' preserveAspectRatio=none>"
            f"{zero}{poly('bench', '#8b94a3', 1.5)}{poly('twr', '#5aa9ff', 2.2)}</svg>")


_SIG_STATUS = {"effective": ("유효", "#3ddc84"), "harmful": ("역효과", "#ff5c63"),
               "inconclusive": ("판단 보류", "#8b94a3"), "no_data": ("데이터 없음", "#4b5563")}
_SLEEVE_KO = {"value": "밸류", "brain": "뇌", "close_scan": "close_scan", "other": "기타",
              "income": "배당·이자"}


def _sleeve_bars(s: dict, s_m1: dict) -> str:
    keys = [k for k in ("value", "brain", "close_scan", "other", "income") if k in s]
    if not keys:
        return "<span class=muted>슬리브 데이터 없음 — argus nav-backfill --sleeves --apply</span>"
    mx = max(abs((s[k].get("contrib") or 0)) for k in keys) or 1e-9
    rows = []
    for k in keys:
        c = s[k].get("contrib") or 0.0
        wpct = abs(c) / mx * 48
        color = "#3ddc84" if c >= 0 else "#ff5c63"
        bar = (f"<div style='position:relative;height:10px;background:#1b2130;border-radius:3px'>"
               f"<div style='position:absolute;top:0;height:10px;{'left:50%' if c >= 0 else f'right:50%'};"
               f"width:{wpct:.1f}%;background:{color};border-radius:3px'></div>"
               f"<div style='position:absolute;left:50%;top:-2px;height:14px;border-left:1px solid #3a4356'></div></div>")
        m1 = (s_m1.get(k) or {}).get("contrib")
        roc = s[k].get("return_on_capital")
        rows.append(f"<tr><td style='width:84px'>{_SLEEVE_KO[k]}</td><td>{bar}</td>"
                    f"<td class=mono style='text-align:right'>{_pp(c)}</td>"
                    f"<td class=mono style='text-align:right'>{_pp(m1)}</td>"
                    f"<td class=mono style='text-align:right'>{_pp(roc, 1) if k != 'income' else ''}</td></tr>")
    return ("<table><tr><th>슬리브</th><th>누적 기여(%p)</th><th style='text-align:right'>누적</th>"
            "<th style='text-align:right'>최근 30일</th><th style='text-align:right'>원가 대비</th></tr>"
            + "".join(rows) + "</table>")


def _vol_s(v) -> str:
    return "–" if v is None else f"{v * 100:.1f}%"


def _perf_strip_html(d: dict) -> str:
    """탭 위 한 줄 — TOTAL·KR·US 누적 TWR vs 지수."""
    pf = d.get("perf") or {}
    nav = pf.get("nav") or {}
    if not nav or not (nav.get("TOTAL") or {}).get("last"):
        return ""
    items = []
    for b in ("TOTAL", "KR", "US"):
        x = nav.get(b) or {}
        s = x.get("summary") or {}
        if not s.get("n_days"):
            continue
        bench = f" <span class=muted>vs 지수</span> {_pp(s.get('bench'))}" if s.get("bench") is not None else ""
        items.append(f"<b>{b}</b> {_pp(s.get('twr'))}{bench} <span class=muted>· 1주</span> {_pp(x['w1']['twr'])}")
    first = (nav.get("TOTAL") or {}).get("first") or "-"
    last = (nav.get("TOTAL") or {}).get("last") or "-"
    return (f"<div class=panel style='margin-top:12px;font-size:13px'>"
            f"<span class=muted>성과 {first}~{last} · 시간가중</span> &nbsp; "
            + " &nbsp;│&nbsp; ".join(items) + "</div>")


def _perf_card_html(d: dict) -> str:
    """0-F 성과 카드 — NAV(TWR·지수·노출 매칭 초과·MDD) · 곡선 · 슬리브 기여 · 신호 상태."""
    pf = d.get("perf") or {}
    if pf.get("error"):
        return f"<div class=panel><span class=muted>성과 카드 오류: {escape(pf['error'])}</span></div>"
    nav = pf.get("nav") or {}
    if not nav or not any((nav.get(b) or {}).get("last") for b in ("KR", "US")):
        return ("<div class=panel><span class=muted>NAV 원장이 비어 있음 — "
                "argus nav-backfill --sleeves --apply 로 채우거나 장 마감 후 첫 기록을 기다리세요.</span></div>")
    p = ["<div class=panel style='margin-bottom:16px'>",
         "<div style='display:flex;justify-content:space-between;align-items:baseline'>"
         "<b>성과 · 일별 NAV 원장</b>"
         f"<span class=muted style='font-size:12px'>{escape(str((nav.get('TOTAL') or {}).get('first') or '-'))} ~ "
         f"{escape(str((nav.get('TOTAL') or {}).get('last') or '-'))} · 시간가중(TWR) · 입출금 제외</span></div>",
         "<table style='margin-top:10px'><tr><th>장부</th><th>누적</th><th>지수</th><th>지수 대비</th>"
         "<th>노출 매칭 초과</th><th>1주</th><th>1개월</th><th>최대낙폭</th><th>변동성</th>"
         "<th>샤프</th><th>노출</th></tr>"]
    for b in ("TOTAL", "KR", "US"):
        x = nav.get(b) or {}
        s = x.get("summary") or {}
        if not s.get("n_days"):
            continue
        sh = "–" if s.get("sharpe") is None else f"{s['sharpe']:.2f}"
        expo = x.get("exposure")
        p.append(f"<tr><td><b>{b}</b>{' <small class=muted>' + escape(str(x.get('bench_symbol'))) + '</small>' if b != 'TOTAL' else ''}</td>"
                 f"<td class=mono>{_pp(s.get('twr'))}</td><td class=mono>{_pp(s.get('bench'))}</td>"
                 f"<td class=mono>{_pp(s.get('excess'))}</td>"
                 f"<td class=mono>{_pp(s.get('exposure_matched_excess'))}</td>"
                 f"<td class=mono>{_pp(x['w1']['twr'])}</td><td class=mono>{_pp(x['m1']['twr'])}</td>"
                 f"<td class=mono>{_pp(s.get('max_drawdown'))}</td>"
                 f"<td class=mono>{_vol_s(s.get('vol_annual'))}</td>"
                 f"<td class=mono>{sh}</td>"
                 f"<td class=mono>{'–' if expo is None else f'{expo*100:.0f}%'}</td></tr>")
    p.append("</table>")
    p.append("<div class=muted style='font-size:11px;margin-top:4px'>노출 매칭 초과 = 그날 주식 비중만큼 "
             "지수를 들었을 때보다 얼마나 나았나(현금 효과 제거). 파랑=계좌, 회색=지수.</div>")
    p.append("<div style='display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:10px'>")
    for b in ("KR", "US"):
        x = nav.get(b) or {}
        p.append(f"<div><div class=muted style='font-size:12px'>{b} 누적 vs {escape(str(x.get('bench_symbol') or ''))}</div>"
                 f"{_curve_svg(x.get('curve') or [])}</div>")
    p.append("</div>")
    sl, sl_m1 = pf.get("sleeves") or {}, pf.get("sleeves_m1") or {}
    p.append("<div style='display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px'>")
    for b in ("KR", "US"):
        s = sl.get(b) or {}
        rng = s.get("_range") or ["-", "-"]
        res = (s.get("_check") or {}).get("max_abs_residual")
        res_s = "" if res is None else f" · 대사 잔차 최대 {res:,.2f}"
        p.append(f"<div><div class=muted style='font-size:12px'>{b} 슬리브 기여 ({rng[0]}~{rng[1]}{res_s})</div>"
                 f"{_sleeve_bars(s, sl_m1.get(b) or {})}</div>")
    p.append("</div>")
    sig = pf.get("signals") or {}
    rows = sig.get("rows") or []
    p.append(f"<div style='margin-top:14px'><div class=muted style='font-size:12px'>신호 레지스트리 "
             f"({escape(str(sig.get('today') or '미실행'))} · 지수 대비 20일 초과 스프레드, 종목 부트스트랩 95% CI)</div>")
    if not rows:
        p.append("<span class=muted>argus signals 를 한 번 돌리면 표시됩니다.</span>")
    else:
        p.append("<table><tr><th>신호</th><th>시장</th><th>비교</th><th>n</th><th>스프레드</th>"
                 "<th>95% CI</th><th>최근 60일</th><th>상태</th></tr>")
        for r in rows:
            lab, color = _SIG_STATUS.get(r.get("status"), (str(r.get("status")), "#8b94a3"))
            ci = r.get("ci95")
            sp = r.get("spread_pp")
            rec = r.get("recent60")
            p.append(f"<tr title='{escape(str(r.get('note') or ''))}'><td>{escape(r['id'])}</td>"
                     f"<td>{escape(str(r['market']))}</td><td>{escape(str(r.get('name') or ''))}</td>"
                     f"<td class=mono>{r.get('n_treat') if r.get('n_treat') is not None else '–'}/"
                     f"{r.get('n_base') if r.get('n_base') is not None else '–'}</td>"
                     f"<td class=mono>{'–' if sp is None else f'{sp:+.2f}'}</td>"
                     f"<td class=mono>{'–' if not ci else f'[{ci[0]:+.2f}, {ci[1]:+.2f}]'}</td>"
                     f"<td class=mono>{'–' if rec is None else f'{rec:+.2f}'}</td>"
                     f"<td><span style='color:{color};font-weight:600'>{lab}</span></td></tr>")
        p.append("</table>")
    p.append("</div></div>")
    return "".join(p)


def _perf_html(d: dict) -> str:
    t = d.get("trades")
    names = d.get("names", {})
    p = ['<div class="tabpage page-perf">']
    try:
        p.append(_perf_card_html(d))
    except Exception as e:  # noqa: BLE001 — 성과 카드 오류가 탭을 막지 않게
        p.append(f"<div class=panel><span class=muted>성과 카드 오류: {escape(str(e))}</span></div>")
    if not t or (t.get("n", 0) == 0 and not t.get("closed")):
        # store 기준: 청산 없어도 카드는 0으로 보여줄 수 있음
        if not t:
            p.append("<div class=panel><span class=muted>성과 데이터 없음.</span></div>")
        else:
            n = 0
            p.append("<div class=grid>")
            p.append("<div class=card><div class=k>승률</div><div class='v'>– "
                     "<small>0승 0패</small></div></div>")
            p.append(f"<div class=card><div class=k>진입거래</div><div class='v mono'>{t.get('entries',0)}</div></div>")
            p.append("<div class=card><div class=k>청산거래</div><div class='v mono'>0</div></div>")
            p.append("<div class=card><div class=k>실현손익 <small>₩환산</small></div>"
                     "<div class='v mono'>0</div></div>")
            p.append("<div class=card><div class=k>수익률 <small>원금대비</small></div>"
                     "<div class='v mono'>–</div></div>")
            p.append("</div>")
    else:
        n = t["n"]; wr = t["win_rate"]
        wr_s = f"{wr*100:.0f}%" if wr is not None else "–"
        rk = t.get("realized_krw"); rt = t.get("ret_total")
        rkcls = "pos" if (rk or 0) >= 0 else "neg"
        rtcls = "pos" if (rt or 0) >= 0 else "neg"
        # 요약 카드 5개
        p.append("<div class=grid>")
        p.append(f"<div class=card><div class=k>승률</div><div class='v'>{wr_s} "
                 f"<small>{t['wins']}승 {t['losses']}패</small></div></div>")
        p.append(f"<div class=card><div class=k>진입거래</div><div class='v mono'>{t.get('entries',0)}</div></div>")
        p.append(f"<div class=card><div class=k>청산거래</div><div class='v mono'>{n}</div></div>")
        p.append(f"<div class=card><div class=k>실현손익 <small>₩환산</small></div>"
                 f"<div class='v mono {rkcls}'>{_fmt(rk) if rk is not None else '–'}</div></div>")
        p.append(f"<div class=card><div class=k>수익률 <small>원금대비</small></div>"
                 f"<div class='v mono {rtcls}'>{('%+.2f%%'%rt) if rt is not None else '–'}</div></div>")
        p.append("</div>")
        if n < 5:
            p.append(f"<div class=sub style='margin:-6px 0 10px'>&#9888; 표본 {n}건 — 승률·수익률은 아직 표본이 작습니다.</div>")

    # 알파
    alpha = d.get("alpha") or []
    if alpha:
        p.append("<div class=sec>알파 (지수 B&H 대비, 첫 체결일 기준·평가수익률)</div><div class=panel>")
        p.append("<table><tr><th>시장</th><th>시작</th><th>포트폴리오</th><th>벤치마크</th>"
                 "<th>지수 수익률</th><th>알파</th></tr>")
        for a in alpha:
            pr = a["port_ret"]; br = a.get("bench_ret"); al = a.get("alpha")
            prc = "pos" if pr >= 0 else "neg"
            brs = ("%+.2f%%" % br) if br is not None else "–"
            als = ("%+.2f%%p" % al) if al is not None else "–"
            alc = "pos" if (al or 0) >= 0 else "neg"
            p.append(f"<tr><td>{escape(a['market'])}</td><td class=mono>{a['since']}~</td>"
                     f"<td class='mono {prc}'>{pr:+.2f}%</td><td>{escape(a['bench'])}</td>"
                     f"<td class=mono>{brs}</td><td class='mono {alc}'><b>{als}</b></td></tr>")
        p.append("</table></div>")

    # 전략별 성과
    closed = d.get("closed_pos") or []
    p.append("<div class=sec>전략별 성과 (store 청산)</div><div class=panel>")
    if closed:
        agg: dict[str, dict] = {}
        for c in closed:
            strat = c.get("strategy") or "–"
            a = agg.setdefault(strat, {"n": 0, "wins": 0, "total_pnl": 0.0, "rets": []})
            a["n"] += 1
            if (c.get("pnl") or 0) > 0:
                a["wins"] += 1
            a["total_pnl"] += float(c.get("pnl") or 0)
            rp = _closed_ret_pct(c)
            if rp is not None:
                a["rets"].append(rp)
        p.append("<table><tr><th>전략</th><th>거래수</th><th>승률</th><th>실현손익</th><th>평균수익률</th></tr>")
        for strat, a in sorted(agg.items(), key=lambda kv: kv[1]["n"], reverse=True):
            wr = a["wins"] / a["n"] if a["n"] else None
            wr_s = f"{wr*100:.0f}%" if wr is not None else "–"
            tp = a["total_pnl"]; tpcls = "pos" if tp >= 0 else "neg"
            ar = sum(a["rets"]) / len(a["rets"]) if a["rets"] else None
            ar_s = f"{ar:+.2f}%" if ar is not None else "–"
            arcls = "pos" if (ar or 0) >= 0 else "neg"
            p.append(f"<tr><td>{escape(str(strat))}</td><td class=mono>{a['n']}</td>"
                     f"<td class=mono>{wr_s}</td><td class='mono {tpcls}'>{_fmt(tp,0)}</td>"
                     f"<td class='mono {arcls}'>{ar_s}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>청산 표본 없음.</span>")
    p.append("</div>")

    # 도시에 A/B
    p.append("<div class=sec>도시에 기반 vs 비도시에</div>")
    if closed:
        buckets = {True: {"n": 0, "wins": 0, "rets": []}, False: {"n": 0, "wins": 0, "rets": []}}
        for c in closed:
            meta = _safe_json(c.get("meta"))
            key = bool(meta.get("dossier_id"))
            b = buckets[key]
            b["n"] += 1
            if (c.get("pnl") or 0) > 0:
                b["wins"] += 1
            rp = _closed_ret_pct(c)
            if rp is not None:
                b["rets"].append(rp)
        p.append("<div class=grid>")
        for key, label in ((True, "도시에 기반"), (False, "비도시에")):
            b = buckets[key]
            wr = b["wins"] / b["n"] if b["n"] else None
            wr_s = f"{wr*100:.0f}%" if wr is not None else "–"
            ar = sum(b["rets"]) / len(b["rets"]) if b["rets"] else None
            ar_s = f"{ar:+.2f}%" if ar is not None else "–"
            arcls = "pos" if (ar or 0) >= 0 else "neg"
            p.append(f"<div class=card><div class=k>{label}</div>"
                     f"<div class='v mono' style='font-size:16px'>{b['n']}건 · 승률 {wr_s}</div>"
                     f"<div class='mono {arcls}' style='margin-top:4px'>평균수익률 {ar_s}</div></div>")
        p.append("</div>")
    else:
        p.append("<div class=panel><span class=muted>청산 표본 없음.</span></div>")

    # 측정층 — 그림자 · 캘리브레이션 · 매니저
    inst = d.get("instrumentation") or {}
    sh = inst.get("shadow") or {}
    cal = inst.get("calibration") or {}
    mgr = inst.get("manager_epochs") or {}
    ov = sh.get("overall") or {}
    p.append("<div class=sec>측정층</div>")
    p.append("<div class=sub style='margin:-4px 0 10px'>"
             "그림자 장부 · 확신도 캘리브레이션 · 매니저 세대</div>")
    p.append("<div class=panel>")
    n_sc = ov.get("n_scored") or 0
    n_op = ov.get("n_open") or 0
    n_pe = ov.get("n_pending") or 0
    wr_sh = ov.get("win_rate")
    wr_s = f"{wr_sh*100:.0f}%" if wr_sh is not None else "–"
    avg_sh = ov.get("avg_ret_pct")
    avg_s = f"{avg_sh:+.2f}%" if avg_sh is not None else "–"
    avg_cls = "pos" if (avg_sh or 0) >= 0 else "neg"
    cal_on = cal.get("calibrated")
    ss = ov.get("small_sample")
    ss_note = (f"<div class=sub style='margin:8px 0 0'>&#9888; 채점 {n_sc}건 — "
               "표본 부족. 이 숫자로 메인·슬리브를 바꾸지 마라</div>"
               if ss or n_sc < 20 else
               "<div class=sub style='margin:8px 0 0'>"
               "측정 참고. 평가 프로토콜은 체크리스트 — 이 화면에서 승격하지 마라</div>")
    p.append(f"<div class=grid>"
             f"<div class=card><div class=k>그림자 채점</div>"
             f"<div class='v mono'>{n_sc}"
             f"<small> 미채점 {n_op} · 대기 {n_pe}</small></div></div>"
             f"<div class=card><div class=k>그림자 승률</div>"
             f"<div class='v mono'>{wr_s}</div></div>"
             f"<div class=card><div class=k>그림자 평균수익</div>"
             f"<div class='v mono {avg_cls}'>{avg_s}</div></div>"
             f"<div class=card><div class=k>확신 캘리브레이션</div>"
             f"<div class='v'>{'적용' if cal_on else '대기'}"
             f"<small class=mono> n={cal.get('n',0)}</small></div></div>"
             f"<div class=card><div class=k>매니저 결정</div>"
             f"<div class='v mono'>{mgr.get('n',0)}"
             f"<small> 폴백 {mgr.get('fallback_n',0)}</small></div></div>"
             f"</div>{ss_note}")
    va = sh.get("verifier_value_add") or {}
    if va.get("delta_pp") is not None:
        dp = va["delta_pp"]
        v_avg = va.get("vetoed_avg_ret_pct")
        f_avg = va.get("filled_actual_avg_ret_pct")
        v_s = f"{v_avg:+.2f}%" if v_avg is not None else "–"
        f_s = f"{f_avg:+.2f}%" if f_avg is not None else "–"
        p.append(f"<div class=sub>검증 부가가치 "
                 f"<span class='mono {'pos' if dp >= 0 else 'neg'}'>{dp:+.2f}pp</span> "
                 f"<span class=muted>(거부 가정 {v_s} vs 실체결 {f_s})</span></div>")
    by_b = sh.get("by_bucket") or {}
    if by_b:
        p.append("<div class=sub>차단 사유별 그림자</div>"
                 "<table><tr><th>사유</th><th>n</th><th>승률</th><th>평균수익</th></tr>")
        for bk, agg in sorted(by_b.items(), key=lambda x: -(x[1].get("n") or 0)):
            if not agg.get("n"):
                continue
            wr = agg.get("win_rate")
            wr_b = f"{wr*100:.0f}%" if wr is not None else "–"
            ar = agg.get("avg_ret_pct")
            ar_b = f"{ar:+.2f}%" if ar is not None else "–"
            ar_cls = "pos" if (ar or 0) >= 0 else "neg"
            p.append(f"<tr><td>{escape(str(bk))}</td><td class=mono>{agg['n']}</td>"
                     f"<td class=mono>{wr_b}</td>"
                     f"<td class='mono {ar_cls}'>{ar_b}</td></tr>")
        p.append("</table>")
    by_ep = mgr.get("by_epoch") or {}
    if by_ep:
        p.append("<div class=sub>매니저 세대 <span class=muted>(최근 30일)</span></div>"
                 "<table><tr><th>모델</th><th>프롬프트</th><th>태그</th><th>결정</th></tr>")
        for ep, cnt in list(by_ep.items())[:6]:
            fe = _fmt_manager_epoch(ep)
            p.append(f"<tr><td><b>{escape(fe['label'])}</b></td>"
                     f"<td class=mono>{escape(fe['prompt'])}</td>"
                     f"<td>{_epoch_badges_html(fe['badges'])}</td>"
                     f"<td class=mono>{cnt}</td></tr>")
        p.append("</table>")
    pending = inst.get("recent_pending") or []
    if pending:
        p.append("<div class=sub>대기 중 그림자 <span class=muted>(armed · 미체결)</span></div>"
                 "<table><tr><th>종목</th><th>트랙</th><th>상태</th><th>진입가</th></tr>")
        for r in pending:
            sym = r.get("symbol") or ""
            ep = r.get("entry_price")
            ep_s = f"{ep:,.0f}" if isinstance(ep, (int, float)) else escape(str(ep or "–"))
            p.append(f"<tr><td>{_sym_display(sym, names)}</td>"
                     f"<td>{escape(_sleeve_ko(r.get('sleeve')))}</td>"
                     f"<td>{escape(_shadow_status_ko(r.get('block_status')))}</td>"
                     f"<td class=mono>{ep_s}</td></tr>")
        p.append("</table>")
    p.append("</div>")

    p.append(_gate_postmortem_html(d.get("gate_postmortem")))

    # 거래별 실현손익 (store 청산 — 전략별 성과와 동일 원천)
    p.append("<div class=sec>실현손익 (거래별)</div><div class=panel>")
    if t and t["closed"]:
        p.append("<table><tr><th>거래일자</th><th>시장</th><th>종목명</th><th>전략</th>"
                 "<th>매수가</th><th>매도가</th><th>실현손익</th><th>수익률</th></tr>")
        for c in reversed(t["closed"]):
            cls = "pos" if c["net"] > 0 else "neg"
            mk = c.get("market") or ""
            dp = 0 if mk == "KR" else 2
            buy_s = _fmt(c.get("avg_price"), dp) if c.get("avg_price") is not None else "–"
            sell_s = _fmt(c.get("exit_price"), dp) if c.get("exit_price") is not None else "–"
            val = f"${c['net']:,.2f}" if mk == "US" else f"{c['net']:,.0f}"
            rp = ("%+.2f%%" % c["ret_pct"]) if c.get("ret_pct") is not None else "–"
            strat = c.get("strategy") or "–"
            p.append(f"<tr><td class=mono>{_fmt_ts(c.get('ts'))}</td><td>{escape(mk)}</td>"
                     f"<td>{_pos_name(c, names)}</td><td>{escape(str(strat))}</td>"
                     f"<td class=mono>{buy_s}</td><td class=mono>{sell_s}</td>"
                     f"<td class='mono {cls}'>{val}</td><td class='mono {cls}'>{rp}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>아직 청산된 거래 없음.</span>")
    p.append("</div></div>")
    return "".join(p)


# ───────────────────────── 탭4: 밸류 ─────────────────────────

def _is_value_pos(x: dict) -> bool:
    """밸류 트랙 포지션인가 — strategy='value' 또는 meta.source='value'."""
    return (x.get("strategy") == "value"
            or _safe_json(x.get("meta")).get("source") == "value")


def _sleeve_base(vcfg: dict, snap: dict | None, m: str) -> float:
    """슬리브 예산의 기준 금액 — RiskGate._exposure_base 와 같은 기준.

    exposure_base='equity' 면 실계좌 스냅샷의 현금+평가(시장별), 산출 실패·0 이하면
    capital 폴백(대시보드는 read-only — 절대 예외를 올리지 않는다).
    """
    cap = float((vcfg.get("capital") or {}).get(m) or 0)
    if str(vcfg.get("exposure_base") or "capital").lower() != "equity":
        return cap
    try:
        s = snap or {}
        eq = (float((s.get("cash") or {}).get(m) or 0)
              + float((s.get("market_value") or {}).get(m) or 0))
    except (TypeError, ValueError, AttributeError):
        return cap
    return eq if eq > 0 else cap


def _value_html(d: dict) -> str:
    now = d["now"]
    names = d.get("names", {})
    vcfg = d.get("value_cfg") or {}
    px = d.get("pos_px", {})
    tsd = int(vcfg.get("time_stop_days") or 0)
    rows = [x for x in (d.get("positions") or [])
            if x.get("state") == "open" and _is_value_pos(x)]
    p = ['<div class="tabpage page-value">']

    # 1) 슬리브 현황(시장별 예산/투자/잔여) — ValueRunner._sleeve 와 **같은 순수 함수**로
    #    계산한다(compute_sleeve). 예산은 뇌 사용량에 반응하는 동적 값이다.
    p.append("<div class=sec>밸류 슬리브 (시장별)</div><div class=grid>")
    snap = d.get("snapshot")
    open_rows = [x for x in (d.get("positions") or []) if x.get("state") == "open"]
    for m in (vcfg.get("markets") or ["KR", "US"]):
        invested = sum(float(x.get("qty") or 0) * float(x.get("avg_price") or 0)
                       for x in rows if x.get("market") == m)
        brain = sum(float(x.get("qty") or 0) * float(x.get("avg_price") or 0)
                    for x in open_rows
                    if x.get("market") == m and not _is_value_pos(x))
        # capital 기준일 때만 working BUY 차감(로드 시 스냅). equity 면 이중 차감 금지.
        working = float((d.get("working_buy_notional") or {}).get(m) or 0)
        s = compute_sleeve(max_gross_exposure=vcfg.get("max_gross_exposure"),
                           base=_sleeve_base(vcfg, snap, m),
                           value_invested=invested, brain_invested=brain,
                           working_buy_notional=working)
        budget, room = s["budget"], s["room"]
        used_s = f"{invested / budget * 100:.0f}%" if budget else "–"
        rcls = "neg" if room <= 0 else "pos"
        p.append(f"<div class=card><div class=k>{escape(m)} 슬리브 <small>"
                 f"동적 · 총노출 한도 − 뇌 사용</small></div>"
                 f"<div class='v mono' style='font-size:17px'>{_money(budget, m)}</div>"
                 f"<div class='mono muted' style='margin-top:4px;font-size:12px'>"
                 f"투자 {_money(invested, m)} ({used_s})</div>"
                 f"<div class='mono muted' style='font-size:12px'>"
                 f"뇌 사용 {_money(s['brain_invested'], m)}</div>"
                 f"<div class='mono {rcls}' style='font-size:12px'>잔여 {_money(room, m)}</div>"
                 f"</div>")
    p.append(f"<div class=card><div class=k>밸류 보유</div>"
             f"<div class='v mono'>{len(rows)}</div>"
             f"<small class=muted>시간손절 {tsd}일" + ("" if tsd else " (비활성)") + "</small></div>")
    p.append("</div>")

    # 2) 밸류 포지션
    p.append("<div class=sec>밸류 포지션</div><div class=panel>")
    if rows:
        p.append("<table><tr><th>종목명</th><th>시장</th><th>수량</th><th>평단</th><th>현재가</th>"
                 "<th>수익률</th><th>적정가 밴드</th><th>목표까지</th><th>보유일</th>"
                 "<th>시간손절</th><th>트랜치</th></tr>")
        for x in rows:
            mk = str(x.get("market") or "KR")
            dp = 0 if mk == "KR" else 2
            meta = _safe_json(x.get("meta"))
            avg = x.get("avg_price")
            cur_px = px.get(x.get("symbol"))
            ret_s, rcls = "–", ""
            try:
                if cur_px is not None and avg:
                    r = (float(cur_px) - float(avg)) / float(avg) * 100
                    ret_s = f"{r:+.2f}%"
                    rcls = "pos" if r >= 0 else "neg"
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            lo, hi = meta.get("fair_low"), meta.get("fair_high")
            band = (f"{_fmt(lo, dp)}~{_fmt(hi, dp)}" if lo is not None or hi is not None
                    else "–")
            # 목표(적정가 하단)까지 남은 여력 — 현재가가 없으면 계산하지 않는다.
            room_s = "–"
            try:
                if lo is not None and cur_px:
                    room_s = f"{(float(lo) / float(cur_px) - 1) * 100:+.1f}%"
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            held_d = None
            if x.get("opened_at"):
                held_d = (now - float(x["opened_at"])) / 86400
            held_s = f"{held_d:.0f}일" if held_d is not None else "–"
            # 시간손절 D-day: 남은 일수. 초과면 강조(neg).
            ts_s, tcls = "–", "muted"
            if tsd > 0 and held_d is not None:
                left = tsd - held_d
                ts_s = f"D-{left:.0f}" if left >= 0 else f"초과 {abs(left):.0f}일"
                tcls = "neg" if left < 0 else "muted"
            tr = meta.get("tranches")
            tr_s = (f"{meta.get('tranche_idx')}/{len(tr)}"
                    if isinstance(tr, list) and tr and meta.get("tranche_idx") else "–")
            trail = _trail_badge(meta)                       # 트레일링 활성 표식(목표까지 칸에)
            p.append(f"<tr><td>{_pos_name(x, names)}</td><td>{escape(mk)}</td>"
                     f"<td class=mono>{_fmt(x.get('qty'),0)}</td>"
                     f"<td class=mono>{_fmt(avg,dp)}</td>"
                     f"<td class=mono>{_fmt(cur_px,dp) if cur_px is not None else '–'}</td>"
                     f"<td class='mono {rcls}'>{ret_s}</td>"
                     f"<td class=mono>{band}</td><td class=mono>{room_s}{trail}</td>"
                     f"<td class=mono>{held_s}</td>"
                     f"<td class='mono {tcls}'>{ts_s}</td>"
                     f"<td class=mono>{escape(tr_s)}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>밸류 포지션 없음.</span>")
    p.append("</div>")

    # 3) 저평가 워치리스트 상위
    wl = d.get("value_watchlist") or []
    p.append("<div class=sec>저평가 워치리스트 (확신도 상위)</div><div class=panel>")
    if wl:
        p.append("<table><tr><th>종목명</th><th>시장</th><th>확신도</th>"
                 "<th>적정가 밴드</th><th>현재가</th><th>스캔</th></tr>")
        for e in wl:
            mk = str(e.get("market") or "KR")
            dp = 0 if mk == "KR" else 2
            lo, hi = _fair_band(e)
            band = (f"{_fmt(lo, dp)}~{_fmt(hi, dp)}" if lo is not None or hi is not None
                    else "–")
            conv = e.get("conviction")
            conv_s = f"{_conv(conv):.2f}" if conv is not None else "–"
            # 스냅샷 시세 우선, 없으면 스캔 시점 metrics.price(밴드 산정 기준과 동일).
            cur_px = px.get(e.get("symbol"))
            if cur_px is None:
                try:
                    mp = (e.get("metrics") or {}).get("price")
                    cur_px = float(mp) if mp is not None else None
                except (TypeError, ValueError, AttributeError):
                    cur_px = None
            px_s = _fmt(cur_px, dp) if cur_px is not None else "–"
            p.append(f"<tr><td>{_name(e.get('symbol'), names)}</td><td>{escape(mk)}</td>"
                     f"<td class=mono>{conv_s}</td><td class=mono>{band}</td>"
                     f"<td class=mono>{px_s}</td>"
                     f"<td class=mono>{_fmt_ts(e.get('ts'))}</td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>저평가 종목 없음(또는 워치리스트 미생성).</span>")
    p.append("</div>")

    # 4) 최근 밸류 판단 이력
    vds = d.get("value_decisions") or []
    p.append("<div class=sec>최근 밸류 판단</div><div class=panel>")
    if vds:
        p.append("<table><tr><th>시각</th><th>종목명</th><th>액션</th><th>판정</th></tr>")
        for r in vds:
            ap = r.get("approved")
            if ap is True:
                vcls, vlab = "vd-approved", "승인"
            elif ap is False:
                vcls, vlab = "vd-vetoed", "거부"
            else:
                vcls, vlab = "vd-other", "–"
            p.append(f"<tr><td class=mono>{_fmt_ts(r.get('ts'))}</td>"
                     f"<td>{_name(r.get('symbol'), names)}</td>"
                     f"<td class=mono>{escape(str(r.get('action') or '–'))}</td>"
                     f"<td><span class={vcls}>{vlab}</span></td></tr>")
        p.append("</table>")
    else:
        p.append("<span class=muted>밸류 판단 기록 없음.</span>")
    p.append("</div></div>")
    return "".join(p)


# ───────────────────────── 탭5: 시스템 ─────────────────────────

def _ops_card_html(d: dict) -> str:
    """시스템 탭 상단 — mode / bridge armed / 예산 / 사유 / 다음 액션."""
    mode = str(d.get("brain_mode") or "ok")
    armed = d.get("bridge_armed")
    if armed is True:
        armed_s, armed_col = "armed", "#3ddc84"
    elif armed is False:
        armed_s, armed_col = "미무장", "#ff5c63"
    else:
        armed_s, armed_col = "–", "#9aa4b2"
    mode_col = {
        "ok": "#3ddc84", "bridge": "#ffb454",
        "circuit_open": "#ff5c63", "auth_needed": "#ff5c63",
    }.get(mode, "#9aa4b2")
    reasons = list(d.get("ops_reasons") or [])
    alert = d.get("alert") or {}
    if not reasons and alert.get("active"):
        reasons = list(alert.get("reasons") or [])
    actions = list(d.get("ops_actions") or [])
    if not actions and alert.get("actions"):
        actions = list(alert.get("actions") or [])
    budget = d.get("budget") or alert.get("budget") or {}
    budget_line = escape(str(budget.get("line") or "—"))
    pct_html = f"<span class=mono>{budget_line}</span>"
    qk = budget.get("quota_label") or budget.get("quota_kind") or ""
    cd = budget.get("countdown") or "—"
    reason_html = ("<br>".join(escape(r) for r in reasons[:3])
                   if reasons else '<span class=muted>경보 없음</span>')
    action_html = ("<br>".join(escape(a) for a in actions[:2])
                   if actions else '<span class=muted>—</span>')
    return (
        f"<div class=card style='grid-column:1/-1'>"
        f"<div class=k>Ops</div>"
        f"<div class=v style='font-size:14px;line-height:1.45'>"
        f"뇌 <span class=mono style='color:{mode_col}'>{escape(mode)}</span>"
        f" · 브릿지 <span class=mono style='color:{armed_col}'>{armed_s}</span>"
        f"<div style='margin-top:8px'><span class=muted>예산</span><br>{pct_html}"
        f"{(' · ' + escape(str(qk))) if qk else ''}"
        f"{(' · 리셋까지 ' + escape(str(cd))) if budget.get('countdown') and mode != 'ok' else ''}"
        f"</div>"
        f"<div style='margin-top:8px'><span class=muted>사유</span><br>{reason_html}</div>"
        f"<div style='margin-top:8px'><span class=muted>다음</span><br>{action_html}</div>"
        f"</div></div>"
    )


def _exec_ops_html(d: dict, *, compact: bool = False) -> str:
    """지정가·재대사·세션별 체결 실측 카드."""
    ex = d.get("exec_ops")
    if not ex:
        return (
            "<div class=card style='grid-column:1/-1'>"
            "<div class=k>체결·재대사</div>"
            "<div class=v muted>오늘 실측 없음(또는 집계 실패)</div></div>"
        )
    rh = ex.get("reconcile_health") or "none"
    rh_col = {
        "quiet": "#3ddc84", "drift": "#ffb454", "noisy": "#ff5c63", "none": "#9aa4b2",
    }.get(rh, "#9aa4b2")
    rh_lab = {
        "quiet": "조용", "drift": "소폭 보정", "noisy": "잦은 채택/청산", "none": "기록 없음",
    }.get(rh, rh)
    by = ex.get("by_session") or {}
    sess_html = " · ".join(
        f"{ex.get('session_labels', {}).get(k, k)} {by.get(k, 0)}"
        for k in ("premarket", "regular", "aftermarket")
        if by.get(k)
    ) or "세션별 체결 없음"
    avg = ex.get("avg_slip_pct")
    worst = ex.get("worst_slip_pct")
    slip_s = "—"
    if avg is not None:
        slip_s = f"평균 {avg:+.2f}%"
        if worst is not None:
            slip_s += f" · 최악 {worst:+.2f}%"
    recon = ex.get("reconcile") or {}
    line = escape(str(ex.get("line") or ""))
    body = (
        f"<div class=v style='font-size:14px;line-height:1.45'>"
        f"<span class=mono>{line}</span>"
        f"<div style='margin-top:8px'><span class=muted>세션</span> {escape(sess_html)}</div>"
        f"<div style='margin-top:4px'><span class=muted>지정가 슬립</span> "
        f"<span class=mono>{escape(slip_s)}</span>"
        f" <span class=muted>(+불리)</span></div>"
        f"<div style='margin-top:4px'><span class=muted>재대사</span> "
        f"<span style='color:{rh_col}'>{escape(rh_lab)}</span>"
        f" <span class='muted mono'>"
        f"{recon.get('n', 0)}회"
        f" · 채택 {recon.get('adopted', 0)}"
        f" · 청산 {recon.get('closed', 0)}"
        f" · 갱신 {recon.get('updated', 0)}</span></div>"
    )
    if not compact:
        prev = ex.get("fills_preview") or []
        if prev:
            body += ("<table style='margin-top:10px;font-size:12px'>"
                     "<tr><th>시각</th><th>종목</th><th>세션</th>"
                     "<th>지정</th><th>체결</th><th>슬립</th></tr>")
            names = d.get("names") or {}
            for f in prev[:6]:
                sp = f.get("slip_pct")
                sp_s = f"{sp:+.2f}%" if sp is not None else "—"
                lim = f.get("limit"); fil = f.get("fill")
                body += (
                    f"<tr><td class=mono>{_hms(f.get('ts'))}</td>"
                    f"<td>{_name(f.get('symbol'), names)}</td>"
                    f"<td>{escape(str(ex.get('session_labels', {}).get(f.get('session'), f.get('session') or '–')))}</td>"
                    f"<td class=mono>{lim if lim is not None else '–'}</td>"
                    f"<td class=mono>{fil if fil is not None else '–'}</td>"
                    f"<td class=mono>{sp_s}</td></tr>"
                )
            body += "</table>"
    body += "</div>"
    return (
        f"<div class=card style='grid-column:1/-1'>"
        f"<div class=k>체결·재대사 (오늘)</div>{body}</div>"
    )


def _system_html(d: dict) -> str:
    age = d["hb_age"]; hb = d["hb"] or {}
    pid = d.get("pid")
    alive = d.get("pid_alive")
    dot = '<span class="dot ok"></span>' if alive else '<span class="dot bad"></span>'
    t = d.get("tally", {})
    p = ['<div class="tabpage page-system">', "<div class=grid>"]
    p.append(_ops_card_html(d))
    p.append(_exec_ops_html(d, compact=True))
    p.append(f"<div class=card><div class=k>워커 프로세스</div><div class=v>{dot}{'살아있음' if alive else '없음'} "
             f"<small>pid {pid if pid else '–'}</small></div></div>")
    p.append(f"<div class=card><div class=k>하트비트</div><div class='v mono'>{'%.0fs'%age if age is not None else '–'}</div></div>")
    p.append(f"<div class=card><div class=k>틱 / 폴</div><div class='v mono'>{hb.get('ticks','–')}<small> / {hb.get('polled','–')}</small></div></div>")
    p.append(f"<div class=card><div class=k>대시보드</div><div class=v>인프로세스 <small>:{PORT}</small></div></div>")
    p.append(_brain_health_card(d))
    p.append(_brain_health_card(d, prefix="value", label="밸류 연속실패"))
    p.append("</div>")
    # 12시간 이벤트 집계
    def g(k): return t.get(k, 0)
    p.append("<div class=sec>최근 12시간 활동</div><div class=grid>")
    for k, lab, col in [("wake", "각성", "#7fd1ff"), ("cycle", "완주", "#5aa9ff"),
                        ("entry", "진입", "#3ddc84"), ("exit", "청산", "#ffb454"),
                        ("arm", "대기등록", "#c9a3ff"), ("disarm", "대기해제", "#9aa4b2"),
                        ("strategy_exit", "전략청산", "#ffb454"),
                        ("dossier", "도시에", "#5aa9ff"), ("disclosure", "공시", "#c9a3ff"),
                        ("error", "에러", "#ff5c63" if g("error") else "#3ddc84")]:
        p.append(f"<div class=card><div class=k>{lab}</div><div class='v mono' style='color:{col}'>{g(k)}</div></div>")
    p.append("</div>")
    # 최근 이벤트 30건
    p.append("<div class=sec>최근 이벤트</div><div class=panel><table>"
             "<tr><th>시각</th><th>종류</th><th>종목</th><th>내용</th></tr>")
    for e in d.get("events", []):
        col = KIND_COLORS.get(e["kind"], "#9aa4b2")
        detail = escape((e.get("payload") or "")[:90])
        p.append(f"<tr><td class=mono>{_hms(e['ts'])}</td>"
                 f"<td style='color:{col};font-weight:600'>{escape(e['kind'])}</td>"
                 f"<td class=mono>{escape(str(e.get('symbol') or ''))}</td>"
                 f"<td class='muted mono' style='font-size:11px'>{detail}</td></tr>")
    p.append("</table></div></div>")
    return "".join(p)


BENCH_CHART_JS = """
<script>
(function(){
  function fmtPct(v){return (v>=0?'+':'')+v.toFixed(2)+'%';}
  function fmtAlpha(v){return (v>=0?'+':'')+v.toFixed(2)+'%p';}
  function cls(v){return v>=0?'pos':'neg';}
  document.querySelectorAll('.bc-wrap').forEach(function(wrap){
    var dataEl=wrap.querySelector('.bc-data');
    if(!dataEl)return;
    var meta,pts,bname,b2name;
    try{meta=JSON.parse(dataEl.textContent);}catch(e){return;}
    pts=meta.points||[]; bname=meta.bench||'코스피'; b2name=meta.bench2||'';
    if(!pts.length)return;
    var svg=wrap.querySelector('svg');
    var overlay=svg.querySelector('.bc-overlay');
    var vline=svg.querySelector('.bc-vline');
    var dotP=svg.querySelector('.bc-dot-port');
    var dotB=svg.querySelector('.bc-dot-bench');
    var dotU=svg.querySelector('.bc-dot-bench2');
    var tip=wrap.querySelector('.bc-tip');
    if(!overlay||!tip)return;
    function show(i,clientX,clientY){
      var p=pts[i];
      vline.setAttribute('x1',p.x); vline.setAttribute('x2',p.x);
      vline.setAttribute('visibility','visible');
      dotP.setAttribute('cx',p.x); dotP.setAttribute('cy',p.yp);
      dotP.setAttribute('visibility','visible');
      dotB.setAttribute('cx',p.x); dotB.setAttribute('cy',p.yb);
      dotB.setAttribute('visibility','visible');
      if(dotU && p.yb2!=null){
        dotU.setAttribute('cx',p.x); dotU.setAttribute('cy',p.yb2);
        dotU.setAttribute('visibility','visible');
      }
      var html=
        '<div class=bc-tip-dt>'+p.date+'</div>'+
        '<div class=bc-tip-row><span class=bc-tip-lab>Argus</span>'+
        '<span class="bc-tip-val '+cls(p.port)+'">'+fmtPct(p.port)+'</span></div>'+
        '<div class=bc-tip-row><span class=bc-tip-lab>'+bname+'</span>'+
        '<span class="bc-tip-val '+cls(p.bench)+'">'+fmtPct(p.bench)+'</span></div>';
      if(b2name && p.bench2!=null){
        html+=
          '<div class=bc-tip-row><span class=bc-tip-lab>'+b2name+'</span>'+
          '<span class="bc-tip-val '+cls(p.bench2)+'">'+fmtPct(p.bench2)+'</span></div>'+
          '<div class=bc-tip-row><span class=bc-tip-lab>알파('+bname+')</span>'+
          '<span class="bc-tip-val '+cls(p.alpha)+'"><b>'+fmtAlpha(p.alpha)+'</b></span></div>'+
          '<div class=bc-tip-row><span class=bc-tip-lab>알파('+b2name+')</span>'+
          '<span class="bc-tip-val '+cls(p.alpha2)+'"><b>'+fmtAlpha(p.alpha2)+'</b></span></div>';
      }else{
        html+=
          '<div class=bc-tip-row><span class=bc-tip-lab>알파</span>'+
          '<span class="bc-tip-val '+cls(p.alpha)+'"><b>'+fmtAlpha(p.alpha)+'</b></span></div>';
      }
      tip.innerHTML=html;
      tip.hidden=false;
      var wr=wrap.getBoundingClientRect();
      var tx=clientX-wr.left+14, ty=clientY-wr.top-72;
      tip.style.left=Math.max(8,Math.min(tx,wrap.clientWidth-tip.offsetWidth-8))+'px';
      tip.style.top=Math.max(8,ty)+'px';
    }
    function hide(){
      vline.setAttribute('visibility','hidden');
      dotP.setAttribute('visibility','hidden');
      dotB.setAttribute('visibility','hidden');
      if(dotU) dotU.setAttribute('visibility','hidden');
      tip.hidden=true;
    }
    overlay.addEventListener('mousemove',function(ev){
      var sr=svg.getBoundingClientRect();
      var vb=svg.viewBox.baseVal;
      var scale=vb.width/sr.width;
      var x=(ev.clientX-sr.left)*scale;
      var padL=pts[0].x, padR=pts[pts.length-1].x;
      var rel=(x-padL)/(padR-padL||1);
      var i=Math.round(rel*(pts.length-1));
      i=Math.max(0,Math.min(pts.length-1,i));
      show(i,ev.clientX,ev.clientY);
    });
    overlay.addEventListener('mouseleave',hide);
  });
})();
</script>
"""

TAB_JS = """
<script>
(function(){
  var ids=['today','research','perf','value','system'];
  try{
    var saved=localStorage.getItem('argusTab');
    if(saved){var el=document.getElementById('t-'+saved); if(el) el.checked=true;}
  }catch(e){}
  ids.forEach(function(t){
    var el=document.getElementById('t-'+t);
    if(el) el.addEventListener('change',function(){try{localStorage.setItem('argusTab',t);}catch(e){}});
  });
  // 도씨에 카드 펼침 유지(심볼 집합). 서버는 open을 강제하지 않는다.
  var DOS_KEY='argusDosOpen';
  function loadOpen(){
    try{return JSON.parse(localStorage.getItem(DOS_KEY)||'[]');}catch(e){return [];}
  }
  function saveOpen(arr){
    try{localStorage.setItem(DOS_KEY, JSON.stringify(arr));}catch(e){}
  }
  var openSet={};
  loadOpen().forEach(function(s){ if(s) openSet[s]=1; });
  document.querySelectorAll('details.dos-card[data-sym]').forEach(function(d){
    var sym=d.getAttribute('data-sym');
    if(sym && openSet[sym]) d.open=true;
    d.addEventListener('toggle', function(){
      if(!sym) return;
      if(d.open) openSet[sym]=1; else delete openSet[sym];
      saveOpen(Object.keys(openSet));
    });
  });
  // 스크롤 위치 복원(meta-refresh 후)
  try{
    var y=sessionStorage.getItem('argusScroll');
    if(y!=null){ var n=parseInt(y,10); if(!isNaN(n)) requestAnimationFrame(function(){ window.scrollTo(0,n); }); }
  }catch(e){}
  function rememberScroll(){
    try{sessionStorage.setItem('argusScroll', String(window.scrollY||0));}catch(e){}
  }
  window.addEventListener('scroll', rememberScroll, {passive:true});
  window.addEventListener('pagehide', rememberScroll);
})();
</script>
""" + BENCH_CHART_JS


def render(d: dict) -> str:
    if not d.get("db"):
        return "<html><body style='background:#0b0e14;color:#e6e9ef;font-family:sans-serif;padding:40px'>" \
               "bot.db 를 찾을 수 없습니다. 데몬이 한 번 이상 돌아야 생성됩니다.</body></html>"
    now = d["now"]
    parts = ["<!doctype html><html lang=ko><head><meta charset=utf-8>",
             f"<meta http-equiv=refresh content={REFRESH_SEC}>",
             "<meta name=viewport content='width=device-width,initial-scale=1'>",
             "<title>Argus Night Watch</title><style>", CSS, "</style>",
             # 탭 라디오보다 먼저 저장된 탭을 읽어 첫 페인트 깜빡임 줄임
             "<script>(function(){try{var s=localStorage.getItem('argusTab');"
             "if(s)document.documentElement.setAttribute('data-tab',s);}catch(e){}})();</script>",
             "</head><body><div class=wrap>"]
    mode_label = "LIVE 실계좌" if d.get("live_mode") else "페이퍼 모드"
    parts.append(
        f"<h1><span class=eye>&#128065;</span> Argus <span style='color:#8b94a3'>Night Watch</span></h1>"
        f"<div class=sub>{datetime.fromtimestamp(now).strftime('%Y-%m-%d %H:%M:%S')} 기준 · "
        f"{REFRESH_SEC}초마다 자동 갱신 · {mode_label}</div>")
    # 경보 배너(탭 위, 항상 노출)
    a = d.get("alert")
    if a:
        since = a.get("since")
        since_s = _hms(since) if isinstance(since, (int, float)) else "?"
        reasons = "".join(f"<li>{escape(str(x))}</li>" for x in a.get("reasons", []))
        parts.append(f"<div class=alert style='margin-top:14px'>&#9888; <b>경보 발생</b> (since {since_s})<ul>{reasons}</ul></div>")
    # 자산 관제 패널(탭 위, 항상 노출 — 라이브 운영자가 실계좌를 한눈에)
    try:
        parts.append(_asset_html(d))
    except Exception as e:  # 자산 패널 오류가 대시보드를 막지 않게
        parts.append(f"<div class=asset><span class=muted>자산 패널 오류: {escape(str(e))}</span></div>")
    try:
        parts.append(_perf_strip_html(d))
    except Exception:  # noqa: BLE001
        pass
    # 탭 — 기본 checked 는 오늘. head 의 data-tab + 직후 스크립트가 저장된 탭으로 덮어쓴다.
    parts.append('<div class=tabs>')
    parts.append('<input type=radio name=tab id=t-today checked>')
    parts.append('<input type=radio name=tab id=t-research>')
    parts.append('<input type=radio name=tab id=t-perf>')
    parts.append('<input type=radio name=tab id=t-value>')
    parts.append('<input type=radio name=tab id=t-system>')
    parts.append("<script>(function(){try{var s=localStorage.getItem('argusTab')||"
                 "document.documentElement.getAttribute('data-tab');"
                 "if(!s)return;var el=document.getElementById('t-'+s);if(el)el.checked=true;}catch(e){}})();</script>")
    parts.append('<nav class=tabbar>'
                 '<label for=t-today>오늘</label>'
                 '<label for=t-research>리서치</label>'
                 '<label for=t-perf>성과</label>'
                 '<label for=t-value>밸류</label>'
                 '<label for=t-system>시스템</label></nav>')
    parts.append(_today_html(d))
    parts.append(_research_html(d))
    parts.append(_perf_html(d))
    parts.append(_value_html(d))
    parts.append(_system_html(d))
    parts.append('</div>')  # .tabs
    parts.append(f"<div class=foot>Argus · 읽기전용 대시보드(입금액 입력만 저장) · {datetime.fromtimestamp(now).strftime('%H:%M:%S')} 생성</div>")
    parts.append("</div>")
    parts.append(TAB_JS)
    parts.append("</body></html>")
    return "".join(parts)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path in ("/favicon.ico",):
            self.send_response(204); self.end_headers(); return
        try:
            html = render(_gather())
        except Exception as e:  # 대시보드는 절대 죽지 않게
            html = f"<html><body style='background:#0b0e14;color:#ff5c63;font-family:monospace;padding:40px'>" \
                   f"render error: {escape(str(e))}</body></html>"
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        """유일한 쓰기: 총 입금액 저장(/deposits). 로컬 같은 출처 폼에서만 받는다.

        DNS 리바인딩·다른 사이트의 교차 출처 POST 를 막으려고 Host 와 Origin 을 둘 다
        127.0.0.1/localhost:포트 로 제한한다(Origin 없으면 거부 — 브라우저 폼은 늘 보낸다).
        """
        if self.path.split("?", 1)[0] != "/deposits":
            self.send_response(404); self.end_headers(); return
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin") or ""
        if (self.headers.get("Host") or "") not in hosts or \
                origin not in {f"http://{h}" for h in hosts}:
            self.send_response(403); self.end_headers(); return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > _DEPOSIT_BODY_MAX:
            self.send_response(413); self.end_headers(); return
        from urllib.parse import parse_qs
        form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
        val = parse_deposit((form.get("total_krw") or [""])[0])
        if val is None:
            self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("입금액 형식 오류 — 숫자(원)만 입력".encode("utf-8"))
            return
        save_deposits(val)
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def log_message(self, *a):  # 콘솔/로그 소음 억제
        pass


def start_background(port: int = PORT) -> ThreadingHTTPServer:
    """대시보드 HTTP 서버를 데몬 스레드로 띄우고 서버 객체를 반환한다.

    watch 프로세스에 인프로세스로 병합하기 위한 진입점(별도 pythonw 불필요). 읽기전용
    (bot.db mode=ro)이라 감시 루프의 SQLite 쓰기를 방해하지 않는다. 데몬 스레드라
    호출 프로세스가 끝나면 함께 종료된다.
    """
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True).start()
    return srv


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
