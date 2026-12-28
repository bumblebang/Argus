"""코드 진입/청산 실행기 — 감시 루프(빠른손)가 뇌를 거치지 않고 즉시 집행.

청산(ExitExecutor): 손절/익절 트리거 시 보유 전량 즉시 매도.
진입(EntryExecutor): 뇌가 배정한 진입대기(armed) 종목의 캔들에 전략 decide() 를 돌려
  BUY 신호가 뜨면 그때 매수한다 — "뇌가 BUY→즉시 시장가"가 아니라 코드가 진입 타이밍을
  잡는다(데이트레: 종목/전략/파라미터는 LLM, 진입/청산은 코드). ExitExecutor 의 대칭.

손절·익절·진입 모두 하드 게이트(broker.execute)를 그대로 통과한다.
페이퍼/라이브는 broker.mode 와 DRY_RUN 이 정한다.
"""
from __future__ import annotations

import json
import time

from ..logging_setup import get_logger
from ..store_fill import fill_event_payload
from ..risk_gate import Order
from ..runner import candles_to_df, order_price, patch_live_price
from ..strategies import build_strategy, REGISTRY
from ..strategies.base import Action, Position
from ..agents.conviction import size_weight, min_lot_adjust, skip_position_headroom
from ..agents.wiring import combine_stop_target
from .backoff import backoff_delay
from .entry_basis import BASIS_SIGNAL, BASIS_ZONE

log = get_logger("engine.execution")

# 가격이 불리하게 움직이는 중이라 빨리 다시 시도해야 하는 청산(백오프 상한을 짧게).
URGENT_EXIT_KINDS = frozenset({"stop_hit", "trail_stop", "close_scan_exit", "session_end"})

_LOOKBACK_BUFFER = 10        # min_candles 위에 여유분(지표 안정화)


def _meta_of(pos: dict) -> dict:
    meta = pos.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            meta = {}
    return meta if isinstance(meta, dict) else {}


def _entry_weight(meta: dict, sig_weight=None, risk=None) -> float | None:
    """armed meta 의 목표비중 — 코드 base_position_pct(arm 시 스탬프) 우선.

    LLM/시그널 target_weight 는 사이징에 쓰지 않는다(구 armed 행 폴백만).
    스윙/장투 갭대기는 즉시 체결과 같은 conviction_sizing 식.
    데이트레(day)는 사이클이 사이징 전에 arm 하므로 확신 배율 없이 base 그대로.
    """
    base = meta.get("base_position_pct")
    if base is None and risk is not None:
        base = getattr(risk, "base_position_pct", None)
    if base is None:
        base = sig_weight if sig_weight is not None else meta.get("target_weight")
    if base is None:
        return None
    hz = str(meta.get("horizon") or "day").lower()
    enabled = bool(meta.get("conviction_sizing")) and hz != "day"
    floor = float(meta.get(
        "conviction_size_floor",
        getattr(risk, "conviction_size_floor", 0.75) if risk else 0.75))
    span = float(meta.get(
        "conviction_size_span",
        getattr(risk, "conviction_size_span", 0.25) if risk else 0.25))
    cap = meta.get("max_position_pct")
    if cap is None and risk is not None:
        cap = getattr(risk, "max_position_pct", None)
    return size_weight(float(base), meta.get("conviction"), enabled=enabled,
                       floor=floor, span=span, cap=cap)


def _entry_lot(meta: dict, market: str, price: float, risk, sig_weight=None,
               *, equity: float | None = None) -> tuple[float | None, float]:
    """갭대기 스윙은 즉시 체결과 같은 min_lot. 데이트레·옛 행은 수량 하한 없음."""
    weight = _entry_weight(meta, sig_weight, risk=risk)
    if weight is None:
        return None, 0.0
    hz = str(meta.get("horizon") or "day").lower()
    cap = float(equity) if equity is not None and float(equity) > 0 else float(
        getattr(risk, "capital", {}).get(market, 0) or 0)
    return min_lot_adjust(
        weight, price=price, capital=cap,
        conviction=meta.get("conviction"),
        min_lot_conviction=meta.get("min_lot_conviction"),
        enabled=(hz != "day"))


def _sizing_equity(risk, broker, market: str) -> float:
    if hasattr(risk, "sizing_base_amount"):
        return float(risk.sizing_base_amount(broker, market))
    return float(getattr(risk, "capital", {}).get(market, 0) or 0)


def _stamp_basis(store, armed: dict, meta: dict, basis: str) -> None:
    """armed 행 meta 에 진입 근거를 찍는다 — promote_armed 가 meta 를 보존하므로
    체결 후 포지션에 그대로 남는다. **주문 전에** 찍어야 체결 미러(락 안)와 경합하지 않는다.
    실패해도 진입은 막지 않는다(basis 는 추론 폴백이 있다).
    """
    if meta.get("entry_basis") == basis:
        return
    try:
        store.update_position(int(armed["id"]), meta={**meta, "entry_basis": basis})
    except Exception as e:  # 스탬프 실패로 진입을 막지 않는다
        log.warning("entry_basis 스탬프 실패 %s: %s", armed.get("symbol"), e)


class ExitExecutor:
    """거부된 청산은 종목별 지수 백오프(retry_base_sec → 2배 … 상한)로 재시도.

    감시 루프는 1초 틱이라 백오프가 없으면 시간외 스프레드 초과 같은 거부가 매초
    주문 시도·호가 조회·error 이벤트를 만든다(09-23 ROIV 한 종목 30분간 ~1,400건).

    백오프는 종목 단위다 — 브로커는 청산 kind 와 무관하게 같은 전량 매도를 내므로
    거부 사유도 같다(kind 별로 두면 kind 수만큼 주문을 번갈아 낸다). 대신 상한을
    kind 긴급도로 가른다: 손절·트레일·종가청산은 urgent_retry_max_sec(30초), 익절·
    시간손절 등은 retry_max_sec(120초). 익절 거부가 쌓인 streak 이 손절을 2분씩 막지
    않는다. 체결되면 그 종목의 백오프를 푼다.
    """

    def __init__(self, broker, store, *, retry_base_sec: float = 10.0,
                 retry_max_sec: float = 120.0, urgent_retry_max_sec: float = 30.0,
                 clock=time.time) -> None:
        self.broker = broker
        self.store = store
        self.retry_base_sec = float(retry_base_sec)
        self.retry_max_sec = float(retry_max_sec)
        self.urgent_retry_max_sec = float(urgent_retry_max_sec)
        self._clock = clock
        # sym -> (streak, last_attempt_ts)
        self._retry: dict[str, tuple[int, float]] = {}

    def _delay(self, kind: str, streak: int) -> float:
        cap = (self.urgent_retry_max_sec if kind in URGENT_EXIT_KINDS
               else self.retry_max_sec)
        return backoff_delay(self.retry_base_sec, streak, cap)

    def ready(self, symbol: str, kind: str) -> bool:
        """이 (종목, kind) 로 지금 주문을 내도 되는가(백오프 경과)."""
        streak, last_ts = self._retry.get(symbol, (0, 0.0))
        if streak <= 0:
            return True
        return self._clock() - last_ts >= self._delay(str(kind), streak)

    def __call__(self, symbol: str, market: str, price: float | None, trigger) -> bool:
        """보유 전량 시장 청산. 체결되면 True. (감시 루프가 트리거 시 호출)"""
        pos = self.broker.position(symbol)
        if pos.qty <= 0 or not price or price <= 0:
            return False
        kind = str(getattr(trigger, "kind", "exit"))
        if not self.ready(symbol, kind):
            return False
        now = self._clock()
        streak, last_ts = self._retry.get(symbol, (0, 0.0))
        if now - last_ts > self.retry_max_sec * 2:
            streak = 0                         # 오래 조용했으면 새 사건으로 본다
        sell_qty = pos.qty
        res = self.broker.execute_with_mirror(
            Order(symbol, market, "SELL", sell_qty, price),
            reason=f"[exit] {kind}", store=self.store, exit_reason=kind)
        if not res:
            why = res.reject_reason or getattr(self.broker, "last_reject_reason", None) or "gate_rejected"
            streak += 1
            self._retry[symbol] = (streak, now)
            self.store.log_event("error", symbol,
                                 {"where": "exit", "kind": kind, "reason": why,
                                  "retry_in_sec": self._delay(kind, streak),
                                  "attempt": streak})
            return False
        self._retry.pop(symbol, None)
        acct = self.broker.position(symbol)
        self.store.log_event("exit", symbol, fill_event_payload(
            res, kind=kind, price=res.avg_price or price, qty=sell_qty,
            account_qty=acct.qty))
        log.info("코드 청산 %s filled=%s acct=%s @ %.2f (%s)",
                 symbol, res.filled_qty, acct.qty, res.avg_price or price, kind)
        return True


class EntryExecutor:
    """진입대기(armed) 종목에 배정 전략을 적용해 BUY 신호 시 코드가 진입한다.

    뇌가 (종목·전략·파라미터)를 store.arm_candidate 로 배정 → 감시 루프가 매 틱 이
    실행기를 호출 → 캔들에 strategy.decide() → BUY 면 사이징·하드게이트 통과 후 매수하고
    armed→open 으로 승격(진입가 기준 손절/목표 확정). StrategyRunner(청산)의 진입 대칭.

    plan_fn(entry_price, horizon, params) -> (stop, target) 주입 시 진입가·전략 파라미터
    기준으로 손절/목표를 확정한다(보통 pipeline.entry_stop_target). 전략은 armed 행에 이미
    배정돼 있으므로(뇌 선택), 여기선 손절/목표만 계산한다.
    """

    def __init__(self, gateway, broker, risk, store, plan_fn=None,
                 day_enabled=True) -> None:
        self.gw = gateway
        self.broker = broker
        self.risk = risk
        self.store = store
        self.plan_fn = plan_fn
        # 데이 트랙 스위치(bool 또는 매 평가마다 부르는 callable — 설정 핫리로드).
        # 꺼지면 이미 등록된 day armed 도 진입하지 않고 해제한다(끄기 전 등록분).
        self.day_enabled = day_enabled

    def _day_on(self) -> bool:
        v = self.day_enabled
        try:
            return bool(v() if callable(v) else v)
        except Exception:
            return False

    def _headroom(self, symbol: str, market: str, price: float,
                  equity: float) -> float:
        """종목 잔여 한도 = equity×종목상한 − 현 보유 평가액.

        보유분을 빼지 않으면 이미 상한을 채운 종목에도 예산이 남은 것처럼 보이고,
        min_lot 부활 경로에선 실제로 1주가 통과한다. cycle.py 와 정의를 맞춘다.
        """
        hard_cap = float(getattr(self.risk, "max_position_pct", 0.25) or 0.25)
        try:
            held = float(self.broker.position(symbol).qty) * float(price)
        except (TypeError, ValueError, AttributeError):
            held = 0.0
        return max(0.0, equity * hard_cap - held)

    def evaluate(self, armed: dict, market: str, price: float | None = None) -> dict:
        """진입대기 1건에 전략 적용. BUY 신호면 진입 집행. 반환: {action, executed, reason}.

        price(실시간가) 주어지면 캐시 캔들의 마지막봉 종가를 패치해 1초 반응성 확보.
        meta 에 entry_zone(갭 진입 가드) 이 있으면 전략 신호 대신 도시에 진입존/무효화가
        기준으로 진입/해제를 판정한다(_evaluate_zone).
        """
        meta = _meta_of(armed)
        zone = meta.get("entry_zone")
        if zone:
            return self._evaluate_zone(armed, market, price, meta, zone)
        if str(meta.get("horizon") or "").lower() == "day" and not self._day_on():
            self.store.close_position(armed["id"], reason="disarm:day_disabled")
            self.store.log_event("disarm", armed.get("symbol"), {"reason": "day_disabled"})
            log.info("진입대기 해제(데이 트랙 꺼짐) %s", armed.get("symbol"))
            return {"action": "skip", "executed": False, "reason": "day_disabled"}

        sym = armed.get("symbol")
        if sym and (any(r["symbol"] == sym for r in self.store.get_open_positions())
                    or self.broker.position(sym).qty > 0):
            return {"action": "skip", "executed": False, "reason": "already_held"}
        name = armed.get("strategy")
        if not name or name not in REGISTRY:
            return {"action": "skip", "executed": False, "reason": "전략 미배정"}
        strat = build_strategy(name, meta.get("params", {}))
        raw = self.gw.candles(sym, interval=strat.candle_interval,
                              count=strat.min_candles + _LOOKBACK_BUFFER)
        df = patch_live_price(candles_to_df(raw), price, market=market)
        if len(df) < strat.min_candles:
            return {"action": "hold", "executed": False, "reason": "캔들 부족"}

        sig = strat.decide(df, Position(symbol=sym, qty=0.0, avg_price=0.0))
        if sig.action != Action.BUY:
            return {"action": sig.action.value, "executed": False, "reason": sig.reason}

        _stamp_basis(self.store, armed, meta, BASIS_SIGNAL)
        exec_px = order_price(price, df)
        equity = _sizing_equity(self.risk, self.broker, market)
        weight, min_qty = _entry_lot(meta, market, exec_px, self.risk, sig.target_weight,
                                    equity=equity)
        qty = self.risk.size_buy(
            market, exec_px, weight, min_qty=min_qty, base_equity=equity,
            notional_cap=(None if skip_position_headroom(min_qty)
                          else self._headroom(sym, market, exec_px, equity)))
        if qty <= 0:
            return {"action": "buy", "executed": False, "reason": "사이징 0"}

        buy_cap = (None if skip_position_headroom(min_qty)
                   else self._headroom(sym, market, exec_px, equity))
        res = self.broker.execute_with_mirror(
            Order(sym, market, "BUY", qty, exec_px, notional_cap=buy_cap),
            reason=f"[entry:{name}] {sig.reason}",
            store=self.store, armed_id=armed["id"], plan_fn=self.plan_fn)
        if not res:
            why = res.reject_reason or getattr(self.broker, "last_reject_reason", None) or "gate_rejected"
            self.store.log_event("error", sym, {"where": "entry", "reason": why})
            return {"action": "buy", "executed": False, "reason": why}

        from ..shadow_ledger import cancel_shadow_on_fill, shadow_sleeve_of
        cancel_shadow_on_fill(self.store, sym, sleeve=shadow_sleeve_of(
            armed.get("strategy"), armed.get("meta")))
        acct = self.broker.position(sym)
        self.store.log_event("entry", sym, fill_event_payload(
            res, strategy=name, price=res.avg_price or exec_px, qty=acct.qty,
            reason=sig.reason))
        log.info("코드 진입 %s filled=%s acct=%s @ %.2f (%s: %s)",
                 sym, res.filled_qty, acct.qty, res.avg_price or exec_px, name, sig.reason)
        return {"action": "buy", "executed": True, "reason": sig.reason}

    def _evaluate_zone(self, armed: dict, market: str, price: float | None,
                       meta: dict, zone: dict) -> dict:
        """갭 진입 가드 모드: 도시에 진입존/무효화가/만료 기준 진입·해제 판정.

        캔들 대신 감시층이 배치 폴링한 라이브가(price 인자)만 쓴다 — 존 판정에 캔들이
        불필요하고, gateway.candles 호출은 CHART 예산을 쓰므로 여기선 호출하지 않는다.
        """
        sym = armed.get("symbol")
        if sym and (any(r["symbol"] == sym for r in self.store.get_open_positions())
                    or self.broker.position(sym).qty > 0):
            return {"action": "skip", "executed": False, "reason": "already_held"}
        if not price or price <= 0:
            return {"action": "hold", "executed": False, "reason": "가격 미확보(존 모드)"}

        if price < zone["invalidation"]:
            self.store.close_position(armed["id"], reason="disarm:invalidated")
            self.store.log_event("disarm", sym, {"reason": "invalidated", "price": price})
            return {"action": "disarm", "executed": False, "reason": "무효화가 하회"}

        expires_at = zone.get("expires_at")
        if expires_at and time.time() > expires_at:
            self.store.close_position(armed["id"], reason="disarm:dossier_expired")
            self.store.log_event("disarm", sym, {"reason": "dossier_expired", "price": price})
            return {"action": "disarm", "executed": False, "reason": "도시에 만료"}

        if zone["low"] <= price <= zone["high"]:
            _stamp_basis(self.store, armed, meta, BASIS_ZONE)
            equity = _sizing_equity(self.risk, self.broker, market)
            weight, min_qty = _entry_lot(meta, market, price, self.risk, equity=equity)
            qty = self.risk.size_buy(
                market, price, weight, min_qty=min_qty, base_equity=equity,
                notional_cap=(None if skip_position_headroom(min_qty)
                              else self._headroom(sym, market, price, equity)))
            if qty <= 0:
                return {"action": "buy", "executed": False, "reason": "사이징 0"}
            buy_cap = (None if skip_position_headroom(min_qty)
                       else self._headroom(sym, market, price, equity))
            res = self.broker.execute_with_mirror(
                Order(sym, market, "BUY", qty, price, notional_cap=buy_cap),
                reason="[entry:zone] 존 진입",
                store=self.store, armed_id=armed["id"],
                plan_fn=lambda p, h, params: combine_stop_target(
                    p, h, params, zone.get("invalidation"), zone.get("target"))[:2])
            if not res:
                why = res.reject_reason or getattr(self.broker, "last_reject_reason", None) or "gate_rejected"
                self.store.log_event("error", sym, {"where": "entry", "reason": why})
                return {"action": "buy", "executed": False, "reason": why}
            from ..shadow_ledger import cancel_shadow_on_fill, shadow_sleeve_of
            cancel_shadow_on_fill(self.store, sym, sleeve=shadow_sleeve_of(
            armed.get("strategy"), armed.get("meta")))
            acct = self.broker.position(sym)
            self.store.log_event("entry", sym, fill_event_payload(
                res, strategy=armed.get("strategy"), price=res.avg_price or price,
                qty=acct.qty, reason="존 진입"))
            log.info("코드 진입(존) %s filled=%s acct=%s @ %.2f",
                     sym, res.filled_qty, acct.qty, res.avg_price or price)
            return {"action": "buy", "executed": True, "reason": "존 진입"}

        return {"action": "hold", "executed": False, "reason": "존 밖 대기"}
