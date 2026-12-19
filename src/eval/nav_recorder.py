"""NAV 일일 기록기 (0-C) — 계좌 스냅샷 갱신 직후 호출, 장부별 마감 후 1회 nav_daily 에 적재.

매매 경로와 무관한 관측 전용이다. 모든 실패는 삼키고 로그만 남긴다(스냅샷 갱신·데몬 무영향).
흐름 조회(/transactions)가 실패하면 ext_flow=NULL 로 기록해 리포트가 그날을 '흐름 미확인'으로
표시한다 — 행 자체를 빼면 다음 날 수익률이 이틀치로 뭉쳐 더 나빠진다.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Callable

from ..logging_setup import get_logger
from . import nav as N

log = get_logger("eval.nav_recorder")

DEFAULT_BENCH = {"KR": "069500", "US": "SPY"}
# 첫 기록(직전 행 없음)의 흐름 조회 구간.
_FIRST_LOOKBACK_SEC = 86400.0


def nav_cfg(raw: dict | None) -> dict:
    c = dict((raw or {}).get("nav") or {})
    return {
        "enabled": bool(c.get("enabled", True)),
        "bench": {**DEFAULT_BENCH, **(c.get("bench") or {})},
        "risk_free_annual": float(c.get("risk_free_annual", 0.0) or 0.0),
    }


def bench_close_from_history(symbol: str, market: str, date: str) -> float | None:
    """Yahoo 일봉에서 그날 종가. 없으면 None(그날 지수 비교만 빠진다)."""
    try:
        from ..datasources.history import fetch_history
        df = fetch_history(symbol, interval="1d", range_="1mo", market=market,
                           max_age_hours=1)
        if df is None or len(df) == 0:
            return None
        for t, c in zip(df["time"], df["close"]):
            if str(t)[:10] == date:
                return float(c)
    except Exception as e:
        log.debug("지수 종가 조회 실패 %s %s: %s", symbol, date, e)
    return None


def maybe_record_nav(store, snapshot: dict | None, *, now: float | None = None,
                     list_tx: Callable[..., list] | None = None,
                     bench_close: Callable[[str, str, str], float | None] | None = None,
                     cfg_raw: dict | None = None,
                     markets: tuple[str, ...] = ("KR", "US")) -> list[str]:
    """마감 후 첫 스냅샷이면 장부별 nav_daily 1행 기록. 반환 = 기록한 'BOOK:date' 목록."""
    cfg = nav_cfg(cfg_raw)
    if not cfg["enabled"] or store is None or not isinstance(snapshot, dict):
        return []
    now = time.time() if now is None else float(now)
    books = snapshot.get("books") or {}
    fx = N._num((snapshot.get("fx") or {}).get("USDKRW"))
    items = snapshot.get("items") or []
    bench_close = bench_close or bench_close_from_history
    written: list[str] = []
    for book in markets:
        try:
            date = N.record_due(book, now)
            if not date or book not in books:
                continue
            last = store.last_nav(book)
            if last and last["date"] >= date:
                continue
            bsnap = books[book] or {}
            if N._num(bsnap.get("equity")) is None:
                continue
            since = float(last["created_at"]) if last else now - _FIRST_LOOKBACK_SEC
            flows = None
            if list_tx is not None:
                try:
                    d0 = datetime.fromtimestamp(since, N.KST).date() - timedelta(days=1)
                    d1 = datetime.fromtimestamp(now, N.KST).date()
                    txs = list_tx(types=list(N.NAV_TX_TYPES), date_from=d0.isoformat(),
                                  date_to=d1.isoformat())
                    flows = N.classify_flows(txs, book, since, now)
                except Exception as e:
                    log.warning("[nav] %s 거래내역 조회 실패 → 흐름 미확인으로 기록: %s", book, e)
            sym = cfg["bench"].get(book)
            close = bench_close(sym, book, date) if sym else None
            row = N.build_nav_row(
                book, date, bsnap, flows=flows,
                bench={sym: close} if (sym and close) else None,
                n_positions=sum(1 for it in items if (it.get("market") or "") == book),
                fx_usdkrw=fx, source="live", created_at=now)
            if store.upsert_nav(row):
                written.append(f"{book}:{date}")
                log.info("[nav] %s %s equity=%.2f flow=%s exposure=%s", book, date,
                         row["equity"], row["ext_flow"],
                         None if row["gross_exposure"] is None else round(row["gross_exposure"], 3))
        except Exception as e:     # 관측 실패가 스냅샷 갱신을 막지 않게
            log.warning("[nav] %s 기록 실패(무시): %s", book, e)
    return written
