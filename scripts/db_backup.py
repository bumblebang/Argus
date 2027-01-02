"""bot.db(+ 있으면 flow.db) 온라인 백업 — `argus db-backup` (작업 스케줄러 ArgusBackup 이 매일 04:10 호출).

  argus db-backup                       # config db_backup.dir 로 백업 + 보존 정리
  argus db-backup --dest D:\\x --keep 7  # 설정 무시하고 지정
  argus db-backup --check               # 백업 없이 최신 백업 신선도만 출력

종료 코드: 0 성공 / 1 무결성 실패·신선도 경보 / 2 설정 없음.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="bot.db 온라인 백업")
    ap.add_argument("--dest", default=None, help="백업 폴더(기본: config db_backup.dir)")
    ap.add_argument("--keep", type=int, default=None, help="보존 개수(기본: config, 없으면 14)")
    ap.add_argument("--db", default=None, help="원본 DB(기본: paths 'db')")
    ap.add_argument("--check", action="store_true", help="백업하지 않고 신선도만 점검")
    args = ap.parse_args(argv)

    from src import ops_db_backup as B
    from src import paths as P
    try:
        from src.config import load_config
        raw = load_config().raw
    except Exception:
        raw = {}
    cfg = B.backup_cfg(raw)
    if args.dest:
        cfg["dir"] = Path(args.dest)
    if args.keep is not None:
        cfg["keep"] = args.keep
    if cfg["dir"] is None:
        print("[db-backup] 백업 폴더 미설정 — config.yaml db_backup.dir 또는 --dest", file=sys.stderr)
        return 2

    if args.check:
        reasons = B.freshness_reasons(cfg, time.time())
        latest = B.latest_backup(cfg["dir"])
        print(json.dumps({"latest": str(latest) if latest else None, "reasons": reasons},
                         ensure_ascii=False))
        return 1 if reasons else 0

    db = Path(args.db) if args.db else Path(P.resolve("db", configured="data/bot.db"))
    res = B.run_backup(db, cfg["dir"], keep=cfg["keep"])
    print(json.dumps(res, ensure_ascii=False))
    ok = bool(res["ok"])
    # 투자 지도 원자료 — 국내 이익 전망은 지나간 날의 값을 다시 구할 수 없다. --db 지정 시에는 그 파일만.
    flow = Path(P.data_root()) / "data" / "state" / "flow.db"
    if not args.db and flow.is_file():
        fres = B.run_backup(flow, cfg["dir"], keep=cfg["keep"], prefix="flow")
        print(json.dumps(fres, ensure_ascii=False))
        ok = ok and bool(fres["ok"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
