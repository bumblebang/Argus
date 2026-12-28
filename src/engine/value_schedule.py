"""밸류 트랙의 하루 1회 실행 시각과 실패 재시도.

성공은 ValueRunner 가 state 파일에 적는다(그날 다시 돌지 않는다). 여기서는 그 기록이 없는
시장만 다시 깨운다 — 한 번 실패했다고 그날 진입·매도 검토를 통째로 건너뛰지 않게.
'그날'은 시장 현지 거래일이다. 미장은 KST 자정을 넘겨도 같은 날이라 재시도가 이어진다.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from ..agents.value_trade import market_done, value_trade_cfg
from ..logging_setup import get_logger
from ..market_hours import trading_date
from ..session_policy import market_value_due, value_sessions_from_raw

log = get_logger("src.value_schedule")

_KST = ZoneInfo("Asia/Seoul")
RETRY_SEC = 1200.0        # 실패한 시도가 끝난 뒤 다음 시도까지
MAX_TRIES = 3             # 첫 시도 + 재시도 2번


@dataclass
class _Try:
    day: str
    n: int = 0
    last: float = 0.0
    gave_up: bool = False


def window_start(market: str, day: str, hhmm: str) -> float:
    """현지 거래일 day 의 실행 시각(epoch). hhmm 은 KST — 미장 자정 이후 시각은 다음 날이다."""
    h, m = (int(x) for x in str(hhmm).split(":"))
    d = datetime.fromisoformat(day)
    base = datetime(d.year, d.month, d.day, h, m, tzinfo=_KST)
    for add in (0, 1):
        ts = (base + timedelta(days=add)).timestamp()
        if trading_date(market, ts) == day:
            return ts
    return base.timestamp()


class ValueSchedule:
    """한 틱마다 '지금 깨울 시장'을 정한다. 스레드·시계 없이 시험할 수 있게 분리."""

    def __init__(self, windows: dict, *, due_fn: Callable[[str, float], bool],
                 done_fn: Callable[[str, float], bool],
                 give_up_fn: Callable[[str, str, int], None] | None = None) -> None:
        self.windows = windows
        self.due_fn = due_fn
        self.done_fn = done_fn
        self.give_up_fn = give_up_fn
        self._tries: dict[str, _Try] = {}

    def _give_up(self, market: str, t: _Try) -> None:
        if not t.gave_up:
            t.gave_up = True
            log.error("[value][%s] %s 실행 실패 — %d회 시도 모두 실패", market, t.day, t.n)
            if self.give_up_fn:
                self.give_up_fn(market, t.day, t.n)

    def tick(self, markets, now: float, *, busy: bool = False) -> list[str]:
        """깨워야 할 시장 목록. busy(실행 중)면 기다리고 재시도 간격은 끝난 뒤부터 잰다."""
        wake = []
        for m in markets:
            if m not in self.windows:
                continue
            day = trading_date(m, now)
            t = self._tries.get(m)
            if self.done_fn(m, now):
                self._tries.pop(m, None)
                continue
            if busy:
                if t:
                    t.last = now
                continue
            if t and t.day != day:                 # 날이 바뀔 때까지 성공하지 못했다
                self._give_up(m, t)
                self._tries.pop(m)
                t = None
            if not self.due_fn(m, now):
                if t:                              # 장이 끝나 더 시도할 수 없다
                    self._give_up(m, t)
                continue
            if now < window_start(m, day, self.windows[m]):
                continue
            t = t or self._tries.setdefault(m, _Try(day))
            if t.n and now - t.last < RETRY_SEC:
                continue
            if t.n >= MAX_TRIES:
                self._give_up(m, t)
                continue
            t.n += 1
            t.last = now
            if t.n > 1:
                log.warning("[value][%s] %s 재시도 %d/%d", m, day, t.n - 1, MAX_TRIES - 1)
            wake.append(m)
        return wake


def start_value_timer(worker, cfg, markets, store=None) -> threading.Event:
    """60초마다 판정해 워커를 깨우는 데몬 스레드. Event.set() 으로 정지."""
    sessions = value_sessions_from_raw(cfg.raw)

    def give_up(market: str, day: str, tries: int) -> None:
        if store is not None:
            store.log_event("value_gave_up", None,
                            {"market": market, "day": day, "tries": tries})

    sched = ValueSchedule(value_trade_cfg(cfg)["windows"],
                          due_fn=lambda m, ts: market_value_due(m, sessions, ts),
                          done_fn=market_done, give_up_fn=give_up)
    stop = threading.Event()

    def loop():
        while not stop.wait(60):
            try:
                if sched.tick(markets, time.time(), busy=bool(worker.running)):
                    worker.wake("value_daily")
            except Exception as e:
                log.warning("밸류 타이머 오류(무시): %s", e)

    threading.Thread(target=loop, name="value_timer", daemon=True).start()
    return stop
