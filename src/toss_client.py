"""토스증권 Open API 클라이언트 (실제 OpenAPI 3.1 스펙 v1.1.5 기준).

Base URL: https://openapi.tossinvest.com
인증: OAuth2 Client Credentials -> POST /oauth2/token (form-urlencoded) -> Bearer JWT.
모든 응답은 {result: ...} 로 감싸짐(ApiResponse) -> _request 가 result 를 벗겨서 반환.
계좌 관련 엔드포인트는 헤더 X-Tossinvest-Account = accountSeq(정수) 필요.
시세 값(가격/수량)은 문자열로 내려옴.
"""
from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path
from typing import Any

import requests

from .config import ROOT, TossCredentials
from .logging_setup import get_logger

log = get_logger("toss.client")

# 토큰을 디스크에 캐시 -> 스크립트/실행마다 재발급하지 않고 1개를 재사용한다.
# (재발급 폭주가 BASIC tier rate limit/쿨다운을 유발하므로 반드시 캐시할 것)
# cwd 상대경로 금지 — doctor/watch/스크립트가 다른 cwd 로 뜨면 캐시가 갈라져
# 상호 무효화(401 thrash)가 난다. 항상 리포 ROOT 아래 고정.
_TOKEN_CACHE = ROOT / "data" / ".token.json"

# 실제 스펙 기준 엔드포인트 (data/openapi.json 에서 확정)
EP = {
    "token":        ("POST",   "/oauth2/token"),
    "accounts":     ("GET",    "/api/v1/accounts"),
    "candles":      ("GET",    "/api/v1/candles"),
    "prices":       ("GET",    "/api/v1/prices"),
    "orderbook":    ("GET",    "/api/v1/orderbook"),
    "holdings":     ("GET",    "/api/v1/holdings"),
    "buying_power": ("GET",    "/api/v1/buying-power"),
    "sellable":     ("GET",    "/api/v1/sellable-quantity"),
    "order_create": ("POST",   "/api/v1/orders"),
    "order_cancel": ("POST",   "/api/v1/orders/{order_id}/cancel"),
    "order_modify": ("POST",   "/api/v1/orders/{order_id}/modify"),
    "order_get":    ("GET",    "/api/v1/orders/{order_id}"),
    "order_list":   ("GET",    "/api/v1/orders"),
    "exchange_rate":("GET",    "/api/v1/exchange-rate"),
    "calendar":     ("GET",    "/api/v1/market-calendar/{country}"),
    "stocks":       ("GET",    "/api/v1/stocks"),
    "warnings":     ("GET",    "/api/v1/stocks/{symbol}/warnings"),
    "rankings":     ("GET",    "/api/v1/rankings"),
    "transactions": ("GET",    "/api/v1/transactions"),
}

# EP key -> rate limit 그룹 (BASIC tier 는 그룹별 TPS 가 다름). engine.ratelimit 참조.
EP_GROUP = {
    "token":        "AUTH",
    "accounts":     "ACCOUNT",
    "holdings":     "ASSET",
    "buying_power": "ACCOUNT",
    "sellable":     "ACCOUNT",
    "candles":      "MARKET_DATA_CHART",
    "prices":       "MARKET_DATA",
    "orderbook":    "MARKET_DATA",
    "order_create": "ORDER",
    "order_cancel": "ORDER",
    "order_modify": "ORDER",
    "order_get":    "ORDER_HISTORY",
    "order_list":   "ORDER_HISTORY",
    "exchange_rate":"MARKET_INFO",
    "calendar":     "MARKET_INFO",
    "stocks":       "STOCK",
    "warnings":     "STOCK",
    "rankings":     "RANKING",
    "transactions": "TRANSACTION",
}

_CCY = {"KR": "KRW", "US": "USD"}  # 시장 -> 통화

_RETRY_ATTEMPTS = 4
_BACKOFF_CAP_SEC = 8.0
# order_create 는 브로커 락 + 게이트웨이 락 안에서 불린다 — 전체 소요를 짧게 묶는다.
# 시도당 (연결, 응답) 타임아웃과 재시도 포함 총 데드라인. 데드라인을 넘길 대기는
# 하지 않고 마지막 결과로 끝낸다(멱등키가 있으면 결과 불명은 local 해소가 푼다).
_ORDER_RETRY_ATTEMPTS = 3
_ORDER_BACKOFF_CAP_SEC = 2.0
_ORDER_TIMEOUT = (3.05, 5.0)
_ORDER_DEADLINE_SEC = 10.0
# 서버가 주문을 '받지 않았음'이 확정인 4xx 에서 뺄 상태. 408(요청 타임아웃)·409
# (동일 주문 키 처리 중)는 접수 여부가 불명이다.
_AMBIGUOUS_4XX = {408, 409}
# 공식 스펙(v1.2.17) 409 중 확정 거부 — 주문키 처리 중이 아니라 반대방향 미체결 존재.
_DEFINITIVE_CODES = {"opposite-pending-order-exists"}
# 4xx 지만 같은 키의 이전 주문이 접수됐을 수 있는 코드(다른 본문으로 같은 키 재요청).
_AMBIGUOUS_CODES = {"idempotency-key-conflict", "request-in-progress"}
# 401 중 토큰을 새로 받아 한 번 더 시도할 코드. invalid-token 은 쓰로틀 신호일 수도
# 있어 별도 처리(토큰 나이로 판별).
_REISSUE_401_CODES = ("expired-token", "token-revoked")


def _backoff_wait(attempt: int, cap: float = _BACKOFF_CAP_SEC) -> float:
    return min(2 ** attempt, cap) + random.uniform(0, 0.5)


def _error_code(body: Any) -> str:
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("code") or "")
    return ""


class TossAPIError(RuntimeError):
    """definitive=True 면 서버가 이 요청을 처리하지 않았음이 확정(주문 미접수).

    주문 경로가 '거부'와 '결과 불명'을 가르는 근거다. 4xx(408·409 제외)와 전송 전
    실패(토큰 발급 등)만 확정으로 본다. 5xx·전송 예외는 접수됐을 수 있다.
    409 opposite-pending-order-exists 는 확정, 422 idempotency-key-conflict 는 불명.
    재시도 중 한 번이라도 결과 불명 시도가 있었으면 호출측이 definitive=False 로 넘긴다.
    """

    def __init__(self, status: int, body: Any, *, definitive: bool | None = None):
        super().__init__(f"Toss API error {status}: {body}")
        self.status = status
        self.body = body
        if definitive is None:
            st = int(status or 0)
            code = _error_code(body)
            if code in _DEFINITIVE_CODES:
                definitive = True
            elif code in _AMBIGUOUS_CODES:
                definitive = False
            else:
                definitive = 400 <= st < 500 and st not in _AMBIGUOUS_4XX
        self.definitive = bool(definitive)

    @property
    def code(self) -> str:
        """ErrorResponse.error.code (예: insufficient-buying-power). 없으면 ""."""
        return _error_code(self.body)


class TossClient:
    def __init__(self, creds: TossCredentials, timeout: int = 10, rate_limiter=None):
        self.creds = creds
        self.timeout = timeout
        self.session = requests.Session()
        self._token: str | None = None
        self._token_exp: float = 0.0
        self._token_issued_at: float = 0.0     # 마지막 발급 시각(쓰로틀/경합 판별용)
        self._token_lock = threading.Lock()    # 동시 재발급 직렬화(스레드 간 토큰 경합 방지)
        # 그룹별 토큰버킷(engine.ratelimit.GroupRateLimiter). None 이면 페이싱 없음(기존 동작).
        self.rate_limiter = rate_limiter

    # ── 인증 ──────────────────────────────────────────────
    def _valid(self, tok: str | None, exp: float) -> bool:
        return bool(tok) and time.time() < exp - 120  # 만료 2분 전까지 유효로 간주

    def _load_cached(self) -> bool:
        try:
            d = json.loads(_TOKEN_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if d.get("client_id") == self.creds.client_id and self._valid(d.get("access_token"), d.get("exp", 0)):
            self._token, self._token_exp = d["access_token"], d["exp"]
            # issued_at 복원 — 없으면 '방금 로드'로 취급(age≈0). 구캐시가 0으로
            # 남으면 401 직후 age>60 로 잘못 재발급 thrash 한다.
            issued = d.get("issued_at")
            try:
                self._token_issued_at = float(issued) if issued is not None else time.time()
            except (TypeError, ValueError):
                self._token_issued_at = time.time()
            return True
        return False

    def _ensure_token(self) -> str:
        if self._valid(self._token, self._token_exp):
            return self._token
        # 락으로 동시 재발급 직렬화: 락 대기 중 다른 스레드가 발급했으면 그걸 쓴다
        # (client당 토큰 1개 정책 → 스레드들이 앞다퉈 재발급하면 서로 무효화하는 thrash).
        with self._token_lock:
            if self._valid(self._token, self._token_exp):
                return self._token
            if self._load_cached():  # 디스크 캐시 재사용 (재발급 폭주 방지)
                return self._token
            _, path = EP["token"]
            data = None
            for attempt in range(4):
                self._acquire("token")
                resp = self.session.post(
                    self.creds.base_url + path,
                    data={"grant_type": "client_credentials",
                          "client_id": self.creds.client_id,
                          "client_secret": self.creds.client_secret},
                    timeout=self.timeout,
                )
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    base = float(retry_after) if retry_after else 2 ** attempt
                    wait = base + random.uniform(0, 0.5)
                    log.warning("429 token rate limit -> %.1fs 후 재시도", wait)
                    time.sleep(wait)
                    continue
                if resp.status_code != 200:
                    raise TossAPIError(resp.status_code, resp.text)
                data = resp.json()
                break
            else:
                raise TossAPIError(429, "token rate limit 재시도 초과")
            self._token = data["access_token"]
            self._token_exp = time.time() + int(data.get("expires_in", 3600))
            self._token_issued_at = time.time()
        try:
            _TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
            _TOKEN_CACHE.write_text(json.dumps(
                {"client_id": self.creds.client_id, "access_token": self._token,
                 "exp": self._token_exp, "issued_at": self._token_issued_at}),
                encoding="utf-8")
        except OSError as e:
            log.warning("토큰 캐시 저장 실패: %s", e)
        log.info("토큰 신규 발급 (만료 %ss)", data.get("expires_in"))
        return self._token

    def _invalidate_token(self) -> None:
        """stale 토큰 폐기: 메모리·디스크 캐시 비워 다음 호출이 강제 재발급하게 한다.

        토스는 client당 토큰 1개만 유효 → 다른 프로세스가 재발급하면 이 프로세스의
        캐시 토큰이 서버에서 무효화돼 401 invalid-token 이 난다. 이때 캐시까지 지워야
        _load_cached 가 stale 토큰을 다시 읽지 않는다.
        """
        self._token = None
        self._token_exp = 0.0
        self._token_issued_at = 0.0
        try:
            _TOKEN_CACHE.unlink(missing_ok=True)
        except OSError as e:
            log.warning("토큰 캐시 삭제 실패: %s", e)

    def _headers(self, account_seq: int | str | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self._ensure_token()}", "Accept": "application/json"}
        if account_seq is not None:
            h["X-Tossinvest-Account"] = str(account_seq)
        return h

    # ── 공용 요청 (ApiResponse.result 언랩) ───────────────
    def _acquire(self, key: str) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.acquire(EP_GROUP.get(key, ""))

    def _request(self, key: str, *, params: dict | None = None, json: dict | None = None,
                 account_seq: int | str | None = None, path_params: dict | None = None,
                 max_attempts: int | None = None, timeout: float | None = None) -> Any:
        """max_attempts·timeout 은 호출별 상한(없으면 기본). 가격 가드 호가처럼 늦느니
        포기하는 게 나은 조회는 1회·짧은 타임아웃으로 부른다."""
        method, path = EP[key]
        if path_params:
            path = path.format(**path_params)
        url = self.creds.base_url + path
        # order_create: clientOrderId(10분 멱등키, 공식 스펙 v1.2.17)가 있으면 서버가 같은
        # 키 재요청에 이전 결과를 돌려주고 처리 중이면 409 request-in-progress 를 준다 —
        # 전송 예외·5xx·409 재시도가 이중주문이 되지 않는다. 키가 없으면 401·429(서버가
        # 처리 전 거절 — 미접수 확정)만 재시도하고 나머지는 즉시 전파.
        is_order = key == "order_create"
        idempotent = bool(is_order and isinstance(json, dict) and json.get("clientOrderId"))
        if max_attempts is None:
            max_attempts = _ORDER_RETRY_ATTEMPTS if is_order else _RETRY_ATTEMPTS
        max_attempts = max(1, int(max_attempts))
        cap = _ORDER_BACKOFF_CAP_SEC if is_order else _BACKOFF_CAP_SEC
        if timeout is not None:
            req_timeout: Any = timeout
        else:
            req_timeout = _ORDER_TIMEOUT if is_order else self.timeout
        started = time.monotonic()
        # 주문: 한 번이라도 '서버가 받았을 수 있는' 시도가 있었으면 이후 어떤 실패도
        # 미접수 확정이 아니다(재시도가 401·429 로 거절돼도 첫 요청은 접수됐을 수 있다).
        ambiguous = False
        token_retried = False

        def _fail(status: int, body: Any) -> TossAPIError:
            if is_order and ambiguous:
                return TossAPIError(status, body, definitive=False)
            return TossAPIError(status, body)

        def _can_wait(wait: float) -> bool:
            """주문은 총 데드라인 안에서만 기다린다(브로커·게이트웨이 락 점유 상한)."""
            if not is_order:
                return True
            return time.monotonic() - started + wait <= _ORDER_DEADLINE_SEC

        for attempt in range(max_attempts):
            last_try = attempt == max_attempts - 1
            self._acquire(key)                  # 재시도마다 토큰 소비(429 폭주 방지)
            try:
                headers = self._headers(account_seq)
            except Exception as e:
                if not is_order:
                    raise
                # 토큰 발급 실패 — 이번 요청은 안 나갔다. 앞선 시도가 불명이면 불명 유지.
                raise TossAPIError(getattr(e, "status", 0) or 0,
                                   f"토큰 발급 실패(주문 미전송): {e}",
                                   definitive=not ambiguous) from e
            try:
                resp = self.session.request(method, url, params=params, json=json,
                                            headers=headers, timeout=req_timeout)
            except requests.exceptions.RequestException as e:
                # 타임아웃·연결 끊김·DNS 는 곧 회복되는 일과성 장애다. 여기서 그냥
                # 튀면 계좌 동기화가 조회 1회 실패로 원장을 낡은 채 둔다.
                # 멱등키 없는 order_create 는 재시도 자체가 이중주문 — 즉시 전파.
                if not is_order:
                    if last_try:
                        raise
                    wait = _backoff_wait(attempt, cap)
                    log.warning("%s 요청 실패(%s: %s) -> %.1fs 후 재시도",
                                key, type(e).__name__, e, wait)
                    time.sleep(wait)
                    continue
                # 연결 수립 전 타임아웃만 '안 보냄' 확정. 그 외(응답 타임아웃·끊김)는
                # 서버가 받았을 수 있다.
                if not isinstance(e, requests.exceptions.ConnectTimeout):
                    ambiguous = True
                wait = _backoff_wait(attempt, cap)
                if last_try or not idempotent or not _can_wait(wait):
                    raise _fail(0, f"주문 전송 실패({type(e).__name__}): {e}") from e
                log.warning("%s 요청 실패(%s: %s) -> %.1fs 후 재시도",
                            key, type(e).__name__, e, wait)
                time.sleep(wait)
                continue
            code = _error_code(resp.text) if resp.status_code >= 400 else ""
            if resp.status_code == 401 and code in _REISSUE_401_CODES:
                # 만료·다른 발급으로 대체 — 새 토큰으로 1회 재시도(처리 전 거절).
                if not token_retried and not last_try:
                    log.warning("401 %s -> 토큰 재발급 후 재시도", code)
                    self._invalidate_token()
                    token_retried = True
                    continue
                raise _fail(resp.status_code, resp.text)
            if resp.status_code == 401 and "invalid-token" in resp.text:
                # 401 invalid-token 은 (a)stale 토큰 또는 (b)BASIC tier 쓰로틀 신호다.
                # 방금 발급한 토큰이 401 이면 쓰로틀/경합이므로 '재발급하지 말고' 백오프 후 같은
                # 토큰으로 재시도한다(잦은 재발급 자체가 쓰로틀 대상 → thrash 원인). 오래된 토큰만 1회 재발급.
                age = time.time() - self._token_issued_at
                if age > 60 and not token_retried and not last_try:
                    log.warning("401 invalid-token (토큰 %.0fs 경과, stale 추정) -> 재발급 1회 후 재시도", age)
                    self._invalidate_token()
                    token_retried = True
                    continue
                wait = _backoff_wait(attempt, cap)
                if last_try or not _can_wait(wait):
                    raise _fail(resp.status_code, resp.text)
                log.warning("401 invalid-token (쓰로틀 추정, 토큰 %.0fs 전 발급) -> 재발급 없이 %.1fs 백오프", age, wait)
                time.sleep(wait)
                continue
            if resp.status_code == 429:
                # 문서 권장: Retry-After 존중 + 지수 백오프 + 지터. 주문도 Retry-After 를
                # 줄이지 않는다 — 더 일찍 보내면 또 429 다. 데드라인을 넘기면 대기 대신
                # 여기서 끝낸다(미접수 확정, 앞선 불명 시도가 없을 때).
                retry_after = resp.headers.get("Retry-After")
                try:
                    base = float(retry_after) if retry_after else float(2 ** attempt)
                except ValueError:
                    base = float(2 ** attempt)
                wait = base + random.uniform(0, 0.5)
                if last_try or not _can_wait(wait):
                    raise _fail(resp.status_code, resp.text)
                log.warning("429 rate limit (group=%s, Retry-After=%s) -> %.1fs 후 재시도",
                            resp.headers.get("X-RateLimit-Group", "?"), retry_after, wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 500 or (
                    idempotent and resp.status_code == 409
                    and code not in _DEFINITIVE_CODES):
                # 서버측 일과성 오류·동일 주문키 처리 중 — 재시도 대상.
                # 멱등키 없는 order_create·그 밖의 4xx 는 재시도 안 함.
                if is_order:
                    ambiguous = True
                wait = _backoff_wait(attempt, cap)
                if last_try or (is_order and not idempotent) or not _can_wait(wait):
                    raise _fail(resp.status_code, resp.text)
                log.warning("%s 서버 오류 %s -> %.1fs 후 재시도",
                            key, resp.status_code, wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise _fail(resp.status_code, resp.text)
            body = resp.json() if resp.content else {}
            return body.get("result", body) if isinstance(body, dict) else body
        raise _fail(429, "rate limit 재시도 초과")

    # ── 계좌 ──────────────────────────────────────────────
    def get_accounts(self) -> list[dict]:
        """[{accountNo, accountSeq, accountType}]. accountSeq 가 헤더용 정수 식별자."""
        return self._request("accounts") or []

    def get_holdings(self, account_seq: int | str, symbol: str | None = None) -> dict:
        params = {"symbol": symbol} if symbol else None
        return self._request("holdings", params=params, account_seq=account_seq)

    def get_buying_power(self, account_seq: int | str, market: str) -> dict:
        return self._request("buying_power", params={"currency": _CCY.get(market, "KRW")},
                             account_seq=account_seq)

    def get_sellable(self, account_seq: int | str, symbol: str) -> dict:
        return self._request("sellable", params={"symbol": symbol}, account_seq=account_seq)

    def orderbook(self, symbol: str) -> dict:
        """GET /api/v1/orderbook — 매수/매도 호가. 레벨: {price, volume} 문자열."""
        return self._request("orderbook", params={"symbol": symbol}) or {}

    # ── 시세 ──────────────────────────────────────────────
    def get_candle_page(self, symbol: str, interval: str = "1d", count: int = 60,
                        adjusted: bool = True, before: str | None = None) -> dict:
        """캔들 1페이지. interval='1m'|'1d', count≤200.

        반환: {candles: [...], nextBefore: ISO8601|None}.
        다음 페이지는 nextBefore 를 before 로 그대로 넘긴다(스펙).
        """
        params: dict[str, Any] = {
            "symbol": symbol, "interval": interval, "count": count, "adjusted": adjusted}
        if before:
            params["before"] = before
        res = self._request("candles", params=params)
        if isinstance(res, dict):
            return {"candles": res.get("candles") or [],
                    "nextBefore": res.get("nextBefore")}
        return {"candles": res or [], "nextBefore": None}

    def get_candles(self, symbol: str, interval: str = "1d", count: int = 60,
                    adjusted: bool = True, before: str | None = None) -> list[dict]:
        """interval 은 '1m' 또는 '1d' 만 지원. 반환: [Candle{timestamp, openPrice, ...}] (값은 문자열)."""
        return self.get_candle_page(symbol, interval=interval, count=count,
                                    adjusted=adjusted, before=before)["candles"]

    def get_prices(self, symbols: list[str] | str) -> list[dict]:
        s = symbols if isinstance(symbols, str) else ",".join(symbols)
        return self._request("prices", params={"symbols": s}) or []

    def get_price(self, symbol: str) -> dict | None:
        rows = self.get_prices(symbol)
        return rows[0] if rows else None

    # ── 주문 ──────────────────────────────────────────────
    def place_order(self, *, account_seq: int | str, symbol: str, side: str,
                    qty=None, order_amount=None,
                    order_type: str = "MARKET", price: float | None = None,
                    time_in_force: str = "DAY", client_order_id: str | None = None) -> dict:
        """주문 생성. ``qty``와 ``order_amount`` 중 정확히 하나만 문자열로 전송."""
        if (qty is None) == (order_amount is None):
            raise ValueError("qty와 order_amount 중 정확히 하나가 필요합니다")
        body: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
        }
        if order_amount is not None:
            if order_type != "MARKET":
                raise ValueError("order_amount 주문은 MARKET만 지원합니다")
            body["orderAmount"] = str(order_amount)
        else:
            body["quantity"] = str(qty)
            body["timeInForce"] = time_in_force
        if order_amount is None and order_type == "LIMIT" and price is not None:
            body["price"] = str(price)
        if client_order_id:
            body["clientOrderId"] = client_order_id
        return self._request("order_create", json=body, account_seq=account_seq)

    def cancel_order(self, account_seq: int | str, order_id: str) -> dict:
        # 본문이 없으면 Content-Type 이 빠져 서버가 415 unsupported-content-type 로
        # 거절한다(09-17~09-29 취소 전부 실패). 스펙 예시대로 빈 JSON 객체를 보낸다.
        return self._request("order_cancel", path_params={"order_id": order_id},
                             json={}, account_seq=account_seq)

    def list_orders(self, account_seq: int | str, *, status: str,
                    symbol: str | None = None, date_from: str | None = None,
                    date_to: str | None = None, cursor: str | None = None,
                    limit: int | None = None) -> dict:
        """GET /api/v1/orders — 주문 목록. status=OPEN(전량) | CLOSED(페이지).

        반환 {orders:[Order...], nextCursor, hasNext}. from/to 는 KST 날짜(YYYY-MM-DD).
        """
        params: dict[str, Any] = {"status": status}
        if symbol:
            params["symbol"] = symbol
        if date_from:
            params["from"] = date_from
        if date_to:
            params["to"] = date_to
        if cursor:
            params["cursor"] = cursor
        if limit:
            params["limit"] = int(limit)
        res = self._request("order_list", params=params, account_seq=account_seq)
        if isinstance(res, dict):
            return res
        if isinstance(res, list):
            return {"orders": res, "nextCursor": None, "hasNext": False}
        # 빈 본문(None) 등은 '주문 0건' 이 아니다 — orders 키 없이 돌려 호출측이 미확인 처리.
        return {}

    def list_transactions(self, account_seq: int | str, *,
                          types: list[str] | tuple[str, ...] | None = None,
                          date_from: str | None = None, date_to: str | None = None,
                          cursor: str | None = None, limit: int | None = 100) -> dict:
        """GET /api/v1/transactions — 거래내역 1페이지(v1.2.32, 그룹 TRANSACTION).

        반환 {transactions:[...], nextCursor, hasNext}. from/to 는 **결제일** 기준 KST 날짜.
        금액은 부호 없는 문자열 — 방향은 transactionType·isCancellation 으로 판정(eval.nav).
        """
        params: dict[str, Any] = {}
        if types:
            params["transactionTypes"] = ",".join(types)
        if date_from:
            params["from"] = date_from
        if date_to:
            params["to"] = date_to
        if cursor:
            params["cursor"] = cursor
        if limit:
            params["limit"] = int(limit)
        res = self._request("transactions", params=params, account_seq=account_seq)
        return res if isinstance(res, dict) else {}

    def list_transactions_all(self, account_seq: int | str, *, max_pages: int = 20,
                              **kw: Any) -> list[dict]:
        """list_transactions 를 hasNext 가 끝날 때까지(최대 max_pages) 이어 받는다.

        페이지 상한에 걸리면 RuntimeError — 잘린 목록으로 흐름을 계산하면 NAV 가 틀린다.
        """
        out: list[dict] = []
        cursor = None
        for _ in range(max_pages):
            res = self.list_transactions(account_seq, cursor=cursor, **kw)
            out.extend(res.get("transactions") or [])
            if not res.get("hasNext"):
                return out
            cursor = res.get("nextCursor")
            if not cursor:
                return out
        raise RuntimeError(f"거래내역 페이지 상한({max_pages}) 초과 — 기간을 줄여 다시 조회")

    def get_order(self, account_seq: int | str, order_id: str) -> dict:
        """GET /api/v1/orders/{order_id} — 단건 주문 조회(체결 대사용).

        반환 Order{status, price, quantity, execution{filledQuantity,
        averageFilledPrice, filledAmount, commission, tax, ...}, ...}. 값은 문자열.
        status: PENDING/PARTIAL_FILLED/FILLED/CANCELED/REJECTED 등.
        """
        return self._request("order_get", path_params={"order_id": order_id},
                             account_seq=account_seq)

    # ── 시황(Market Info) ─────────────────────────────────
    def get_exchange_rate(self, base: str = "USD", quote: str = "KRW") -> dict:
        return self._request("exchange_rate",
                             params={"baseCurrency": base, "quoteCurrency": quote})

    def get_market_calendar(self, country: str, date: str | None = None) -> dict:
        params = {"date": date} if date else None
        return self._request("calendar", params=params, path_params={"country": country})

    def get_stock_info(self, symbols: list[str] | str) -> list[dict]:
        """GET /api/v1/stocks?symbols=... (배치 최대 200). 반환: [StockInfo{symbol,
        securityType, status, isCommonShare, market, name, ...}] (값은 문자열/enum)."""
        s = symbols if isinstance(symbols, str) else ",".join(symbols)
        res = self._request("stocks", params={"symbols": s})
        if isinstance(res, dict):
            return res.get("stocks", [])
        return res or []

    def get_stock_warnings(self, symbol: str) -> list[dict]:
        return self._request("warnings", path_params={"symbol": symbol}) or []

    # OpenAPI: count 상한 100. 초과 시 400 — 발굴 discover_pool(250 등)이 그대로 오면 실패.
    MAX_RANKINGS_COUNT = 100

    def get_rankings(self, *, rank_type: str, market_country: str, duration: str,
                     count: int = 100, exclude_investment_caution: bool = True) -> dict:
        """GET /api/v1/rankings — 시장 거래대금/거래량·급등락·토스 체결 랭킹.

        데이트레 풀은 type=MARKET_TRADING_AMOUNT (주 수가 아닌 대금). 반환:
        {rankedAt, rankings:[{rank,symbol,tradingAmount,tradingVolume,price,...}]}.
        count 는 API 상한(100)으로 클램프.
        """
        want = max(1, int(count))
        capped = min(want, self.MAX_RANKINGS_COUNT)
        if want > self.MAX_RANKINGS_COUNT:
            log.warning("rankings count=%d > %d — API 상한으로 클램프",
                        want, self.MAX_RANKINGS_COUNT)
        return self._request("rankings", params={
            "type": rank_type,
            "marketCountry": market_country,
            "duration": duration,
            "count": capped,
            "excludeInvestmentCaution": bool(exclude_investment_caution),
        }) or {}
