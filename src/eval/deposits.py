"""총 입금액 자동 집계 — 토스 거래내역의 입금(DEPOSIT)·출금(WITHDRAWAL)만 합산.

대시보드 누적수익률의 분모("내가 넣은 돈")로 쓴다. 환전(EXCHANGE_IN/OUT)은 계좌 안 KRW↔USD
이동이라 넣지 않는다. 배당·이자는 수익이라 넣지 않는다.

데몬의 자산 스냅샷 갱신 직후 maybe_refresh 를 부르면, 파일이 max_age 보다 오래됐을 때만
전체 기간을 다시 조회해 data/state/deposits_auto.json 에 원자적으로 쓴다. 조회 실패는 삼키고
직전 파일을 그대로 둔다(관측 전용 — 매매 경로 무영향).
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from ..logging_setup import get_logger
from . import nav as N

log = get_logger("eval.deposits")

TYPES = ("DEPOSIT", "WITHDRAWAL")
# 거래내역 조회 시작일 — 계좌 개설 전이면 빈 구간일 뿐이라 넉넉히 잡는다.
HISTORY_FROM = "2015-01-01"
DEFAULT_MAX_AGE_SEC = 900.0


def default_path() -> Path:
    """data/state/deposits_auto.json (gitignore). 격리 실행이면 그 data root 아래."""
    from ..paths import data_root
    return data_root() / "data" / "state" / "deposits_auto.json"


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def summarize(txs: Iterable[dict]) -> dict:
    """거래내역 → 통화별 입금·출금 합계와 건수.

    금액은 부호 없는 netAmount(없으면 amount). isCancellation 이면 방향을 뒤집는다.
    미결제(settled=False)는 뺀다. 통화는 currency(없으면 장부 기본 통화).
    """
    by_ccy: dict[str, dict] = {}
    n_dep = n_wd = 0
    first = last = None
    for tx in txs or []:
        typ = (tx.get("transactionType") or "").upper()
        if typ not in TYPES or tx.get("settled") is False:
            continue
        amt = _num(tx.get("netAmount"))
        if amt is None:
            amt = _num(tx.get("amount"))
        if amt is None:
            continue
        ccy = (tx.get("currency") or "").upper()
        if not ccy:
            ccy = "USD" if (tx.get("marketCountry") or "").upper() == "US" else "KRW"
        sign = -1.0 if tx.get("isCancellation") else 1.0
        slot = by_ccy.setdefault(ccy, {"deposit": 0.0, "withdrawal": 0.0})
        if typ == "DEPOSIT":
            slot["deposit"] += sign * amt
            n_dep += 1
        else:
            slot["withdrawal"] += sign * amt
            n_wd += 1
        d = (tx.get("transactionTime") or tx.get("settlementDate") or "")[:10] or None
        if d:
            first = d if first is None or d < first else first
            last = d if last is None or d > last else last
    for slot in by_ccy.values():
        slot["deposit"] = round(slot["deposit"], 6)
        slot["withdrawal"] = round(slot["withdrawal"], 6)
        slot["net"] = round(slot["deposit"] - slot["withdrawal"], 6)
    return {"by_ccy": by_ccy, "n_deposit": n_dep, "n_withdrawal": n_wd,
            "first": first, "last": last}


def net_krw(ledger: dict | None, fx_usdkrw: float | None) -> float | None:
    """원화 환산 순입금(입금−출금). USD 입금이 있는데 환율이 없으면 None."""
    if not isinstance(ledger, dict):
        return None
    by = ledger.get("by_ccy")
    if not isinstance(by, dict):
        return None
    total = 0.0
    for ccy, slot in by.items():
        net = _num((slot or {}).get("net"))
        if net is None:
            return None
        if ccy == "KRW":
            total += net
        elif ccy == "USD":
            if net and not fx_usdkrw:
                return None
            total += net * float(fx_usdkrw or 0.0)
        elif net:
            return None      # 다른 통화는 환산 근거가 없다
    return total


def load(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("by_ccy"), dict):
        return None
    return data


def save(ledger: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def maybe_refresh(list_tx: Callable[..., list] | None, path: Path | None = None, *,
                  now: float | None = None,
                  max_age_sec: float = DEFAULT_MAX_AGE_SEC) -> bool:
    """파일이 max_age_sec 보다 오래됐으면 전체 입출금을 다시 조회해 저장. 저장했으면 True."""
    if list_tx is None:
        return False
    now = time.time() if now is None else float(now)
    path = default_path() if path is None else Path(path)
    cur = load(path)
    if cur and now - float(cur.get("updated_at") or 0) < max_age_sec:
        return False
    try:
        today = datetime.fromtimestamp(now, N.KST).date().isoformat()
        txs = list_tx(types=list(TYPES), date_from=HISTORY_FROM, date_to=today)
        ledger = summarize(txs)
        ledger["updated_at"] = now
        save(ledger, path)
        return True
    except Exception as e:      # 관측 실패가 스냅샷 갱신을 막지 않게
        log.warning("[deposits] 입출금 조회 실패(직전 값 유지): %s", e)
        return False
