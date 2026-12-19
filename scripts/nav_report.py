"""NAV 원장 리포트 (0-C) — `argus nav` / `python scripts/nav_report.py`.

  argus nav                    # 장부별 요약 + 최근 10일
  argus nav --since 2026-12-01 --days 20
  argus nav --json             # 기계용

읽기 전용(Store readonly). 지표 정의는 src/eval/nav.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _pct(v, nd=2):
    return "—" if v is None else f"{v * 100:+.{nd}f}%"


def build_report(store, *, since: str | None = None, rf_annual: float = 0.0,
                 bench: dict | None = None) -> dict:
    from src.eval import nav as N
    from src.eval.nav_recorder import DEFAULT_BENCH
    bench = {**DEFAULT_BENCH, **(bench or {})}
    rows = {b: store.nav_rows(b, since) for b in ("KR", "US")}
    out: dict = {"since": since, "rf_annual": rf_annual, "books": {}}
    for b, rs in rows.items():
        daily = N.daily_returns(rs, bench_key=bench.get(b))
        out["books"][b] = {"rows": len(rs), "first": rs[0]["date"] if rs else None,
                           "last": rs[-1]["date"] if rs else None,
                           "bench_symbol": bench.get(b),
                           "summary": N.summarize(daily, rf_annual=rf_annual),
                           "daily": daily}
    tot = N.total_krw(rows["KR"], rows["US"])
    tdaily = N.daily_returns(tot)
    out["books"]["TOTAL"] = {"rows": len(tot), "first": tot[0]["date"] if tot else None,
                             "last": tot[-1]["date"] if tot else None,
                             "summary": N.summarize(tdaily, rf_annual=rf_annual),
                             "daily": tdaily}
    return out


def format_report(rep: dict, days: int = 10) -> str:
    lines = [f"NAV 리포트 (since={rep['since'] or '전체'}, 무위험 {rep['rf_annual'] * 100:.2f}%/년)"]
    for b, info in rep["books"].items():
        s = info["summary"]
        lines.append("")
        lines.append(f"[{b}] {info['first'] or '-'} ~ {info['last'] or '-'} · 기록 {info['rows']}행 · "
                     f"수익률 {s['n_days']}일")
        if not s["n_days"]:
            lines.append("  (수익률 계산에 필요한 2행 이상이 아직 없음)")
            continue
        sharpe = "—" if s.get("sharpe") is None else f"{s['sharpe']:.2f}"
        beta = "—" if s.get("beta") is None else f"{s['beta']:.2f}"
        lines.append(f"  TWR {_pct(s['twr'])} · 최대낙폭 {_pct(s['max_drawdown'])} · "
                     f"변동성(연) {_pct(s.get('vol_annual'), 1)} · 샤프 {sharpe}")
        if s.get("bench") is not None:
            lines.append(f"  지수({info.get('bench_symbol')}) {_pct(s['bench'])} · 지수 대비 {_pct(s['excess'])}"
                         f" · 노출 매칭 초과 {_pct(s.get('exposure_matched_excess'))}"
                         f" · 평균 노출 {_pct(s.get('avg_exposure'), 0)}"
                         f" · 베타 {beta}")
        if s.get("flow_unknown_days"):
            lines.append(f"  ⚠ 흐름 미확인 {s['flow_unknown_days']}일 — 그날 입출금이 있었다면 수익률이 틀림")
        lines.append("  최근: " + " | ".join(
            f"{d['date'][5:]} {_pct(d['r'])}" for d in info["daily"][-days:]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="NAV 원장 리포트")
    ap.add_argument("--since", default=None, help="YYYY-MM-DD 이후만")
    ap.add_argument("--days", type=int, default=10, help="최근 일간 수익률 표시 개수")
    ap.add_argument("--rf", type=float, default=None, help="연 무위험수익률(소수). 기본 config nav.risk_free_annual")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from src.config import load_config
    from src.engine.store import Store
    from src.eval.nav_recorder import nav_cfg
    cfg = load_config()
    ncfg = nav_cfg(cfg.raw)
    try:
        store = Store((cfg.raw.get("run") or {}).get("db_path", "data/bot.db"), readonly=True)
    except FileNotFoundError as e:
        print(f"DB 없음: {e}")
        return 1
    rf = ncfg["risk_free_annual"] if args.rf is None else args.rf
    rep = build_report(store, since=args.since, rf_annual=rf, bench=ncfg["bench"])
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_report(rep, days=args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
