"""0-D 슬리브(트랙) 기여 — 밸류·뇌·close_scan·기타가 NAV 변화에 각각 얼마나 기여했나.

입력은 NAV 백필과 같다(거래 효과 + 일봉 종가 + 현재 실계좌). 종목 보유를 그 시점에 열려 있던
포지션의 전략으로 슬리브에 귀속한다.

  일별 슬리브 손익 = Σ_종목∈슬리브 (평가액_D − 평가액_D-1) + 그날 매매 현금(매도 +, 매수 −)
  대사: Σ슬리브 + income(배당+이자−수수료) + residual = (equity_D − equity_D-1) − 외부흐름

residual 은 비교 대상 equity(라이브 nav_daily 등)와 복원값의 차이 — 측정 버그 탐지용.
"""
from __future__ import annotations

import json
from bisect import bisect_right

from . import nav_backfill as B

SLEEVES = ("value", "brain", "close_scan", "other")
SLACK_S = 86400.0   # 매매 추정 시각(정오)과 포지션 opened_at 의 어긋남 허용


def sleeve_of(strategy: str | None, meta: dict | str | None) -> str:
    """funnel.cash_utilization 과 같은 규칙: value > close_scan > 뇌(전략 있음) > 기타."""
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    meta = meta or {}
    if strategy == "value" or meta.get("source") == "value":
        return "value"
    if meta.get("horizon") == "close_scan":
        return "close_scan"
    src = str(meta.get("source") or "")
    if not strategy or src.startswith("reconcile") or src == "manual":
        return "other"
    return "brain"


class SleeveMap:
    """(종목, 시각) → 슬리브. 그 시각(+여유) 이전에 열린 가장 최근 포지션의 슬리브."""

    def __init__(self, positions: list[dict], slack: float = SLACK_S):
        self.slack = slack
        self._by: dict[str, tuple[list[float], list[str]]] = {}
        tmp: dict[str, list[tuple[float, str]]] = {}
        for p in positions or []:
            if p.get("opened_at") is None or not p.get("symbol"):
                continue
            tmp.setdefault(str(p["symbol"]), []).append(
                (float(p["opened_at"]), sleeve_of(p.get("strategy"), p.get("meta"))))
        for s, lst in tmp.items():
            lst.sort()
            self._by[s] = ([x[0] for x in lst], [x[1] for x in lst])

    def at(self, symbol: str, ts: float) -> str:
        got = self._by.get(str(symbol))
        if not got:
            return "other"
        opens, sl = got
        i = bisect_right(opens, ts + self.slack) - 1
        return sl[i] if i >= 0 else "other"


def sleeve_daily(book: str, dates: list[str], effs: list[dict], *, cash_now: float,
                 qty_now: dict, now_ts: float, closes: dict, smap: SleeveMap,
                 equity: dict | None = None, flows: dict | None = None,
                 source: str = "backfill") -> list[dict]:
    """거래일 목록 → sleeve_daily 행. 첫날은 기준일(슬리브 행만, 손익 0·원가=그날 평가액).

    equity/flows: {date: 값} — 대사 기준(없으면 복원 equity 로 대사 → residual≈0).
    """
    dates = sorted(dates)
    if not dates:
        return []
    t0 = B.record_ts(book, dates[0])
    cash, qty = B.state_at(t0, effs, cash_now, qty_now, now_ts)
    px = {s: B._close_on(closes.get(s), dates[0]) for s in qty}
    cost = {s: q * (px[s] or 0.0) for s, q in qty.items() if q > 0}
    prev_mv = {s: q * (px[s] or 0.0) for s, q in qty.items() if q > 0}
    prev_sl = {s: smap.at(s, t0) for s in qty}
    prev_eq = cash + sum(prev_mv.values())
    if equity and dates[0] in equity:
        prev_eq = equity[dates[0]]
    prev_t = t0
    rows = []
    for sl in SLEEVES:      # 기준일: 손익 0, 원가=평가액 (다음날 노출·기여 계산의 전일 값)
        syms = [s for s in prev_mv if prev_sl.get(s, "other") == sl]
        rows.append({"date": dates[0], "book": book, "sleeve": sl, "pnl": 0.0, "realized": 0.0,
                     "cost_basis": sum(cost.get(s, 0.0) for s in syms),
                     "mv": sum(prev_mv[s] for s in syms), "n": len(syms),
                     "source": source, "created_at": t0})
    for d in dates[1:]:
        t = B.record_ts(book, d)
        pnl = {s: 0.0 for s in SLEEVES}
        realized = {s: 0.0 for s in SLEEVES}
        income = 0.0
        flow = 0.0
        for e in effs:
            if not (prev_t < e["ts"] <= t):
                continue
            income += e["dividend"] + e["interest"] - e["fee"]
            flow += e["flow"]
            cash += e["cash"]
            for s, dq in e["qty"].items():
                sl = smap.at(s, e["ts"])
                if e["type"] in B.TRADES:
                    pnl[sl] += e["cash"]
                before = qty.get(s, 0.0)
                if dq > 0:
                    cost[s] = cost.get(s, 0.0) + (-e["cash"] if e["type"] in B.TRADES else 0.0)
                elif before > 1e-9:
                    frac = min(1.0, -dq / before)
                    c_out = cost.get(s, 0.0) * frac
                    cost[s] = cost.get(s, 0.0) - c_out
                    if e["type"] in B.TRADES:
                        realized[sl] += e["cash"] - c_out
                qty[s] = before + dq
                if abs(qty[s]) <= 1e-9:
                    qty.pop(s)
                    cost.pop(s, None)
        mv = {}
        cur_sl = {}
        for s, q in qty.items():
            if q <= 0:
                continue
            p = B._close_on(closes.get(s), d)
            mv[s] = q * (p or 0.0)
            cur_sl[s] = smap.at(s, t)
        for s, v in mv.items():
            pnl[cur_sl[s]] += v
        for s, v in prev_mv.items():
            pnl[prev_sl.get(s, "other")] -= v
        eq = cash + sum(mv.values())
        if equity and d in equity:
            eq = equity[d]
        if flows and d in flows and flows[d] is not None:
            flow = flows[d]
        residual = (eq - prev_eq - flow) - sum(pnl.values()) - income
        for sl in SLEEVES:
            syms = [s for s in mv if cur_sl[s] == sl]
            rows.append({"date": d, "book": book, "sleeve": sl, "pnl": pnl[sl],
                         "realized": realized[sl],
                         "cost_basis": sum(cost.get(s, 0.0) for s in syms),
                         "mv": sum(mv[s] for s in syms), "n": len(syms),
                         "source": source, "created_at": t})
        rows.append({"date": d, "book": book, "sleeve": "income", "pnl": income, "realized": None,
                     "cost_basis": None, "mv": None, "n": None, "source": source, "created_at": t})
        rows.append({"date": d, "book": book, "sleeve": "residual", "pnl": residual,
                     "realized": None, "cost_basis": None, "mv": None, "n": None,
                     "source": source, "created_at": t})
        prev_mv, prev_sl, prev_eq, prev_t = mv, cur_sl, eq, t
    return rows


def summarize(rows: list[dict], *, equity: dict | None = None,
              bench_ret: dict | None = None) -> dict:
    """슬리브별 누적 기여·실현·평균 투입 원가·원가 대비 수익률·노출 매칭 초과 기여.

    equity: {date: 그날 equity} (기여 %p 분모 = 전일 equity), bench_ret: {date: 지수 일수익률}.
    노출 매칭 초과 기여 = Σ_d (pnl_d / E_{d-1} − (mv_{d-1} / E_{d-1}) × 지수_d).
    """
    dates = sorted({r["date"] for r in rows})
    by = {}
    for r in rows:
        by.setdefault(r["sleeve"], {})[r["date"]] = r
    out = {}
    for sl, per in by.items():
        pnl = sum((per[d]["pnl"] or 0.0) for d in per)
        entry = {"pnl": pnl}
        if sl in SLEEVES:
            cb = [(per[d]["cost_basis"] or 0.0) for d in dates if d in per]
            avg_cb = sum(cb) / len(cb) if cb else 0.0
            entry.update({
                "realized": sum((per[d]["realized"] or 0.0) for d in per),
                "avg_cost_basis": avg_cb,
                "return_on_capital": (pnl / avg_cb) if avg_cb > 0 else None,
                "days_held": sum(1 for d in per if (per[d]["n"] or 0) > 0),
            })
        if equity:
            # 전일 = equity 가 있는 직전 날짜(첫 손익일의 전일은 행이 없는 기준일)
            eq_dates = sorted(equity)
            contrib, excess = 0.0, 0.0
            for d in dates:
                i = bisect_right(eq_dates, d) - 1
                if eq_dates and i >= 0 and eq_dates[i] == d:
                    i -= 1
                prev = eq_dates[i] if i >= 0 else None
                if prev is None or not equity[prev] or d not in per:
                    continue
                e_prev = equity[prev]
                c = (per[d]["pnl"] or 0.0) / e_prev
                contrib += c
                if sl in SLEEVES and bench_ret and bench_ret.get(d) is not None:
                    mv_prev = (per.get(prev) or {}).get("mv") or 0.0
                    excess += c - (mv_prev / e_prev) * bench_ret[d]
            entry["contrib"] = contrib
            if sl in SLEEVES and bench_ret:
                entry["exposure_matched_excess"] = excess
        out[sl] = entry
    res = [abs(r["pnl"] or 0.0) for r in rows if r["sleeve"] == "residual"]
    out["_check"] = {"days": len(dates), "max_abs_residual": max(res) if res else 0.0}
    return out
