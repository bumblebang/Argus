"""수집용 HTTP — 출처마다 속도를 제한하고, 막히면 즉시 멈춘다.

야후·네이버는 매매 쪽(캔들·지수·수급)도 쓴다. 여기서 몰아 불러 주소가 막히면 매매 입력까지
끊기므로, 차단 신호(429·999, 연속 403)가 오면 그 출처의 남은 요청을 포기한다.
"""
from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36"
BLOCK_CODES = frozenset({429, 999})
FORBIDDEN_LIMIT = 3              # 403 은 종목 하나만 막힌 것일 수 있어 연달아 나올 때만 차단으로 본다
# 출처별 초당 요청 상한
RATES = {"query1.finance.yahoo.com": 4.0, "finnhub.io": 0.8, "navercomp.wisereport.co.kr": 4.0,
         "m.stock.naver.com": 4.0, "opendart.fss.or.kr": 4.0, "www.alphavantage.co": 0.8}
DEFAULT_RATE = 5.0


class Blocked(RuntimeError):
    """출처가 요청을 막았다 — 이번 회차는 이 출처를 더 부르지 않는다."""


class Http:
    def __init__(self, *, rates: dict[str, float] | None = None, retries: int = 1,
                 session: requests.Session | None = None, sleep=time.sleep, clock=time.monotonic):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA})
        self.rates = RATES if rates is None else rates
        self.retries = retries
        self._sleep, self._clock = sleep, clock
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}
        self._blocked: dict[str, int] = {}
        self._forbidden: dict[str, int] = {}

    def _wait(self, host: str) -> None:
        gap = 1.0 / self.rates.get(host, DEFAULT_RATE)
        with self._lock:
            now = self._clock()
            at = max(now, self._next.get(host, 0.0))
            self._next[host] = at + gap
        if at > now:
            self._sleep(at - now)

    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            timeout: float = 15, allow: tuple[int, ...] = ()) -> requests.Response:
        """allow 에 적은 상태 코드는 예외 없이 그대로 돌려준다(예: 자료 없는 종목의 404)."""
        host = urlsplit(url).netloc
        for attempt in range(self.retries + 1):
            if host in self._blocked:
                raise Blocked(f"{host} 차단됨({self._blocked[host]})")
            self._wait(host)
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=timeout)
            except requests.RequestException as e:
                if attempt < self.retries:
                    self._sleep(1.0)
                    continue
                # 예외 문구에는 키가 든 주소가 섞인다 → 종류만 남긴다
                raise RuntimeError(f"{host} 연결 실패({type(e).__name__})") from None
            with self._lock:
                n = self._forbidden[host] = self._forbidden.get(host, 0) + 1 if r.status_code == 403 else 0
                if r.status_code in BLOCK_CODES or n >= FORBIDDEN_LIMIT:
                    self._blocked[host] = r.status_code
            if host in self._blocked:
                raise Blocked(f"{host} 차단됨({r.status_code})")
            if r.status_code in allow:
                return r
            if r.status_code >= 500 and attempt < self.retries:
                self._sleep(1.0)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{host} 오류({r.status_code})")
            return r
        raise RuntimeError(f"{host} 오류")          # 도달하지 않음
