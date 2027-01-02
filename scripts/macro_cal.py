"""매크로 이벤트 캘린더 배치 → data/macro_calendar.json.

  python scripts/macro_cal.py
  python scripts/macro_cal.py --dry

run_market_state.bat 에 earnings_cal 옆 편입. 연준·한국은행 공식 페이지를 읽어 yaml 과
맞추고, focus 가 이 파일로 이벤트 렌즈를 켠다. LLM·토스 호출 없음. 하드게이트 없음.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import ROOT
from src.logging_setup import setup_logging, get_logger
from src.datasources.macro_cal import (KST, build_calendar, calendar_reasons,
                                       read_calendar, release_at)

OUT = ROOT / "data" / "macro_calendar.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="외부 조회 없이 yaml 만으로 만든다")
    args = ap.parse_args()
    setup_logging("INFO")
    log = get_logger("macro.batch")

    out = OUT
    if args.dry:
        cal = build_calendar(official_fn=None)
        # yaml 만 담은 dry 결과로 운영 매크로 캘린더를 덮지 않는다.
        from src.paths import dry_output_path
        out = dry_output_path(OUT)
    else:
        cal = build_calendar(prev=read_calendar(OUT))

    now = datetime.now(KST)
    ahead = [e for e in cal["events"] if (release_at(e["id"], e["date"]) or now) > now]
    log.info("macro_calendar: 전체 %d건, 앞으로 %d건", len(cal["events"]), len(ahead))
    for e in ahead[:4]:
        log.info("  다음: %s %s 발표(KST) %s [%s]", e["label"], e["date"], e["release_kst"],
                 e["source"])
    for r in calendar_reasons(cal, now):
        log.warning("  %s", r)

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(cal, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out)
    log.info("저장: %s", out)
    return 0


if __name__ == "__main__":
    from src.cli.legacy import warn_legacy_script
    warn_legacy_script("argus macro-cal")
    sys.exit(main())
