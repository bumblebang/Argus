"""0-F 주간 리포트 — `argus weekly` / `python scripts/weekly_report.py` (토 09:00 ArgusWeeklyReport).

  argus weekly               # data/weekly_report.md + data/reports/weekly_YYYY-MM-DD.md + ntfy 요약
  argus weekly --no-push     # 푸시 없이
직전에 run_weekly_report.bat 가 nav-backfill --sleeves --apply(슬리브 현재까지 갱신)와
signals 를 먼저 돌린다. 계좌 수치라 공개 페이지·저장소에는 싣지 않는다(data/ 는 gitignore).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

PREV_SIGNALS = "weekly_signals_prev.json"


def _push(title: str, message: str, cfg_raw: dict) -> bool:
    topic = ((os.getenv("NTFY_TOPIC") or "").strip()
             or str((cfg_raw.get("alerts") or {}).get("ntfy_topic") or "").strip())
    if not topic:
        return False
    try:
        import requests

        from src.eval.plain import title_header
        r = requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                          headers={"Title": title_header(title)}, timeout=5)
        return 200 <= int(r.status_code) < 300
    except Exception:  # noqa: BLE001
        return False


def _with_basket(md: str, lines: list[str], data: Path) -> tuple[str, list[str]]:
    """밸류 묶음 그림자 포트폴리오(value_basket_latest.json)가 있으면 리포트·푸시에 덧붙인다."""
    from src.eval import value_basket as VB

    p = data / VB.LATEST_JSON
    if not p.is_file():
        return md, lines
    try:
        res = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return md, lines
    body = VB.to_markdown(res).split("\n", 1)[-1]          # 제목 줄은 소제목으로 바꿔 붙임
    md = md + "\n\n## 밸류 묶음 그림자 포트폴리오\n" + body
    return md, lines + VB.weekly_lines(res)


def _with_brain_ab(md: str, lines: list[str], data: Path) -> tuple[str, list[str]]:
    """뇌 그림자 A/B(brain_ab_latest.json)가 있으면 리포트·푸시에 덧붙인다."""
    from src.eval import brain_ab as AB

    p = data / AB.LATEST_JSON
    if not p.is_file():
        return md, lines
    try:
        res = json.loads(p.read_text(encoding="utf-8"))
        body = AB.to_markdown(res).split("\n", 1)[-1]
        extra = AB.weekly_lines(res)
    except (ValueError, KeyError, TypeError):
        return md, lines
    return md + "\n\n## 뇌 그림자 A/B (1-B)\n" + body, lines + extra


def _with_noprog(md: str, lines: list[str], data: Path) -> tuple[str, list[str]]:
    """밸류 무진전 정리 그림자(value_noprog_latest.json)가 있으면 리포트·푸시에 덧붙인다."""
    from src.eval import value_noprog as NP

    p = data / NP.LATEST_JSON
    if not p.is_file():
        return md, lines
    try:
        res = json.loads(p.read_text(encoding="utf-8"))
        body = NP.to_markdown(res).split("\n", 1)[-1]
        extra = NP.weekly_lines(res)
    except (ValueError, KeyError, TypeError):
        return md, lines
    return md + "\n\n## 밸류 무진전 정리 그림자\n" + body, lines + extra


def _with_exits(md: str, lines: list[str], data: Path) -> tuple[str, list[str]]:
    """밸류 매도 추적(value_exits_latest.json)이 있으면 리포트·푸시에 덧붙인다."""
    from src.eval import value_exits as VX

    p = data / VX.LATEST_JSON
    if not p.is_file():
        return md, lines
    try:
        res = json.loads(p.read_text(encoding="utf-8"))
        body = VX.to_markdown(res).split("\n", 1)[-1]
        extra = VX.weekly_lines(res)
    except (ValueError, KeyError, TypeError):
        return md, lines
    return md + "\n\n## 밸류 매도 추적\n" + body, lines + extra


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="주간 리포트")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--root", default=None, help="운영 체크아웃 경로(개발 worktree 에서 실행 시)")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    data = root / "data"

    from src.config import load_config
    from src.dashboard_perf import signal_overview, weekly_report
    from src.engine.store import Store

    cfg = load_config(root / "config.yaml")
    store = Store(root / "data" / "state" / "bot.db", readonly=True)
    prev_p = data / PREV_SIGNALS
    prev = None
    if prev_p.is_file():
        try:
            prev = json.loads(prev_p.read_text(encoding="utf-8"))
        except ValueError:
            prev = None
    md, lines = weekly_report(store, data, cfg.raw, prev_signals=prev)
    n_main = len(lines)
    md, lines = _with_basket(md, lines, data)
    md, lines = _with_brain_ab(md, lines, data)
    md, lines = _with_noprog(md, lines, data)
    md, lines = _with_exits(md, lines, data)
    if len(lines) > n_main:
        lines[n_main:] = ["", "[참고용 측정 — '결론'이 뜰 때만 보면 돼요]",
                          *(f"- {ln}" for ln in lines[n_main:])]
    (data / "weekly_report.md").write_text(md, encoding="utf-8")
    arch = data / "reports"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / f"weekly_{datetime.now():%Y-%m-%d}.md").write_text(md, encoding="utf-8")
    prev_p.write_text(json.dumps(signal_overview(data), ensure_ascii=False), encoding="utf-8")
    print(md)
    for ln in lines:
        print("[ntfy]", ln)
    if not args.no_push:
        ok = _push("Argus 주간 성적표", "\n".join(lines), cfg.raw)
        print(f"푸시 {'OK' if ok else '실패/토픽없음'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
