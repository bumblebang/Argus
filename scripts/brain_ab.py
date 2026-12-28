"""뇌 도전자 비교 채점 (1-B) — `argus brain-ab`.

본선(decisions.jsonl)과 도전자(brain_ab_b.jsonl)의 같은 사이클 짝을 20일 지수 대비로 채점해
data/brain_ab_latest.{json,md} 로 남긴다. 측정 전용(매매 경로 무관).

  python scripts/brain_ab.py
  python scripts/brain_ab.py --root ../argus   # 개발 worktree 에서 운영 데이터로
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="뇌 그림자 A/B 채점")
    ap.add_argument("--root", default=None, help="운영 체크아웃 경로(개발 worktree 에서 실행 시)")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    if args.root:
        from src import paths
        paths.set_data_root(root)
    data = root / "data"

    from src import paths as P
    from src.eval import brain_ab as AB

    journal = Path(P.resolve("decisions", configured="data/decisions.jsonl"))
    res = AB.build(data, journal=journal)
    if not args.no_save:
        AB.save(res, data)
    print(AB.to_markdown(res))
    for ln in AB.weekly_lines(res):
        print("[요약]", ln)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
