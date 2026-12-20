"""0-E 신호 레지스트리 — `argus signals` / `python scripts/signal_registry.py`.

  argus signals                 # 7개 신호 채점 → data/signal_registry_latest.{json,md} + 표 출력
  argus signals --since-days 180
평일 19:00 eval_experiments 배치에서도 같이 돈다(상태 전이 시 ntfy).
--root: 다른 체크아웃(개발 worktree)에서 운영 data/ 로 돌릴 때.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="신호 레지스트리 v0")
    ap.add_argument("--since-days", type=float, default=365.0)
    ap.add_argument("--root", default=None)
    ap.add_argument("--iters", type=int, default=2000)
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT

    from src.config import load_config
    from src.engine.store import Store
    from src.eval.signals import build_and_save, to_markdown

    cfg = load_config(root / "config.yaml")
    store = Store(root / "data" / "state" / "bot.db")
    result, lines = build_and_save(store, root / "data", cfg.raw, since_days=args.since_days,
                                   iters=args.iters)
    print(to_markdown(result))
    for sid, s in result["signals"].items():
        if s.get("skipped"):
            print(f"  {sid}: 관측 {s.get('n_obs')} · 제외 {s['skipped']}")
    for ln in lines:
        print("[전이]", ln)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
