"""밸류 하루 1회 실행 — 실패 재시도·포기 알림·미장 자정 경계."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.agents.schemas import DecisionOutput, ValidationOutput
from src.engine import value_schedule as vs

from tests.test_value_trade import _build_runner, _entry, _mock_llm_factory

KST = ZoneInfo("Asia/Seoul")
WIN = {"KR": "10:00", "US": "23:00"}


def _ts(mo, d, h, mi=0):
    return datetime(2026, 12, d, h, mi, tzinfo=KST).timestamp() if mo == 12 else \
        datetime(2027, mo, d, h, mi, tzinfo=KST).timestamp()


class Sim:
    """1분마다 tick. outcomes[market] = 시도별 성공 여부, 실행은 run_min 분 걸린다."""

    def __init__(self, outcomes, *, run_min=5, open_fn=None):
        self.outcomes, self.run_min = {k: list(v) for k, v in outcomes.items()}, run_min
        self.done, self.runs, self.gave, self.job = set(), [], [], None
        self.sched = vs.ValueSchedule(
            WIN, due_fn=open_fn or self._open,
            done_fn=lambda m, t: (m, vs.trading_date(m, t)) in self.done,
            give_up_fn=lambda *a: self.gave.append(a))

    @staticmethod
    def _open(m, t):
        k = datetime.fromtimestamp(t, KST)
        hm = k.hour * 60 + k.minute
        return 540 <= hm < 930 if m == "KR" else (hm >= 1410 or hm < 360)   # 미장 23:30~06:00

    def go(self, start, end):
        t = start
        while t <= end:
            if self.job and t >= self.job[1]:
                m, _, ok, day = self.job
                if ok:
                    self.done.add((m, day))
                self.job = None
            for m in self.sched.tick(["KR", "US"], t, busy=self.job is not None):
                ok = self.outcomes.get(m, [True]).pop(0)
                self.job = (m, t + self.run_min * 60, ok, vs.trading_date(m, t))
                self.runs.append((m, datetime.fromtimestamp(t, KST).strftime("%d %H:%M")))
            t += 60
        return self


def test_success_runs_once():
    s = Sim({"KR": [True]}).go(_ts(12, 28, 9), _ts(12, 28, 16))
    assert s.runs == [("KR", "28 10:00")] and s.gave == []


def test_failure_retries_then_succeeds():
    s = Sim({"KR": [False, True]}).go(_ts(12, 28, 9), _ts(12, 28, 16))
    assert s.runs[0] == ("KR", "28 10:00") and len(s.runs) == 2 and s.gave == []
    assert s.runs[1][1] >= "28 10:24"                    # 끝난 뒤 20분


def test_gives_up_after_three_tries_and_reports_once():
    s = Sim({"KR": [False] * 9}).go(_ts(12, 28, 9), _ts(12, 28, 23))
    assert len(s.runs) == 3
    assert s.gave == [("KR", "2026-12-28", 3)]


def test_gives_up_when_market_closes_first():
    s = Sim({"KR": [False] * 9}, run_min=1,
            open_fn=lambda m, t: m == "KR" and _ts(12, 28, 9) <= t < _ts(12, 28, 10, 10))
    s.go(_ts(12, 28, 9), _ts(12, 28, 12))
    assert len(s.runs) == 1 and s.gave == [("KR", "2026-12-28", 1)]


def test_us_retry_crosses_kst_midnight_and_keeps_next_day():
    """자정 넘어 성공해도 같은 거래일 몫이다 — 다음 날 저녁 실행을 건너뛰지 않는다."""
    s = Sim({"US": [False, False, True, True]}, run_min=10)
    s.go(_ts(12, 28, 23), _ts(12, 30, 0, 30))
    us = [r for r in s.runs if r[0] == "US"]
    assert us[0][1] == "28 23:30" and us[2][1].startswith("29 00:")
    assert us[3][1] == "29 23:30" and len(us) == 4 and s.gave == []


def test_long_run_does_not_burn_tries():
    s = Sim({"KR": [False, True]}, run_min=45).go(_ts(12, 28, 9), _ts(12, 28, 16))
    assert len(s.runs) == 2 and s.runs[1][1] >= "28 11:04"


@pytest.mark.parametrize("market,day,hhmm,want", [
    ("KR", "2026-12-28", "10:00", _ts(12, 28, 10)),
    ("US", "2026-12-28", "23:00", _ts(12, 28, 23)),
    ("US", "2026-12-28", "00:30", _ts(12, 29, 0, 30)),
])
def test_window_start(market, day, hhmm, want):
    assert vs.window_start(market, day, hhmm) == want


def test_worker_reports_running_flag():
    from src.engine.brain import BrainWorker
    seen = []
    w = BrainWorker(cycle_fn=lambda: seen.append(w.running), kind_prefix="value")
    w.wake("value_daily")
    assert w.run_pending() and seen == [True] and w.running is False


def test_failed_worker_can_be_woken_again_immediately():
    """밸류 워커에 쿨다운이 남아 있으면 재시도가 건너뛰어진다."""
    import inspect
    from src.engine import orchestrator
    assert "cooldown_sec=0" in inspect.getsource(orchestrator._build_value_worker)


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
    at = lambda d, h, mi: datetime(2026, 7, d, h, mi, tzinfo=KST).timestamp()
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"US": "20260713"}), encoding="utf-8")
    assert market_done("US", at(13, 23, 50), p) and market_done("US", at(14, 0, 30), p)
    assert not market_done("US", at(14, 23, 0), p)               # 다음 거래일 몫은 남아 있다
