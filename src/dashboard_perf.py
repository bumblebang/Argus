"""0-F 성과 데이터 조립 — 대시보드 성과 카드·주간 리포트가 같은 숫자를 쓰게 한 곳에서 계산.

입력: nav_daily(0-C) · sleeve_daily(0-D) · data/signal_registry_latest.json(0-E). 읽기 전용.
계좌 수치라 공개 페이지(public_page)에는 싣지 않는다.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .eval import plain
from .eval import nav as N
from .eval import sleeves as S
from .eval.nav_recorder import DEFAULT_BENCH

BOOKS = ("KR", "US", "TOTAL")
CCY = {"KR": "KRW", "US": "USD", "TOTAL": "KRW"}


def _compound(rs) -> float | None:
    rs = [r for r in rs if r is not None]
    if not rs:
        return None
    acc = 1.0
    for r in rs:
        acc *= 1.0 + r
    return acc - 1.0


def _window(daily: list[dict], last: str | None, days: int) -> dict:
    """마지막 기록일 기준 최근 days 캘린더일 — 계좌·지수 누적 수익."""
    if not last or not daily:
        return {"twr": None, "bench": None, "n": 0}
    cut = (date.fromisoformat(last) - timedelta(days=days)).isoformat()
    w = [d for d in daily if d["date"] > cut]
    b = [d.get("bench_r") for d in w]
    return {"twr": _compound(d["r"] for d in w),
            "bench": _compound(b) if w and all(x is not None for x in b) else None,
            "n": len(w)}


def _curve(daily: list[dict], max_points: int = 120) -> list[dict]:
    """누적 지수(시작=0%) — 계좌·지수. 점이 많으면 균등 솎아냄(마지막 점 유지)."""
    acc, bacc, out = 1.0, 1.0, []
    for d in daily:
        acc *= 1.0 + d["r"]
        if d.get("bench_r") is not None:
            bacc *= 1.0 + d["bench_r"]
        out.append({"date": d["date"], "twr": acc - 1.0,
                    "bench": (bacc - 1.0) if d.get("bench_r") is not None or bacc != 1.0 else None})
    if len(out) > max_points:
        step = len(out) / max_points
        out = [out[int(i * step)] for i in range(max_points - 1)] + [out[-1]]
    return out


def nav_overview(store, *, rf_annual: float = 0.0, bench: dict | None = None,
                 since: str | None = None) -> dict:
    bench = {**DEFAULT_BENCH, **(bench or {})}
    rows = {b: store.nav_rows(b, since) for b in ("KR", "US")}
    rows["TOTAL"] = N.total_krw(rows["KR"], rows["US"])
    out: dict[str, Any] = {}
    for b in BOOKS:
        rs = rows[b]
        daily = N.daily_returns(rs, bench_key=bench.get(b))
        last = rs[-1]["date"] if rs else None
        out[b] = {"first": rs[0]["date"] if rs else None, "last": last,
                  "bench_symbol": bench.get(b), "ccy": CCY[b],
                  "equity": N._num(rs[-1].get("equity")) if rs else None,
                  "exposure": N._num(rs[-1].get("gross_exposure")) if rs else None,
                  "sources": sorted({r.get("source") for r in rs if r.get("source")}),
                  "summary": N.summarize(daily, rf_annual=rf_annual),
                  "w1": _window(daily, last, 7), "m1": _window(daily, last, 30),
                  "curve": _curve(daily), "daily": daily}
    return out


def sleeve_overview(store, nav: dict, *, since: str | None = None,
                    recent_days: int | None = None) -> dict:
    """장부별 슬리브 요약. recent_days 를 주면 마지막 기록일 기준 그 기간만."""
    out = {}
    for b in ("KR", "US"):
        rows = store.sleeve_rows(b, since)
        if recent_days and rows:
            last = max(r["date"] for r in rows)
            cut = (date.fromisoformat(last) - timedelta(days=recent_days)).isoformat()
            rows = [r for r in rows if r["date"] > cut]     # nav _window 과 같은 경계
        if not rows:
            out[b] = {}
            continue
        eq = {r["date"]: N._num(r.get("equity")) for r in store.nav_rows(b, since)}
        eq = {d: v for d, v in eq.items() if v}
        bret = {d["date"]: d.get("bench_r") for d in (nav.get(b) or {}).get("daily") or []}
        s = S.summarize(rows, equity=eq, bench_ret=bret)
        s["_range"] = [min(r["date"] for r in rows), max(r["date"] for r in rows)]
        out[b] = s
    return out


def signal_overview(data_dir: Path | str) -> dict:
    p = Path(data_dir) / "signal_registry_latest.json"
    if not p.is_file():
        return {"asof": None, "rows": []}
    try:
        res = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {"asof": None, "rows": []}
    rows = []
    for sid, s in (res.get("signals") or {}).items():
        if not s.get("markets"):
            rows.append({"id": sid, "market": "—", "name": "—", "status": "no_data",
                         "error": s.get("error"), "note": s.get("note")})
        for mkt, comps in (s.get("markets") or {}).items():
            for c in comps:
                rows.append({"id": sid, "market": mkt, "name": c.get("name"),
                             "status": c.get("status"), "spread_pp": c.get("spread_pp"),
                             "ci95": c.get("ci95"), "n_treat": c.get("n_treat"),
                             "n_base": c.get("n_base"), "ic": c.get("ic"),
                             "recent60": (c.get("recent60") or {}).get("spread_pp"),
                             "note": s.get("note")})
    return {"asof": res.get("asof"), "today": res.get("today"), "rows": rows}


def gather_perf(store, data_dir: Path | str, cfg_raw: dict | None = None) -> dict:
    from .eval.nav_recorder import nav_cfg

    ncfg = nav_cfg(cfg_raw)
    nav = nav_overview(store, rf_annual=ncfg["risk_free_annual"], bench=ncfg["bench"])
    return {"nav": nav,
            "sleeves": sleeve_overview(store, nav),
            "sleeves_m1": sleeve_overview(store, nav, recent_days=30),
            "signals": signal_overview(data_dir)}


# ---------------------------------------------------------------- 주간 리포트

SLEEVE_KO = {"value": "밸류", "brain": "뇌", "close_scan": "close_scan", "other": "기타",
             "income": "배당·이자", "residual": "잔차"}
STATUS_KO = {"effective": "유효", "harmful": "역효과", "inconclusive": "판단 보류",
             "no_data": "데이터 없음"}


def _pct(v, nd: int = 2) -> str:
    return "—" if v is None else f"{v * 100:+.{nd}f}%"


def weekly_report(store, data_dir: Path | str, cfg_raw: dict | None = None, *,
                  prev_signals: dict | None = None) -> tuple[str, list[str]]:
    """(마크다운, ntfy 요약 줄). prev_signals = 지난주 signal_overview 결과(상태 변화 비교)."""
    perf = gather_perf(store, data_dir, cfg_raw)
    nav = perf["nav"]
    sl_w = sleeve_overview(store, nav, recent_days=7)
    md = [f"# 주간 리포트 — {nav['TOTAL']['last'] or nav['KR']['last'] or '-'}", ""]
    md += ["## 수익률", "", "| 장부 | 1주 | 지수 1주 | 1개월 | 누적 TWR | 지수 누적 | 노출 매칭 초과 | 최대낙폭 |",
           "|---|---|---|---|---|---|---|---|"]
    for b in BOOKS:
        x = nav[b]
        s = x["summary"]
        md.append(f"| {b} | {_pct(x['w1']['twr'])} | {_pct(x['w1']['bench'])} | {_pct(x['m1']['twr'])} | "
                  f"{_pct(s.get('twr'))} | {_pct(s.get('bench'))} | "
                  f"{_pct(s.get('exposure_matched_excess'))} | {_pct(s.get('max_drawdown'))} |")
    md += ["", "## 슬리브 기여 (이번 주 · 누적, 전일 equity 대비 %p)", "",
           "| 장부 | 슬리브 | 이번 주 | 누적 | 누적 노출 매칭 초과 |", "|---|---|---|---|---|"]
    best_worst = []
    for b in ("KR", "US"):
        cum = perf["sleeves"].get(b) or {}
        w = sl_w.get(b) or {}
        for sl in (*S.SLEEVES, "income"):
            if sl not in cum and sl not in w:
                continue
            wc = (w.get(sl) or {}).get("contrib")
            md.append(f"| {b} | {SLEEVE_KO[sl]} | {_pct(wc)} | {_pct((cum.get(sl) or {}).get('contrib'))} | "
                      f"{_pct((cum.get(sl) or {}).get('exposure_matched_excess'))} |")
            if sl in S.SLEEVES and wc is not None:
                best_worst.append((wc, b, sl))
        if w.get("_check", {}).get("max_abs_residual", 0) > 0.01:
            md.append(f"| {b} | (대사 잔차 최대) | {w['_check']['max_abs_residual']:,.2f} | | |")
    sig = perf["signals"]
    changes, plain_changes = [], []
    if prev_signals:
        prev = {(r["id"], r["market"], r["name"]): r.get("status") for r in prev_signals.get("rows") or []}
        for r in sig["rows"]:
            p = prev.get((r["id"], r["market"], r["name"]))
            if p and p != r.get("status"):
                changes.append(f"{r['id']} [{r['market']}] {r['name']}: "
                               f"{STATUS_KO.get(p, p)} → {STATUS_KO.get(r['status'], r['status'])}")
                plain_changes.append(plain.signal_change(r["id"], r["market"], r["name"],
                                                         p, r["status"]))
    md += ["", f"## 신호 상태 (레지스트리 {sig.get('today') or '-'})", ""]
    eff = [r for r in sig["rows"] if r.get("status") == "effective"]
    harm = [r for r in sig["rows"] if r.get("status") == "harmful"]
    md.append(f"유효 {len(eff)} · 역효과 {len(harm)} · 전체 {len(sig['rows'])}")
    for r in eff + harm:
        ci = r.get("ci95")
        md.append(f"- {STATUS_KO[r['status']]}: {r['id']} [{r['market']}] {r['name']} "
                  f"{r.get('spread_pp'):+.2f}%p" + (f" [{ci[0]:+.2f}, {ci[1]:+.2f}]" if ci else ""))
    md.append("")
    md.append("이번 주 상태 변화: " + ("; ".join(changes) if changes else "없음"))
    md += ["", "측정 전용 — 매매 경로 미연결. 계좌 수치이므로 공개 금지."]

    t = nav["TOTAL"]
    total = t["w1"]["twr"]
    lines = ["이번 주 수익률 " + ("데이터 없음" if total is None else f"{total * 100:+.1f}%")]
    lines += [f"{plain.market(b)} {plain.vs_index(nav[b]['w1']['twr'], nav[b]['w1']['bench'])}"
              for b in ("KR", "US")]
    if best_worst:
        best_worst.sort()
        lo, hi = best_worst[0], best_worst[-1]

        def _who(x) -> str:
            return f"{plain.market(x[1])} {SLEEVE_KO[x[2]]} {x[0] * 100:+.1f}%p"
        lines.append(f"가장 보탬 된 매매: {_who(hi)}"
                     + (f" · 가장 부진: {_who(lo)}" if len(best_worst) > 1 else ""))
    else:
        lines.append("매매별 기여: 데이터 없음")
    if plain_changes:
        lines.append(f"판단 성적 변화 {len(plain_changes)}건")
        lines += [f"- {c}" for c in plain_changes[:2]]
        if len(plain_changes) > 2:
            lines.append(f"- 외 {len(plain_changes) - 2}건")
    else:
        lines.append(f"판단 성적: 지난주와 같음 (도움 됨 {len(eff)} · 역효과 {len(harm)})")
    return "\n".join(md) + "\n", lines
