"""1-B 뇌 그림자 A/B — 도전자 프롬프트 생성·교대 배정·arm 기록·채점."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from src.agents import DecisionAgent, DecisionOutput, MockLLM, ValidationAgent
from src.agents import decision_agent as DA
from src.agents import brain_challenger as BC
from src.agents.brain_model_policy import brain_decision_cfg
from src.agents.cycle import run_cycle
from src.agents.cycle_runner import CycleRunner
from src.agents.schemas import Proposal, ValidationOutput, ValidationVerdict
from src.engine.store import Store
from src.eval import brain_ab as AB
from src.risk import RiskManager

from tests.test_brain_freeze import _broker, _decision, _responder


# ---------------------------------------------------------------- 프롬프트


def test_b1_prompt_applies_every_edit_and_keeps_the_rest():
    b = BC.challenger_prompt("b1")
    for old, new in BC._B1_EDITS:
        assert old not in b or old.startswith("\n\n오늘의 렌즈")   # 삽입 앵커는 새 문구 안에 남음
        assert new in b
    assert "공포에 사고 탐욕에 파는 방향이 기본값이다" not in b
    assert "진입 근거로 적극 인용" not in b
    assert "뉴스·공시 추격 금지" in b and "얕은 눌림" in b
    # 치환 밖 문구는 그대로(SELL·보유 재평가·도시에 원칙)
    for keep in ("보유 종목 재평가(thesis 깨짐):", "시간 손절(positions[].time_stop",
                 "도시에(candidates[].dossier", "약세 스틸맨(BUY 제안에 필수"):
        assert keep in b and keep in DA.SYSTEM
    assert b != DA.SYSTEM


def test_build_prompt_fails_loudly_when_anchor_missing_or_duplicated():
    with pytest.raises(ValueError):
        BC.build_prompt("abc", [("zzz", "y")])
    with pytest.raises(ValueError):
        BC.build_prompt("aa", [("a", "b")])
    with pytest.raises(ValueError):
        BC.challenger_prompt("nope")


def test_challenger_agent_uses_b_prompt():
    seen = []

    def r(schema, system, user):
        seen.append(system)
        return DecisionOutput(market_view="중립", proposals=[])
    agent = BC.ChallengerAgent(MockLLM(r), "b1")
    agent.decide("{}")
    assert seen == [BC.challenger_prompt("b1")] and agent.AB_ARM == "B"


def test_make_decision_agent_variants():
    llm = MockLLM(lambda *a: None)
    assert not hasattr(BC.make_decision_agent(llm, None), "AB_ARM") or \
        getattr(BC.make_decision_agent(llm, None), "AB_ARM", None) is None
    a = BC.make_decision_agent(llm, "A", "b1")
    assert type(a) is DecisionAgent and a.AB_ARM == "A"
    assert isinstance(BC.make_decision_agent(llm, "B", "b1"), BC.ChallengerAgent)
    assert getattr(DecisionAgent(llm), "AB_ARM", None) is None    # 클래스 오염 없음


# ---------------------------------------------------------------- 배정


def _runner(store=None):
    r = CycleRunner.__new__(CycleRunner)
    r.store = store
    return r


ON = {"brain_decision": {"new_buys": "shadow", "challenger": "b1"}}


def test_policy_parses_challenger():
    assert brain_decision_cfg(ON)["challenger"] == "b1"
    assert brain_decision_cfg({"brain_decision": {"challenger": "B1 "}})["challenger"] == "b1"
    assert brain_decision_cfg({"brain_decision": {"challenger": "zz"}})["challenger"] is None
    assert brain_decision_cfg({})["challenger"] is None


def test_ab_alternates_only_when_frozen():
    r = _runner()
    assert [r._ab_arm(ON)[0] for _ in range(4)] == ["A", "B", "A", "B"]
    assert r._ab_arm(ON)[1] == "b1"
    live = {"brain_decision": {"new_buys": "live", "challenger": "b1"}}
    assert _runner()._ab_arm(live) == (None, None)         # 동결 해제 → A/B 꺼짐
    assert _runner()._ab_arm({"brain_decision": {"new_buys": "shadow"}}) == (None, None)


def test_ab_resumes_from_last_cycle_event(tmp_path):
    st = Store(tmp_path / "bot.db")
    st.log_event("cycle", None, {"manager": {"arm": "A"}})
    assert _runner(st)._ab_arm(ON)[0] == "B"


# ---------------------------------------------------------------- 기록


def _run(tmp_path, agent):
    llm = agent.llm
    return run_cycle(context_json="{}", decision_agent=agent,
                     validation_agent=ValidationAgent(llm, min_conviction=0.6),
                     broker=_broker(tmp_path),
                     risk=RiskManager(capital={"KR": 1_000_000}, max_position_pct=0.2),
                     price_lookup={"005930": 1000}, journal_path=tmp_path / "d.jsonl",
                     new_buys="shadow")


def test_arm_recorded_in_manager_and_journal(tmp_path):
    llm = MockLLM(_responder(_decision()))
    res = _run(tmp_path, BC.make_decision_agent(llm, "B", "b1"))
    assert res.manager["arm"] == "B" and res.manager["challenger"] == "b1"
    assert res.executed[0]["status"] == "frozen"
    rec = json.loads((tmp_path / "d.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["manager"]["arm"] == "B"
    res_a = _run(tmp_path, BC.make_decision_agent(llm, "A", "b1"))
    assert res_a.manager["arm"] == "A"
    assert res_a.manager["decision"]["prompt_hash"] != res.manager["decision"]["prompt_hash"]
    res_off = _run(tmp_path, BC.make_decision_agent(llm, None))
    assert "arm" not in res_off.manager


# ---------------------------------------------------------------- 채점


def test_conviction_v2_drops_setup_and_stab_and_blends_llm():
    cc = {"code": 0.68, "llm": 0.5,
          "parts": ["base 0.48", "손익비 2≥2 +", "안정화 ret20 +34.5% +0.12", "셋업 bp 승률 60% +0.08",
                    "→ 0.68"]}
    assert AB.conviction_v2(cc) == pytest.approx(0.5 * 0.48 + 0.5 * 0.5)
    assert AB.conviction_v2({"code": 0.3, "parts": ["안정화 실패(칼) -0.12"]}) == pytest.approx(0.42)
    assert AB.conviction_v2(None) is None


def _bdays(a, b):
    d, out = a, []
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _bdays(date(2026, 6, 1), date(2026, 9, 30))
KST = timezone(timedelta(hours=9))


def _series_of(daily):
    px, out = 100.0, []
    for d in DAYS:
        px *= 1 + daily
        out.append((datetime(d.year, d.month, d.day, tzinfo=KST), px))
    return out


SER = {"069500": _series_of(0.0), "UP": _series_of(0.004), "DN": _series_of(-0.004)}


def _journal(tmp_path, n=40):
    lines = []
    for i in range(n):
        d = DAYS[i]
        ts = datetime(d.year, d.month, d.day, 1, 0, tzinfo=timezone.utc).isoformat()
        for arm, buy, hold in (("A", "DN", "UP"), ("B", "UP", "DN")):
            lines.append(json.dumps({
                "ts": ts, "manager": {"arm": arm}, "context_ref": f"ref{i}",
                "proposals": [{"symbol": buy, "market": "KR", "side": "BUY", "horizon": "swing"},
                              {"symbol": hold, "market": "KR", "side": "HOLD"}],
                "conviction_code": {buy: {"code": 0.6, "llm": 0.7, "parts": []}}}))
    lines.append(json.dumps({"ts": ts, "manager": {}, "proposals": [
        {"symbol": "UP", "market": "KR", "side": "BUY"}]}))           # arm 없음 → 제외
    p = tmp_path / "decisions.jsonl"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def test_load_obs_only_ab_cycles_with_features(tmp_path):
    ctx = {"market": {"regime": {"KR": {"label": "risk_off"}}},
           "candidates": [{"symbol": "UP", "news": [{"t": 1}], "drawdown_pct": -7, "dossier": {"x": 1}}]}
    obs = AB.load_obs(_journal(tmp_path, 2), ctx_loader=lambda ref: ctx)
    assert len(obs) == 8 and {o["meta"]["arm"] for o in obs} == {"A", "B"}
    up_b = next(o for o in obs if o["symbol"] == "UP" and o["meta"]["arm"] == "B")
    assert up_b["label"] == "B:BUY" and up_b["meta"]["news"] and up_b["meta"]["dossier"]
    assert up_b["meta"]["regime"] == "risk_off" and up_b["meta"]["conv_v2"] is not None


def test_score_and_verdict(tmp_path):
    obs = AB.load_obs(_journal(tmp_path, 60), ctx_loader=lambda ref: None)
    res = AB.score(obs, lambda s: SER.get(s, []))
    a, b = res["arms"]["A"], res["arms"]["B"]
    # 에피소드 중복 제거(같은 종목·라벨 20일 창) → 60일에서 arm 당 BUY 몇 개
    assert b["buy_n"] >= 2 and b["buy_pp"] > 0 > a["buy_pp"]
    assert b["spread"]["spread_pp"] > 0 > a["spread"]["spread_pp"]
    assert b["buy_abs_pct"] > 0
    assert res["verdict"]["checks"]["b_beats_a"] and res["verdict"]["checks"]["b_abs_positive"]
    assert not res["verdict"]["checks"]["n"] and not res["verdict"]["pass"]   # n<30
    md = AB.to_markdown(res)
    assert "B 도전자" in md and "R4" in md and "미통과" in md
    assert "도전자 +" in AB.weekly_lines(res)[0] and "아직 측정 중" in AB.weekly_lines(res)[0]


def test_build_and_weekly_report_hook(tmp_path):
    import sys
    from pathlib import Path
    j = _journal(tmp_path, 3)
    res = AB.build(tmp_path, journal=j, series=lambda s: SER.get(s, []))
    AB.save(res, tmp_path)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import weekly_report as WR
    md, lines = WR._with_brain_ab("# r", ["a"], tmp_path)
    assert "## 뇌 그림자 A/B (1-B)" in md and len(lines) == 2
    md2, l2 = WR._with_brain_ab("# r", ["a"], tmp_path / "none")
    assert l2 == ["a"]
