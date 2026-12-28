"""밸류 하루 1회 실행 — 실패 재시도·포기 알림·미장 자정 경계."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.engine import value_schedule as vs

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
