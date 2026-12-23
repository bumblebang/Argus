"""밸류 매도 추적 — `argus exits`.

청산별 이익 보전율·청산 후 수익·이전 트레일 규칙이었다면의 결과를 계산해
data/value_exits_latest.{json,md} 로 남긴다. 측정 전용(매매 경로 무관).

  python scripts/value_exits.py --refresh       # 일봉 갱신(6시간 캐시) 후 계산
  python scripts/value_exits.py --root ../argus # 개발 worktree 에서 운영 데이터로
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

HIST_MAX_AGE_H = 6


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="밸류 매도 추적")
    ap.add_argument("--root", default=None, help="운영 체크아웃 경로(개발 worktree 에서 실행 시)")
    ap.add_argument("--refresh", action="store_true", help="일봉 갱신(6시간 캐시) 후 계산")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    if args.root:
        from src import paths
        paths.set_data_root(root)
    data = root / "data"

    from src.eval import value_exits as VX

    db = data / "state" / "bot.db"
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        positions = VX.load_value_positions(conn)
    finally:
        conn.close()
    bars_fn = VX.default_bars_fn(HIST_MAX_AGE_H if args.refresh else None)
    res = VX.build(positions, bars_fn)
    if not args.no_save:
        VX.save(res, data)
    print(VX.to_markdown(res))
    for ln in VX.weekly_lines(res):
        print("[요약]", ln)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
