"""NAV 백필 (0-C 2/2) — 오늘 실계좌 상태에서 거래내역을 거꾸로 되감아 과거 일별 equity 복원.

positions 테이블은 청산 시 수량을 0 으로 지우고 분할매수를 같은 행에 합쳐 과거 보유 수량을
복원할 수 없다. 대신 토스 /transactions 의 매매(정확한 수량·정산금액 netAmount)와 비매매
현금흐름을 쓴다:

    상태_T = 상태_now − Σ_{T < 발생시각 ≤ now} 효과

매매 발생시각은 응답에 없다(transactionTime 은 결제 처리시각). settlementDate 에서 결제 지연
영업일(lag)을 빼 거래일을 추정하고, 그날 정오(현지)로 둔다. lag 는 시장별로 후보를 돌려
live_sync·reconcile 이벤트의 실제 현금(기준점)과 가장 잘 맞는 값을 고른다(scripts/nav_backfill).
"""
from __future__ import annotations

import math
from datetime import date as Date, datetime, time as dtime, timedelta
from typing import Iterable

from . import nav as N

TZ = {"KR": N.KST, "US": N.ET}
RECORD_AT = {"KR": N.KR_RECORD_AFTER, "US": N.US_RECORD_AFTER_ET}
CASH_IN = frozenset({"SELL", "DEPOSIT", "EXCHANGE_IN", "DIVIDEND", "INTEREST"})
CASH_OUT = frozenset({"BUY", "WITHDRAWAL", "EXCHANGE_OUT", "FEE"})
QTY_SIGN = {"BUY": 1.0, "SECURITIES_TRANSFER_IN": 1.0,
            "SELL": -1.0, "SECURITIES_TRANSFER_OUT": -1.0}
TRADES = frozenset({"BUY", "SELL"})


def record_ts(book: str, d: str) -> float:
    """장부 거래일 d 의 기록 시각(epoch) — 라이브 기록기와 같은 기준."""
    y, m, dd = (int(x) for x in d.split("-"))
    return datetime(y, m, dd, RECORD_AT[book].hour, RECORD_AT[book].minute,
                    tzinfo=TZ[book]).timestamp()


def sub_business_days(d: str, n: int, holidays: Iterable[str] = ()) -> str:
    hol = set(holidays)
    cur = Date.fromisoformat(d)
    left = n
    while left > 0:
        cur -= timedelta(days=1)
        if cur.weekday() < 5 and cur.isoformat() not in hol:
            left -= 1
    return cur.isoformat()


def effect_ts(tx: dict, lag: dict, holidays: dict) -> float | None:
    """거래 효과가 장부에 반영된 시각 추정. 매매=추정 거래일 정오(현지), 그 외=처리시각."""
    typ = (tx.get("transactionType") or "").upper()
    book = (tx.get("marketCountry") or "").upper()
    if typ in TRADES:
        sd = tx.get("settlementDate")
        if not sd or book not in TZ:
            return None
        td = sub_business_days(sd, int(lag.get(book, 0)), holidays.get(book) or ())
        y, m, dd = (int(x) for x in td.split("-"))
        return datetime(y, m, dd, 12, 0, tzinfo=TZ[book]).timestamp()
    return N.parse_tx_time(tx.get("transactionTime"))


def effects(txs: Iterable[dict], book: str, lag: dict, holidays: dict) -> list[dict]:
    """장부의 거래 → [{ts, cash, qty:{sym:Δ}, kind, flow, income, fee}] (발생시각 오름차순)."""
    out = []
    for tx in txs or []:
        if (tx.get("marketCountry") or "").upper() != book:
            continue
        typ = (tx.get("transactionType") or "").upper()
        ts = effect_ts(tx, lag, holidays)
        if ts is None:
            continue
        sign = -1.0 if tx.get("isCancellation") else 1.0
        amt = N._num(tx.get("netAmount"))
        if amt is None:
            amt = N._num(tx.get("amount")) or 0.0
        cash = 0.0
        if typ in CASH_IN:
            cash = sign * amt
        elif typ in CASH_OUT:
            cash = -sign * amt
        qty = {}
        if typ in QTY_SIGN and tx.get("symbol"):
            q = N._num(tx.get("quantity")) or 0.0
            qty[str(tx["symbol"])] = sign * QTY_SIGN[typ] * q
        out.append({
            "ts": ts, "type": typ, "cash": cash, "qty": qty,
            "flow": cash if typ in (N.FLOW_IN | N.FLOW_OUT) else 0.0,
            "dividend": cash if typ == "DIVIDEND" else 0.0,
            "interest": cash if typ == "INTEREST" else 0.0,
            "fee": -cash if typ == "FEE" else 0.0,
        })
    out.sort(key=lambda e: e["ts"])
    return out


def state_at(ts: float, effs: list[dict], cash_now: float, qty_now: dict,
             now_ts: float) -> tuple[float, dict]:
    """시각 ts 의 (현금, 보유수량) — now 에서 (ts, now] 효과를 되감는다."""
    cash = float(cash_now)
    qty = {k: float(v) for k, v in qty_now.items()}
    for e in effs:
        if ts < e["ts"] <= now_ts:
            cash -= e["cash"]
            for s, dq in e["qty"].items():
                qty[s] = qty.get(s, 0.0) - dq
    return cash, {s: q for s, q in qty.items() if abs(q) > 1e-9}


def _close_on(series: dict | None, d: str) -> float | None:
    """그날 종가, 없으면 직전 가용 종가(휴장·결측 이월)."""
    if not series:
        return None
    if d in series:
        return series[d]
    prior = [k for k in series if k <= d]
    return series[max(prior)] if prior else None


def reconstruct(book: str, dates: list[str], effs: list[dict], *, cash_now: float,
                qty_now: dict, now_ts: float, closes: dict, bench_symbol: str | None,
                fx: dict | None = None) -> list[dict]:
    """거래일 목록 → nav_daily 행(source=backfill). 종가 없는 보유는 note 로 남기고 평가 0."""
    rows = []
    prev_ts = None
    for d in sorted(dates):
        t = record_ts(book, d)
        cash, qty = state_at(t, effs, cash_now, qty_now, now_ts)
        mv, missing, neg = 0.0, [], []
        for s, q in qty.items():
            if q < 0:
                neg.append(s)
                continue
            px = _close_on(closes.get(s), d)
            if px is None:
                missing.append(s)
                continue
            mv += q * px
        win = [e for e in effs if (prev_ts is None or e["ts"] > prev_ts) and e["ts"] <= t]
        flows = None if prev_ts is None else {
            "ext_flow": sum(e["flow"] for e in win),
            "dividend": sum(e["dividend"] for e in win),
            "interest": sum(e["interest"] for e in win),
            "fee": sum(e["fee"] for e in win), "n_transfer": 0}
        notes = []
        if missing:
            notes.append("missing_close:" + ",".join(sorted(missing)))
        if neg:
            notes.append("negative_qty:" + ",".join(sorted(neg)))
        if prev_ts is None:
            notes.append("baseline")
        bclose = _close_on(closes.get(bench_symbol), d) if bench_symbol else None
        equity = cash + mv
        row = N.build_nav_row(
            book, d, {"equity": equity, "mv": mv, "cash": cash,
                      "ccy": "KRW" if book == "KR" else "USD"},
            flows=flows if flows is not None else {"ext_flow": 0.0, "dividend": 0.0,
                                                   "interest": 0.0, "fee": 0.0, "n_transfer": 0},
            bench={bench_symbol: bclose} if (bench_symbol and bclose) else None,
            n_positions=sum(1 for q in qty.values() if q > 0),
            fx_usdkrw=(fx or {}).get(d), source="backfill",
            note=";".join(notes) or None, created_at=t)
        rows.append(row)
        prev_ts = t
    return rows


def last_due(book: str, now_ts: float, holidays: dict | None = None) -> str | None:
    """기록 시각(KR 20:10·US 17:00 ET)이 지난 가장 최근 거래일.

    같은 시각으로 하루씩 되돌리면 마감 전에 돌렸을 때 어느 날도 걸리지 않아, 오늘까지
    복원 대상이 되고 그날 정식 기록이 막힌다. 지난 날은 하루가 끝난 시각으로 본다.
    """
    tz = TZ[book]
    today = datetime.fromtimestamp(now_ts, tz).date()
    for back in range(0, 15):
        d = today - timedelta(days=back)
        ts = now_ts if back == 0 else datetime(d.year, d.month, d.day, 23, 59, tzinfo=tz).timestamp()
        got = N.record_due(book, ts, holidays)
        if got:
            return got
    return None


def live_window_open(book: str, d: str, now_ts: float) -> bool:
    """그날 정식(live) 기록이 아직 가능한가 — 현지 날짜가 바뀌기 전."""
    return datetime.fromtimestamp(now_ts, TZ[book]).date().isoformat() <= d


_FLOW_COLS = ("ext_flow", "dividend", "interest", "fee")


def repair_rows(rows: Iterable[dict], txs: list[dict], book: str, *, tx_from: float,
                tx_until: float, bench_symbol: str | None = None,
                bench: dict | None = None) -> list[dict]:
    """정식 행의 흐름을 '바로 앞 행 이후'로 다시 맞춘다. 바뀐 행만 돌려준다.

    정식 기록기는 그때의 마지막 행 이후 흐름을 담는다. 빠진 날을 백필이 채우면 그 흐름이
    두 행에 겹쳐 두 번 빠진다. 조회 실패(NULL)로 남은 흐름과 비어 있는 지수도 같이 채운다.
    평가액·현금은 건드리지 않고, 고치기 전 흐름은 note(flow_fixed)에 남긴다.
    거래내역이 구간 전체를 덮지 않으면(tx_from~tx_until 밖) 흐름은 그대로 둔다.
    """
    out = []
    prev = None
    for r in sorted((x for x in rows if x.get("book") == book), key=lambda x: x["date"]):
        live = r.get("source") == "live"
        if prev is not None and (live or prev.get("source") == "live"):
            new, notes, changed = dict(r), [n for n in str(r.get("note") or "").split(";") if n], False
            since, until = float(prev["created_at"]), float(r["created_at"])
            if tx_from <= since < until <= tx_until:
                fl = N.classify_flows(txs, book, since, until)
                if any(r.get(c) is None or abs(float(r[c]) - fl[c]) > 0.005 for c in _FLOW_COLS):
                    changed = True
                    new.update({c: round(fl[c], 6) for c in _FLOW_COLS})
                    notes = [n for n in notes if n != "flow_unknown"
                             and not n.startswith("securities_transfer")]
                    if fl["n_transfer"]:
                        notes.append(f"securities_transfer×{fl['n_transfer']}")
                    if live and not any(n.startswith("flow_fixed") for n in notes):
                        was = r.get("ext_flow")
                        notes.append(f"flow_fixed(전 {'없음' if was is None else was})")
            if live and bench_symbol and not (r.get("bench") or {}).get(bench_symbol):
                close = (bench or {}).get(r["date"])          # 그날 종가만 — 이월하지 않는다
                if close:
                    changed = True
                    new["bench"] = {**(r.get("bench") or {}), bench_symbol: close}
            if changed:
                new["note"] = ";".join(notes) or None
                out.append(new)
        prev = r
    return out


def anchor_errors(anchors: list[tuple[float, float]], effs: list[dict], *, cash_now: float,
                  qty_now: dict, now_ts: float) -> dict:
    """기준점(실제 현금) 대비 복원 현금 오차 — {n, mae, max_abs, worst:[(ts, actual, est)]}."""
    errs = []
    for ts, actual in anchors:
        est, _ = state_at(ts, effs, cash_now, qty_now, now_ts)
        errs.append((ts, actual, est, est - actual))
    if not errs:
        return {"n": 0, "mae": None, "max_abs": None, "worst": []}
    abs_e = [abs(e[3]) for e in errs]
    worst = sorted(errs, key=lambda e: -abs(e[3]))[:5]
    return {"n": len(errs), "mae": sum(abs_e) / len(abs_e), "max_abs": max(abs_e),
            "median_abs": sorted(abs_e)[len(abs_e) // 2],
            "worst": [(w[0], w[1], round(w[2], 2)) for w in worst]}


def pick_lag(book: str, txs: list[dict], anchors: list[tuple[float, float]], *, cash_now: float,
             qty_now: dict, now_ts: float, holidays: dict,
             candidates: Iterable[int] = (0, 1, 2, 3)) -> tuple[int, dict]:
    """결제 지연 후보 중 기준점 평균 절대오차가 가장 작은 값.

    중앙값은 쓰지 않는다 — 매매가 없는 구간의 기준점이 대부분이라 어느 lag 든 0 이 된다.
    남는 오차는 주로 장중 시각 차이(NXT 프리마켓 08:00 체결을 '정오'로 둔 것)라 일별 NAV
    (20:10 기록)에는 영향이 없다.
    """
    best = None
    for lag in candidates:
        effs = effects(txs, book, {book: lag}, holidays)
        st = anchor_errors(anchors, effs, cash_now=cash_now, qty_now=qty_now, now_ts=now_ts)
        key = st.get("mae")
        key = math.inf if key is None else key
        if best is None or key < best[2]:
            best = (lag, st, key)
    return best[0], best[1]
