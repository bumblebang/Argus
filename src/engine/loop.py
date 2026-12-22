"""Argus-Watch — 상시 감시 루프 (M1 골격).

장중에 보유+후보 종목을 주기 폴링하고(감시층, /prices 배치=싸다) 트리거를
평가해 events 로 남긴다. 트리거가 임박(watch/act)이면 정밀층(캔들)을 선별 폴링하고,
act 가 뜨면 각성 콜백(on_wake)으로 '뇌(LLM)'를 깨울 수 있다(M2 연결 지점).

설계 원칙
  - 단일 프로세스·단일 Gateway(토스 토큰 1개 정책). 빠른손=코드/느린뇌=LLM 분리.
  - 폴링예산 2층: 감시층=/prices 배치(MARKET_DATA 1콜, 전종목), 정밀층=캔들(CHART, 선별 소수).
  - 장시간 인지: 열린 시장만 폴링, 둘 다 닫히면 길게 대기.
  - 테스트 용이: now_fn/sleep_fn 주입, run_once() 로 1틱만 실행 가능.

뇌 각성(on_wake)·실제 매매 연결은 M2. M1 은 "감시→트리거→로깅"까지.
"""
from __future__ import annotations

import inspect
import json
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from ..code_rev import current_code_rev
from ..config import ROOT
from ..datasources.breadth import label_of
from ..logging_setup import get_logger
from ..market_hours import current_session, is_tradable, near_session_end, market_day, _SESSIONS
from .gateway import TossGateway
from .store import Store
from . import triggers as T
from .entry_basis import SignalExitConfig, parse_signal_exit
from .exit_policy import (ExitPolicyConfig, time_stop_trigger, thesis_inval_trigger,
                          close_scan_exit_trigger)
from .wake_request import consume_brain_wake
from . import extra_wake_state as ews

log = get_logger("engine.loop")

from ..session_policy import (
    DEFAULT_BRAIN_SESSIONS,
    DEFAULT_TRADING_SESSIONS,
    brain_sessions_from_raw,
    parse_session_map,
    trading_sessions_from_raw,
)

# MA20 캐시(data/ma20.json, 장전 배치 부산물) 신선도 한도. 넘으면 캐시를 안 쓴다 —
# 낡은 MA20 으로 국면을 오판하느니 live_slice 의 지수 프록시로 폴백하는 게 낫다.
_MA20_MAX_AGE_SEC = 5 * 86400
_MA20_PATH = ROOT / "data" / "ma20.json"


def _iso_epoch(s: Any) -> float | None:
    """ISO8601 문자열 -> epoch. 파싱 불가면 None. tz 없으면 UTC 로 본다(배치가 UTC 로 쓴다)."""
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def ma20_reader(path: str | Path | None = None, max_age_sec: float = _MA20_MAX_AGE_SEC,
                now_fn: Callable[[], float] = time.time) -> Callable[[], dict]:
    """data/ma20.json 을 mtime 캐시로 읽는 얇은 리더 반환. {symbol: {ma20, close, n, market}}.

    감시 루프는 1초마다 도는데 매 틱 디스크를 읽으면 낭비 — 파일이 바뀐 때만 다시 파싱한다
    (scripts/watch.py 의 _earnings_calendar_reader 와 같은 패턴).

    빈 dict 를 돌려주는 경우 = 실시간 브레드스 비활성(= live_slice 가 지수 프록시로 폴백):
      - 파일 없음/깨짐(장전 배치가 아직 안 돌았거나 실패)
      - asof 가 max_age_sec 보다 오래됨(배치가 멎어 MA20 이 낡음)
    신선도는 매 호출마다 재판정한다 — 배치가 멎으면 mtime 은 그대로인데 데이터만 늙는다.
    경고는 파일이 바뀔 때까지 1회만(1초 틱 로그 스팸 방지).
    """
    p = Path(path) if path else _MA20_PATH
    cache: dict = {"mtime": None, "symbols": {}, "asof": None, "raw": None, "warned": False}

    def read() -> dict:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return {}
        if cache["mtime"] != mtime:
            cache["mtime"] = mtime
            cache["warned"] = False
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                cache["symbols"] = data.get("symbols") or {}
                cache["raw"] = data.get("asof")
                cache["asof"] = _iso_epoch(cache["raw"])
            except (OSError, ValueError) as e:
                log.warning("MA20 캐시 로드 실패(실시간 브레드스 비활성): %s", e)
                cache["symbols"], cache["asof"], cache["raw"] = {}, None, None
        if not cache["symbols"]:
            return {}
        asof = cache["asof"]
        # asof 가 없으면(필드 누락·형식 깨짐) 신선도를 증명할 수 없다 -> 안 쓴다(보수적).
        if asof is None or (now_fn() - asof) > max_age_sec:
            if not cache["warned"]:
                cache["warned"] = True
                log.warning("MA20 캐시가 낡음/무효(asof=%s) — 실시간 브레드스 비활성, "
                            "지수 프록시로 폴백.", cache["raw"])
            return {}
        return cache["symbols"]

    return read


# 트레일 래칫 확인 기본값 — 단일 이상 틱(10-01 PLTR +19.9% 1체결)이 손절가를 끌어올리지 않게.
_TRAIL_CONFIRM_SEC = 60.0
_TRAIL_CONFIRM_PRINTS = 2


@dataclass
class WatchConfig:
    watch_interval_sec: float = 5.0    # 감시층 폴링 주기(장중)
    idle_interval_sec: float = 60.0    # 장 닫힘 시 대기 주기
    precision_per_tick: int = 3        # 틱당 정밀(캔들) 폴링 최대 종목수(CHART 예산 보호)
    strategy_per_tick: int = 3         # 틱당 전략 실행(캔들+청산판단) 최대 보유종목수
    entry_per_tick: int = 3            # 틱당 진입 판단(캔들+진입신호) 최대 armed 종목수
    vol_window: int = 12               # 변동성 트리거용 최근 스냅샷 수(주기×window ≈ 관측창)
    vol_spike_pct: float = 0.03        # 단기 급변 임계
    stop_buffer_pct: float = 0.005     # 손절 임박 버퍼
    brain_interval_sec: float = 0.0    # 주기 각성: 0보다 크면 N초마다 뇌 재평가(0=트리거만)
    session_end_exit_min: float = 0.0  # 장 마감 N분 전 데이트레(day) 강제청산(0=비활성)
    stale_quote_sec: float = 0.0       # 시간외 세션 체결정지 판정 임계(초). 0=비활성(기존 동작)
    # 시장별 거래 허용 세션(market_hours.current_session 기준). 기본=정규장 전용(기존 동작).
    trading_sessions: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_TRADING_SESSIONS))
    # 정기각성이 도는 시장별 세션. 기본=정규장 전용(기존 동작). 프리장을 열면 그 세션에서도
    # brain_interval_sec 주기로 뇌가 재평가한다(NXT 프리마켓처럼 실가격이 형성되는 구간용).
    brain_sessions: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_BRAIN_SESSIONS))
    # 지정 시각(시장 로컬 HH:MM) 1회 각성. {market: (HH:MM,...)}. 기본={}=비활성(기존 동작).
    extra_wakes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # extra 발화 dedup 영속 파일. 빈 문자열이면 paths extra_wake_state 기본.
    extra_wake_state_path: str = ""
    # 재기동 직후 N초 동안 extra 전부 억제(폭주 방지). 0=비활성.
    extra_wake_grace_sec: float = 120.0
    # HH:MM 이후 이 many 분까지만 발화 — 창 지나면 그날 catch-up 안 함.
    extra_wake_window_min: float = 5.0
    # Athena 등 외부 배치가 남기는 각성 요청 파일. 빈 문자열이면 비활성.
    wake_request_path: str = "data/brain_wake_request.json"
    # 트레일링 스톱(목표가 도달 시 전량 청산 대신 이익 태우기). 최상위 trailing 블록에서 읽는다.
    # 기본={}=비활성(기존 동작: 목표가 전량 청산). 정규화형: {enabled, base_pct, regime_mult, horizons}.
    trailing: dict = field(default_factory=dict)
    # 공통 청산 바닥(v1: time_stop). 최상위 exit_policy 블록.
    exit_policy: "ExitPolicyConfig | None" = None
    # Athena Phase 2 — 갭/무효화 임박 → athena_queue (athena.phase2 블록).
    athena_phase2: dict = field(default_factory=dict)
    # 신호 청산 정책(진입근거 바인딩·최소보유·확정봉). 최상위 strategy_exit 블록.
    strategy_exit: SignalExitConfig = field(default_factory=SignalExitConfig)
    # snapshots 보존 초(기본 7일, events 와 동일). shadow·다일 폴백에 필요.
    # 틱 밀도가 높으면 DB 증가 주의 — 필요 시 단축하거나 prune_batch 조정.
    snapshots_retain_sec: float = 7 * 86400.0
    # prune 시도 주기(초). 배치 삭제로 한 번에 못 지워도 다음 주기에 이어감.
    snapshots_prune_interval_sec: float = 3600.0
    # prune 1배치당 최대 행 수(틱 블로킹 상한).
    snapshots_prune_batch: int = 200_000
    # 관측용 events 보존 초(기본 7일). 0=prune 비활성.
    # 원장·귀속이 읽는 kind 는 대상이 아니다(Store.PRUNABLE_EVENT_KINDS).
    events_retain_sec: float = 7 * 86400.0
    events_prune_interval_sec: float = 3600.0
    events_prune_batch: int = 50_000

    @staticmethod
    def _parse_exit_policy(raw: dict) -> "ExitPolicyConfig":
        from .exit_policy import parse_exit_policy
        return parse_exit_policy(raw)

    @staticmethod
    def _parse_session_map(block: Any,
                           default: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        return parse_session_map(block, default)

    @staticmethod
    def _parse_sessions(raw: dict) -> dict[str, tuple[str, ...]]:
        return trading_sessions_from_raw(raw)

    @staticmethod
    def _parse_trailing(raw: dict) -> dict:
        """config 최상위 trailing 블록 → 정규화 dict(또는 비활성 {}).

        블록이 없거나 enabled 가 아니면 빈 dict 를 돌려 트레일링 전체 비활성 = 기존 동작
        (목표가 전량 청산). 하위호환 최우선 — 오타로 뭔가 켜지는 것보다 꺼지는 쪽이 안전하다.
        """
        block = (raw or {}).get("trailing") or {}
        if not isinstance(block, dict) or not block.get("enabled"):
            return {}
        horizons = block.get("horizons", ["swing", "position"])
        if isinstance(horizons, str):
            horizons = [horizons]
        if not isinstance(horizons, (list, tuple)):
            horizons = ["swing", "position"]
        regime_mult: dict[str, float] = {}
        rm = block.get("regime_mult")
        if isinstance(rm, dict):
            for k, v in rm.items():
                try:
                    regime_mult[str(k)] = float(v)
                except (TypeError, ValueError):
                    pass
        # 밸류 전용 트레일 폭 — 밸류의 목표가는 적정가 **하단**이라 거기서 트레일이
        # 켜지는데, 실제 논지는 적정가 **상단**까지 본다(하단 +12% / 상단 +36% 수준).
        # 스윙과 같은 3~8% 폭이면 상단으로 가는 정상 눌림에 털려 논지의 뒷부분을 못 먹는다.
        try:
            value_base = block.get("value_base_pct")
            value_base = float(value_base) if value_base is not None else None
        except (TypeError, ValueError):
            value_base = None
        # 밸류 최고수익 보전 비율 — 트레일 활성 후 손절가 ≥ 평단×(1+ratio×최고수익률).
        # 12-22 백테스트(밸류 24건): 최고 +20% 를 찍고 +4~8% 에 털리는 반납이 주 손실원.
        # 0~1 밖·오류는 무시(None = 보전 없음, 구 동작).
        try:
            keep = block.get("value_keep_ratio")
            keep = float(keep) if keep is not None else None
            if keep is not None and not (0.0 < keep < 1.0):
                keep = None
        except (TypeError, ValueError):
            keep = None
        # 밸류에 국면 배수를 곱할지. 기본 True(구 동작). risk_on 1.6 배면 밸류 폭이 19% 까지
        # 벌어져 상승분을 거의 다 반납했다 → 운영은 false(고정 폭).
        value_regime = block.get("value_use_regime", True)
        value_regime = value_regime if isinstance(value_regime, bool) else True
        # 래칫 확인(이상 틱 가드): 활성화·peak 갱신은 confirm_sec 동안 지속되고 서로 다른
        # 체결이 confirm_prints 건 이상 찍힌 가격 수준만 쓴다. 0 이면 확인 없음(구 동작).
        try:
            confirm_sec = max(0.0, float(block.get("confirm_sec", _TRAIL_CONFIRM_SEC)))
        except (TypeError, ValueError):
            confirm_sec = _TRAIL_CONFIRM_SEC
        try:
            confirm_prints = max(1, int(block.get("confirm_prints", _TRAIL_CONFIRM_PRINTS)))
        except (TypeError, ValueError):
            confirm_prints = _TRAIL_CONFIRM_PRINTS
        return {
            "enabled": True,
            "base_pct": float(block.get("base_pct", 0.05)),
            "value_base_pct": value_base,
            "value_keep_ratio": keep,
            "value_use_regime": value_regime,
            "regime_mult": regime_mult,
            "horizons": tuple(str(h) for h in horizons),
            "confirm_sec": confirm_sec,
            "confirm_prints": confirm_prints,
        }

    @classmethod
    def from_config(cls, raw: dict) -> "WatchConfig":
        w = (raw or {}).get("watch", {})
        d = cls()
        return cls(
            watch_interval_sec=float(w.get("watch_interval_sec", d.watch_interval_sec)),
            idle_interval_sec=float(w.get("idle_interval_sec", d.idle_interval_sec)),
            precision_per_tick=int(w.get("precision_per_tick", d.precision_per_tick)),
            strategy_per_tick=int(w.get("strategy_per_tick", d.strategy_per_tick)),
            entry_per_tick=int(w.get("entry_per_tick", d.entry_per_tick)),
            vol_window=int(w.get("vol_window", d.vol_window)),
            vol_spike_pct=float(w.get("vol_spike_pct", d.vol_spike_pct)),
            stop_buffer_pct=float(w.get("stop_buffer_pct", d.stop_buffer_pct)),
            brain_interval_sec=float(w.get("brain_interval_sec", d.brain_interval_sec)),
            session_end_exit_min=float(w.get("session_end_exit_min", d.session_end_exit_min)),
            stale_quote_sec=float(w.get("stale_quote_sec", d.stale_quote_sec)),
            # 거래 세션은 watch 블록이 아니라 최상위 trading_sessions 블록에서 읽는다.
            trading_sessions=cls._parse_sessions(raw),
            # 정기각성 세션·지정시각 각성은 watch 블록 안에서 읽는다(trading_sessions 와 달리
            # 최상위가 아니라 watch 하위 — brain_interval_sec 등 다른 뇌 설정과 같이 둔다).
            brain_sessions=brain_sessions_from_raw(raw),
            extra_wakes=cls._parse_session_map(w.get("extra_wakes"), {}),
            extra_wake_state_path=str(w.get("extra_wake_state_path", d.extra_wake_state_path) or ""),
            extra_wake_grace_sec=float(w.get("extra_wake_grace_sec", d.extra_wake_grace_sec)),
            extra_wake_window_min=float(w.get("extra_wake_window_min", d.extra_wake_window_min)),
            wake_request_path=str(w.get("wake_request_path", d.wake_request_path) or ""),
            # 트레일링은 watch 블록이 아니라 최상위 trailing 블록에서 읽는다(trading_sessions 와 동일).
            trailing=cls._parse_trailing(raw),
            exit_policy=cls._parse_exit_policy(raw),
            athena_phase2=cls._parse_athena_phase2(raw),
            strategy_exit=parse_signal_exit(raw),
            snapshots_retain_sec=float(
                w.get("snapshots_retain_sec", d.snapshots_retain_sec)),
            snapshots_prune_interval_sec=float(
                w.get("snapshots_prune_interval_sec", d.snapshots_prune_interval_sec)),
            snapshots_prune_batch=int(
                w.get("snapshots_prune_batch", d.snapshots_prune_batch)),
            events_retain_sec=float(
                w.get("events_retain_sec", d.events_retain_sec)),
            events_prune_interval_sec=float(
                w.get("events_prune_interval_sec", d.events_prune_interval_sec)),
            events_prune_batch=int(
                w.get("events_prune_batch", d.events_prune_batch)),
        )

    @staticmethod
    def _parse_athena_phase2(raw: dict) -> dict:
        from ..agents.athena_phase2 import phase2_cfg
        return phase2_cfg(raw or {})


# watchlist_fn 반환형: {market: {"positions": [pos dict...], "candidates": [symbol...]}}
WatchlistFn = Callable[[], dict]


def _extra_wake_tz(market: str) -> ZoneInfo:
    """extra_wakes HH:MM — 시장 로컬 벽시계(KR=KST, US=ET, DST 자동)."""
    tzname = _SESSIONS.get(market, ("Asia/Seoul",))[0]
    return ZoneInfo(tzname)


def _blank_market() -> dict:
    return {"positions": [], "candidates": [], "armed": []}


# market_state.json 은 수 MB(뉴스 포함) — 1초 틱마다 두 번 파싱하면 틱 예산을 갉아먹는다.
# 파일이 바뀔 때(mtime·크기)만 다시 읽는다. 반환 dict 는 공유되므로 호출측은 읽기 전용.
_MS_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def _load_market_state_cached(p: Path) -> dict:
    try:
        st = p.stat()
    except OSError:
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    key = str(p)
    hit = _MS_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    try:
        ms = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}          # 쓰는 중 반쪽 파일 등 — 캐시하지 않고 다음 틱에 재시도
    if not isinstance(ms, dict):
        return {}
    _MS_CACHE[key] = (sig, ms)
    return ms


def _read_regime(market_state_path: str | Path | None) -> dict:
    """market_state.json 에서 시장별 현재 국면 라벨만 가볍게 추출. {market: label}."""
    if not market_state_path:
        return {}
    ms = _load_market_state_cached(Path(market_state_path))
    try:
        return {m: (v or {}).get("label") for m, v in (ms.get("regime") or {}).items()}
    except AttributeError:
        return {}


def _read_market_state(path: str | Path | None = None) -> dict:
    """market_state.json 전체(수급 streak 등). 파일이 바뀔 때만 재파싱."""
    p = Path(path) if path else ROOT / "data" / "market_state.json"
    return _load_market_state_cached(p)


def build_watchlist(cfg, store: Store,
                    market_state_path: str | Path | None = "data/market_state.json",
                    universe: dict | None = None) -> dict:
    """기본 watchlist: 보유 포지션 + 진입대기(armed) + 후보(유니버스)를 시장별로 묶는다.

    보유(open)는 손절/익절·전략청산 대상, armed(진입대기)는 진입신호 대상, 후보는 단순 감시.
    셋 다 감시층 /prices 배치에 들어가 가격이 추적된다(스냅샷). 현재 국면(regime)은 "_regime"
    키로 함께 실어 보유분 regime_flip(국면 반전 → thesis 재평가) 트리거에 쓴다.

    universe 를 주면(UniverseProvider.markets() 런타임 재독분) cfg.universe 대신 그걸 쓴다 —
    유니버스에서 빠진 심볼이라도 store 의 보유/armed 는 아래에서 그대로 포함(감시 지속).
    """
    universe = universe if universe is not None else (cfg.universe or {})
    by_market: dict[str, dict] = {}
    for market, lst in universe.items():
        cands = [it.get("symbol") for it in (lst or []) if it.get("symbol")]
        by_market[market] = {**_blank_market(), "candidates": cands}
    for row in store.get_open_positions():
        pos = dict(row)
        market = pos.get("market") or "KR"
        by_market.setdefault(market, _blank_market())["positions"].append(pos)
    for row in store.get_armed():
        a = dict(row)
        market = a.get("market") or "KR"
        by_market.setdefault(market, _blank_market())["armed"].append(a)
    by_market["_regime"] = _read_regime(market_state_path)   # 시장 아님(예약 키)
    return by_market


def _meta_field(pos: dict, key: str) -> Any:
    """포지션/armed 행 meta(JSON 문자열 or dict)에서 key 추출. 없으면 None."""
    meta = pos.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            return None
    return meta.get(key) if isinstance(meta, dict) else None


def _meta_dict(pos: dict) -> dict:
    """포지션 meta(JSON 문자열 or dict) → dict 복사본. 없거나 깨졌으면 빈 dict.

    _meta_field 는 단일 키만 읽지만, 트레일 상태 갱신은 meta 전체를 수정해 되써야 하므로
    복사본을 돌려준다(원본 문자열/dict 을 직접 건드리지 않게).
    """
    meta = pos.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            return {}
    return dict(meta) if isinstance(meta, dict) else {}


def _entry_regime_of(pos: dict) -> str | None:
    """보유 포지션 meta 의 진입 시점 국면(entry_regime). 없으면 None(트리거 비활성)."""
    return _meta_field(pos, "entry_regime")


def _horizon_of(pos: dict) -> str | None:
    """포지션/armed 행의 보유기간(meta.horizon). day 면 종가 강제청산 대상."""
    return _meta_field(pos, "horizon")


def _is_value_position(pos: dict) -> bool:
    """밸류 트랙이 연 포지션인가(meta.source 우선, 없으면 strategy)."""
    if _meta_field(pos, "source") == "value":
        return True
    return str(pos.get("strategy") or "").lower() == "value"


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None   # NaN 제외


def _rotated(lst: list, offset: int) -> list:
    """per_tick 상한 슬라이스의 기아(starvation) 방지 — 틱마다 시작점을 돌린다."""
    if len(lst) <= 1:
        return lst
    off = offset % len(lst)
    return lst[off:] + lst[:off]


def _interleave_by_market(items: list[tuple], markets: tuple[str, ...], limit: int) -> list:
    """시장별 버킷을 TRADE_MARKETS 순서로 라운드로빈 — KR/US 겹침 시 US 기아 방지."""
    if limit <= 0 or not items:
        return []
    buckets: dict[str, list] = {m: [] for m in markets}
    extra: dict[str, list] = {}
    for it in items:
        m = it[0]
        if m in buckets:
            buckets[m].append(it)
        else:
            extra.setdefault(m, []).append(it)
    order = [m for m in markets if buckets.get(m)]
    order += [m for m in extra if m not in order]
    for m, lst in extra.items():
        buckets.setdefault(m, []).extend(lst)
    out: list = []
    idx = 0
    guard = limit * max(len(order), 1) * 20 + len(items)
    while len(out) < limit and idx < guard:
        progressed = False
        for m in order:
            if len(out) >= limit:
                break
            if buckets.get(m):
                out.append(buckets[m].pop(0))
                progressed = True
        if not progressed:
            break
        idx += 1
    return out


@dataclass
class TickResult:
    polled: int = 0                    # 가격 폴링된 종목 수
    triggers: list = field(default_factory=list)
    precision: list = field(default_factory=list)  # 정밀 폴링한 심볼
    exits: list = field(default_factory=list)       # 코드 청산한 심볼
    entries: list = field(default_factory=list)     # 코드 진입한 심볼(armed→open)
    woke: bool = False
    markets_open: list = field(default_factory=list)
    poll_failed: list = field(default_factory=list)  # 시세 폴링 실패로 건너뛴 시장
    # 시세 폴링은 성공했는데 가격이 안 온 보유 종목(손절 평가 불가).
    held_unpriced: list = field(default_factory=list)


# 코드(빠른손)가 즉시 처리하는 청산 트리거 — 뇌를 거치지 않는다.
_EXIT_KINDS = {"stop_hit", "trail_stop", "target_hit", "time_stop",
               "close_scan_exit", "value_fair_high"}
# 청산 트리거 시도 우선순위(작을수록 먼저). 한 틱에 종목당 주문은 한 번만 낸다 —
# 브로커 주문은 kind 와 무관하게 같은 전량 매도라, 거부되면 다른 kind 로 또 내도
# 같은 이유로 거부된다. 손절이 늘 먼저 시도·기록되게 한다.
_EXIT_PRIORITY = {"stop_hit": 0, "trail_stop": 1, "close_scan_exit": 2,
                  "time_stop": 3, "target_hit": 4, "value_fair_high": 5}
# 같은 (종목, kind) 트리거 이벤트 기록 간격. 조건이 유지되는 동안 매 틱 다시 뜨는
# 상태형 트리거(청산 조건·논거 무효화)만 줄인다 — 판단은 매 틱 그대로.
# 급등락·국면 반전 같은 사건형 트리거는 발생마다 기록한다.
_TRIGGER_LOG_COOLDOWN_SEC = 60.0
_THROTTLED_TRIGGER_KINDS = _EXIT_KINDS | {"thesis_invalidation"}
# 스톱 청산 호가 확인: 가격 가드는 max_jump_pct(8%) 넘게 튄 틱만 의심한다. 그 아래
# 오류 틱이 손절선을 건드리면 그대로 청산됐다(10-07 XOM 시간외 156.88 < 손절 158 →
# 1초 뒤 실제 체결 164.48). 스톱 청산 직전 최우선 매수호가가 스톱보다 tol 넘게 위면
# '아직 안 깨짐'으로 보고 이번엔 보류, recheck 초 뒤 다시 본다. 호가를 못 구하면
# 진짜 급락 손절을 막지 않게 그대로 청산한다(fail-open).
_STOP_CONFIRM_KINDS = frozenset({"stop_hit", "trail_stop"})
_STOP_CONFIRM_TOL_PCT = 0.01
_STOP_CONFIRM_RECHECK_SEC = 5.0
# 호가 시각이 이보다 낡으면 그 호가로는 손절을 보류하지 않는다(멈춘 호가가 손절을 막음).
_STOP_CONFIRM_QUOTE_MAX_AGE_SEC = 60.0
# 호가 확인 보류의 총 상한 — 연속 보류가 이 시간을 넘으면 청산한다. 매수호가가 스톱
# 위라는 뜻이니 그 값에 팔아도 손절가보다 나쁘지 않다. 기한 없는 보류는 없다.
_STOP_CONFIRM_MAX_HOLD_SEC = 300.0
# 보유 종목 가격이 이 시간 넘게 안 오면 하트비트 ok=False(손절 평가가 조용히 사라짐 방지).
_HELD_UNPRICED_ALERT_SEC = 30.0
# 시장 시세 폴링 실패 error 이벤트 기록 간격(1초 틱 × 장애 지속 스팸 방지).
_POLL_ERROR_LOG_SEC = 60.0


class WatchLoop:
    def __init__(self, gateway: TossGateway, store: Store, watchlist_fn: WatchlistFn, *,
                 markets: Iterable[str] = ("KR", "US"),
                 config: WatchConfig | None = None,
                 on_wake: Callable[[str, list], None] | None = None,
                 on_pool_refresh: Callable[[str, str, str], None] | None = None,
                 executor: Callable[[str, str, float, object], bool] | None = None,
                 strategy_runner=None,
                 entry_executor=None,
                 on_prices: Callable[[dict], None] | None = None,
                 heartbeat_path: str | Path | None = None,
                 ma20_fn: Callable[[], dict] | None = None,
                 now_fn: Callable[[], float] = time.time,
                 sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self.gw = gateway
        self.store = store
        self.watchlist_fn = watchlist_fn
        self.markets = tuple(markets)
        self.cfg = config or WatchConfig()
        self.on_wake = on_wake
        self.on_pool_refresh = on_pool_refresh
        self.executor = executor          # 손절/익절 코드 청산기(symbol,market,price,trigger)->bool
        self.strategy_runner = strategy_runner   # 보유분 전략기반 청산 실행기(.evaluate(pos,market))
        self.entry_executor = entry_executor     # armed 종목 전략기반 진입 실행기(.evaluate(armed,market))
        self.on_prices = on_prices               # 이번 틱 실시간가 콜백(계좌 마크 갱신 등)
        self.heartbeat_path = Path(heartbeat_path) if heartbeat_path else None
        self._code_rev = current_code_rev()
        self._now = now_fn
        self._sleep = sleep_fn
        self._ticks = 0
        # 변동성 트리거용 심볼별 가격 링버퍼(인메모리; 재시작 시 수 틱 만에 재축적).
        self._hist: dict[str, deque] = defaultdict(lambda: deque(maxlen=self.cfg.vol_window))
        # 트레일 래칫 확인용 심볼별 (ts, price, 체결키) 창(인메모리). 재시작 직후엔 창이
        # confirm_sec 를 덮을 때까지 래칫을 쉰다 — 영속된 손절가는 그대로 집행된다.
        self._trail_samples: dict[str, deque] = {}
        # regime_flip 중복 각성 방지: 심볼→마지막으로 각성시킨 국면(인메모리, 재시작 시 1회 재평가).
        self._regime_acked: dict[str, str] = {}
        # 강등된 전략 반대신호의 마지막 각성 시각 {(symbol, strategy): ts} — 쿨다운.
        self._signal_woke: dict[tuple[str, str], float] = {}
        # 트리거 이벤트 마지막 기록 시각 {(symbol, kind): ts} — 매 틱 동일 기록 스팸 방지.
        self._trigger_logged: dict[tuple[str, str], float] = {}
        # 스톱 청산 호가 확인에서 보류된 종목 → 다음 확인 시각.
        self._stop_hold_until: dict[str, float] = {}
        # 이번 보류 구간의 첫 보류 시각(총 보류 상한용). 스톱 트리거가 사라지면 비운다.
        self._stop_hold_since: dict[str, float] = {}
        # 보유 종목 가격 누락 시작 시각 / 마지막 경보 기록 시각.
        self._held_unpriced_since: dict[str, float] = {}
        self._held_unpriced_logged: dict[str, float] = {}
        # 시장별 시세 폴링 실패 마지막 기록 시각.
        self._poll_err_logged: dict[str, float] = {}
        self._last_brain_wake = 0.0    # 주기 각성 타이머(개장 첫 틱에 바로 1회 발화)
        self._rr = 0                   # per_tick 상한 라운드로빈 오프셋(기아 방지)
        self._last_session: dict[str, str] = {}     # 세션 경계 리셋용: 시장→직전 틱 세션명
        self._extra_fired: dict[tuple[str, str], str] = ews.load_fired(
            self.cfg.extra_wake_state_path or None)
        self._extra_grace_until = 0.0   # run_forever 기동 시 grace_until 설정
        self._last_snapshots_prune = 0.0  # snapshots 만료 prune 타이머
        self._last_events_prune = 0.0     # 관측 events 만료 prune 타이머
        # 유동성 illiquid 집합(시간외 체결정지 종목). 이 루프 스레드가 매 틱 갱신하고
        # 뇌 워커(별도 스레드)가 illiquid_snapshot() 으로 읽는다 → 순회 중 크기 변경
        # (RuntimeError) 을 막으려면 양쪽 다 락을 거쳐야 한다.
        self._illiquid_lock = threading.Lock()
        self.illiquid_symbols: set[str] = set()
        # 실시간 유니버스 브레드스: 이 루프가 매 틱 폴링하는 전 종목 실시간가 + 장전 배치가
        # 만든 MA20 캐시로 계산한다(추가 조회 0). 빠른 슬라이스 갱신기(별도 스레드)가
        # breadth_snapshot() 으로 읽어 regime 으로 채택 → 지수 2개 프록시를 대체.
        self._ma20_fn = ma20_fn or ma20_reader(now_fn=now_fn)
        self._breadth_lock = threading.Lock()
        self._breadth: dict[str, dict] = {}

    def _maybe_prune_snapshots(self) -> None:
        """만료 snapshots 배치 삭제. retain_sec<=0 이면 끔."""
        retain = float(self.cfg.snapshots_retain_sec or 0)
        if retain <= 0:
            return
        interval = max(60.0, float(self.cfg.snapshots_prune_interval_sec or 3600.0))
        now = self._now()
        if self._last_snapshots_prune and (now - self._last_snapshots_prune) < interval:
            return
        self._last_snapshots_prune = now
        try:
            info = self.store.prune_snapshots(
                older_than_sec=retain,
                now=now,
                batch_limit=int(self.cfg.snapshots_prune_batch or 200_000),
            )
        except Exception as e:
            log.warning("snapshots prune 실패: %s", e)
            self._safe_event("error", None, {"where": "prune_snapshots", "err": str(e)})
            return
        deleted = int((info or {}).get("deleted") or 0)
        if deleted:
            log.info("snapshots prune: deleted=%s done=%s",
                     deleted, (info or {}).get("done"))
            self.store.log_event("snapshots_prune", None, info)

    def _maybe_prune_events(self) -> None:
        """만료 관측 events 배치 삭제. retain_sec<=0 이면 끔.

        athena_queue 처럼 틱마다 쌓이는 kind 가 bot.db 를 비대화시킨다
        (2026-09-13 실측: events 68만행 중 athena_queue 39만행).
        """
        retain = float(self.cfg.events_retain_sec or 0)
        if retain <= 0:
            return
        interval = max(60.0, float(self.cfg.events_prune_interval_sec or 3600.0))
        now = self._now()
        if self._last_events_prune and (now - self._last_events_prune) < interval:
            return
        self._last_events_prune = now
        try:
            info = self.store.prune_events(
                older_than_sec=retain,
                now=now,
                batch_limit=int(self.cfg.events_prune_batch or 50_000),
            )
        except Exception as e:
            log.warning("events prune 실패: %s", e)
            self._safe_event("error", None, {"where": "prune_events", "err": str(e)})
            return
        deleted = int((info or {}).get("deleted") or 0)
        if deleted:
            log.info("events prune: deleted=%s done=%s",
                     deleted, (info or {}).get("done"))
            self.store.log_event("events_prune", None, info)

    def breadth_snapshot(self) -> dict:
        """열린 시장의 실시간 브레드스 스냅샷(스레드 안전).

        {market: {"breadth_above_ma20":.., "n":.., "label":.., "source":"universe_live",
                  "ts":epoch}}
        감시 루프 스레드가 매 틱 갱신하고 슬라이스 갱신기(다른 스레드)가 읽으므로
        illiquid_snapshot 과 같은 락 패턴으로 복사본을 뜬다. 닫힌 시장·데이터 부족(n=0)
        시장은 아예 빠진다 — 낡은 값을 남기면 소비자의 지수 프록시 폴백이 안 걸린다.
        """
        with self._breadth_lock:
            return {m: dict(v) for m, v in self._breadth.items()}

    def _set_breadth(self, snap: dict) -> None:
        """이번 틱 브레드스로 통째 교체(락 1회). 이번 틱에 없는 시장은 자동으로 사라진다."""
        with self._breadth_lock:
            self._breadth = snap

    @staticmethod
    def _market_breadth(symbols: Iterable[str], price_of: dict, ma20: dict,
                        ts: float) -> dict | None:
        """이 시장 감시종목의 20일선 상회 비율. 계산 불가(n=0)면 None.

        분모는 ①이번 틱 실시간가가 있고 ②MA20 캐시에 있는 종목뿐 — 폴링 실패·신규 상장 등
        한쪽이라도 없으면 뺀다(없는 걸 0 으로 세면 브레드스가 아래로 왜곡된다).
        순수 인메모리 계산: 디스크·네트워크 접촉 없음(MA20 은 이미 캐시된 dict).
        """
        above = total = 0
        for sym in symbols:
            price = price_of.get(sym)
            row = ma20.get(sym)
            if price is None or price <= 0 or not isinstance(row, dict):
                continue
            m = row.get("ma20")
            if not isinstance(m, (int, float)) or m <= 0:
                continue
            total += 1
            if price > m:
                above += 1
        if not total:
            return None
        pct = above / total
        return {"breadth_above_ma20": round(pct, 3), "n": total,
                "label": label_of(pct), "source": "universe_live", "ts": ts}

    def illiquid_snapshot(self) -> set[str]:
        """시간외 체결정지 종목 스냅샷(스레드 안전).

        감시 루프 스레드가 매 틱 갱신하는 집합을 뇌 워커(다른 스레드)가 읽으므로
        락 안에서 복사본을 뜬다. 뇌는 이 집합의 종목을 신규진입 후보에서 제외한다
        (청산 경로는 이 필터를 타지 않는다 — 위험 축소를 막으면 안 된다).
        """
        with self._illiquid_lock:
            return set(self.illiquid_symbols)

    # ── 하트비트: stall 감지용. 매 틱 epoch 기록 → 외부 watchdog 이 신선도 검사. ──
    def _beat(self, res: "TickResult", *, tick_error: bool = False) -> None:
        if not self.heartbeat_path:
            return
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            # 장중인데 폴링 0 또는 틱 예외면 ok=False — age 만 보면 가짜 초록이 된다.
            now_ts = self._now()
            should_be_open = [m for m in self.markets
                              if is_tradable(m, self.cfg.trading_sessions.get(m), now_ts)]
            markets = list(res.markets_open or [])
            polled = int(res.polled or 0)
            should_poll = bool(should_be_open)
            poll_failed = list(res.poll_failed or [])
            held_unpriced = list(res.held_unpriced or [])
            # 한 시장만 시세가 죽어도 다른 시장 폴링이 polled>0 을 채우므로 따로 본다.
            # 보유 종목 가격 누락도 손절 평가 공백이라 ok=False.
            ok = ((not tick_error) and (not poll_failed) and (not held_unpriced)
                  and (not should_poll or polled > 0))
            payload = {
                "ts": now_ts, "ticks": self._ticks,
                "should_be_open": should_be_open,
                "markets_open": markets, "polled": polled,
                "ok": ok, "tick_error": bool(tick_error),
                "poll_failed": poll_failed,
                "held_unpriced": held_unpriced,
                "code_rev": self._code_rev,
            }
            # trading_health: 시세 ok 와 별개(HALT/pause/sync/미확인 주문).
            try:
                br = getattr(self, "broker", None) or getattr(self, "_broker", None)
                if br is None and self.executor is not None:
                    br = getattr(self.executor, "broker", None)
                if br is not None and hasattr(br, "trading_health"):
                    payload["trading_health"] = br.trading_health()
            except Exception as e:
                payload["trading_health"] = {"store_error": str(e)}
            tmp = self.heartbeat_path.with_suffix(
                self.heartbeat_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.heartbeat_path)
        except OSError as e:
            log.warning("하트비트 기록 실패: %s", e)

    # ── 종가 강제청산: day 보유 전량 청산 + day 진입대기 해제 ──────────
    def _session_end_flatten(self, market: str, positions: dict, armed: dict,
                             price_of: dict, res: "TickResult") -> None:
        """장 마감 임박 시 데이트레(day) 포지션을 코드가 즉시 정리한다(오버나잇 금지).

        처리한 심볼은 positions/armed dict 에서 제거 — 같은 틱의 후속 평가에서 빠진다.
        가격 미확보 종목은 이번 틱은 건너뛰고 다음 틱(1초 뒤)에 재시도된다.
        """
        for sym in list(positions):
            pos = positions[sym]
            if _horizon_of(pos) != "day" or not self.executor:
                continue
            price = price_of.get(sym)
            if not price or price <= 0:
                continue
            t = T.session_end_trigger(sym, market)
            try:
                if self.executor(sym, pos.get("market", market), price, t):
                    # 성공 시에만 trigger 로깅(마감창 매 틱 재시도의 이벤트 스팸 방지 —
                    # 실패는 ExitExecutor 가 error 이벤트로 이미 남긴다).
                    self.store.log_event("trigger", sym, t.as_event())
                    res.exits.append(sym)
                    positions.pop(sym)
            except Exception as e:
                log.error("종가 청산 실패 %s: %s", sym, e)
                self.store.log_event("error", sym, {"where": "session_end", "err": str(e)})
        for sym in list(armed):
            a = armed[sym]
            if _horizon_of(a) != "day":
                continue
            try:
                self.store.close_position(a["id"], reason="disarm:session_end")
                self.store.log_event("disarm", sym, {"reason": "session_end"})
                armed.pop(sym)
                log.info("진입대기 해제(장 마감) %s", sym)
            except Exception as e:
                log.error("진입대기 해제 실패 %s: %s", sym, e)
                self.store.log_event("error", sym, {"where": "disarm", "err": str(e)})

    def _demoted_signal(self, sym: str, res: dict, now: float) -> "T.Trigger | None":
        """강등된 전략 반대신호 → 각성 트리거. 종목·전략 단위 쿨다운으로 폭주를 막는다.

        신호는 조건이 유지되는 동안 매 틱 반복해서 뜬다(크로스는 확정봉이 바뀔 때까지
        같은 값). 쿨다운이 없으면 LLM 세션 한도를 그대로 태운다 — CONTEXT.md 운영 리스크.
        """
        name = str(res.get("strategy") or "")
        key = (sym, name)
        cd = float(getattr(self.cfg.strategy_exit, "wake_cooldown_sec", 0.0) or 0.0)
        last = self._signal_woke.get(key)
        if cd > 0 and last is not None and (now - last) < cd:
            return None
        self._signal_woke[key] = now
        t = T.strategy_signal_trigger(sym, name, str(res.get("reason") or ""),
                                      str(res.get("basis") or ""))
        self.store.log_event("trigger", sym, t.as_event())
        return t

    # ── 트레일링 스톱(목표가 도달 시 전량 청산 대신 이익 태우기) ──────────
    def _is_trail_target(self, pos: dict) -> bool:
        """이 보유 포지션이 트레일링 대상인가.

        적용: trailing.enabled + horizon(meta.horizon)이 대상목록(기본 swing/position) +
        target_price 존재. 제외: 비활성/day/목표가 없음/meta.horizon 없는 동기화 포지션
        (정보 없으면 개입 안 함 — 안전). 이 판정이 곧 position_triggers 의 suppress_target.
        """
        tr = self.cfg.trailing
        if not tr.get("enabled"):
            return False
        hz = _horizon_of(pos)                    # meta.horizon (없으면 None)
        if hz is None or hz not in tr.get("horizons", ()):
            return False
        return bool(pos.get("target_price"))

    def _trail_pct(self, market: str, cur_regime: dict,
                   pos: dict | None = None) -> float:
        """실제 트레일 폭 = base_pct × regime_mult[현재국면].

        밸류 포지션(meta.source=='value' 또는 strategy=='value')은 value_base_pct 를 쓴다
        — 목표가(적정가 하단)에서 트레일이 켜지므로 스윙 폭이면 상단 가기 전에 털린다.
        value_use_regime=False 면 밸류는 국면 배수 없이 value_base_pct 고정.
        라벨 없거나 매핑에 없으면 배수 1.0.
        """
        tr = self.cfg.trailing
        base = tr.get("base_pct", 0.05)
        if pos is not None and _is_value_position(pos):
            vb = tr.get("value_base_pct")
            if vb is not None:
                base = vb
            if tr.get("value_use_regime", True) is False:
                return base                       # 밸류 고정 폭 — 국면 배수 미적용
        label = (cur_regime or {}).get(market)
        mult = tr.get("regime_mult", {}).get(label, 1.0)
        return base * mult

    def _value_keep_floor(self, pos: dict, peak: float) -> float:
        """밸류 최고수익 보전 손절가 = 평단×(1+ratio×(peak/평단−1)). 해당 없으면 0.

        트레일 폭(peak 대비 %)만으로는 최고 +20% 에서도 손절가가 본전 근처라 상승분을
        다 반납할 수 있다 — 벌어놓은 이익의 일정 비율을 손절가 바닥으로 고정한다.
        """
        keep = self.cfg.trailing.get("value_keep_ratio")
        if not keep or not _is_value_position(pos):
            return 0.0
        avg = _num(pos.get("avg_price"))
        if not avg or avg <= 0 or not peak or peak <= avg:
            return 0.0
        return avg * (1 + keep * (peak / avg - 1))

    def _persist_trail(self, pos: dict, new_stop: float, meta: dict) -> None:
        """트레일 상태(meta) + 상향된 손절가를 store 에 영속. id 없으면(테스트 등) 스킵.

        재시작 후에도 trail_active/trail_peak 이 살아 있어야 이익을 놓치지 않는다(활성/신고가
        갱신 시에만 호출돼 매 틱 디스크 쓰기를 피한다).
        """
        pid = pos.get("id")
        if self.store is None or not pid:
            return
        self.store.update_position(pid, stop_price=new_stop, meta=meta)

    def _trail_confirmed_price(self, sym: str, price: float | None,
                               payload: dict | None, now: float) -> float | None:
        """트레일 래칫에 쓸 '지속 확인가' — 단일 이상 틱이 손절가를 끌어올리지 못하게.

        사고(2026-10-01 06:09 KST, US 애프터): PLTR lastPrice 가 186.49→223.59 로 1체결만
        튀었다가 186.38 로 돌아왔다. 그 한 틱으로 트레일이 켜져 손절가가 212.41(현재가 위)로
        영속돼 매 틱 trail_stop 매도를 시도했다. 그 틱은 ~6초간 매 폴링에 같은 값으로 보여
        "N틱 연속"으로는 못 막는다.

        정책: 최근 confirm_sec 창(창 시작 시점의 직전 가격 포함)의 최저가를 확인가로 쓴다.
        가격이 창 내내 그 수준 이상이었다는 뜻이라 단발 스파이크는 확인가가 될 수 없고,
        확인가 ≤ 현재가라 트레일 손절가가 현재가를 넘을 수도 없다. 추가로 창 안에 서로 다른
        체결(payload.timestamp, 없으면 가격값)이 confirm_prints 건 미만이면 None — 한 값에
        고정된 오류가(09-23 ROIV 30분)도 확인되지 않는다. 창이 confirm_sec 를 아직 못
        덮었으면(재시작·첫 보유) None. 상향 래칫 전용 — 손절 하향 돌파는 지연시키지 않는다.
        """
        if price is None or price <= 0:
            return None
        # 키 없음(직접 구성한 설정) = 기본 가드 켬 — 끄려면 명시적으로 0.
        confirm_sec = float(self.cfg.trailing.get("confirm_sec", _TRAIL_CONFIRM_SEC) or 0.0)
        if confirm_sec <= 0:
            return price                          # 확인 비활성 — 구 동작(틱 즉시 반영)
        ts_raw = payload.get("timestamp") if isinstance(payload, dict) else None
        key = ts_raw or price
        # maxlen 없음 — 아래 시간 prune 이 크기를 창 길이로 묶는다(maxlen 이 앵커를 밀어내면
        # confirm_sec 가 길 때 영영 확인되지 않는다).
        q = self._trail_samples.setdefault(sym, deque())
        q.append((now, price, key))
        cutoff = now - confirm_sec
        # 창 시작 시점에 유효했던 가격(cutoff 이전 마지막 표본) 하나만 앵커로 남긴다.
        while len(q) >= 2 and q[1][0] <= cutoff:
            q.popleft()
        if q[0][0] > cutoff:
            return None                           # 창이 confirm_sec 를 아직 못 덮음
        need = int(self.cfg.trailing.get("confirm_prints", _TRAIL_CONFIRM_PRINTS) or 1)
        if len({k for _, _, k in q}) < need:
            return None
        return min(p for _, p, _ in q)

    def _update_trailing(self, pos: dict, price: float | None, market: str,
                         cur_regime: dict, last: float | None = None) -> None:
        """트레일 대상 포지션의 상태기계 갱신(활성화 / 최고가 래칫). 손절가는 올리기만.

        빠른손 청산 트리거 평가 '전에' 호출된다 — 여기서 stop_price 를 끌어올려 두면 같은 틱의
        position_triggers 가 그 트레일링 스톱으로 trail_stop 을 낸다(별도 청산 경로 불필요).
          1) 미활성 + price>=target → 활성화: trail_active, trail_peak=price, 손절가 상향.
          2) 활성 + price>trail_peak → trail_peak 갱신, 손절가 래칫업(올라갔을 때만 영속).
        손절가는 항상 max(현재 stop, peak×(1-trail_pct), 밸류 보전 바닥) — 절대 내리지 않는다.
          3) 밸류 + 신고가 아님 → 저장 peak 로 규칙 재적용(조여졌을 때만 상향·영속).
        price 는 _trail_confirmed_price 의 확인가(단일 틱 아님), last 는 이번 틱 원시가(기록용).
        """
        if price is None or price <= 0:
            return
        target = pos.get("target_price")
        if not target:
            return
        meta = _meta_dict(pos)
        pct = self._trail_pct(market, cur_regime, pos)
        cur_stop = pos.get("stop_price") or 0.0
        sym = pos.get("symbol")

        if not meta.get("trail_active"):
            if price < target:
                return                            # 아직 목표가 미도달 — 트레일 미개입
            new_stop = max(cur_stop, price * (1 - pct), self._value_keep_floor(pos, price))
            meta["trail_active"] = True
            meta["trail_peak"] = price
            pos["meta"] = meta
            pos["stop_price"] = new_stop
            self._persist_trail(pos, new_stop, meta)
            self.store.log_event("trail_activated", sym,
                                 {"price": price, "last": last, "target": target,
                                  "stop": new_stop, "trail_pct": pct})
            log.info("트레일링 활성 %s — 목표가 %s 돌파(확인가 %.2f), 손절가 %.2f 로 상향"
                     "(트레일 %.1f%%)", sym, target, price, new_stop, pct * 100)
            return

        peak = meta.get("trail_peak") or 0.0
        if price <= peak:
            # 신고가 아님 — 보통은 손절가 유지(영속·로그 스팸 방지). 단 밸류는 저장된 peak
            # 기준으로 현 규칙(폭·보전)을 다시 적용해, 규칙이 조여지면 이미 트레일 중인
            # 포지션에도 즉시 반영한다. 래칫이라 올라갈 때만 영속 — 평시엔 no-op.
            if not _is_value_position(pos) or peak <= 0:
                return
            new_stop = max(cur_stop, peak * (1 - pct), self._value_keep_floor(pos, peak))
            if new_stop <= cur_stop * (1 + 1e-9):
                return
            pos["stop_price"] = new_stop
            self._persist_trail(pos, new_stop, meta)
            self.store.log_event("trail_raised", sym,
                                 {"price": price, "last": last, "peak": peak, "stop": new_stop,
                                  "reason": "rule_reapply"})
            log.info("트레일 재적용 %s — peak %.2f 기준 손절가 %.2f→%.2f", sym, peak,
                     cur_stop, new_stop)
            return
        new_stop = max(cur_stop, price * (1 - pct), self._value_keep_floor(pos, price))
        meta["trail_peak"] = price
        pos["meta"] = meta
        pos["stop_price"] = new_stop
        self._persist_trail(pos, new_stop, meta)
        self.store.log_event("trail_raised", sym,
                             {"price": price, "last": last, "peak": price, "stop": new_stop})

    def _mark_brain_wake(self) -> None:
        """정기 각성 시계를 지금으로. Athena 훅·08:00 extra 가 시간 그리드를 맞춘다."""
        self._last_brain_wake = self._now()

    def _call_on_wake(self, reason: str, triggers: list, *,
                      at: str | None = None, market: str | None = None) -> None:
        """on_wake 콜백 — BrainWorker.wake(at=,market=) 지원 시 메타 전달."""
        if not self.on_wake:
            return
        sig = inspect.signature(self.on_wake)
        params = sig.parameters
        if ("at" in params or "market" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())):
            self.on_wake(reason, triggers, at=at, market=market)
        else:
            self.on_wake(reason, triggers)

    def _stop_confirmed(self, sym: str, trig, now_ts: float) -> bool:
        """스톱 청산 직전 호가 확인. 매수호가가 스톱보다 확실히 위면 보류(False).

        보류 중엔 recheck 초 동안 호가를 다시 부르지 않는다(1초 틱마다 호가 콜 방지).
        호가 실패·빈 호가·스톱 값 없음은 청산 진행(True) — 진짜 손절을 막지 않는다.
        """
        since = self._stop_hold_since.get(sym)
        if since is not None and now_ts - since >= _STOP_CONFIRM_MAX_HOLD_SEC:
            # 기한 없는 보류 금지 — 호가가 계속 스톱 위라도 상한이 지나면 청산.
            self._release_stop_hold(sym)
            log.warning("스톱 청산 보류 상한(%.0f초) 경과 %s — 청산 진행",
                        _STOP_CONFIRM_MAX_HOLD_SEC, sym)
            self._safe_event("stop_hold_expired", sym, {
                "kind": getattr(trig, "kind", None),
                "held_sec": round(now_ts - since, 1)})
            return True
        hold = self._stop_hold_until.get(sym)
        if hold is not None and now_ts < hold:
            return False
        self._stop_hold_until.pop(sym, None)
        stop = _num((getattr(trig, "payload", None) or {}).get("stop"))
        best_quote = getattr(self.gw, "best_quote", None)
        if not stop or stop <= 0 or best_quote is None:
            self._release_stop_hold(sym)
            return True
        try:
            q = best_quote(sym)
        except Exception as e:
            log.warning("스톱 확인 호가 실패 %s(청산 진행): %s", sym, e)
            self._release_stop_hold(sym)
            return True
        bid = _num(q[0]) if q else None
        if not bid or bid <= stop * (1 + _STOP_CONFIRM_TOL_PCT):
            self._release_stop_hold(sym)
            return True
        quote_at = _num(q[2]) if q and len(q) > 2 else None
        if quote_at is not None and now_ts - quote_at > _STOP_CONFIRM_QUOTE_MAX_AGE_SEC:
            # 낡은 호가는 '아직 안 깨짐'의 근거가 못 된다 — 청산 진행.
            log.warning("스톱 확인 호가 낡음 %s(%.0f초) — 청산 진행", sym, now_ts - quote_at)
            self._release_stop_hold(sym)
            return True
        self._stop_hold_since.setdefault(sym, now_ts)
        self._stop_hold_until[sym] = now_ts + _STOP_CONFIRM_RECHECK_SEC
        key = (sym, "stop_unconfirmed")
        last = self._trigger_logged.get(key)
        if last is None or now_ts - last >= _TRIGGER_LOG_COOLDOWN_SEC:
            self._trigger_logged[key] = now_ts
            payload = getattr(trig, "payload", None) or {}
            log.warning("스톱 청산 보류 %s: 트리거가 %s · 매수호가 %s > 스톱 %s",
                        sym, payload.get("price"), bid, stop)
            self._safe_event("stop_unconfirmed", sym, {
                "kind": trig.kind, "price": payload.get("price"),
                "stop": stop, "bid": bid,
                "ask": _num(q[1]) if len(q) > 1 else None})
        return False

    def _release_stop_hold(self, sym: str) -> None:
        self._stop_hold_until.pop(sym, None)
        self._stop_hold_since.pop(sym, None)

    def _safe_event(self, kind: str, sym: str | None, payload: dict | None) -> None:
        """이벤트 기록 — DB 실패를 삼킨다. 예외 처리·정리 경로에서 다시 던지면
        감시 루프 프로세스가 죽는다(DB 쓰기 1회 실패 = 손절 감시 정지)."""
        try:
            self.store.log_event(kind, sym, payload)
        except Exception as e:
            log.error("이벤트 기록 실패(무시) [%s %s]: %s", kind, sym, e)

    def _note_held_price(self, sym: str, price: float | None, now_ts: float,
                         res: "TickResult") -> None:
        """보유 종목 가격 누락 추적 — 손절 평가가 조용히 사라지지 않게."""
        if price is not None:
            if self._held_unpriced_since.pop(sym, None) is not None:
                log.info("보유 종목 시세 복구 %s", sym)
            return
        since = self._held_unpriced_since.setdefault(sym, now_ts)
        if now_ts - since < _HELD_UNPRICED_ALERT_SEC:
            return
        res.held_unpriced.append(sym)
        last = self._held_unpriced_logged.get(sym)
        if last is None or now_ts - last >= _POLL_ERROR_LOG_SEC:
            self._held_unpriced_logged[sym] = now_ts
            log.error("보유 종목 시세 누락 %s(%.0f초) — 손절 평가 불가", sym, now_ts - since)
            self._safe_event("held_price_missing", sym,
                             {"missing_sec": round(now_ts - since, 1)})

    # ── 한 틱: 폴링 → 트리거 평가 → 정밀 → 로깅 ──────────────
    def run_once(self) -> TickResult:
        res = TickResult()
        # 외부 각성 요청(Athena 종료 등) — 시장 개장 여부와 무관하게 idle 틱에서도 소비.
        if self.on_wake and self.cfg.wake_request_path:
            req = consume_brain_wake(self.cfg.wake_request_path)
            if req:
                reason = str(req.get("reason") or "external")
                res.woke = True
                self.store.log_event("wake", None, {
                    "reason": reason, "source": "wake_request",
                    "market": req.get("market"),
                })
                try:
                    self._mark_brain_wake()
                    mkt = str(req.get("market") or "").strip() or None
                    self._call_on_wake(reason, [], at=None, market=mkt)
                except Exception as e:
                    log.error("외부 각성 콜백 실패: %s", e)
                    self.store.log_event("error", None,
                                         {"where": "on_wake_request", "err": str(e)})

        # 거래 게이트: 정규장뿐 아니라 설정된 세션(프리/애프터)까지 '이번 틱에 행동할 시장'.
        # 설정이 없으면 trading_sessions 기본값이 정규장 전용이라 기존 동작 그대로다.
        now_ts = self._now()
        open_markets = [m for m in self.markets
                        if is_tradable(m, self.cfg.trading_sessions.get(m), now_ts)]
        res.markets_open = open_markets
        if not open_markets:
            self._set_breadth({})      # 전 시장 휴장 — 낡은 브레드스 제거(프록시 폴백)
            return res
        # 세션명은 아래 게이트들(데이트레 진입·주기 각성)이 다시 쓴다 — 틱당 1회만 조회.
        sessions = {m: current_session(m, now_ts) for m in open_markets}

        wl: dict = {}
        try:
            wl = self.watchlist_fn()
        except Exception as e:
            log.error("watchlist 로드 실패(빈 dict): %s", e)
            self.store.log_event("error", None, {"where": "watchlist_fn", "err": str(e)})
        ms_full = _read_market_state()
        cur_regime = wl.get("_regime", {})          # {market: label} — regime_flip 비교용
        imminent: list[tuple[str, str, list]] = []  # (market, symbol, triggers)
        managed: list[tuple[str, str, dict]] = []   # 보유분(전략청산 대상)
        armed_list: list[tuple[str, str, dict]] = []  # 진입대기(전략진입 대상)
        live_price: dict[str, float] = {}           # 이번 틱 실시간가(전략 decide 패치용)
        # 이번 틱 브레드스는 새 dict 에 모았다가 끝에서 통째 교체 — 이번 틱에 못 구한
        # 시장(휴장·감시종목 없음·MA20 캐시 없음)은 자동으로 스냅샷에서 빠진다.
        breadth_new: dict[str, dict] = {}
        ma20 = self._ma20_fn() or {}                # mtime 캐시(파일 안 바뀌면 디스크 미접촉)

        for market in open_markets:
            mdata = wl.get(market) or {}
            positions = {p["symbol"]: p for p in mdata.get("positions", []) if p.get("symbol")}
            armed = {p["symbol"]: p for p in mdata.get("armed", []) if p.get("symbol")}
            candidates = [s for s in mdata.get("candidates", []) if s]
            symbols = list(dict.fromkeys([*positions.keys(), *armed.keys(), *candidates]))

            # 세션 경계 리셋: 세션이 바뀌면 이 시장 심볼들의 가격이력을 비운다 — 프리장
            # 갭업을 '방금 급변'으로 오인해 헛 vol_spike 각성이 뜨는 것 방지. 첫 틱(직전
            # 세션 기록 없음)에는 리셋하지 않는다.
            cur_sess = sessions.get(market)
            if self._last_session.get(market) not in (None, cur_sess):
                for sym in symbols:
                    self._hist.pop(sym, None)
            self._last_session[market] = cur_sess

            if not symbols:
                continue

            # 감시층: /prices 배치 1콜(스냅샷 자동 기록). 한 시장 시세 장애가 다른 시장
            # 감시·청산까지 멈추지 않게 이 시장만 건너뛴다.
            try:
                rows = self.gw.poll_prices(symbols, record=True)
            except Exception as e:
                res.poll_failed.append(market)
                last = self._poll_err_logged.get(market)
                if last is None or now_ts - last >= _POLL_ERROR_LOG_SEC:
                    self._poll_err_logged[market] = now_ts
                    log.error("시세 폴링 실패 %s(이 시장만 건너뜀): %s", market, e)
                    self.store.log_event("error", None, {
                        "where": "poll_prices", "market": market, "err": str(e)})
                continue
            res.polled += len(rows)
            price_of = {r["symbol"]: r["price"] for r in rows if r.get("symbol")}
            payload_of = {r["symbol"]: r.get("payload") for r in rows if r.get("symbol")}

            # 실시간 브레드스: 방금 폴링한 이 시장 전 종목 가격 + MA20 캐시로 20일선 상회
            # 비율을 계산한다(추가 조회 0 — MA20 은 일봉 기반이라 장중에 안 변한다).
            if ma20:
                b = self._market_breadth(symbols, price_of, ma20, now_ts)
                if b:
                    breadth_new[market] = b

            # 종가 강제청산: 장 마감 임박 시 데이트레(day) 보유는 전량 청산, day 진입대기는
            # 해제(오버나잇 금지). 청산/해제된 심볼은 이후 전략·진입 평가에서 빠진다.
            if self.cfg.session_end_exit_min > 0 and near_session_end(
                    market, minutes=int(self.cfg.session_end_exit_min),
                    now=datetime.fromtimestamp(self._now(), tz=timezone.utc),
                    allowed=self.cfg.trading_sessions.get(market)):
                self._session_end_flatten(market, positions, armed, price_of, res)

            # 유동성 판정 결과를 이 시장 단위로 모았다가 마지막에 락 한 번으로 반영한다
            # (1초틱 × 종목수만큼 락을 잡지 않기 위해).
            stale_syms: set[str] = set()
            fresh_syms: set[str] = set()

            for sym in symbols:
                price = price_of.get(sym)
                if price is not None:
                    self._hist[sym].append(price)
                    live_price[sym] = price
                if sym in positions:
                    self._note_held_price(sym, price, now_ts, res)

                # 유동성 판정: 시간외 세션에서 체결이 멈춘 종목은 뇌 신규진입 후보에서
                # 제외(illiquid). 정규장이거나 비활성(stale_quote_sec<=0)이면 이 시장
                # 심볼은 매 틱 여기서 자동 해제된다(세션이 바뀌면 즉시 풀림). 파싱 실패/
                # 키 없음은 fail-open(illiquid 아님) — 시세 포맷이 바뀌었다고 전 종목
                # 거래를 막지 않는다.
                if self.cfg.stale_quote_sec > 0 and sessions.get(market) != "regular":
                    payload = payload_of.get(sym)
                    ts_raw = payload.get("timestamp") if isinstance(payload, dict) else None
                    stale = False
                    if ts_raw:
                        try:
                            stale = (now_ts - datetime.fromisoformat(ts_raw).timestamp()
                                     > self.cfg.stale_quote_sec)
                        except (ValueError, TypeError):
                            stale = False
                    (stale_syms if stale else fresh_syms).add(sym)
                else:
                    fresh_syms.add(sym)

                trigs: list[T.Trigger] = []
                if sym in positions:
                    ep = self.cfg.exit_policy
                    if ep and ep.enabled:
                        ts = time_stop_trigger(positions[sym], cfg=ep, now=now_ts)
                        if ts:
                            trigs.append(ts)
                    cs = close_scan_exit_trigger(
                        positions[sym], market=market, now=now_ts,
                        sessions=self.cfg.trading_sessions.get(market))
                    if cs:
                        trigs.append(cs)
                    # thesis 무효화(price/flow/time) — flow_streak 은 market_state.flows
                    from ..thesis_watch import flow_streak_from_market_state
                    fstr = flow_streak_from_market_state(ms_full, sym)
                    ti = thesis_inval_trigger(positions[sym], price=price, now=now_ts,
                                              flow_streak=fstr)
                    if ti:
                        trigs.append(ti)
                    # 밸류 적정가 상단 — 트레일/손절보다 먼저 넣어 청산 사유 우선권 확보.
                    vf = T.value_fair_high_trigger(positions[sym], price)
                    if vf:
                        trigs.append(vf)
                    # 트레일링: 목표가 도달 시 전량 청산 대신 손절가를 끌어올려(래칫) 이익을
                    # 태운다. 청산 트리거 평가 '전에' stop_price 를 갱신해야 같은 틱의
                    # position_triggers 가 그 트레일링 스톱으로 trail_stop 을 낸다. 트레일 대상은
                    # target_hit 을 억제(목표가는 청산가가 아니라 활성화 지점).
                    suppress_target = self._is_trail_target(positions[sym])
                    if suppress_target:
                        # 래칫은 지속 확인가로만 — 단일 이상 틱이 손절가를 현재가 위로 못 올린다.
                        level = self._trail_confirmed_price(sym, price, payload_of.get(sym),
                                                            now_ts)
                        self._update_trailing(positions[sym], level, market, cur_regime,
                                              last=price)
                    # 래칫된 stop 을 깨는 건 손절이 아니라 이익 확정 — kind=trail_stop.
                    trail_on = bool(_meta_dict(positions[sym]).get("trail_active"))
                    trigs += T.position_triggers(positions[sym], price,
                                                 stop_buffer_pct=self.cfg.stop_buffer_pct,
                                                 suppress_target=suppress_target,
                                                 trailing_active=trail_on)
                    # 국면 반전 → 뇌 각성(thesis 재평가). 연속 반전 동안 1회만(인메모리 dedup).
                    # 반전이 해소되면(같은 국면 복귀/neutral) ack 을 비워 다음 반전이 재발화.
                    rt = T.regime_flip_trigger(sym, _entry_regime_of(positions[sym]),
                                               cur_regime.get(market))
                    if rt:
                        if self._regime_acked.get(sym) != rt.payload["current_regime"]:
                            trigs.append(rt)
                            self._regime_acked[sym] = rt.payload["current_regime"]
                    else:
                        self._regime_acked.pop(sym, None)
                vt = T.volatility_trigger(sym, list(self._hist[sym]),
                                          spike_pct=self.cfg.vol_spike_pct)
                if vt:
                    trigs.append(vt)

                for t in trigs:
                    if t.kind in _THROTTLED_TRIGGER_KINDS:
                        key = (sym, t.kind)
                        last = self._trigger_logged.get(key)
                        if last is None or now_ts - last >= _TRIGGER_LOG_COOLDOWN_SEC:
                            self._trigger_logged[key] = now_ts
                            self.store.log_event("trigger", sym, t.as_event())
                    else:
                        self.store.log_event("trigger", sym, t.as_event())
                    res.triggers.append(t)
                if len(self._trigger_logged) > 5000:
                    self._trigger_logged = {
                        k: v for k, v in self._trigger_logged.items()
                        if now_ts - v < _TRIGGER_LOG_COOLDOWN_SEC}

                # 빠른손: 손절/익절은 코드가 즉시 청산(뇌 안 거침). 청산하면 이 심볼은
                # 정밀/각성 대상에서 제외(포지션 사라짐).
                exited = False
                if self.executor and sym in positions:
                    pos_market = positions[sym].get("market", market)
                    # 청산 트리거를 우선순위(손절 먼저)로 보고, 백오프가 끝난 첫 kind 로
                    # 한 번만 주문한다. 거부되면 이번 틱은 끝 — 다른 kind 로 같은 매도를
                    # 또 내지 않는다(백오프 중인 kind 는 건너뛰고 다음 kind 를 본다).
                    exit_trigs = sorted((t for t in trigs if t.kind in _EXIT_KINDS),
                                        key=lambda t: _EXIT_PRIORITY.get(t.kind, 99))
                    ready = getattr(self.executor, "ready", None)
                    if not any(t.kind in _STOP_CONFIRM_KINDS for t in exit_trigs):
                        self._release_stop_hold(sym)
                    for t in exit_trigs:
                        try:
                            is_ready = ready is None or ready(sym, t.kind)
                        except Exception as e:   # 한 종목 판정 오류가 틱 전체를 죽이지 않게
                            log.error("청산 백오프 판정 실패 %s: %s", sym, e)
                            is_ready = True
                        if not is_ready:
                            continue
                        if (t.kind in _STOP_CONFIRM_KINDS
                                and not self._stop_confirmed(sym, t, now_ts)):
                            break
                        try:
                            if self.executor(sym, pos_market, price, t):
                                res.exits.append(sym)
                                exited = True
                        except Exception as e:
                            log.error("코드 청산 실패 %s: %s", sym, e)
                            self._safe_event("error", sym, {"where": "exit", "err": str(e)})
                        break
                if exited:
                    continue
                if sym in positions:                 # 보유분 → 전략기반 청산 대상
                    managed.append((market, sym, positions[sym]))
                if sym in armed and sym not in positions:  # 진입대기(미보유만)
                    # 프리·애프터에서도 day/swing/position 진입. 데이트레 오버나잇은
                    # 오늘 마지막 허용 세션 종료 N분 전(_session_end_flatten)이 막는다.
                    armed_list.append((market, sym, armed[sym]))
                if T.URGENCY.get(T.max_urgency(trigs) or "info", 0) >= T.URGENCY["watch"]:
                    imminent.append((market, sym, trigs))

            # 이 시장 유동성 판정 반영(락 1회). 다른 시장 심볼은 건드리지 않는다.
            if stale_syms or fresh_syms:
                with self._illiquid_lock:
                    self.illiquid_symbols |= stale_syms
                    self.illiquid_symbols -= fresh_syms

        self._set_breadth(breadth_new)   # 이번 틱 브레드스 공개(락 1회, 통째 교체)

        # 정밀층: 임박 종목만 캔들 폴링(CHART 예산 보호 위해 틱당 상한).
        # 각성 후보 = 코드청산이 아닌 트리거(기회 신호: vol_spike/관심가/손절근접 등).
        # 손절/익절은 이미 코드가 처리했으니 뇌를 깨우지 않는다.
        wake_triggers: list[T.Trigger] = []
        prec_pool = _interleave_by_market(
            imminent, self.markets, max(self.cfg.precision_per_tick, len(imminent)))
        for market, sym, trigs in _rotated(prec_pool, self._rr)[: self.cfg.precision_per_tick]:
            try:
                candles = self.gw.candles(sym, interval="1m", count=20)
            except Exception as e:  # 정밀 폴링 실패는 틱 전체를 죽이지 않는다.
                log.warning("정밀 폴링 실패 %s: %s", sym, e)
                self.store.log_event("error", sym, {"where": "precision", "err": str(e)})
                continue
            res.precision.append(sym)
            last = candles[-1] if candles else None
            self.store.log_event("precision", sym, {"n": len(candles), "last": last})
            wake_triggers += [t for t in trigs if t.kind not in _EXIT_KINDS]

        # 각성: 기회 트리거가 있으면 뇌를 깨운다(비동기·쿨다운은 BrainWorker 가).
        if wake_triggers:
            res.woke = True
            payload = [t.as_event() | {"symbol": t.symbol} for t in wake_triggers]
            self.store.log_event("wake", None, {"triggers": payload})
            if self.on_wake:
                try:
                    from ..agents.context import infer_wake_market
                    wake_mkt = infer_wake_market(None, None, triggers=wake_triggers)
                    self._call_on_wake("wake_triggers", wake_triggers,
                                       market=wake_mkt)
                except Exception as e:
                    log.error("각성 콜백 실패: %s", e)
                    self.store.log_event("error", None, {"where": "on_wake", "err": str(e)})

        # Phase 2: 갭·무효화 임박 → Athena 재소환 큐(athena_queue).
        if self.cfg.athena_phase2.get("enabled", True) and live_price:
            try:
                from ..agents.athena_phase2 import scan_athena_triggers
                n = scan_athena_triggers(
                    self.store, self.cfg.athena_phase2, live_price,
                    market_state=ms_full, ma20=ma20, now=now_ts)
                if n:
                    self.store.log_event("athena_scan", None, {"enqueued": n})
            except Exception as e:
                log.warning("Athena 트리거 스캔 실패(무시): %s", e)

        # 이번 틱 실시간가 통지(계좌 마크 갱신 → 미실현 손익이 리스크 게이트에 보이게).
        if self.on_prices and live_price:
            try:
                self.on_prices(live_price)
            except Exception as e:
                log.warning("실시간가 콜백 실패(무시): %s", e)

        # 전략 실행(빠른손): 보유분에 배정된 전략을 코드가 돌려 신호기반 청산(데드크로스 등).
        # 캔들 호출이라 틱당 상한으로 CHART 예산 보호. 라운드로빈으로 기아 방지
        # (상한보다 보유가 많아도 모든 종목이 차례로 평가된다).
        self._rr += 1
        demoted: list[T.Trigger] = []
        if self.strategy_runner:
            for market, sym, pos in _rotated(managed, self._rr)[: self.cfg.strategy_per_tick]:
                try:
                    r = self.strategy_runner.evaluate(pos, market, live_price.get(sym))
                    if r.get("executed"):
                        res.exits.append(sym)
                    elif r.get("demoted"):
                        t = self._demoted_signal(sym, r, now_ts)
                        if t:
                            demoted.append(t)
                except Exception as e:
                    log.error("전략 실행 실패 %s: %s", sym, e)
                    self.store.log_event("error", sym, {"where": "strategy", "err": str(e)})

        # 강등된 반대신호 → 코드가 팔지 않고 뇌를 깨워 진입 논거를 재평가시킨다.
        # 이번 틱에 이미 깼으면 트리거만 남긴다(같은 틱 LLM 이중 호출 방지) — 뇌는
        # 어차피 보유 포지션 전체를 컨텍스트로 받으므로 이 신호를 놓치지 않는다.
        if demoted:
            res.triggers.extend(demoted)
            if self.on_wake and not res.woke:
                res.woke = True
                payload = [t.as_event() | {"symbol": t.symbol} for t in demoted]
                self.store.log_event("wake", None, {"triggers": payload,
                                                    "reason": "strategy_signal"})
                try:
                    from ..agents.context import infer_wake_market
                    self._call_on_wake(
                        "wake_triggers", demoted,
                        market=infer_wake_market(None, None, triggers=demoted))
                except Exception as e:
                    log.error("강등신호 각성 실패: %s", e)
                    self.store.log_event("error", None,
                                         {"where": "on_wake_signal", "err": str(e)})

        # 진입 실행(빠른손): armed 종목에 배정전략 BUY 신호 시 코드가 진입(armed→open).
        # 뇌가 "BUY→즉시 시장가"가 아니라 코드가 진입 타이밍을 잡는다. 실시간가 패치로 1초 반응.
        if self.entry_executor:
            for market, sym, apos in _rotated(armed_list, self._rr)[: self.cfg.entry_per_tick]:
                try:
                    r = self.entry_executor.evaluate(apos, market, live_price.get(sym))
                    if r.get("executed"):
                        res.entries.append(sym)
                except Exception as e:
                    log.error("진입 실행 실패 %s: %s", sym, e)
                    self.store.log_event("error", sym, {"where": "entry", "err": str(e)})

        # 주기 각성: 트리거가 없어도 brain_interval 마다 뇌가 유니버스를 재평가한다.
        # 데이트레 실행(진입/청산)은 위 빠른손이 매 틱 하지만, '무엇을 armed 할지'는 뇌가 정한다 →
        # 잔잔한 날에도 뇌가 주기적으로 돌아야 종목·전략이 배정된다(vol_spike 3%에만 의존 X).
        # 정기 각성은 brain_sessions 에 설정된 세션에서만(기본=정규장 전용). 이벤트 각성은
        # 위에서 전 세션 발화한다. 이미 이번 틱에 깼으면(외부 요청·트리거) 건너뛴다.
        brain_open = any(sessions.get(m) in self.cfg.brain_sessions.get(m, ())
                         for m in sessions)
        if (self.on_wake and not res.woke and self.cfg.brain_interval_sec > 0 and brain_open
                and (self._now() - self._last_brain_wake) >= self.cfg.brain_interval_sec):
            self._last_brain_wake = self._now()
            res.woke = True
            self.store.log_event("wake", None, {"reason": "periodic"})
            try:
                self.on_wake("periodic", [])
            except Exception as e:
                log.error("주기 각성 콜백 실패: %s", e)
                self.store.log_event("error", None, {"where": "on_wake_periodic", "err": str(e)})

        # 지정 시각 1회 각성: 세션 주기와 별개로 그 시각(KST)이 지나면 그 거래일 1회만.
        # 같은 틱에서 이미 깼으면(외부 요청·periodic·트리거) 건너뛴다(LLM 이중 호출 방지).
        # 열린 시장에서만 평가 -> 휴장일엔 open_markets 가 비어 이 블록 자체가 안 돈다.
        if (self.on_wake or self.on_pool_refresh) and not res.woke:
            for m in open_markets:
                now_local = datetime.fromtimestamp(now_ts, tz=_extra_wake_tz(m))
                for hhmm in self.cfg.extra_wakes.get(m, ()):
                    try:
                        datetime.strptime(hhmm, "%H:%M")
                    except ValueError:
                        log.warning("extra_wakes 시각 형식 오류(무시) %s: %s", m, hhmm)
                        continue
                    day = market_day(m, now_local)
                    if not ews.should_fire_extra(
                            market=m, hhmm=hhmm, trading_day=day,
                            fired=self._extra_fired, now_ts=now_ts,
                            grace_until=self._extra_grace_until,
                            window_min=self.cfg.extra_wake_window_min):
                        continue
                    key = (m, hhmm)
                    self._extra_fired[key] = day
                    ews.save_fired(self._extra_fired,
                                   path=self.cfg.extra_wake_state_path or None,
                                   now_fn=self._now)
                    wake_reason = ews.reason_for_extra(m, hhmm)
                    if ews.is_pool_only_reason(wake_reason):
                        self.store.log_event("pool_refresh", None,
                                             {"reason": wake_reason, "market": m,
                                              "at": hhmm})
                        if self.on_pool_refresh:
                            try:
                                self.on_pool_refresh(m, hhmm, wake_reason)
                            except Exception as e:
                                log.error("풀 refresh 콜백 실패: %s", e)
                                self.store.log_event("error", None,
                                                     {"where": "on_pool_refresh",
                                                      "err": str(e)})
                        break
                    res.woke = True
                    self._mark_brain_wake()
                    self.store.log_event("wake", None,
                                         {"reason": wake_reason, "market": m, "at": hhmm})
                    try:
                        self._call_on_wake(wake_reason, [], at=hhmm, market=m)
                    except Exception as e:
                        log.error("지정시각 각성 콜백 실패: %s", e)
                        self.store.log_event("error", None,
                                             {"where": "on_wake_extra", "err": str(e)})
                    break  # 틱당 extra 1회 — 다음 슬롯은 다음 틱
                if res.woke:
                    break
        return res

    # ── 상시 루프 ─────────────────────────────────────────────
    def run_forever(self, stop_event=None, max_ticks: int | None = None) -> int:
        """장중엔 watch_interval, 휴장엔 idle_interval 로 쉬며 무한 폴링.

        stop_event(threading.Event 호환) 가 set 되면 종료. max_ticks 로 횟수 제한(테스트).
        """
        ticks = 0
        grace = float(self.cfg.extra_wake_grace_sec or 0)
        if grace > 0:
            self._extra_grace_until = self._now() + grace
        else:
            self._extra_grace_until = 0.0
        self._safe_event("loop_start", None,
                         {"markets": list(self.markets), "cfg": vars(self.cfg)})
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                if max_ticks is not None and ticks >= max_ticks:
                    break
                tick_error = False
                try:
                    res = self.run_once()
                except Exception as e:  # 한 틱 실패가 루프를 죽이지 않게.
                    log.exception("틱 실패: %s", e)
                    # 예외 처리 블록에서 DB 를 다시 쓰다 실패하면 루프가 죽는다 — 삼킨다.
                    self._safe_event("error", None, {"where": "tick", "err": str(e)})
                    res = TickResult()
                    tick_error = True
                ticks += 1
                self._ticks = ticks
                self._beat(res, tick_error=tick_error)  # ok 포함 — polled=0 가짜 초록 방지
                try:
                    self._maybe_prune_snapshots()
                    self._maybe_prune_events()
                except Exception as e:  # 정리 작업 실패도 감시 루프를 죽이지 않는다.
                    log.error("prune 실패(무시): %s", e)
                interval = (self.cfg.watch_interval_sec if res.markets_open
                            else self.cfg.idle_interval_sec)
                self._sleep(interval)
        except KeyboardInterrupt:
            log.info("중단 요청(Ctrl-C) — 루프 종료.")
        finally:
            self._safe_event("loop_stop", None, {"ticks": ticks})
        return ticks
