"""일별 NAV 원장 계산 (0-C) — 순수 함수만. I/O 는 nav_recorder·store·scripts/nav_report.

장부(book) = 시장 통화 계좌: KR(KRW) · US(USD). 봇이 계좌 전체를 위임받아 운용하므로
장부 equity(현금+평가) 가 곧 운용 성과의 분모다.

수익률은 시간가중(TWR): r_t = (E_t − F_t) / E_{t−1} − 1.
  F_t = 외부 흐름(입금·출금·환전 입출) — 기록 시각 직전 구간(transactionTime 기준)에 발생한 것으로
  본다. 배당·이자는 수익, 외화보관수수료 등 FEE 는 비용이라 F 에 넣지 않는다(성과에 귀속).

비교 3종:
  1) 절대 TWR  2) 지수 대비 초과(TWR − 지수)  3) 노출 매칭 초과 a_t = r_t − g_{t−1}·b_t
     (g = 전일 평가/자산 = 총노출, b = 지수 일간 수익률) — "같은 현금 비중으로 지수를 들었을 때"
     대비. 현금 비중 효과를 걷어낸 순수 종목 선택 효과.
"""
from __future__ import annotations

import math
from datetime import datetime, time as dtime
from typing import Iterable
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")

# 외부 흐름: 장부 입장에서 들어오고 나가는 돈. 환전은 KR→US 이동이면 KR 유출·US 유입.
FLOW_IN = frozenset({"DEPOSIT", "EXCHANGE_IN"})
FLOW_OUT = frozenset({"WITHDRAWAL", "EXCHANGE_OUT"})
INCOME = {"DIVIDEND": "dividend", "INTEREST": "interest"}
COST = {"FEE": "fee"}
TRANSFER = frozenset({"SECURITIES_TRANSFER_IN", "SECURITIES_TRANSFER_OUT"})
# NAV 기록기가 조회하는 유형(매매는 equity 에 이미 반영 — 조회하지 않는다).
NAV_TX_TYPES = tuple(sorted(FLOW_IN | FLOW_OUT | set(INCOME) | set(COST) | TRANSFER))

# 기록 시각: KR 은 NXT 애프터마켓(20:00) 종료 뒤, US 는 정규장 마감(16:00 ET) 뒤.
KR_RECORD_AFTER = dtime(20, 10)
US_RECORD_AFTER_ET = dtime(17, 0)

TRADING_DAYS = 252


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_tx_time(s) -> float | None:
    """transactionTime(ISO, +09:00) → epoch. 미결제(null)·형식 오류는 None."""
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def classify_flows(txs: Iterable[dict], book: str, since_ts: float, until_ts: float) -> dict:
    """거래내역 → 장부 구간 (since_ts, until_ts] 의 외부 흐름·배당·이자·수수료.

    금액은 부호 없는 netAmount(없으면 amount). isCancellation 이면 방향을 뒤집는다.
    증권 입출고는 금액이 없어 흐름으로 못 잡는다 → n_transfer 로 세어 note 에 남긴다.
    """
    out = {"ext_flow": 0.0, "dividend": 0.0, "interest": 0.0, "fee": 0.0,
           "n_tx": 0, "n_transfer": 0}
    for tx in txs or []:
        if (tx.get("marketCountry") or "").upper() != book:
            continue
        if tx.get("settled") is False:
            continue
        t = parse_tx_time(tx.get("transactionTime"))
        if t is None or not (since_ts < t <= until_ts):
            continue
        typ = (tx.get("transactionType") or "").upper()
        if typ in TRANSFER:
            out["n_transfer"] += 1
            out["n_tx"] += 1
            continue
        amt = _num(tx.get("netAmount"))
        if amt is None:
            amt = _num(tx.get("amount"))
        if amt is None:
            continue
        sign = -1.0 if tx.get("isCancellation") else 1.0
        if typ in FLOW_IN:
            out["ext_flow"] += sign * amt
        elif typ in FLOW_OUT:
            out["ext_flow"] -= sign * amt
        elif typ in INCOME:
            out[INCOME[typ]] += sign * amt
        elif typ in COST:
            out[COST[typ]] += sign * amt
        else:
            continue
        out["n_tx"] += 1
    return out


def record_due(book: str, now_ts: float, holidays: dict | None = None) -> str | None:
    """지금 기록해야 할 장부 거래일(ISO) — 아직 마감 전이거나 휴장이면 None.

    KR: KST 거래일 20:10 이후 그날. US: ET 거래일 17:00 이후 그 세션일(KST 로는 다음 날 아침).
    """
    if holidays is None:
        from ..market_hours import holidays as all_holidays
        holidays = all_holidays()
    if book == "KR":
        local, after = datetime.fromtimestamp(now_ts, KST), KR_RECORD_AFTER
    elif book == "US":
        local, after = datetime.fromtimestamp(now_ts, ET), US_RECORD_AFTER_ET
    else:
        return None
    d = local.date().isoformat()
    if local.weekday() >= 5 or d in (holidays.get(book) or set()):
        return None
    return d if local.time() >= after else None


def build_nav_row(book: str, date: str, book_snap: dict, *, flows: dict | None,
                  bench: dict | None, n_positions: int | None, fx_usdkrw: float | None,
                  source: str = "live", note: str | None = None,
                  created_at: float | None = None) -> dict:
    """account_snapshot.books[book] + 흐름 → nav_daily 행."""
    equity = _num(book_snap.get("equity"))
    mv = _num(book_snap.get("mv"))
    cash = _num(book_snap.get("cash"))
    notes = [note] if note else []
    if flows is None:
        notes.append("flow_unknown")
    elif flows.get("n_transfer"):
        notes.append(f"securities_transfer×{flows['n_transfer']}")
    return {
        "date": date, "book": book, "ccy": book_snap.get("ccy") or ("KRW" if book == "KR" else "USD"),
        "equity": equity, "cash": cash, "mv": mv,
        "ext_flow": None if flows is None else round(flows["ext_flow"], 6),
        "dividend": None if flows is None else round(flows["dividend"], 6),
        "interest": None if flows is None else round(flows["interest"], 6),
        "fee": None if flows is None else round(flows["fee"], 6),
        "unrealized_pnl": _num(book_snap.get("pnl")),
        "gross_exposure": (mv / equity) if (mv is not None and equity) else None,
        "n_positions": n_positions,
        "bench": bench or None,
        "fx_usdkrw": fx_usdkrw,
        "source": source,
        "note": ";".join(notes) or None,
        "created_at": created_at,
    }


# ── 수익률 ──────────────────────────────────────────────────────
def daily_returns(rows: list[dict], bench_key: str | None = None) -> list[dict]:
    """날짜순 행 → 일간 {date, r, bench_r, exposure_prev, active}. 첫 행은 기준점이라 제외.

    E_{t−1} ≤ 0 이거나 equity 결측이면 그날은 건너뛴다(기준점만 이어 받음).
    """
    out: list[dict] = []
    rows = sorted(rows, key=lambda x: x["date"])
    prev = None
    for row in rows:
        e = _num(row.get("equity"))
        if e is None:
            continue
        if prev is not None and (_num(prev.get("equity")) or 0) > 0:
            f = _num(row.get("ext_flow")) or 0.0
            r = (e - f) / float(prev["equity"]) - 1.0
            b = None
            if bench_key:
                b0 = _num((prev.get("bench") or {}).get(bench_key))
                b1 = _num((row.get("bench") or {}).get(bench_key))
                if b0 and b1:
                    b = b1 / b0 - 1.0
            g = _num(prev.get("gross_exposure"))
            act = (r - g * b) if (b is not None and g is not None) else None
            out.append({"date": row["date"], "r": r, "bench_r": b,
                        "exposure_prev": g, "active": act,
                        "flow_unknown": row.get("ext_flow") is None})
        prev = row
    return out


def _compound(xs: Iterable[float]) -> float:
    acc = 1.0
    for x in xs:
        acc *= 1.0 + x
    return acc - 1.0


def max_drawdown(rets: Iterable[float]) -> float:
    """일간 수익률 → 최대낙폭(음수 또는 0)."""
    peak, idx, mdd = 1.0, 1.0, 0.0
    for r in rets:
        idx *= 1.0 + r
        peak = max(peak, idx)
        mdd = min(mdd, idx / peak - 1.0)
    return mdd


def summarize(daily: list[dict], *, rf_annual: float = 0.0,
              periods: int = TRADING_DAYS) -> dict:
    """daily_returns 결과 → 기간 요약. 표본이 2일 미만이면 변동성·샤프·베타는 None."""
    rs = [d["r"] for d in daily]
    n = len(rs)
    out: dict = {"n_days": n, "twr": _compound(rs) if n else None,
                 "max_drawdown": max_drawdown(rs) if n else None,
                 "flow_unknown_days": sum(1 for d in daily if d.get("flow_unknown"))}
    with_b = [d for d in daily if d.get("bench_r") is not None]
    if with_b:
        out["bench"] = _compound(d["bench_r"] for d in with_b)
        out["twr_on_bench_days"] = _compound(d["r"] for d in with_b)
        out["excess"] = out["twr_on_bench_days"] - out["bench"]
    act = [d["active"] for d in daily if d.get("active") is not None]
    out["exposure_matched_excess"] = _compound(act) if act else None
    exps = [d["exposure_prev"] for d in daily if d.get("exposure_prev") is not None]
    out["avg_exposure"] = (sum(exps) / len(exps)) if exps else None
    if n >= 2:
        mean = sum(rs) / n
        var = sum((x - mean) ** 2 for x in rs) / (n - 1)
        sd = math.sqrt(var)
        out["vol_annual"] = sd * math.sqrt(periods)
        rf_d = rf_annual / periods
        out["sharpe"] = ((mean - rf_d) / sd * math.sqrt(periods)) if sd > 0 else None
        out["rf_annual"] = rf_annual
    else:
        out["vol_annual"] = out["sharpe"] = None
    if len(with_b) >= 2:
        xs = [d["bench_r"] for d in with_b]
        ys = [d["r"] for d in with_b]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        vx = sum((x - mx) ** 2 for x in xs)
        cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        out["beta"] = (cov / vx) if vx > 0 else None
    return out


def total_krw(kr_rows: list[dict], us_rows: list[dict]) -> list[dict]:
    """KR·US 장부 → KST 날짜별 합산(KRW). KR 거래일 D 에 US 는 D 이전 마지막 세션을 짝짓는다
    (US 세션 D−1 은 KST D 아침에 끝나 KR D 마감 전에 확정).

    US 흐름은 짝지은 US 행들 사이 구간 합을 그날 환율로 환산한다. KR↔US 환전은 양쪽 흐름이
    상쇄되어 합산 수익률에 들어가지 않는다(환전 스프레드만 남음).
    """
    us = sorted((r for r in us_rows if _num(r.get("equity")) is not None), key=lambda x: x["date"])
    out: list[dict] = []
    j = -1
    for kr in sorted(kr_rows, key=lambda x: x["date"]):
        ek = _num(kr.get("equity"))
        if ek is None:
            continue
        us_flow, unknown = 0.0, kr.get("ext_flow") is None
        while j + 1 < len(us) and us[j + 1]["date"] < kr["date"]:
            j += 1
            if out:     # 첫 짝 이전 US 흐름은 기준점에 녹아 있다
                if us[j].get("ext_flow") is None:
                    unknown = True
                us_flow += _num(us[j].get("ext_flow")) or 0.0
        if j < 0:
            continue
        u = us[j]
        fx = _num(u.get("fx_usdkrw")) or _num(kr.get("fx_usdkrw"))
        if not fx:
            continue
        eu = float(u["equity"])
        mv = (_num(kr.get("mv")) or 0.0) + (_num(u.get("mv")) or 0.0) * fx
        eq = ek + eu * fx
        out.append({
            "date": kr["date"], "book": "TOTAL", "ccy": "KRW", "equity": eq, "mv": mv,
            "ext_flow": None if unknown else (_num(kr.get("ext_flow")) or 0.0) + us_flow * fx,
            "gross_exposure": mv / eq if eq else None, "fx_usdkrw": fx,
            "us_date": u["date"],
        })
    return out
