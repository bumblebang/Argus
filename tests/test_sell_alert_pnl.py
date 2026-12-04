"""매도 체결 알림에 거래차익 — broker 가 매도 live_order 에 차익 필드를 싣고,
alert_check 가 제목·본문에 '+52,140원 (+5.9%)' 형태로 보여 준다.

차익 공식은 원장(apply_fill)과 같다: (체결가 − 평단) × 수량 − 수수료·세금.
기준 평단을 모르면 필드를 싣지 않는다 — 틀린 숫자보다 없는 게 낫다.
"""
import base64
import json
import sys
import time
from pathlib import Path

from src.broker import Broker
from src.engine.store import Store
from src.paper_account import PaperAccount
from src.risk_gate import Order, RiskGate
from src.strategies.base import Position

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import alert_check as ac  # noqa: E402

SYM = "005930"


class _Client:
    def __init__(self, detail):
        self.detail = detail
        self.placed = []

    def get_sellable(self, seq, symbol):
        return {"sellableQuantity": 100}

    def orderbook(self, symbol, market=None):
        return None

    def place_order(self, **kw):
        self.placed.append(kw)
        return {"orderId": f"O{len(self.placed)}"}

    def get_order(self, account_seq, order_id):
        return self.detail

    def cancel_order(self, account_seq, order_id):
        return {"ok": True}


def _filled(qty, avg, commission=90, tax=10):
    return {"status": "FILLED",
            "execution": {"filledQuantity": qty, "averageFilledPrice": avg,
                          "commission": commission, "tax": tax}}


def _broker(tmp_path, detail, *, qty=10, avg=70_000):
    store = Store(tmp_path / "t.db")
    acct = PaperAccount(cash={"KR": 1_000_000}, fee_rate={"KR": 0.0},
                        slippage_bps={"KR": 0.0}, state_path=tmp_path / "a.json")
    gate = RiskGate({"capital": {"KR": 10_000_000}, "max_position_pct": 1.0,
                     "max_positions": 5, "daily_loss_limit_pct": 0.5,
                     "kill_switch_file": str(tmp_path / "HALT")})
    broker = Broker(account=acct, gate=gate, client=_Client(detail), mode="live",
                    account_seq="A1", live_markets=["KR"], store=store,
                    reconcile_poll_attempts=1, reconcile_poll_sec=0.0)
    if qty:
        acct.positions[SYM] = Position(symbol=SYM, qty=qty, avg_price=avg)
        acct.symbol_market[SYM] = "KR"
        store.open_position(SYM, "KR", qty, avg)
    return store, broker


def _live_orders(store):
    return [json.loads(r["payload"]) for r in store.conn.execute(
        "SELECT payload FROM events WHERE kind='live_order' ORDER BY id").fetchall()]


# ── broker: payload 필드 ─────────────────────────────────────────
def test_immediate_full_sell_carries_pnl(tmp_path):
    store, broker = _broker(tmp_path, _filled(10, 72_000))
    broker.execute(Order(SYM, "KR", "SELL", 10, 71_000), "exit")
    p = _live_orders(store)[-1]
    assert p["avg_price"] == 70_000
    assert p["pnl"] == (72_000 - 70_000) * 10 - 100          # 19,900
    assert p["pnl_pct"] == round(19_900 / 700_000 * 100, 2)
    assert p["pnl_fee"] == 100
    assert p["remaining_qty"] == 0
    assert p["market"] == "KR"
    assert p["opened_at"] > 0
    # 원장 오늘 실현과 일치 — 대시보드와 숫자가 갈라지지 않는다
    assert p["realized_today"] == broker.account.daily_realized_pnl("KR") == 19_900


def test_partial_sell_reports_remaining(tmp_path):
    store, broker = _broker(tmp_path, _filled(4, 68_000, commission=0, tax=0))
    broker.execute(Order(SYM, "KR", "SELL", 4, 68_000), "exit")
    p = _live_orders(store)[-1]
    assert p["pnl"] == (68_000 - 70_000) * 4                   # 손실
    assert p["pnl_pct"] < 0
    assert p["remaining_qty"] == 6


def test_buy_has_no_pnl_fields(tmp_path):
    store, broker = _broker(tmp_path, _filled(1, 70_000), qty=0)
    broker.execute(Order(SYM, "KR", "BUY", 1, 70_000), "entry")
    p = _live_orders(store)[-1]
    assert "pnl" not in p and "avg_price" not in p


def test_unknown_basis_omits_pnl(tmp_path):
    _store, broker = _broker(tmp_path, _filled(1, 70_000), qty=0)
    assert broker._sell_pnl_fields(SYM, "KR", 1, 70_000, 0, None,
                                   ledger_applied=True) == {}


def test_deferred_sell_carries_segment_pnl_only(tmp_path):
    """지연 체결: 증분 구간 실체결가로 차익, 원장 미반영이라 잔량·오늘 실현은 생략."""
    store, broker = _broker(
        tmp_path, {"status": "PENDING", "execution": {"filledQuantity": 0}})
    broker.execute(Order(SYM, "KR", "SELL", 10, 71_000), "exit")
    assert _live_orders(store) == []
    broker.client.detail = _filled(10, 72_000)
    broker.sweep_working_orders()
    p = _live_orders(store)[-1]
    assert p["deferred"] is True
    assert p["avg_price"] == 70_000
    assert p["pnl"] == 19_900
    assert "remaining_qty" not in p and "realized_today" not in p


# ── alert_check: 제목·본문 ────────────────────────────────────────
_NAMES = {SYM: "삼성전자"}


def _sell_payload(**kw):
    p = {"side": "SELL", "qty": 12, "price": 78_400.0, "market": "KR",
         "avg_price": 74_000.0, "pnl": 52_108.0, "pnl_pct": 5.87, "pnl_fee": 692.0,
         "remaining_qty": 0.0, "realized_today": 38_900.0,
         "exit_reason": "target_hit"}
    p.update(kw)
    return p


def test_sell_title_and_body_show_pnl():
    now = time.time()
    p = _sell_payload(opened_at=now - 9 * 86400 - 60)
    assert ac._live_order_title("live_order", p) == "Argus 매도 +52,108원 (+5.9%)"
    msg = ac._format_live_order_msg("live_order", SYM, p, _NAMES, ts=now)
    assert "[LIVE] 매도 삼성전자 x12 @ 78,400" in msg
    assert "평단 74,000 → 차익 +52,108원 (+5.9%)" in msg
    assert "수수료·세금 692원 차감" in msg
    assert "보유 9일 · 전량 청산" in msg
    assert "오늘 실현 +38,900원" in msg
    assert msg.rstrip().splitlines()[-1].startswith("근거:")


def test_loss_and_partial_and_same_day():
    now = time.time()
    p = _sell_payload(pnl=-13_240.0, pnl_pct=-3.1, remaining_qty=3.0,
                      opened_at=now - 3600, realized_today=None)
    assert ac._live_order_title("live_order", p) == "Argus 매도 -13,240원 (-3.1%)"
    msg = ac._format_live_order_msg("live_order", SYM, p, _NAMES, ts=now)
    assert "차익 -13,240원 (-3.1%)" in msg
    assert "보유 당일 · 부분 매도 · 잔여 3주" in msg
    assert "오늘 실현" not in msg


def test_us_currency():
    p = _sell_payload(market="US", price=187.5, avg_price=180.0, pnl=74.2,
                      pnl_pct=4.12, pnl_fee=0.8, realized_today=None, qty=10)
    assert ac._live_order_title("live_order", p) == "Argus 매도 +$74.20 (+4.1%)"
    msg = ac._format_live_order_msg("live_order", "AAPL", p, {})
    assert "@ $187.50" in msg and "평단 $180.00" in msg
    assert "수수료·세금 $0.80 차감" in msg


def test_legacy_payload_falls_back():
    """차익 필드가 없는 예전 이벤트·매수는 기존 형식 그대로."""
    p = {"side": "SELL", "qty": 2, "price": 68000, "exit_reason": "stop_hit"}
    assert ac._live_order_title("live_order", p) == "Argus 체결"
    msg = ac._format_live_order_msg("live_order", SYM, p, _NAMES)
    assert "차익" not in msg and "매도 삼성전자 x2 @ 68,000" in msg
    assert ac._live_order_title("live_order_rejected", {}) == "Argus 주문거부"
    assert ac._live_order_title("live_order_error", {}) == "Argus 주문실패"


def test_korean_title_rfc2047():
    enc = ac._header_safe_title("Argus 매도 +52,108원 (+5.9%)")
    enc.encode("ascii")
    assert enc.startswith("=?UTF-8?B?") and enc.endswith("?=")
    assert base64.b64decode(enc[10:-2]).decode("utf-8") == "Argus 매도 +52,108원 (+5.9%)"
    assert ac._header_safe_title("Argus alert") == "Argus alert"


def test_push_live_orders_uses_pnl_title(tmp_path, monkeypatch):
    store = Store(tmp_path / "bot.db")
    store.log_event("live_order", SYM, _sell_payload())
    monkeypatch.setattr(ac, "DB", tmp_path / "bot.db")
    monkeypatch.setattr(ac, "_PUSH_STATE", tmp_path / "push_state.json")
    monkeypatch.setattr(ac, "_ntfy_topic", lambda: "t")
    monkeypatch.setattr(ac, "_load_symbol_names", lambda: _NAMES)
    pushed = []
    monkeypatch.setattr(ac, "_push", lambda t, m: pushed.append((t, m)) or True)
    ac._push_live_orders(0)
    assert pushed[0][0] == "Argus 매도 +52,108원 (+5.9%)"
    assert "차익 +52,108원" in pushed[0][1]
