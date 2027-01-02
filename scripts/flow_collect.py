"""투자 지도 수집 — `argus flow-collect`. 뉴스·공시·보고서·이익 전망·목표가·금리를 flow.db 에 쌓는다.

  argus flow-collect news              # 언론·중앙은행 피드 (ArgusFlowNews, 매시간)
  argus flow-collect daily             # 나머지 전부 (ArgusFlowDaily, 06:30·20:30)
  argus flow-collect boards            # 받아 둔 자료로 화면(지도 탭)만 다시 만들기
  argus flow-collect rates reports     # 골라서
  argus flow-collect seed              # 9월 이후 쌓인 과거 뉴스 한 번 넣기
  argus flow-collect --status          # 마지막 수집 상태와 경보 사유

AI 호출 없음. 매매 쪽 파일은 읽기만 한다. config.yaml 의 flow.enabled 가 꺼져 있으면 아무것도 하지 않는다.
종료 코드: 0 성공·꺼짐 / 1 실패한 작업 있음 / 2 잘못된 작업 이름.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def status(db: Path, raw: dict) -> int:
    from src.flow.health import JOB_KO, health_reasons
    from src.flow.store import FlowStore
    if not db.is_file():
        print(f"[flow] 아직 수집한 적 없음({db})")
        return 0
    with FlowStore(db, readonly=True) as st:
        for r in st.conn.execute(
                "SELECT * FROM runs WHERE id IN (SELECT max(id) FROM runs GROUP BY job) ORDER BY job"):
            when = datetime.fromtimestamp(r["started_at"]).strftime("%m-%d %H:%M")
            print(f"{'정상' if r['ok'] else '실패'} {when} {JOB_KO.get(r['job'], r['job'])}"
                  f" · 확인 {r['seen']:,} · 새로 {r['added']:,}")
        for t in ("facts", "estimates", "targets", "series"):
            print(f"  {t}: {st.conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]:,}줄")
    for reason in health_reasons(raw, time.time(), db=db):
        print("경보:", reason)
    return 0


def notify(text: str | None, pending: Path) -> bool:
    """새 경고를 휴대폰으로 보낸다(운영 경보와 같은 ntfy 통로). 못 보내면 다음 회차에 함께 보낸다."""
    try:
        waiting = pending.read_text(encoding="utf-8")
    except OSError:
        waiting = ""
    body = "\n\n".join(x for x in (waiting.strip(), (text or "").strip()) if x)
    if not body:
        return True
    from scripts.alert_check import _push
    if _push("Argus 투자 지도", body):
        pending.unlink(missing_ok=True)
        return True
    pending.write_text(body, encoding="utf-8")
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="투자 지도 수집")
    ap.add_argument("jobs", nargs="*", help="news·symbols·outlook·outlook_kr·rates·reports·history·links·boards·seed·daily")
    ap.add_argument("--status", action="store_true", help="수집하지 않고 상태만 출력")
    ap.add_argument("--force", action="store_true", help="오늘 이미 받은 하루 한 번짜리도 다시")
    ap.add_argument("--data", default=None, help="대상 목록을 읽을 data 폴더(개발 worktree 용)")
    ap.add_argument("--db", default=None, help="저장할 DB(기본 data/state/flow.db)")
    args = ap.parse_args(argv)

    from src.config import load_config
    from src.flow import collect as C
    from src.flow.health import flow_enabled
    from src.flow.http import Http
    from src.flow.store import db_path
    from src.logging_setup import setup_logging
    from src.paths import data_root

    try:
        raw = load_config().raw
    except Exception:                            # config.yaml 이 없는 개발 환경
        raw = {}
    db = Path(args.db) if args.db else db_path()
    if args.status:
        return status(db, raw)
    names = [j for a in (args.jobs or ["daily"]) for j in (C.DAILY if a == "daily" else (a,))]
    if bad := [n for n in names if n not in C.JOBS]:
        print(f"[flow] 모르는 작업: {', '.join(bad)}", file=sys.stderr)
        return 2
    if not flow_enabled(raw) and not args.db:
        print("[flow] 꺼져 있음(config.yaml flow.enabled)")
        return 0
    setup_logging("INFO", log_file="flow.log")
    ctx = C.Ctx(data_dir=Path(args.data) if args.data else data_root() / "data", db=db, http=Http(),
                feeds=(raw.get("flow") or {}).get("news_feeds"))
    res = C.run_jobs(dict.fromkeys(names), ctx, force=args.force)
    if (b := res.get("boards")) and not args.db:
        notify(b.detail.get("message"), db.with_name("flow_notify_pending.txt"))
    print(json.dumps({n: None if r is None else {"ok": r.ok, "seen": r.seen, "added": r.added}
                      for n, r in res.items()}, ensure_ascii=False))
    return 1 if any(r is not None and not r.ok for r in res.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
