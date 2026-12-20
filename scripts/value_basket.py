"""밸류 묶음 그림자 포트폴리오 — `argus basket`.

밸류 스캔 저평가 묶음을 변형별(분산·점수·확신도·저변동성·혼합)로 매주 재구성해 굴린 결과를
data/value_basket_latest.{json,md} 로 남긴다. 측정 전용(매매 경로 무관).

  python scripts/value_basket.py --refresh      # 묶음 종목 일봉 갱신(6시간 캐시) 후 계산
  python scripts/value_basket.py --root ../argus # 개발 worktree 에서 운영 데이터로
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HIST_MAX_AGE_H = 6


def _actual_value(store, oos_start: str) -> dict:
    """실제 밸류 슬리브 자본 대비 수익 — 전체·표본 외."""
    from src.dashboard_perf import nav_overview, sleeve_overview

    out: dict = {}
    nav = nav_overview(store)
    for key, since in (("replay", None), ("oos", oos_start)):
        try:
            so = sleeve_overview(store, nav, since=since)
        except Exception:
            continue
        for mkt in ("KR", "US"):
            v = ((so.get(mkt) or {}).get("value") or {})
            out.setdefault(mkt, {})[key] = {"roc": v.get("return_on_capital"),
                                            "contrib": v.get("contrib")}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="밸류 묶음 그림자 포트폴리오")
    ap.add_argument("--root", default=None, help="운영 체크아웃 경로(개발 worktree 에서 실행 시)")
    ap.add_argument("--refresh", action="store_true", help="묶음 종목 일봉 갱신 후 계산")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    if args.root:
        from src import paths
        paths.set_data_root(root)
    data = root / "data"

    from src.engine.store import Store
    from src.eval import value_basket as VB

    history = VB.load_history(data)
    if args.refresh and history:
        from src.datasources.history import fetch_history
        from src.eval.signals import symbol_market

        syms = sorted(VB.symbols_to_refresh(history, now=time.time()))
        fail = 0
        t0 = time.time()
        for s in syms:
            try:
                fetch_history(s, range_="1y", market=symbol_market(s),
                              max_age_hours=HIST_MAX_AGE_H)
            except Exception:
                fail += 1
        print(f"일봉 갱신 {len(syms) - fail}/{len(syms)} ({time.time() - t0:.0f}s)")

    store = Store(data / "state" / "bot.db", readonly=True)
    actual = _actual_value(store, str(VB.OOS_START))
    res = VB.build(data, history=history, actual=actual)
    if not args.no_save:
        VB.save(res, data)
    print(VB.to_markdown(res))
    for ln in VB.weekly_lines(res):
        print("[요약]", ln)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
