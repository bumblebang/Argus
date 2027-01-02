"""쟁점 찾아보기 — `argus flow 반도체`. 시장·업종·종목에서 무슨 일이 이어지고 있는지 날짜순으로 보여준다.

  argus flow                       # 시장 공통 쟁점
  argus flow 반도체                # 낱말·업종·종목 이름·코드로 찾기
  argus flow 금리 --date 2027-01-10   # 그날 봇이 알고 있던 내용
  argus flow 에코프로 --refs        # 근거 기사까지

읽기 전용. AI 호출 없음.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="쟁점 찾아보기")
    ap.add_argument("word", nargs="*", help="낱말·업종·종목 이름이나 코드(비우면 시장 공통)")
    ap.add_argument("--date", default=None, metavar="YYYY-MM-DD", help="그날 끝에 봇이 알고 있던 내용")
    ap.add_argument("--refs", action="store_true", help="근거 기사까지")
    ap.add_argument("--all", action="store_true", help="조용해진 쟁점까지")
    ap.add_argument("--db", default=None)
    args = ap.parse_args(argv)

    from src.flow import issues as I, story
    from src.flow.store import FlowStore, db_path
    db = Path(args.db) if args.db else db_path()
    if not db.is_file():
        print("[flow] 아직 수집한 적 없음")
        return 0
    at = None
    if args.date:
        at = (datetime.fromisoformat(args.date).replace(tzinfo=ZoneInfo("Asia/Seoul")) + timedelta(days=1)).timestamp()
    word = " ".join(args.word)
    with FlowStore(db, readonly=True) as st:
        names = {r["symbol"]: r["name"] for r in st.conn.execute("SELECT symbol,name FROM symbols WHERE name IS NOT NULL")}
        rows = [r for r in story.search(st, word, names, at=at)
                if (word or r["layer"] == I.COMMON) and (args.all or r["state"] in I.OPEN)]
        if not rows:
            print(f"[flow] '{word}' 에 걸리는 쟁점 없음")
        for r in rows:
            where = I.LAYER_KO[r["layer"]] + (f" {r['who']}" if r["who"] else "")
            print(f"\n[{where}] {r['title']} — {r['side']} · {r['state']} · {r['since']}부터")
            for p in r["points"]:
                print(f"  {p['date']}{'' if p['stage'] == '확정' else '(가안)'} {p['text']}")
            print(f"  지금({r['asof']}): {r['now']}")
            if args.refs:
                for x in json.loads(r["refs"]):
                    f = st.conn.execute("SELECT event_date,source,title FROM facts WHERE id=?", (int(x[1:]),)).fetchone()
                    print(f"    · {f['event_date']} {f['source']} {f['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
