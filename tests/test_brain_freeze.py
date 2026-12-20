"""1-A 뇌 신규 매수 동결 — new_buys='shadow' 면 승인된 BUY 를 집행하지 않고 frozen 으로 기록."""
import json

from src.agents import DecisionAgent, DecisionOutput, MockLLM, ValidationAgent
from src.agents.brain_model_policy import brain_decision_cfg, new_buys_mode
from src.agents.cycle import run_cycle
from src.agents.cycle_runner import CycleRunner
from src.agents.schemas import Proposal, ValidationOutput, ValidationVerdict
from src.broker import Broker
from src.engine.store import Store
from src.market_hours import trading_date
from src.paper_account import PaperAccount
from src.risk import RiskManager
from src.risk_gate import RiskGate
from src.shadow_ledger import SHADOW_BLOCK_STATUSES, book_blocked, reason_bucket


def _broker(tmp_path):
    acct = PaperAccount(cash={"KR": 1_000_000}, fee_rate={"KR": 0.0}, slippage_bps={"KR": 0.0},
                        state_path=tmp_path / "acct.json")
    gate = RiskGate({"capital": {"KR": 1_000_000}, "max_position_pct": 0.2, "max_positions": 5,
                     "daily_loss_limit_pct": 0.05, "max_order_notional": {"KR": 500_000},
                     "kill_switch_file": str(tmp_path / "HALT")})
    return Broker(account=acct, gate=gate, client=None, mode="paper")


def _decision(side="BUY", horizon="swing", conviction=0.8):
    return DecisionOutput(market_view="중립", proposals=[Proposal(
        symbol="005930", market="KR", side=side, conviction=conviction, horizon=horizon,
        target_weight=0.2 if side == "BUY" else 0.0, thesis="테스트 근거", key_risks=["변동성"])])


def _responder(decision, approve=True):
    def r(schema, system, user):
        if schema is DecisionOutput:
            return decision
        if schema is ValidationOutput:
            syms = [p["symbol"] for p in json.loads(user)["proposals"]]
            return ValidationOutput(verdicts=[ValidationVerdict(
                symbol=s, approved=approve, reason="ok" if approve else "thesis 모순",
                concerns=[] if approve else ["rule1"]) for s in syms])
        raise AssertionError(schema)
    return r


def _run(tmp_path, decision, *, approve=True, broker=None, **kw):
    llm = MockLLM(_responder(decision, approve))
    broker = broker or _broker(tmp_path)
    res = run_cycle(context_json="{}", decision_agent=DecisionAgent(llm),
                    validation_agent=ValidationAgent(llm, min_conviction=0.6), broker=broker,
                    risk=RiskManager(capital={"KR": 1_000_000}, max_position_pct=0.2),
                    price_lookup={"005930": 1000}, journal_path=tmp_path / "d.jsonl", **kw)
    return res, broker


def test_shadow_swing_buy_is_frozen_not_filled(tmp_path):
    res, broker = _run(tmp_path, _decision(), new_buys="shadow")
    assert res.executed[0]["status"] == "frozen"
    assert broker.position("005930").qty == 0


def test_live_default_still_buys(tmp_path):
    """대조군 — 인자를 넘기지 않으면(밸류 경로) 기존대로 체결."""
    res, broker = _run(tmp_path, _decision())
    assert res.executed[0]["status"] == "filled"
    assert broker.position("005930").qty > 0


def test_shadow_day_buy_not_armed(tmp_path):
    armed = []
    res, _ = _run(tmp_path, _decision(horizon="day"), new_buys="shadow",
                  arm_fn=lambda p, price, **k: armed.append(p.symbol) or True)
    assert res.executed[0]["status"] == "frozen"
    assert armed == []


def test_shadow_gap_zone_buy_not_armed(tmp_path):
    """존 위(갭상승) → 원래는 gap_armed. 동결이면 진입대기도 걸지 않는다."""
    armed = []
    res, _ = _run(tmp_path, _decision(), new_buys="shadow",
                  arm_fn=lambda p, price, **k: armed.append(p.symbol) or True,
                  zone_fn=lambda s: {"entry_low": 800, "entry_high": 900, "invalidation": 700})
    assert res.executed[0]["status"] == "frozen"
    assert armed == []


def test_shadow_close_scan_buy_frozen(tmp_path):
    feats = {"005930": {"pool": "gap_decline", "pool_date": trading_date("KR"),
                        "market": "KR"}}
    res, broker = _run(tmp_path, _decision(horizon="close_scan"), new_buys="shadow",
                       wake_reason="gap_rebound_scan", features_by_sym=feats)
    assert res.executed[0]["status"] == "frozen"
    assert broker.position("005930").qty == 0


def test_shadow_sell_still_executes(tmp_path):
    broker = _broker(tmp_path)
    broker.account.fill("005930", "KR", "BUY", 5, 1000)
    res, _ = _run(tmp_path, _decision(side="SELL", conviction=0.9), broker=broker,
                  new_buys="shadow")
    assert res.executed[0]["status"] == "filled"
    assert broker.position("005930").qty == 0


def test_shadow_vetoed_buy_stays_vetoed(tmp_path):
    res, _ = _run(tmp_path, _decision(), approve=False, new_buys="shadow")
    assert res.executed[0]["status"] == "vetoed"


def test_frozen_booked_to_shadow_ledger_with_own_bucket(tmp_path):
    store = Store(tmp_path / "s.db")
    res, _ = _run(tmp_path, _decision(), new_buys="shadow")
    assert "frozen" in SHADOW_BLOCK_STATUSES
    assert book_blocked(store, res, {"005930": 1000}, sleeve="brain") == 1
    row = store.conn.execute(
        "SELECT block_status, block_bucket, sleeve FROM shadow_positions").fetchone()
    assert (row["block_status"], row["block_bucket"], row["sleeve"]) == ("frozen", "뇌:동결",
                                                                          "brain")
    assert reason_bucket("frozen", "", []) == "뇌:동결"
    store.close()


def test_new_buys_mode_parsing():
    assert new_buys_mode(None) == "live"
    assert new_buys_mode("Shadow ") == "shadow"
    assert new_buys_mode("bogus") == "live"
    assert brain_decision_cfg({})["new_buys"] == "live"
    assert brain_decision_cfg({"brain_decision": {"new_buys": "shadow"}})["new_buys"] == "shadow"
    assert CycleRunner._new_buys_mode({"brain_decision": {"new_buys": "shadow"}}) == "shadow"
    assert CycleRunner._new_buys_mode({}) == "live"
