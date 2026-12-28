"""밸류 트랙 V1 — 셀렉터/타이밍게이트/사전가드/슬리브/러너 E2E/due/kind_prefix/검증프롬프트.

전부 tmp·mock 격리(실계좌·실LLM·실 watchlist 무접촉). now_fn 을 KR 장중 고정 시각으로
주입해 due/신선도를 결정적으로 처리한다.
"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.config import load_config
from src.agents.llm import MockLLM
from src.agents.schemas import (DecisionOutput, ValidationOutput, Proposal,
                                ValidationVerdict)
from src.agents.validation_agent import SYSTEM as VAL_SYSTEM
from src.agents.value_trade import (select_candidates, timing_gate, fair_price_low,
                                    passes_margin_guard, value_trade_cfg, ValueRunner,
                                    compute_sleeve)
from src.engine.brain import BrainWorker
from src.engine.store import Store
from src.paper_account import PaperAccount
from src.risk_gate import RiskGate
from src.broker import Broker
from src.risk import RiskManager

_KST = ZoneInfo("Asia/Seoul")
# 2026-07-13(월) 10:00 KST — KR 장중, 휴장일 아님. due/신선도 결정적 처리용.
_OPEN_NOW = datetime(2026, 7, 13, 10, 0, tzinfo=_KST).timestamp()

_CFG_V = {"markets": ["KR", "US"], "dossier_ttl_hours": 400,
          "min_dossier_conviction": 0.4,
          "max_per_run": 2,
          "max_positions": 3, "hard_stop_pct": 0.20}


class _FakeStore:
    """select_candidates 용 최소 store — 보유/진입대기 심볼만 노출."""
    def __init__(self, open_syms=(), armed_syms=()):
        self._open = [{"symbol": s} for s in open_syms]
        self._armed = [{"symbol": s} for s in armed_syms]

    def get_open_positions(self):
        return self._open

    def get_armed(self):
        return self._armed


def _entry(**kw):
    base = {"name": "x", "market": "KR", "ts": _OPEN_NOW - 100,
            "stance": "undervalued", "conviction": 0.6, "fair_low_pct": 20.0,
            "metrics": {"price": 1000.0}}
    base.update(kw)
    return base


def _synth_uptrend(low=900.0, high=1100.0, n=120):
    closes = [low + (high - low) * (i / (n - 1)) for i in range(n)]
    return pd.DataFrame({"time": range(n), "open": closes, "high": closes,
                         "low": closes, "close": closes, "volume": [1000] * n})


# ── 1) 셀렉터 ──────────────────────────────────────────────────────
def test_selector_filters_stance_conviction_freshness_and_held():
    wl = {
        "A": _entry(conviction=0.8),                              # 통과(가장 높은 확신)
        "B": _entry(conviction=0.5),                              # 통과
        "C": _entry(conviction=0.3),                              # 확신도 미달 → 제외
        "D": _entry(stance="fair", conviction=0.9),              # stance 부적합 → 제외
        "E": _entry(conviction=0.9, ts=_OPEN_NOW - 400 * 3600 - 1),  # 신선도 만료 → 제외
        "F": _entry(conviction=0.9, market="JP"),                # 시장 밖 → 제외
        "G": _entry(conviction=0.9),                             # 보유중 → 제외
        "H": _entry(conviction=0.9),                             # 진입대기 → 제외
    }
    store = _FakeStore(open_syms=["G"], armed_syms=["H"])
    out = select_candidates(wl, store, _CFG_V, _OPEN_NOW)
    assert [c["symbol"] for c in out] == ["A", "B"]              # 확신도 내림차순
    assert out[0]["metrics"]["price"] == 1000.0                  # 항목 전체 담김


def test_selector_rejects_scan_older_than_trade_ttl():
    cfg = {**_CFG_V, "dossier_ttl_hours": 168}
    wl = {
        "A": _entry(ts=_OPEN_NOW - 100 * 3600),
        "B": _entry(ts=_OPEN_NOW - 168 * 3600 - 1),
    }
    out = select_candidates(wl, _FakeStore(), cfg, _OPEN_NOW)
    assert [c["symbol"] for c in out] == ["A"]


# ── 2) 타이밍 게이트 ───────────────────────────────────────────────
def test_timing_gate_passes_on_stabilization():
    df = _synth_uptrend()
    t = timing_gate(df, current_price=1100.0)
    assert t is not None and t["ret_20d_pct"] > 0 and "sma20" in t


def test_timing_gate_fails_below_sma_or_negative_momentum():
    df = _synth_uptrend()
    # 현재가가 SMA20 아래 & 20일 전보다 낮음 → 탈락
    assert timing_gate(df, current_price=800.0) is None


def test_timing_gate_fails_on_insufficient_candles():
    df = _synth_uptrend(n=40)                                    # <60봉
    assert timing_gate(df, current_price=1100.0) is None


# ── 3) 사전 가드 ───────────────────────────────────────────────────
def test_margin_guard_excludes_when_at_or_above_fair_low():
    c = _entry(fair_low_pct=20.0)                                # fair_low = 1200
    assert fair_price_low(c) == 1200.0
    assert passes_margin_guard(c, 1100.0) is True               # 1100 < 1200 → 통과
    assert passes_margin_guard(c, 1200.0) is False              # 도달 → 제외
    assert passes_margin_guard(c, 1300.0) is False              # 초과 → 제외


def test_margin_guard_excludes_when_fair_low_pct_missing():
    c = _entry()
    c.pop("fair_low_pct")
    assert fair_price_low(c) is None
    assert passes_margin_guard(c, 1000.0) is False


# ── 러너 E2E 헬퍼 ──────────────────────────────────────────────────
def _mock_llm_factory(cands):
    def responder(schema, system, user):
        if schema is DecisionOutput:
            props = [Proposal(symbol=c["symbol"], market=c["market"], side="BUY",
                              conviction=0.7, horizon="position", target_weight=0.15,
                              thesis="밸류 진입", key_risks=["r"]) for c in cands]
            return DecisionOutput(market_view="mv", proposals=props)
        syms = [p["symbol"] for p in json.loads(user)["proposals"]]
        return ValidationOutput(verdicts=[ValidationVerdict(
            symbol=s, approved=True, reason="ok") for s in syms])
    return MockLLM(responder)


def _build_runner(tmp_path, watchlist, *, now=_OPEN_NOW, fetch_fn=None,
                  llm_factory=_mock_llm_factory):
    cfg = load_config()
    cfg.raw.setdefault("value_trade", {})["enabled"] = True
    # example capital 이 바뀌어도 슬리브 수치 테스트가 흔들리지 않게 고정.
    capital = {"KR": 1_000_000, "US": 10_000}
    cfg.risk["capital"] = dict(capital)
    cfg.raw.setdefault("risk", {})["capital"] = dict(capital)
    acct = PaperAccount(cash={"KR": 10_000_000, "US": 10_000},
                        state_path=tmp_path / "pa.json")
    gate = RiskGate({"capital": capital, "max_position_pct": 0.2,
                     "max_positions": 5, "daily_loss_limit_pct": 0.05,
                     "max_order_notional": {"KR": 5_000_000, "US": 50_000},
                     "kill_switch_file": str(tmp_path / "HALT")})
    broker = Broker(account=acct, gate=gate, mode="paper")
    risk = RiskManager(capital=capital, max_position_pct=0.2)
    store = Store(tmp_path / "bot.db")
    wl_path = tmp_path / "wl.json"
    wl_path.write_text(json.dumps(watchlist, ensure_ascii=False), encoding="utf-8")
    runner = ValueRunner(
        cfg, store, broker, risk, llm_factory, None,
        fetch_history_fn=(fetch_fn or (lambda s, m: _synth_uptrend())),
        price_fn=None, watchlist_path=wl_path,
        state_path=tmp_path / "state.json", now_fn=lambda: now)
    return runner, store


# ── 5) 러너 E2E(dry) ──────────────────────────────────────────────
def test_runner_e2e_fills_and_mirrors_to_store(tmp_path):
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}   # fair_low = 1300, 현재 1100
    runner, store = _build_runner(tmp_path, wl)
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 1
    rows = store.get_open_positions()
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "900001" and row["strategy"] == "value"
    meta = json.loads(row["meta"])
    assert meta["source"] == "value" and meta["horizon"] == "position"
    entry = row["avg_price"]
    assert abs(row["stop_price"] - entry * 0.8) < 1e-6          # 하드스톱 -20%
    assert row["target_price"] == 1300.0                        # target = fair_price_low
    # 결정 저널(tmp) 기록
    assert (tmp_path / "value_decisions.jsonl").exists()
    # 퍼널에 BUY 집행 결과(사유 포함)가 남는다 — 체결분은 outcomes 에서 뺀다.
    funnel = [json.loads(l) for l in
              (tmp_path / "value_funnel.jsonl").read_text(encoding="utf-8").splitlines()]
    kr = [f for f in funnel if f["market"] == "KR"][-1]
    assert kr["buy_status"] == {"filled": 1} and kr["buy_outcomes"] == []


def test_value_market_fn_corrects_wrong_llm_label(tmp_path):
    """J6 구멍: 밸류 run_cycle 에 market_fn 없으면 LLM US 라벨이 원장·사이징을 오염한다."""
    def wrong_market_llm(cands):
        def responder(schema, system, user):
            if schema is DecisionOutput:
                props = [Proposal(symbol=c["symbol"], market="US", side="BUY",
                                  conviction=0.7, horizon="position",
                                  target_weight=0.15, thesis="오라벨",
                                  key_risks=["r"]) for c in cands]
                return DecisionOutput(market_view="mv", proposals=props)
            syms = [p["symbol"] for p in json.loads(user)["proposals"]]
            return ValidationOutput(verdicts=[ValidationVerdict(
                symbol=s, approved=True, reason="ok") for s in syms])
        return MockLLM(responder)

    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, _ = _build_runner(tmp_path, wl, llm_factory=wrong_market_llm)
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 1
    assert runner.broker.account.symbol_market["900001"] == "KR"
    assert runner.broker.account.position("900001").qty > 0


# ── 6) due 판정: 같은 날 두 번째 run() 은 no-op ──────────────────
def test_second_run_same_day_is_noop(tmp_path):
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, store = _build_runner(tmp_path, wl)
    runner.run()
    assert len(store.get_open_positions()) == 1
    summary2 = runner.run()                                     # 같은 now → due 없음
    assert summary2["due"] == [] and summary2["markets"] == {}
    assert len(store.get_open_positions()) == 1                 # 중복 진입 없음


# ── 4) 슬리브: 예산 소진 / max_positions 스킵 ─────────────────────
def test_sleeve_skips_when_budget_exhausted(tmp_path):
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, store = _build_runner(tmp_path, wl)
    # base = 게이트 기준(exposure_base=capital) 1,000,000. 밸류 절대 상한이 없고 뇌
    # 예약 0·뇌 유휴라 예산은 총노출 한도 1,000,000×0.90 = 900,000. value 로 소진.
    store.open_position("000001", "KR", 900, 1000.0, strategy="value",
                        meta={"source": "value", "horizon": "position",
                              "fair_high": 2000.0})
    # 페이퍼에도 같은 보유가 있어야 SELL 사이징이 동작(출구 전용 사이클).
    runner.broker.account.apply_fill("000001", "KR", "BUY", 900, 1000.0, 0, "seed")
    summary = runner.run()
    m = summary["markets"]["KR"]
    assert m.get("funnel", {}).get("skip_entries") == "sleeve_full"
    assert m.get("funnel", {}).get("exit_only") is True
    assert runner.broker.account.position("900001").qty == 0    # 신규 진입 안 함


def test_sleeve_skips_when_max_positions_reached(tmp_path):
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, store = _build_runner(tmp_path, wl)
    runner.cfg.raw["value_trade"]["max_positions"] = 1          # 상한 1(기본 3)
    # 잔여 예산은 있게(소액) + value 포지션 1개 → count 상한 도달.
    store.open_position("000001", "KR", 1, 1000.0, strategy="value",
                        meta={"source": "value", "horizon": "position"})
    runner.broker.account.apply_fill("000001", "KR", "BUY", 1, 1000.0, 0, "seed")
    summary = runner.run()
    m = summary["markets"]["KR"]
    assert m.get("funnel", {}).get("skip_entries") == "max_positions"
    assert m.get("funnel", {}).get("exit_only") is True


def test_capital_not_slots_limits_new_entries(tmp_path):
    """종목 수 상한은 없다 — 신규를 막는 건 **자금**뿐.

    base 1,000,000 · 예산 = 총노출 90%(=900,000) · 신규 진입 최소 요건 150,000.
    3종(810,000) 뒤 잔여 90,000 < 150,000 → 신규 0. 칸이 남아서가 아니라 돈이 없어서다.
    """
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0}, composite_value=0.5)}
    runner, store = _build_runner(tmp_path, wl)
    assert value_trade_cfg(runner.cfg)["max_positions"] is None      # 밸류 칸 상한 없음
    assert runner.risk.max_positions_for("KR") is None               # 계좌 칸 상한도 없음
    for sym in ("000001", "000002", "000003"):
        store.open_position(sym, "KR", 270, 1000.0, strategy="value",
                            meta={"source": "value"})                # 각 270,000
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 0
    assert runner._market_open_count("KR") == 3
    funnel = [json.loads(l) for l in
              (tmp_path / "value_funnel.jsonl").read_text(encoding="utf-8").splitlines()]
    kr = [f for f in funnel if f["market"] == "KR"][-1]
    assert kr["account_slot_cap"] is None                             # 무제한
    assert kr.get("effective_new_cap", 0) == 0                        # 자금이 막았다
    assert kr.get("skip") != "max_positions"


def test_slots_do_not_block_when_capital_remains(tmp_path):
    """대조군: 이미 여러 종목을 들고 있어도 자금이 남으면 신규가 들어간다."""
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0}, composite_value=0.5)}
    runner, store = _build_runner(tmp_path, wl)
    for sym in ("000001", "000002", "000003", "000004", "000005"):
        store.open_position(sym, "KR", 30, 1000.0, strategy="value",
                            meta={"source": "value"})                # 각 30,000 = 150,000
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 1                    # 6종째도 자금이 있으면 진입
    assert runner._market_open_count("KR") == 6


def test_high_priced_symbol_dropped_before_llm(tmp_path):
    """1주 가격이 티켓보다 비싸면(=정상 사이징 0주) LLM 앞에서 제외 — min_lot 미사용."""
    wl = {"900001": _entry(name="고단가", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 400_000.0})}
    # min_ticket = 1,000,000 × 0.2 × 0.75 = 150,000 < 주가 400,000(합성 시세도 그 배)
    runner, store = _build_runner(
        tmp_path, wl, fetch_fn=lambda s, m: _synth_uptrend(low=360_000, high=440_000))
    summary = runner.run()
    kr = summary["markets"]["KR"]
    assert kr["gated"] == 0 and kr["filled"] == 0
    funnel = [json.loads(l) for l in
              (tmp_path / "value_funnel.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [f for f in funnel if f["market"] == "KR"][-1]["too_expensive"] == 1


def test_value_trade_cfg_sleeve_defaults():
    """슬리브 기본값: 밸류 절대 상한·뇌 예약 없음(둘 다 폐지) / 종목 수 상한 없음."""
    cfg = load_config()
    cfg.raw["value_trade"] = {"enabled": True}                  # 값 미지정 → 기본값
    v = value_trade_cfg(cfg)
    assert "sleeve_pct" not in v
    assert "brain_reserve_pct" not in v
    assert v["max_positions"] is None
    assert v["review_per_run"] == 10
    assert v["new_entries_per_run"] == 1
    assert v["sort_key"] == "composite_value"
    assert v["allow_min_lot"] is False                              # 밸류는 1주 매수 off


# ── 9) 동적 슬리브(compute_sleeve) ────────────────────────────────
_SLEEVE_KW = {"max_gross_exposure": 0.90}


def test_compute_sleeve_brain_idle_uses_full_gross():
    """뇌 유휴 → 총노출 한도 전체(base×0.90). 60% 상한·30% 뇌 예약 없음."""
    s = compute_sleeve(**_SLEEVE_KW, base=1_000_000, value_invested=0,
                       brain_invested=0)
    assert s["budget"] == 900_000.0
    assert s["room"] == 900_000.0 and s["base"] == 1_000_000.0
    assert s["gross_limit"] == 900_000.0
    assert "brain_reserve" not in s


def test_compute_sleeve_working_buy_reduces_room():
    """미체결 BUY 명목은 invested 에 없어도 room 에서 차감."""
    s = compute_sleeve(**_SLEEVE_KW, base=1_000_000, value_invested=100_000,
                       brain_invested=0, working_buy_notional=50_000)
    assert s["invested"] == 100_000.0
    assert s["working_buy"] == 50_000.0
    assert s["room"] == 750_000.0  # 900k - 100k - 50k


def test_working_buy_reserved_uses_applied_not_filled(tmp_path):
    """평균가 결측(filled>applied) 분은 qty−applied 로 room 예약."""
    from src.agents.value_trade import working_buy_reserved_notional
    from src.engine.store import Store
    store = Store(tmp_path / "t.db")
    store.upsert_working_order(
        order_id="W1", symbol="005930", market="KR", side="BUY",
        qty=10, price=70_000, status="UNKNOWN", filled_qty=3,
        applied_qty=0, applied_notional=0, applied_fee=0)
    # filled 기준이면 7×70k, applied 기준이면 10×70k
    n = working_buy_reserved_notional(store, "KR", exposure_base="capital")
    assert n == 10 * 70_000


def test_working_buy_reserved_skips_canceled_and_equity(tmp_path):
    from src.agents.value_trade import working_buy_reserved_notional
    from src.engine.store import Store
    store = Store(tmp_path / "t.db")
    store.upsert_working_order(
        order_id="W1", symbol="005930", market="KR", side="BUY",
        qty=10, price=70_000, status="CANCELED", filled_qty=0)
    store.upsert_working_order(
        order_id="W2", symbol="000660", market="KR", side="BUY",
        qty=5, price=100_000, status="PENDING", filled_qty=0)
    assert working_buy_reserved_notional(store, "KR") == 500_000
    # equity 도 capital 과 같이 전액 차감(예약 끄지 않음)
    assert working_buy_reserved_notional(store, "KR", exposure_base="equity") == 500_000


def test_working_buy_reserved_settled_partial_excludes_cancel_remainder(tmp_path):
    """부분체결 후 취소 — 귀속 대기행은 증분 명목만(취소 잔량·누적avg×rem 금지)."""
    from src.agents.value_trade import working_buy_reserved_notional
    from src.engine.store import Store
    store = Store(tmp_path / "t.db")
    # 누적 5주 @72k, 이미 2주 @70k 반영 → 증분 3주 명목 = 72k*5 − 140k
    store.upsert_working_order(
        order_id="W1", symbol="005930", market="KR", side="BUY",
        qty=10, price=70_000, status="CANCELED", filled_qty=5,
        filled_avg=72_000, applied_qty=2, applied_notional=2 * 70_000)
    store.update_working_order("W1", settled_at=1.0)
    assert abs(working_buy_reserved_notional(store, "KR")
               - (72_000 * 5 - 2 * 70_000)) < 1e-6


def test_working_buy_reserved_settled_avg_missing_uses_order_price(tmp_path):
    """settled BUY avg 결측 시 주문가 폴백 — 스킵하면 room 과소예약."""
    from src.agents.value_trade import working_buy_reserved_notional
    from src.engine.store import Store
    store = Store(tmp_path / "t.db")
    store.upsert_working_order(
        order_id="W1", symbol="005930", market="KR", side="BUY",
        qty=10, price=70_000, status="CANCELED", filled_qty=5,
        filled_avg=None, applied_qty=2, applied_notional=0)
    store.update_working_order("W1", settled_at=1.0)
    assert working_buy_reserved_notional(store, "KR") == 3 * 70_000


def test_compute_sleeve_shrinks_by_brain_usage():
    """뇌 실사용액이 그대로 차감된다(base×0.90 − base×0.50)."""
    s = compute_sleeve(**_SLEEVE_KW, base=1_000_000, value_invested=0,
                       brain_invested=500_000)
    assert s["budget"] == 400_000.0
    assert s["brain_invested"] == 500_000.0


def test_compute_sleeve_heavy_brain_leaves_negative_room():
    s = compute_sleeve(**_SLEEVE_KW, base=1_000_000, value_invested=60_000,
                       brain_invested=850_000)
    assert s["budget"] == 50_000.0                              # base×0.05
    assert s["room"] == -10_000.0                               # 잔여 음수 → 러너는 스킵


def test_compute_sleeve_no_absolute_cap_without_reserve():
    """60% 절대 상한 폐지 — 뇌 유휴면 총노출 한도(base×0.90)까지 쓴다.

    현금 100% 가 아니다: 총노출 한도 밖의 base×0.10 은 항상 남는다.
    """
    s = compute_sleeve(max_gross_exposure=0.90,
                       base=1_000_000, value_invested=600_000, brain_invested=0)
    assert s["budget"] == 900_000.0                             # 60% 를 넘는다
    assert s["room"] == 300_000.0                               # 60% 보유에서도 진입 여지


def test_compute_sleeve_still_deducts_brain_holdings():
    """뇌 예약은 없어도 뇌가 **실제로 보유한** 원가는 밸류 예산에서 빠진다."""
    s = compute_sleeve(max_gross_exposure=0.90,
                       base=1_000_000, value_invested=0, brain_invested=200_000)
    assert s["budget"] == 700_000.0


def test_compute_sleeve_rejects_legacy_args():
    """sleeve_pct·brain_reserve_pct 인자는 사라졌다 — 남은 호출부가 조용히 되살리지 못하게."""
    import pytest
    for legacy in ({"sleeve_pct": 0.6}, {"brain_reserve_pct": 0.3}):
        with pytest.raises(TypeError):
            compute_sleeve(**legacy, max_gross_exposure=0.9, base=1.0,
                           value_invested=0, brain_invested=0)


def test_compute_sleeve_zero_base_blocks_entry():
    """base<=0(US capital 0) → 예산 0 · 잔여 0 이하 → 러너 스킵 경로."""
    s = compute_sleeve(**_SLEEVE_KW, base=0, value_invested=0, brain_invested=0)
    assert s["budget"] == 0.0 and s["room"] <= 0


def test_compute_sleeve_none_gross_treated_as_one():
    s = compute_sleeve(max_gross_exposure=None, base=1_000_000,
                       value_invested=0, brain_invested=0)
    assert s["gross_limit"] == 1_000_000.0                      # gross=1.0
    assert s["budget"] == 1_000_000.0


def test_compute_sleeve_matches_live_numbers():
    """슬리브 산식 검산 — 기존 뇌·밸류 포지션이 있을 때 예산·잔여."""
    s = compute_sleeve(max_gross_exposure=0.90, base=994_006,
                       value_invested=95_760, brain_invested=267_500)
    assert s["budget"] == 627_105.4                             # 894,605.4 − 267,500
    assert s["room"] == 531_345.4


def test_runner_sleeve_uses_brain_usage_and_skips(tmp_path):
    """러너 통합: 뇌가 base×0.85 를 쓰면 밸류 예산이 base×0.05 로 줄어 신규 진입 스킵.

    보유 밸류가 있으면 출구 전용 사이클은 돈다(skip_entries=sleeve_full).
    """
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, store = _build_runner(tmp_path, wl)
    # 뇌(비밸류) 850,000 + 밸류 60,000 → 예산 50,000 < 투자 60,000 → 잔여 음수.
    store.open_position("005930", "KR", 850, 1000.0, strategy="swing", meta={})
    store.open_position("000001", "KR", 60, 1000.0, strategy="value",
                        meta={"source": "value", "horizon": "position"})
    runner.broker.account.apply_fill("000001", "KR", "BUY", 60, 1000.0, 0, "seed")
    sleeve = runner._sleeve("KR", value_trade_cfg(runner.cfg),
                            runner._value_positions())
    assert sleeve["base"] == 1_000_000.0 and sleeve["brain_invested"] == 850_000.0
    assert sleeve["budget"] == 50_000.0 and sleeve["room"] == -10_000.0
    summary = runner.run()
    m = summary["markets"]["KR"]
    assert m.get("funnel", {}).get("skip_entries") == "sleeve_full"
    assert m.get("funnel", {}).get("exit_only") is True
    assert runner.broker.account.position("900001").qty == 0


# ── 7) BrainWorker kind_prefix ────────────────────────────────────
def test_brainworker_kind_prefix_value(tmp_path):
    store = Store(tmp_path / "t.db")
    bw = BrainWorker(lambda: "ok", store=store, kind_prefix="value")
    bw.wake(); bw.run_pending()
    kinds = [r["kind"] for r in store.conn.execute("SELECT kind FROM events").fetchall()]
    assert "value_start" in kinds and "value_done" in kinds
    assert "brain_start" not in kinds and "brain_done" not in kinds


def test_brainworker_default_prefix_unchanged(tmp_path):
    store = Store(tmp_path / "t.db")
    bw = BrainWorker(lambda: "ok", store=store)                 # 기본 "brain"
    bw.wake(); bw.run_pending()
    kinds = [r["kind"] for r in store.conn.execute("SELECT kind FROM events").fetchall()]
    assert "brain_start" in kinds and "brain_done" in kinds


# ── 8) 검증 프롬프트: track=value 단락 삽입 + 기존 규칙 유지 ──────
def test_validation_prompt_has_value_paragraph_and_keeps_rules():
    assert "track=='value'" in VAL_SYSTEM
    # 밸류는 약세 역행이 전제 + 타이밍 게이트가 안정화를 코드로 강제 → 규칙3(a) 면제.
    assert "안정화 요건은 코드가 이미 강제" in VAL_SYSTEM
    assert "규칙3(a)의 안정화 근거를 다시 요구하지 마라" in VAL_SYSTEM
    # 기존 규칙 텍스트 회귀 없음(대표 규칙 잔존 확인)
    assert "단일 지표 의존" in VAL_SYSTEM
    assert "확신도 미달" in VAL_SYSTEM


# ── 9) 밸류 컨텍스트 시황 배선(국면·공포·focus) ───────────────────
def test_value_build_context_includes_market_state_and_focus(tmp_path):
    """프롬프트 4번(국면)이 읽을 market_state·focus 가 컨텍스트에 실려야 한다."""
    from src.agents.value_trade import VALUE_TRADE_SYSTEM

    ms_path = tmp_path / "market_state.json"
    ms_path.write_text(json.dumps({
        "asof": "2026-08-02T00:00:00+00:00",
        "regime": {"KR": {"label": "risk_off", "n": 12}},
        "sentiment": {
            "fear_greed": {"score": 22, "rating": "extreme_fear"},
            "fear_kr": {"score": 17, "rating": "extreme_fear"},
        },
        "macro_kr": {"bok_base_rate": 2.75},
        "markets": {"KS11": {"change_pct": -1.2}},
        "macro": {}, "sectors": {}, "fx": {}, "flows_market": {},
    }, ensure_ascii=False), encoding="utf-8")

    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0)}
    runner, _store = _build_runner(tmp_path, wl)
    runner.market_state_path = ms_path
    gated = [{
        "symbol": "900001", "name": "밸류1", "market": "KR",
        "_current_price": 1000.0, "stance": "undervalued", "conviction": 0.7,
        "thesis": "저평가", "risks": [], "evidence": [], "fundamentals": {},
        "recent_news": [], "metrics": {"price": 1000.0}, "_timing": {"ok": True},
        "ts": _OPEN_NOW, "fair_low_pct": 30.0, "fair_high_pct": 50.0,
    }]
    ctx = json.loads(runner._build_context(
        "KR", value_trade_cfg(runner.cfg),
        {"budget": 100000, "room": 50000, "invested": 0},
        gated, [], _OPEN_NOW))
    assert ctx["market"] == "KR"
    assert ctx["market_state"]["regime"]["KR"]["label"] == "risk_off"
    assert ctx["market_state"]["sentiment"]["fear_kr"]["rating"] == "extreme_fear"
    assert ctx["market_state"]["macro_kr"]["bok_base_rate"] == 2.75
    assert "focus" in ctx and "lenses" in ctx["focus"]
    assert "market_state" in VALUE_TRADE_SYSTEM
    assert "fear_kr" in VALUE_TRADE_SYSTEM
    assert "fear_kr.incomplete" in VALUE_TRADE_SYSTEM


# ── 10) S1~S4 아티팩트 격리 / 정렬 폴백 ───────────────────────────
def test_artifacts_written_to_state_dir_not_repo_data(tmp_path):
    """쿨다운·깔때기는 state 디렉터리에만 — 모듈 기본 경로(data/)면 테스트가 라이브를 덮는다."""
    from src import value_ops
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, _ = _build_runner(tmp_path, wl)
    before = {p: (p.exists() and p.read_bytes())
              for p in (value_ops.COOLDOWN_PATH, value_ops.FUNNEL_PATH,
                        value_ops.JACCARD_PATH)}
    runner.run()
    assert (tmp_path / "value_funnel.jsonl").exists()
    assert runner.cooldown_path == tmp_path / "value_trade_cooldown.json"
    for p, prev in before.items():
        now = p.exists() and p.read_bytes()
        assert now == prev, f"라이브 아티팩트 오염: {p.name}"


def test_sort_fallback_is_list_wide_not_per_item():
    """composite 결손이 하나라도 있으면 리스트 전체가 conviction 폴백.

    종목별 폴백이면 스케일이 달라(composite 0~1 vs conviction 0.4~0.9) 점수 없는
    종목이 항상 1등이 된다.
    """
    wl = {
        "900001": _entry(conviction=0.45, composite_value=0.80),
        "900002": _entry(conviction=0.90),                    # composite 결손
        "900003": _entry(conviction=0.60, composite_value=0.70),
    }
    out = select_candidates(wl, _FakeStore(), _CFG_V, _OPEN_NOW)
    assert [c["symbol"] for c in out] == ["900002", "900003", "900001"]

    wl["900002"]["composite_value"] = 0.10                    # 결손 해소 → Score 정렬
    out = select_candidates(wl, _FakeStore(), _CFG_V, _OPEN_NOW)
    assert [c["symbol"] for c in out] == ["900001", "900003", "900002"]


def test_cap_bump_는_퇴짜보다_훨씬_느슨하다():
    """자리가 없어 밀린 것(cap_bump)과 LLM 퇴짜는 같은 임계를 쓰면 안 된다."""
    cfg = load_config()
    cfg.raw["value_trade"] = {"enabled": True}
    v = value_trade_cfg(cfg)
    assert v["cooldown_hold_n"] == 8
    assert v["cooldown_cap_bump_n"] >= 6
    assert v["cooldown_streak_ttl_days"] > 0


def test_funnel_records_dropped_symbols(tmp_path):
    """숫자만 남으면 '왜 A 를 안 샀나'에 답할 수 없다 — 종목·단계가 남아야."""
    wl = {
        "900001": _entry(name="마진탈락", conviction=0.7, fair_low_pct=-10.0,
                         metrics={"price": 1000.0}),          # fair_low < 현재가
        "900002": _entry(name="정상", conviction=0.7, fair_low_pct=30.0,
                         metrics={"price": 1000.0}),
    }
    runner, _ = _build_runner(tmp_path, wl)
    runner.run()
    funnel = [json.loads(l) for l in
              (tmp_path / "value_funnel.jsonl").read_text(encoding="utf-8").splitlines()]
    kr = [f for f in funnel if f["market"] == "KR"][-1]
    dropped = {d["symbol"]: d["stage"] for d in kr.get("dropped", [])}
    assert dropped.get("900001") == "margin"
    assert "900002" not in dropped


# ── 11) 신규 진입 하드캡(_CapAgent) — LLM 이 여러 개 내도 코드가 자른다 ──────────
def _wl3():
    return {
        "900001": _entry(name="1등", conviction=0.5, fair_low_pct=30.0,
                         metrics={"price": 1000.0}, composite_value=0.9),
        "900002": _entry(name="2등", conviction=0.8, fair_low_pct=30.0,
                         metrics={"price": 1000.0}, composite_value=0.5),
        "900003": _entry(name="3등", conviction=0.9, fair_low_pct=30.0,
                         metrics={"price": 1000.0}, composite_value=0.1),
    }


def test_cap_one_keeps_only_top_score(tmp_path):
    """LLM 이 3종 BUY 를 내도 자리가 1개면 **Score 1등만** 체결된다(확신도 아님)."""
    runner, store = _build_runner(tmp_path, _wl3())
    # 슬리브 900,000(총노출 90%) 중 650,000 사용 → room 250,000, 최소 티켓 150,000 → 캡 1
    store.open_position("000001", "KR", 650, 1000.0, strategy="value",
                        meta={"source": "value"})
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 1
    held = {r["symbol"] for r in store.get_open_positions()}
    assert "900001" in held                       # composite 1등
    assert "900002" not in held and "900003" not in held
    funnel = [json.loads(l) for l in
              (tmp_path / "value_funnel.jsonl").read_text(encoding="utf-8").splitlines()]
    kr = [f for f in funnel if f["market"] == "KR"][-1]
    assert kr["effective_new_cap"] == 1
    drops = {d["symbol"]: d for d in kr["cap_drops"]}
    assert set(drops) == {"900002", "900003"}
    assert drops["900002"]["llm_proposal_rank"] is not None   # LLM 순위도 남는다


def test_cap_zero_blocks_all_and_charges_no_cooldown(tmp_path):
    """자리가 0이면 전부 보류 — 그리고 그건 종목 탓이 아니므로 벌점도 없다."""
    from src.value_ops import load_cooldown
    runner, store = _build_runner(tmp_path, _wl3())
    # 슬리브 900,000 중 800,000 사용 → room 100,000 < 최소 티켓 150,000 → 캡 0
    store.open_position("000001", "KR", 800, 1000.0, strategy="value",
                        meta={"source": "value"})
    summary = runner.run()
    assert summary["markets"]["KR"]["filled"] == 0
    cd = load_cooldown(runner.cooldown_path)
    assert all((cd.get(s) or {}).get("streak", 0) == 0
               for s in ("900001", "900002", "900003"))


def test_fractional_markets_default_and_sizing():
    """미장은 소수점이라 고단가주도 정상 비중으로 산다 — KR 은 정수 유지."""
    from src.risk import RiskManager
    cfg = load_config()
    cfg.raw["value_trade"] = {"enabled": True}
    assert value_trade_cfg(cfg)["fractional_markets"] == ["US"]
    r = RiskManager(capital={"KR": 2_000_000, "US": 725})
    # override=True(밸류 경로) → 소수점, False(뇌·프리장) → 정수 0주
    assert r.size_buy("US", 517.5, 0.18, base_equity=725,
                      allow_fractional=True) == pytest.approx(0.2521, abs=1e-4)
    assert r.size_buy("US", 517.5, 0.18, base_equity=725,
                      allow_fractional=False) == 0
    assert r.size_buy("KR", 450_500, 0.18, base_equity=2_000_000,
                      allow_fractional=False) == 0


# ── 11) 밸류 코드 루브릭 확신도 ────────────────────────────────────
def _conv_code(tmp_path):
    """value_decisions.jsonl 마지막 줄의 conviction_code 블록."""
    lines = [ln for ln in (tmp_path / "value_decisions.jsonl")
             .read_text(encoding="utf-8").splitlines() if ln.strip()]
    return json.loads(lines[-1]).get("conviction_code") or {}


def test_code_rubric_overrides_llm_self_score(tmp_path):
    """LLM 자가채점(0.7)은 사이징에 쓰이지 않는다 — audit 에만 남는다."""
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           composite_value=0.80, metrics={"price": 1000.0})}
    runner, _store = _build_runner(tmp_path, wl)
    runner.run()
    audit = _conv_code(tmp_path)["900001"]
    assert audit["llm"] == 0.7            # LLM 원점수 보존
    assert audit["code"] != 0.7           # 코드가 덮어씀
    # 저평가도(p90 수준) + 안전마진(18%) 둘 다 가산으로 잡혀야 한다
    joined = " ".join(audit["parts"])
    assert "저평가도" in joined and "안전마진" in joined
    assert audit["snap"]["composite_value"] == 0.80


def test_code_rubric_docks_dilution_headline(tmp_path):
    """감점항은 스윙과 공유 — 유상증자 헤드라인이 확신도를 깎는다."""
    common = dict(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                  composite_value=0.60, metrics={"price": 1000.0})
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    clean, _ = _build_runner(tmp_path / "a", {"900001": _entry(**common)})
    clean.run()
    dirty, _ = _build_runner(
        tmp_path / "b",
        {"900001": _entry(**common,
                          recent_news=[{"title": "2000억 유상증자 결정"}])})
    dirty.run()
    a = _conv_code(tmp_path / "a")["900001"]["code"]
    b = _conv_code(tmp_path / "b")["900001"]["code"]
    assert b < a


def test_context_does_not_leak_conviction_threshold(tmp_path):
    """임계값을 컨텍스트로 흘리면 프롬프트만 고쳐도 소용없다."""
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0)}
    runner, _store = _build_runner(tmp_path, wl)
    gated = [{"symbol": "900001", "name": "밸류1", "market": "KR",
              "_current_price": 1000.0, "stance": "undervalued", "conviction": 0.7,
              "thesis": "저평가", "risks": [], "evidence": [], "fundamentals": {},
              "recent_news": [], "metrics": {"price": 1000.0}, "_timing": {},
              "ts": _OPEN_NOW, "fair_low_pct": 30.0, "fair_high_pct": 50.0}]
    ctx = json.loads(runner._build_context(
        "KR", value_trade_cfg(runner.cfg),
        {"budget": 100000, "room": 50000, "invested": 0}, gated, [], _OPEN_NOW))
    assert "min_conviction" not in ctx["constraints"]
    assert "max_position_pct" in ctx["constraints"]


def test_gated_candidate_carries_fair_low(tmp_path):
    """안전마진 축의 입력 — 게이트가 계산한 값을 후보에 실어 채점에 넘긴다."""
    wl = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                           metrics={"price": 1000.0})}
    runner, _store = _build_runner(tmp_path, wl)
    runner.run()
    snap = _conv_code(tmp_path)["900001"]["snap"]
    assert snap["fair_low"] == 1300.0
    assert snap["margin"] is not None and snap["margin"] > 0


def test_code_conviction_floor_default():
    cfg = load_config()
    assert value_trade_cfg(cfg)["code_conviction_floor"] == 0.35


def test_build_value_holdings_time_stop_flag():
    from src.agents.value_trade import build_value_holdings
    opened = _OPEN_NOW - 130 * 86400
    rows = [{"symbol": "V1", "market": "KR", "qty": 10, "avg_price": 1000.0,
             "opened_at": opened, "thesis": "싼 이유",
             "meta": json.dumps({"source": "value", "fair_low": 1200,
                                 "fair_high": 1500})}]
    out = build_value_holdings(rows, {"V1": 1100.0},
                               {"time_stop_days": 120}, _OPEN_NOW, "KR")
    assert len(out) == 1
    assert out[0]["time_stop"]["exceeded"] is True
    assert out[0]["fair_high"] == 1500
    assert out[0]["unrealized_pnl_pct"] == 10.0


def test_value_runner_sells_holding_on_llm_sell(tmp_path):
    """밸류 트랙이 holdings SELL 을 내리면 페이퍼·원장이 닫힌다(출구 소유권)."""
    def sell_llm(cands):
        def responder(schema, system, user):
            if schema is DecisionOutput:
                ctx = json.loads(user)
                holds = ctx.get("holdings") or []
                assert holds and holds[0]["symbol"] == "000001"
                assert holds[0]["time_stop"]["exceeded"] is True
                props = [Proposal(symbol="000001", market="KR", side="SELL",
                                  conviction=0.8, horizon="position",
                                  target_weight=0.0, thesis="120일 논지 반증",
                                  key_risks=["time"])]
                return DecisionOutput(market_view="exit", proposals=props)
            return ValidationOutput(verdicts=[ValidationVerdict(
                symbol="000001", approved=True, reason="ok")])
        return MockLLM(responder)

    runner, store = _build_runner(tmp_path, {}, llm_factory=sell_llm)
    opened = _OPEN_NOW - 130 * 86400
    store.open_position(
        "000001", "KR", 10, 1000.0, strategy="value",
        thesis="옛 논지",
        meta={"source": "value", "horizon": "position",
              "fair_low": 1200, "fair_high": 1600})
    # opened_at 을 과거로 덮어 time_stop 초과
    store.conn.execute("UPDATE positions SET opened_at=? WHERE symbol=?",
                       (opened, "000001"))
    store.conn.commit()
    runner.broker.account.apply_fill("000001", "KR", "BUY", 10, 1000.0, 0, "seed")
    # 시세 주입
    runner.price_fn = lambda syms, m: {s: 1100.0 for s in syms}
    summary = runner.run()
    m = summary["markets"]["KR"]
    assert m.get("sold") == 1
    assert runner.broker.account.position("000001").qty == 0
    open_rows = store.get_open_positions()
    assert not any(r["symbol"] == "000001" for r in open_rows)


# ── 실패와 재시도 ───────────────────────────────────────────────────────
_WL1 = {"900001": _entry(name="밸류1", conviction=0.7, fair_low_pct=30.0,
                         metrics={"price": 1000.0})}


def _events(store, kind):
    return [json.loads(r["payload"]) for r in store.conn.execute(
        "SELECT payload FROM events WHERE kind=? ORDER BY ts", (kind,)).fetchall()]


def _flaky_llm(fail_on, times=1):
    """fail_on 스키마 호출이 times 번 실패하는 LLM."""
    left = {"n": times}

    def factory(cands):
        good = _mock_llm_factory(cands)

        class LLM:
            def __getattr__(self, k):
                return getattr(good, k)

            def structured(self, system, user, schema):
                if schema is fail_on and left["n"] > 0:
                    left["n"] -= 1
                    raise RuntimeError("LLM 실패")
                return good.structured(system, user, schema)
        return LLM()
    return factory


@pytest.mark.parametrize("fail_on", [DecisionOutput, ValidationOutput])
def test_llm_failure_is_retryable_and_leaves_no_trace(tmp_path, fail_on):
    """판단까지의 실패는 다시 돌릴 수 있고, 연속 보류로 세지 않는다."""
    runner, store = _build_runner(tmp_path, _WL1, llm_factory=_flaky_llm(fail_on))
    assert runner.run()["markets"] == {}
    err = _events(store, "value_error")
    assert err[0]["retry"] is True and err[0]["day"] == "20260713"
    assert not runner.cooldown_path.exists() and store.get_open_positions() == []
    assert runner.run()["markets"]["KR"]["filled"] == 1          # 재시도 성공
    assert _events(store, "value_market_done") == [{"market": "KR", "day": "20260713"}]
    assert runner.run()["due"] == []                             # 이제 오늘은 끝


def test_failure_after_orders_is_not_retried(tmp_path, monkeypatch):
    """주문이 나간 뒤의 오류는 재시도하지 않는다 — 같은 종목을 또 사지 않게."""
    runner, store = _build_runner(tmp_path, _WL1)

    def boom(*a, **k):
        raise RuntimeError("미러링 실패")
    monkeypatch.setattr(runner, "_mirror_fills", boom)
    runner.run()
    qty = runner.broker.account.position("900001").qty
    assert qty > 0 and _events(store, "value_error")[0]["retry"] is False
    assert runner.run()["due"] == []
    assert runner.broker.account.position("900001").qty == qty


def test_us_run_after_kst_midnight_counts_for_us_date(tmp_path):
    from src.agents.value_trade import market_done
    at = lambda d, h, mi: datetime(2026, 7, d, h, mi, tzinfo=_KST).timestamp()
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"US": "20260713"}), encoding="utf-8")
    assert market_done("US", at(13, 23, 50), p) and market_done("US", at(14, 0, 30), p)
    assert not market_done("US", at(14, 23, 0), p)               # 다음 거래일 몫은 남아 있다
