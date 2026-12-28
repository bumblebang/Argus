"""0-E 신호 레지스트리 — 에피소드·통계·상태·전이·관측 소스·점수 이력·status_reason 갱신."""
import gzip
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from src.eval import signals as S

KST = timezone(timedelta(hours=9))


def _series(start: date, n: int, step: float) -> list:
    """start 부터 n 일, 매일 step 비율 복리 — (datetime, close)."""
    out, px = [], 100.0
    for i in range(n):
        d = start + timedelta(days=i)
        out.append((datetime(d.year, d.month, d.day, tzinfo=KST), px))
        px *= 1 + step
    return out


def _ts(d: date) -> float:
    return datetime(d.year, d.month, d.day, 10, tzinfo=KST).timestamp()


D0 = date(2026, 9, 1)
SER = {"069500": _series(D0, 120, 0.0), "SPY": _series(D0, 120, 0.0), "A": _series(D0, 120, 0.002),
       "B": _series(D0, 120, -0.001), "C": _series(D0, 30, 0.0)}


def test_episodes_dedupe_immature_and_excess():
    obs = [{"market": "KR", "symbol": "A", "ts": _ts(D0), "label": "x"},
           {"market": "KR", "symbol": "A", "ts": _ts(D0 + timedelta(days=5)), "label": "x"},     # 창 안 중복
           {"market": "KR", "symbol": "A", "ts": _ts(D0 + timedelta(days=5)), "label": "y"},     # 다른 라벨
           {"market": "KR", "symbol": "C", "ts": _ts(D0 + timedelta(days=20)), "label": "x"},    # 창 미성숙
           {"market": "KR", "symbol": "B", "ts": None, "label": "x"}]
    rows, sk = S.episodes(obs, window_days=20, series=lambda s: SER.get(s, []))
    assert [(r["symbol"], r["label"]) for r in rows] == [("A", "x"), ("A", "y")]
    assert rows[0]["excess_pp"] == pytest.approx((1.002 ** 20 - 1) * 100)
    assert sk == {"dup_episode": 1, "immature_or_no_data": 1}


def _rows(vals, label, sym_prefix="S"):
    return [{"symbol": f"{sym_prefix}{i}", "label": label, "excess_pp": v, "value": None,
             "start": D0, "market": "KR", "meta": {}} for i, v in enumerate(vals)]


def test_spread_stats_ci_and_status():
    t = _rows([3.0 + (i % 5) * 0.1 for i in range(40)], "t", "T")
    b = _rows([0.0 + (i % 5) * 0.1 for i in range(40)], "b", "B")
    st = S.spread_stats(t, b, iters=500)
    assert st["spread_pp"] == pytest.approx(3.0)
    assert st["ci95"][0] > 2.5 and st["ci95"][1] < 3.5
    assert S.status_of(st) == "effective"
    st2 = S.spread_stats(b, t, iters=500)
    assert S.status_of(st2) == "harmful"
    assert S.status_of(S.spread_stats(t[:10], b[:10], iters=200)) == "inconclusive"   # n<30
    assert S.status_of(S.spread_stats([], [])) == "no_data"
    assert S.spread_stats(t, b, iters=500) == st                                    # 시드 고정


def test_bootstrap_clusters_by_symbol():
    # 같은 종목 반복 관측 40건(1종목) → 종목 1개뿐이라 CI 없음 → 판단 보류
    t = [{"symbol": "ONE", "label": "t", "excess_pp": 5.0, "start": D0, "market": "KR",
          "meta": {}} for _ in range(40)]
    b = _rows([0.0] * 40, "b")
    st = S.spread_stats(t, b, iters=200)
    assert st["ci95"] is None and S.status_of(st) == "inconclusive"


def test_spearman_and_ic_stats():
    assert S.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert S.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert S.spearman([1, 1, 2], [1, 2, 3]) is not None
    assert S.spearman([1, 2], [1, 2]) is None
    rows = [{"symbol": f"S{i}", "label": "bullish", "value": i / 10, "excess_pp": float(i),
             "start": D0, "market": "KR", "meta": {}} for i in range(10)]
    st = S.ic_stats(rows, iters=400)
    assert st["ic"] == pytest.approx(1.0) and st["spread_pp"] == pytest.approx(5.0)
    assert st["n_treat"] == 5 and st["n_base"] == 5
    assert S.ic_stats(rows, iters=0)["ic_ci95"] is None


def test_evaluate_signal_spread_segments_and_recent():
    t = _rows([2.0] * 3, "buy", "T") + [
        {"symbol": "T9", "label": "buy", "excess_pp": 4.0, "value": None,
         "start": date(2026, 11, 20), "market": "KR", "meta": {"model": "m1"}}]
    b = _rows([0.0] * 3, "hold", "B")
    sig = S.Signal("x", "src", lambda c: [], comparisons=(("buy", "hold"),))
    res = S.evaluate_signal(sig, t + b, today=date(2026, 12, 20), iters=100)
    c = res["markets"]["KR"][0]
    assert c["name"] == "buy − hold" and c["spread_pp"] == pytest.approx(2.5)
    assert c["recent60"]["n_treat"] == 1 and c["recent60"]["n_base"] == 0
    assert c["by_era"]["11-12~ athena 5.5 high"]["n_treat"] == 1
    assert c["by_model"]["m1"]["n_treat"] == 1


def test_run_registry_isolates_failing_signal_and_changes():
    def boom(ctx):
        raise ValueError("x")
    ok = S.Signal("ok", "s", lambda c: [{"symbol": "A", "market": "KR", "ts": _ts(D0), "label": "a"},
                                        {"symbol": "B", "market": "KR", "ts": _ts(D0), "label": "b"}],
                  comparisons=(("a", "b"),))
    res = S.run_registry([S.Signal("bad", "s", boom), ok], {}, window_days={"swing": 20},
                         series=lambda s: SER.get(s, []), today=date(2026, 12, 20), iters=50)
    assert "ValueError" in res["signals"]["bad"]["error"]
    assert res["signals"]["ok"]["markets"]["KR"][0]["n_treat"] == 1
    md = S.to_markdown(res)
    assert "| ok | KR | a − b |" in md and "오류" in md
    prev = json.loads(json.dumps(res, default=str))
    prev["signals"]["ok"]["markets"]["KR"][0]["status"] = "effective"
    assert S.status_changes(prev, res) == [
        "한국 · ok a − b: 도움 됨 → 판단 보류 (아직 차이가 뚜렷하지 않아요)"]
    assert S.status_changes(None, res) == []


class _FakeStore:
    def __init__(self, conn):
        import threading
        self.conn = conn
        self._lock = threading.Lock()


def test_obs_sources(tmp_path):
    from src.engine.store import Store
    st = Store(tmp_path / "b.db")
    st.conn.execute("INSERT INTO dossiers(symbol, market, created_at, expires_at, conviction, "
                    "evidence, source) VALUES('A','KR',?,?,0.7,?, 'athena')",
                    (_ts(D0), _ts(D0) + 1, json.dumps({"stance": "Bullish", "llm_model": "m"})))
    st.conn.execute("INSERT INTO decisions(ts, symbol, action, conviction, thesis, verdict, payload)"
                    " VALUES(?, 'A', 'BUY', 0.6, 't', 'approved', ?)",
                    (_ts(D0), json.dumps({"manager": {"decision": {"model": "mm"}}})))
    st.conn.execute("INSERT INTO decisions(ts, symbol, action, conviction, thesis, verdict, payload)"
                    " VALUES(?, 'B', 'HOLD', 0.1, 't', 'vetoed', '{}')", (_ts(D0),))
    st.conn.commit()
    (tmp_path / "value_stance_history.jsonl").write_text(
        json.dumps({"ts": _ts(D0), "symbol": "A", "stance": "undervalued", "conviction": 0.5})
        + "\nnot json\n", encoding="utf-8")
    (tmp_path / "value_funnel.jsonl").write_text(json.dumps(
        {"market": "KR", "ts": _ts(D0), "dropped": [{"symbol": "B", "stage": "timing"},
                                                     {"symbol": "C", "stage": "margin"}]}) + "\n",
        encoding="utf-8")
    (tmp_path / "ctx").mkdir()
    with gzip.open(tmp_path / "ctx" / "c.json.gz", "wt", encoding="utf-8") as f:
        json.dump({"market": "KR", "candidates": [{"symbol": "A"}]}, f)
    (tmp_path / "value_decisions.jsonl").write_text(json.dumps(
        {"ts": datetime.fromtimestamp(_ts(D0), timezone.utc).isoformat(),
         "context_ref": "ctx/c.json.gz", "manager": {"decision": {"model": "op"}}}) + "\n",
        encoding="utf-8")
    ctx = {"store": st, "data_dir": tmp_path, "since": _ts(D0) - 10}
    a = S.obs_athena(ctx)
    assert a[0]["label"] == "bullish" and a[0]["value"] == 0.7 and a[0]["meta"]["model"] == "m"
    sel = sorted((o["symbol"], o["label"]) for o in S.obs_brain_selection(ctx))
    assert sel == [("A", "buy"), ("B", "hold")]
    v = S.obs_validator(ctx)
    assert [(o["label"], o["meta"]["model"]) for o in v] == [("approved", "mm")]
    assert S.obs_value_stance(ctx)[0]["label"] == "undervalued"
    tg = sorted((o["symbol"], o["label"], o["meta"].get("model")) for o in S.obs_value_timing(ctx))
    assert tg == [("A", "pass", "op"), ("B", "fail", None)]
    assert S.obs_strategy_fit(ctx) == []                           # 이력 없음
    (tmp_path / "strategy_scores_history.jsonl").write_text(
        json.dumps({"asof": _ts(D0) - 100, "best": {"A": "macd", "B": "rsi"}}) + "\n",
        encoding="utf-8")
    st.conn.execute("INSERT INTO positions(symbol, market, strategy, qty, avg_price, opened_at, "
                    "updated_at, state) VALUES('A','KR','macd',1,1,?,?, 'open')",
                    (_ts(D0), _ts(D0)))
    st.conn.commit()
    assert [(o["symbol"], o["label"]) for o in S.obs_strategy_fit(ctx)] == [("A", "fit")]


def test_build_and_save_writes_and_detects_transition(tmp_path, monkeypatch):
    from src.engine.store import Store
    st = Store(tmp_path / "b.db")
    res, lines = S.build_and_save(st, tmp_path, {}, iters=10)
    assert (tmp_path / S.LATEST_JSON).is_file() and (tmp_path / S.LATEST_MD).is_file()
    assert lines == [] and set(res["signals"]) == {s.id for s in S.SIGNALS}
    assert all(not s.get("error") for s in res["signals"].values())


def test_strategy_scores_history_appends(tmp_path):
    from src import strategy_scores as SS
    p = tmp_path / "strategy_scores.json"
    SS._append_history({"asof": 1.0, "symbols": {"A": {"best": "macd"}, "B": {}}},
                       p.with_name(SS.HISTORY_NAME))
    SS._append_history({"asof": 2.0, "symbols": {"A": {"best": "rsi"}}},
                       p.with_name(SS.HISTORY_NAME))
    lines = [json.loads(x) for x in (tmp_path / SS.HISTORY_NAME).read_text().splitlines()]
    assert lines == [{"asof": 1.0, "best": {"A": "macd"}}, {"asof": 2.0, "best": {"A": "rsi"}}]


def test_status_reason_refreshes_without_transition(tmp_path):
    from src import eval_protocol as EP
    path = tmp_path / "reg.json"
    EP.register_experiment(name="e", hypothesis="h", metric="m",
                           kill={"metric": "m", "op": "<", "threshold": -3.0, "min_n": 20},
                           path=path)
    ch = EP.apply_kill_rules(metrics={"m": -0.66, "m__n": 41}, path=path)
    assert ch and ch[0]["status"] == "pass"
    assert EP.apply_kill_rules(metrics={"m": -2.33, "m__n": 64}, path=path) == []
    exp = EP.load_registry(path)["experiments"][0]
    assert exp["status"] == "pass" and exp["status_reason"] == "m -2.33 not < -3.0 (n=64)"


def test_obs_exclude_challenger_arm(tmp_path):
    """도전자(B) 판단은 본선 뇌의 선별력·검증 효과로 세지 않는다."""
    from src.engine.store import Store
    st = Store(tmp_path / "b.db")
    for sym, arm in (("A", "A"), ("B", "B"), ("C", None)):
        for action, verdict in (("BUY", "vetoed"), ("HOLD", None)):
            st.conn.execute(
                "INSERT INTO decisions(ts, symbol, action, conviction, thesis, verdict, payload)"
                " VALUES(?, ?, ?, 0.6, 't', ?, ?)",
                (_ts(D0), sym, action, verdict, json.dumps({"manager": {"arm": arm} if arm else {}})))
    st.conn.commit()
    ctx = {"store": st, "data_dir": tmp_path, "since": _ts(D0) - 10}
    assert {o["symbol"] for o in S.obs_brain_selection(ctx)} == {"A", "C"}
    assert [o["symbol"] for o in S.obs_validator(ctx)] == ["A", "C"]
