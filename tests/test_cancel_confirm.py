"""취소 확인 — 이미 끝난 주문을 취소 실패로 보고 재주문을 최대 5분 막던 결함.

재현(수정 전): 손절 재지정가를 내려고 취소 → 직후 조회는 PENDING_CANCEL → 다음 시도의
재취소는 409 already-canceled. 예외면 상태를 안 보고 실패로 끝내 다음 정산까지 매도가 막혔다
(GAP 12-03, RDDT 12-29~30). 반대로 전량 체결분까지 바로 풀면 원장 반영 전에 같은 주문이 또 나간다.
"""
import json
import time

import pytest

import src.broker as broker_mod
from src.broker import Broker
from src.engine.store import Store
from src.paper_account import PaperAccount
from src.risk_gate import Order, RiskGate
from src.toss_client import TossAPIError

SYM = "005930"


@pytest.fixture(autouse=True)
def _no_call_auction_hold(monkeypatch):
    monkeypatch.setattr(broker_mod, "_call_auction_hold_until", lambda market, placed_at: None)


def _info(status, filled=0, avg=65_000):
    return {"status": status, "execution": {
        "filledQuantity": filled, "averageFilledPrice": avg if filled else None,
        "commission": 0, "tax": 0}}


def _conflict(code):
    return TossAPIError(409, json.dumps({"error": {"code": code, "message": "x"}}))


class _Client:
    """기존 주문 W1 의 조회 응답을 순서대로 돌려준다(마지막 값 반복). 새 주문은 즉시 체결."""

    def __init__(self, states, cancel_error=None, sellable=100):
        self.states = list(states)
        self.cancel_error = cancel_error
        self.sellable = sellable
        self.placed, self.canceled = [], []

    def get_sellable(self, seq, symbol):
        v = self.sellable() if callable(self.sellable) else self.sellable
        if isinstance(v, Exception):
            raise v
        return {"sellableQuantity": v}

    def orderbook(self, symbol, market=None):
        return None

    def place_order(self, **kw):
        self.placed.append(kw)
        return {"orderId": f"N{len(self.placed)}"}

    def get_order(self, seq, order_id):
        if order_id != "W1":
            return _info("FILLED", self.placed[-1]["qty"])
        st = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(st, Exception):
            raise st
        return st

    def cancel_order(self, seq, order_id):
        self.canceled.append(order_id)
        if self.cancel_error is not None:
            raise self.cancel_error
        return {"ok": True}


def _setup(tmp_path, client, *, side="SELL", qty=2, status="PENDING", age=0.0,
           price=65_000, **kw):
    store = Store(tmp_path / "t.db")
    acct = PaperAccount(cash={"KR": 10_000_000}, fee_rate={"KR": 0.0},
                        slippage_bps={"KR": 0.0}, state_path=tmp_path / "a.json")
    gate = RiskGate({"capital": {"KR": 10_000_000}, "max_position_pct": 1.0,
                     "max_positions": 5, "daily_loss_limit_pct": 0.5,
                     "kill_switch_file": str(tmp_path / "HALT")})
    kw = {"reconcile_poll_attempts": 1, "reconcile_poll_sec": 0.0, **kw}
    b = Broker(account=acct, gate=gate, client=client, mode="live", account_seq="A1",
               live_markets=["KR"], store=store, **kw)
    if side == "SELL":
        acct.apply_fill(SYM, "KR", "BUY", qty, 70_000, 0.0, "seed")
    store.upsert_working_order(order_id="W1", symbol=SYM, market="KR", side=side, qty=qty,
                               price=price, status=status, placed_at=time.time() - age)
    return store, b


def _sell(b, qty=2, price=64_000):
    return b.execute(Order(SYM, "KR", "SELL", qty, price), "[exit] trail_stop",
                     exit_reason="trail_stop")


def _kinds(store):
    return [r["kind"] for r in store.conn.execute("SELECT kind FROM events").fetchall()]


@pytest.mark.parametrize("sellable_before", [0, 2])
def test_already_canceled_releases_in_same_attempt(tmp_path, sellable_before):
    """409 already-canceled 는 종결 — 같은 시도에서 새 매도가 나간다.

    매도가능이 아직 0(락 밖 준비 단계에서 해제)이든 이미 풀렸든(락 안 해제) 같다.
    """
    client = _Client([_info("CANCELED")], _conflict("already-canceled"))
    client.sellable = lambda: 2 if client.canceled else sellable_before
    store, b = _setup(tmp_path, client)
    assert _sell(b).ok
    assert [p["qty"] for p in client.placed] == [2]
    assert store.get_working_orders() == []
    assert "working_order_cancel_failed" not in _kinds(store)


def test_pending_cancel_row_is_checked_without_ttl_or_better_price(tmp_path):
    """취소 처리 중인 행은 TTL 전이고 가격이 같아도 확인한다(RDDT 12-30 00:14)."""
    client = _Client([_info("CANCELED")], _conflict("already-canceled"), sellable=2)
    _, b = _setup(tmp_path, client, status="PENDING_CANCEL")
    assert _sell(b, price=65_000).ok
    assert len(client.placed) == 1


def test_still_canceling_keeps_blocking_without_failure_event(tmp_path):
    client = _Client([_info("PENDING_CANCEL")], _conflict("already-processing"), sellable=0)
    store, b = _setup(tmp_path, client, status="PENDING_CANCEL")
    assert not _sell(b).ok
    assert client.placed == []
    assert [r["status"] for r in store.get_working_orders()] == ["PENDING_CANCEL"]
    assert "working_order_cancel_failed" not in _kinds(store)


def test_cancel_error_with_live_order_keeps_blocking(tmp_path):
    """취소가 진짜 실패했고 주문이 살아 있으면 지금처럼 막고 실패로 기록한다."""
    client = _Client([_info("PENDING")], RuntimeError("취소 거부"), sellable=2)
    store, b = _setup(tmp_path, client)
    assert not _sell(b).ok
    assert client.placed == []
    assert [r["status"] for r in store.get_working_orders()] == ["PENDING"]
    assert "working_order_cancel_failed" in _kinds(store)


@pytest.mark.parametrize("failure", [RuntimeError("조회 실패"), {}])
def test_failed_lookup_does_not_overwrite_row(tmp_path, failure):
    """확인 조회 실패를 UNKNOWN 으로 덮으면 다음 시도가 이 행을 건너뛴다."""
    client = _Client([failure, _info("CANCELED")], sellable=2)
    store, b = _setup(tmp_path, client)
    assert not _sell(b).ok
    assert [r["status"] for r in store.get_working_orders()] == ["PENDING"]
    assert _sell(b).ok
    assert len(client.placed) == 1


def test_waits_briefly_for_cancel_confirmation(tmp_path):
    client = _Client([_info("PENDING"), _info("PENDING_CANCEL"), _info("CANCELED")])
    client.sellable = lambda: 0 if len(client.states) > 1 else 2
    _, b = _setup(tmp_path, client, reconcile_poll_attempts=5)
    assert _sell(b).ok
    assert client.canceled == ["W1"] and len(client.placed) == 1


@pytest.mark.parametrize("cancel_error", [None, _conflict("already-filled")])
def test_filled_buy_is_not_bought_again_before_reconcile(tmp_path, cancel_error):
    """원장 반영 전에 풀면 같은 매수가 한 번 더 나간다 — 정산이 처리할 때까지 막는다."""
    client = _Client([_info("FILLED", 2)], cancel_error)
    store, b = _setup(tmp_path, client, side="BUY", age=120.0)
    for _ in range(3):
        assert not b.execute(Order(SYM, "KR", "BUY", 2, 66_000), "entry").ok
    assert client.placed == []
    row, = store.get_working_orders()
    assert row["settled_at"] is None


def test_filled_sell_is_not_sold_again_when_sellable_unknown(tmp_path):
    client = _Client([_info("FILLED", 2)], _conflict("already-filled"),
                     sellable=RuntimeError("조회 실패"))
    _, b = _setup(tmp_path, client, age=120.0)
    for _ in range(3):
        assert not _sell(b).ok
    assert client.placed == []


@pytest.mark.parametrize("sellable", [3, RuntimeError("조회 실패")])
def test_partial_fill_then_cancel_sells_only_remainder(tmp_path, sellable):
    """5주 중 2주 체결 뒤 취소 — 매도가능을 알든 모르든 3주만. 이미 줄인 수량은 두 번 안 깎는다."""
    client = _Client([_info("CANCELED", 2)], _conflict("already-canceled"), sellable=sellable)
    _, b = _setup(tmp_path, client, qty=5)
    assert _sell(b, qty=5).ok
    assert [p["qty"] for p in client.placed] == [3]


def test_unapplied_sell_fill_caps_next_order_when_sellable_unknown(tmp_path):
    """앞 시도에서 정산된 체결분이 원장에 들어가기 전이어도 초과 매도하지 않는다."""
    client = _Client([_info("CANCELED", 2)], sellable=RuntimeError("조회 실패"))
    store, b = _setup(tmp_path, client, qty=5)
    store.update_working_order("W1", status="CANCELED", filled_qty=2, filled_avg=65_000,
                               settled_at=time.time())
    assert _sell(b, qty=5).ok
    assert [p["qty"] for p in client.placed] == [3]


def test_sweep_settles_already_filled_and_notifies_once(tmp_path):
    """정산 경로는 전량 체결도 처리한다 — 바로 뒤 재대사가 원장에 반영한다."""
    client = _Client([_info("PENDING"), _info("FILLED", 2)], _conflict("already-filled"))
    store, b = _setup(tmp_path, client, age=120.0)
    out = b.sweep_working_orders()
    assert out["cancel_failed"] == 0
    row, = store.get_working_orders(settled=True)
    assert row["filled_qty"] == 2.0
    b.sweep_working_orders()
    assert _kinds(store).count("live_order") == 1
