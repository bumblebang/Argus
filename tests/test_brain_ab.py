"""1-B 뇌 도전자 비교 — 프롬프트·그림자 호출(본선 무영향)·짝 채점."""
import json
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from src.agents import DecisionOutput, MockLLM
from src.agents import brain_challenger as BC
from src.agents import decision_agent as DA
from src.agents.brain_model_policy import brain_decision_cfg
from src.agents.cycle_runner import CycleRunner
from src.agents.llm import ClaudeCLIClient
from src.agents.schemas import Proposal
from src.engine.store import Store
from src.eval import brain_ab as AB

from tests.test_brain_freeze import _responder
from tests.test_pipeline import _runner_with


@pytest.fixture(autouse=True)
def _no_cutoff(monkeypatch):
    """채점 시작일은 전용 테스트에서만 본다 — 나머지는 임의 날짜 표본을 쓴다."""
    monkeypatch.setattr(AB, "VALID_FROM", {})


# ---------------------------------------------------------------- 프롬프트


def test_b2_prompt_applies_every_edit_and_keeps_the_rest():
    b = BC.challenger_prompt("b2")
    for old, new in BC._B2_EDITS:
        assert old not in b or old.startswith("\n\n오늘의 렌즈")   # 삽입 앵커는 새 문구 안에 남음
        assert new in b
    assert "공포에 사고" not in b and "진입 근거로 적극 인용" not in b
    assert "뉴스·공시 추격 금지" in b and "얕은 눌림" in b


def test_b2_keeps_every_sell_rule_of_a():
    """매수만 비교한다 — 매도·보유 문구가 A 에서 하나라도 빠지면 실패."""
    b = BC.challenger_prompt("b2")
    lost = [ln for ln in DA.SYSTEM.splitlines() if ln not in b]
    sell = re.compile("SELL|매도|청산|이익 실현|비중 축소|보유|thesis 가 깨")
    assert not [ln for ln in lost if sell.search(ln)]
    # 한 줄에 매수·매도가 같이 있던 문장은 매도 쪽이 남아 있어야 한다
    assert "탐욕에 파는 방향이 기본값이다" in b
    assert "이익 실현·비중 축소를 적극" in b
    assert "이유만으로 기계적으로 비중을 깎지 마라" in b
    # 새로 넣은 문장이 매도 근거를 만들지 않는다
    assert "(SELL)" not in "".join(new for _, new in BC._B2_EDITS)


def test_build_prompt_fails_loudly_when_anchor_missing_or_duplicated():
    with pytest.raises(ValueError):
        BC.build_prompt("abc", [("zzz", "y")])
    with pytest.raises(ValueError):
        BC.build_prompt("aa", [("a", "b")])
    with pytest.raises(ValueError):
        BC.challenger_prompt("b1")                       # 종료된 판


ON = {"brain_decision": {"new_buys": "shadow", "challenger": "b2"}}


def test_challenger_only_while_frozen():
    r = CycleRunner.__new__(CycleRunner)
    assert r._challenger_id(ON) == "b2"
    assert r._challenger_id({"brain_decision": {"new_buys": "live", "challenger": "b2"}}) is None
    assert r._challenger_id({"brain_decision": {"new_buys": "shadow"}}) is None
    assert brain_decision_cfg({"brain_decision": {"challenger": "B2 "}})["challenger"] == "b2"
    assert brain_decision_cfg({"brain_decision": {"challenger": "b1"}})["challenger"] is None


# ---------------------------------------------------------------- 그림자 호출


def test_shadow_client_cannot_touch_live_client_state():
    live = ClaudeCLIClient(command="claude", model="m", fallback_model="f",
                           cursor_bridge=object())
    live.last_source, live.last_quota_error = "cli", None
    c = BC.shadow_client(live)
    assert c.model == "m" and c.fallback_model is None and c.cursor_bridge is None
    assert c.error_dump_path is None
    c.last_source, c.last_quota_error = None, "한도"
    assert live.last_source == "cli" and live.last_quota_error is None
    assert live.fallback_model == "f" and live.cursor_bridge is not None


def _proposal(side="BUY", sym="005930", market="KR"):
    return Proposal(symbol=sym, market=market, side=side, conviction=0.8, horizon="swing",
                    target_weight=0.1, thesis="근거", key_risks=["r"])


def _job(llm, **kw):
    return BC.ShadowJob(cid="b2", llm=llm, ts="2026-12-29T01:00:00+00:00", context="{}", **kw)


def test_run_job_writes_separate_file_with_code_market_and_conviction(tmp_path):
    out = DecisionOutput(market_view="mv", proposals=[_proposal(market="US")])
    sr = BC.ShadowRunner(tmp_path / BC.B_JOURNAL)
    sr.run_job(_job(MockLLM(lambda *a: out), prices={"005930": 1000}, markets={"005930": "KR"},
                    value_held=["B", "A"]))
    row = json.loads((tmp_path / BC.B_JOURNAL).read_text(encoding="utf-8"))
    assert row["ts"] == "2026-12-29T01:00:00+00:00" and row["challenger"] == "b2"
    assert row["proposals"][0]["market"] == "KR"
    assert row["conviction_code"]["005930"]["llm"] == 0.8
    assert row["value_held"] == ["A", "B"] and "error" not in row


def test_failure_and_overflow_leave_error_rows(tmp_path, monkeypatch):
    def boom(*a):
        raise RuntimeError("한도")
    sr = BC.ShadowRunner(tmp_path / BC.B_JOURNAL)
    sr.run_job(_job(MockLLM(boom)))
    monkeypatch.setattr(BC.ShadowRunner, "_loop", lambda self: None)     # 소비하지 않는 상태
    assert all(sr.submit(_job(MockLLM(boom))) for _ in range(BC.QUEUE_MAX))
    assert sr.submit(_job(MockLLM(boom))) is False
    rows = [json.loads(x) for x in
            (tmp_path / BC.B_JOURNAL).read_text(encoding="utf-8").splitlines()]
    assert [r["error"] for r in rows] == ["한도", "queue_full"]


def _cycle(tmp_path, name, *, side="BUY", brain=ON, b=None):
    """실제 CycleRunner.run 1회 → (본선 저널 행, B 행들, 집행 상태, store 요약)."""
    d = tmp_path / name
    d.mkdir()
    prompts = []

    def respond(schema, system, user):
        if schema is DecisionOutput:
            prompts.append(system)
            if system != DA.SYSTEM:
                return b() if b else DecisionOutput(
                    market_view="B", proposals=[_proposal("SELL")])
            return DecisionOutput(market_view="A", proposals=[_proposal(side)])
        return _responder(None)(schema, system, user)
    store = Store(d / "t.db")
    r = _runner_with(d, store, lambda c: MockLLM(respond))
    r.cfg.raw["agents"]["brain_decision"] = dict(brain.get("brain_decision") or {})
    r.account.fill("005930", "KR", "BUY", 3, 1000)
    # 합성 시세는 3초마다 바뀐다 — 두 실행을 비교하려면 고정해야 한다
    r.fetch_candles = lambda sym, m: [
        {"open": 1000 + i, "high": 1010 + i, "low": 990 + i, "close": 1000 + i, "volume": 1000}
        for i in range(30)]
    res = r.run()
    if r._shadow:
        r._shadow._q.join()
    a = [json.loads(x) for x in (d / "dec.jsonl").read_text(encoding="utf-8").splitlines()]
    bp = d / BC.B_JOURNAL
    rows = [json.loads(x) for x in bp.read_text(encoding="utf-8").splitlines()] if bp.exists() else []
    kinds = sorted(k for (k,) in store.conn.execute("SELECT kind FROM events").fetchall())
    shadows = store.conn.execute("SELECT count(*) FROM shadow_positions").fetchone()[0]
    qty = r.account.position("005930").qty
    store.close()
    return {"a": a, "b": rows, "status": [e["status"] for e in res.executed], "qty": qty,
            "kinds": kinds, "shadows": shadows, "prompts": prompts, "res": res}


def test_challenger_sell_never_reaches_the_account(tmp_path):
    """제보 1 — B 가 SELL 을 내도 계좌·저널·그림자 원장은 A 만 돌린 것과 같다."""
    off = _cycle(tmp_path, "off", brain={"brain_decision": {"new_buys": "shadow"}})
    on = _cycle(tmp_path, "on")
    assert on["b"][0]["proposals"][0]["side"] == "SELL"
    assert on["qty"] == off["qty"] == 3
    assert on["status"] == off["status"] and on["kinds"] == off["kinds"]
    assert on["shadows"] == off["shadows"]
    assert len(on["a"]) == 1 and on["a"][0]["proposals"] == off["a"][0]["proposals"]
    assert off["b"] == [] and "arm" not in on["a"][0]["manager"]


def test_pair_shares_input_and_model(tmp_path):
    on = _cycle(tmp_path, "on")
    a, b = on["a"][0], on["b"][0]
    assert a["ts"] == b["ts"] and a["context_sha256"] == b["context_sha256"]
    assert AB._model(a) == AB._model(b) == "mock"
    assert on["prompts"] == [DA.SYSTEM, BC.challenger_prompt("b2")]


def test_challenger_failure_does_not_change_live_cycle(tmp_path):
    def boom():
        raise RuntimeError("B 실패")
    on = _cycle(tmp_path, "on", side="SELL", b=boom)
    assert on["status"] == ["filled"] and on["qty"] == 0         # A 의 SELL 은 그대로 집행
    assert on["b"][0]["error"] == "B 실패"


def test_off_when_freeze_lifted_or_live_used_other_model(tmp_path):
    live = {"brain_decision": {"new_buys": "live", "challenger": "b2"}}
    assert _cycle(tmp_path, "live", brain=live)["b"] == []

    r = CycleRunner.__new__(CycleRunner)
    r._shadow, r.journal_path = None, tmp_path / "d.jsonl"
    for dec in ({"used_fallback": True}, {"source": "bridge"}):
        res = type("R", (), {"manager": {"decision": dec}, "cycle_ts_iso": "t"})()
        assert r._shadow_challenger(ON, MockLLM(None), res, "{}", candidates=[], portfolio={},
                                    prices={}, features={}) is False
    assert not (tmp_path / BC.B_JOURNAL).exists()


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


def _write(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


def _journals(tmp_path, n=40, **b_extra):
    """A 는 내리는 종목을 사고 B 는 오르는 종목을 산다."""
    a_rows, b_rows = [], []
    for i in range(n):
        d = DAYS[i]
        ts = datetime(d.year, d.month, d.day, 1, 0, tzinfo=timezone.utc).isoformat()
        mgr = {"decision": {"model": "m"}}

        def rec(buy, hold):
            return {"ts": ts, "manager": mgr, "context_sha256": f"s{i}",
                    "proposals": [{"symbol": buy, "market": "KR", "side": "BUY", "horizon": "swing"},
                                  {"symbol": hold, "market": "KR", "side": "HOLD"}],
                    "conviction_code": {buy: {"code": 0.6, "llm": 0.7, "parts": []}}}
        a_rows.append({**rec("DN", "UP"), "context_ref": f"ref{i}"})
        b_rows.append({**rec("UP", "DN"), "challenger": "b2", "value_held": [], **b_extra})
    a, b = tmp_path / "decisions.jsonl", tmp_path / BC.B_JOURNAL
    _write(a, a_rows)
    _write(b, b_rows)
    return a, b


def _edit(path, fn):
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    _write(path, fn(rows))


def test_load_obs_skips_pairs_before_valid_from(tmp_path, monkeypatch):
    """뉴스 시점 결함이 있던 기간의 짝은 지우지 않고 채점에서만 뺀다."""
    a, b = _journals(tmp_path, 3)
    monkeypatch.setattr(AB, "VALID_FROM", {"b2": f"{DAYS[2]}T00:00:00+00:00"})
    obs, st = AB.load_obs(a, b, ctx_loader=lambda ref: None)
    assert (st["excluded"], st["tried"], st["pairs"]) == (2, 1, 1)
    assert {o["ts"][:10] for o in obs} == {str(DAYS[2])}


def test_load_obs_pairs_with_features(tmp_path):
    ctx = {"market": {"regime": {"KR": {"label": "risk_off"}}},
           "candidates": [{"symbol": "UP", "news": [{"t": 1}], "drawdown_pct": -7,
                           "dossier": {"stance": "bullish"}}]}
    obs, st = AB.load_obs(*_journals(tmp_path, 2), ctx_loader=lambda ref: ctx)
    assert len(obs) == 8 and st["pairs"] == 2 and st["failed"] == 0
    up_b = next(o for o in obs if o["label"] == "B:BUY")
    assert up_b["symbol"] == "UP" and up_b["meta"]["news"] and up_b["meta"]["regime"] == "risk_off"
    assert up_b["meta"]["dossier_stance"] == "bullish" and up_b["meta"]["conv_v2"] is not None


def test_only_matched_pairs_are_scored(tmp_path):
    """옛 교대 기록(짝 없음)·실패한 B·모델이 다른 짝·이전 도전자는 채점에서 빠진다."""
    a, b = _journals(tmp_path, 6)
    _edit(a, lambda r: [{"ts": "2026-05-20T01:00:00+00:00", "manager": {"arm": "B"},
                         "proposals": [{"symbol": "UP", "market": "KR", "side": "BUY"}]}] + r)

    def spoil(r):
        r[0] = {"ts": r[0]["ts"], "challenger": "b2", "error": "timeout"}
        r[1]["manager"] = {"decision": {"model": "m", "model_resolved": "other"}}
        r[2]["challenger"] = "b1"
        r[3]["context_sha256"] = "다른 입력"
        return r
    _edit(b, spoil)
    obs, st = AB.load_obs(a, b, ctx_loader=lambda ref: None)
    assert (st["tried"], st["failed"], st["pairs"]) == (5, 1, 2)
    assert len(obs) == 8 and {o["ts"][:10] for o in obs} == {str(DAYS[4]), str(DAYS[5])}


def test_value_held_names_leave_hold_and_sell_only(tmp_path):
    a, b = _journals(tmp_path, 1, value_held=["UP"])
    _edit(a, lambda r: [{**r[0], "proposals": r[0]["proposals"] + [
        {"symbol": "UP", "market": "KR", "side": "SELL"},
        {"symbol": "DN", "market": "KR", "side": "SELL"}]}])
    obs, _ = AB.load_obs(a, b, ctx_loader=lambda ref: None)
    assert sorted((o["label"], o["symbol"]) for o in obs) == [
        ("A:BUY", "DN"), ("A:SELL", "DN"), ("B:BUY", "UP"), ("B:HOLD", "DN")]


def test_r4_counts_only_bullish_dossier():
    r4 = {oid: pred for oid, _, pred in AB.OVERLAYS}["R4"]
    assert r4(AB._features({"candidates": [{"symbol": "X", "dossier": {"stance": "bullish"}}]}, "X", "KR"))
    for d in ({"stance": "neutral"}, {"stance": "bearish"}, None):
        assert not r4(AB._features({"candidates": [{"symbol": "X", "dossier": d}]}, "X", "KR"))


def _scored(tmp_path, n):
    a, b = _journals(tmp_path, n)
    return AB.build(tmp_path, journal=a, b_journal=b, series=lambda s: SER.get(s, []))


def test_score_and_verdict(tmp_path):
    res = _scored(tmp_path, 60)
    a, b = res["arms"]["A"], res["arms"]["B"]
    # 에피소드 중복 제거(같은 종목·라벨 20일 창) → 60일에서 arm 당 BUY 몇 개
    assert b["buy_n"] >= 2 and b["buy_pp"] > 0 > a["buy_pp"]
    assert b["spread"]["spread_pp"] > 0 > a["spread"]["spread_pp"]
    assert b["buy_abs_pct"] > 0
    assert res["verdict"]["checks"]["b_beats_a"] and res["verdict"]["checks"]["b_abs_positive"]
    assert not res["verdict"]["checks"]["n"] and not res["verdict"]["pass"]   # n<30
    assert set(res["verdict"]["checks"]) == {"n", "b_buy_minus_hold", "b_beats_a", "b_abs_positive"}
    md = AB.to_markdown(res)
    assert "B 도전자" in md and "R4" in md and "미통과" in md and "통과에 필요한 차이" in md
    assert "SELL (참고" in md
    assert "도전자 +" in AB.weekly_lines(res)[0] and "아직 측정 중" in AB.weekly_lines(res)[0]


def test_need_pp_is_ci_half_width():
    assert AB.need_pp({"ci95": [-1.0, 6.0]}) == 3.5
    assert AB.need_pp({"ci95": None}) is None


def test_weekly_line_reports_challenger_failures(tmp_path):
    a, b = _journals(tmp_path, 2)
    _edit(b, lambda r: [{"ts": x["ts"], "challenger": "b2", "error": "e"} for x in r])
    res = AB.build(tmp_path, journal=a, b_journal=b, series=lambda s: [])
    assert AB.weekly_lines(res)[0].endswith("아직 채점할 결과 없음 · 도전자 응답 실패 2/2회")


def test_build_and_weekly_report_hook(tmp_path):
    import sys
    from pathlib import Path
    AB.save(_scored(tmp_path, 3), tmp_path)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import weekly_report as WR
    md, lines = WR._with_brain_ab("# r", ["a"], tmp_path)
    assert "## 뇌 그림자 A/B (1-B)" in md and len(lines) == 2
    md2, l2 = WR._with_brain_ab("# r", ["a"], tmp_path / "none")
    assert l2 == ["a"]
