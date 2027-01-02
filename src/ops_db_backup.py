"""bot.db 일일 온라인 백업 + 신선도 점검 — `argus db-backup` · alert_check.

0-A(12-21) 이전으로 OneDrive 동기화가 사라져 이 백업이 bot.db 의 유일한 외부 사본이다.
- 백업: sqlite3 backup API(데몬 가동 중에도 일관된 스냅샷) → `<dir>/bot_YYYYmmdd_HHMM.db`
  → integrity_check → 최신 keep 개만 남김.
- 점검: 최신 백업이 max_age_hours 보다 오래됐거나 없으면 경보 사유 1줄(alert_check).
  사유 문자열은 최신 백업 파일명만 담아 5분 주기마다 바뀌지 않게 한다(푸시 중복 방지).

설정(config.yaml, 없으면 백업 대상 없음 = 점검도 끔):
  db_backup:
    dir: "D:\\argus-archive\\db"
    keep: 14
    max_age_hours: 36
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

DEFAULT_KEEP = 14
DEFAULT_MAX_AGE_HOURS = 36.0
PATTERN = "bot_*.db"


def backup_cfg(raw: dict | None) -> dict:
    """config raw → {dir: Path|None, keep, max_age_hours}. dir 없으면 비활성."""
    c = (raw or {}).get("db_backup") or {}
    d = str(c.get("dir") or "").strip()
    return {
        "dir": Path(d) if d else None,
        "keep": int(c.get("keep") or DEFAULT_KEEP),
        "max_age_hours": float(c.get("max_age_hours") or DEFAULT_MAX_AGE_HOURS),
    }


def integrity(db: Path) -> str:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return str(con.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        con.close()


def run_backup(db: Path, dest_dir: Path, *, keep: int = DEFAULT_KEEP,
               now: float | None = None, prefix: str = "bot") -> dict:
    """온라인 백업 1회. 무결성 실패면 그 파일을 지우고 ok=False (보존분은 건드리지 않음).

    prefix 로 다른 DB(flow)도 같은 폴더에 따로 보존한다. 신선도 점검은 bot 만 본다."""
    if not db.is_file():
        raise FileNotFoundError(f"DB 없음: {db}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M", time.localtime(now if now is not None else time.time()))
    dest = dest_dir / f"{prefix}_{stamp}.db"
    tmp = dest.with_suffix(".db.part")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
        # 원본의 WAL 모드가 사본 헤더에 따라온다 → 독립 단일 파일로(읽기 점검이 -shm/-wal 부속 파일을 남기지 않게)
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()
        src.close()
    ok = integrity(tmp)
    if ok != "ok":
        tmp.unlink(missing_ok=True)
        return {"ok": False, "dest": None, "integrity": ok, "removed": []}
    tmp.replace(dest)                      # 완성본만 <prefix>_*.db 이름을 갖는다(신선도 점검 오판 방지)
    removed = prune(dest_dir, keep, prefix=prefix)
    return {"ok": True, "dest": str(dest), "bytes": dest.stat().st_size,
            "integrity": ok, "removed": removed}


def prune(dest_dir: Path, keep: int, *, prefix: str = "bot") -> list[str]:
    if keep <= 0:
        return []
    olds = sorted(dest_dir.glob(f"{prefix}_*.db"))   # 이름이 시각순(bot_YYYYmmdd_HHMM)
    removed = [p.name for p in olds[:-keep]]
    for name in removed:
        (dest_dir / name).unlink(missing_ok=True)
    # 예전 백업(0-A 임시 도구)이 남긴 부속 파일·중단된 .part 잔재 정리 — 본 파일이 없는 것만
    for side in [*dest_dir.glob(f"{prefix}_*.db-shm"), *dest_dir.glob(f"{prefix}_*.db-wal"),
                 *dest_dir.glob(f"{prefix}_*.db.part*")]:
        base = dest_dir / side.name.split(".db", 1)[0]
        if side.name.endswith((".part-shm", ".part-wal", ".part")) or not base.with_suffix(".db").is_file():
            side.unlink(missing_ok=True)
    return removed


def latest_backup(dest_dir: Path) -> Path | None:
    files = sorted(dest_dir.glob(PATTERN)) if dest_dir.is_dir() else []
    return files[-1] if files else None


def freshness_reasons(cfg: dict, now: float) -> list[str]:
    """경보 사유. 설정 없으면 []. 사유 문자열은 최신 파일이 바뀔 때만 바뀐다."""
    d = cfg.get("dir")
    if d is None:
        return []
    limit_h = float(cfg.get("max_age_hours") or DEFAULT_MAX_AGE_HOURS)
    latest = latest_backup(d)
    if latest is None:
        return [f"DB 백업 없음({d}) — ArgusBackup 작업 확인 · `argus db-backup` 수동 실행"]
    age_h = (now - latest.stat().st_mtime) / 3600.0
    if age_h > limit_h:
        return [f"DB 백업 낡음 — 최신 {latest.name} (>{limit_h:.0f}h) · ArgusBackup 작업 확인 · `argus db-backup` 수동 실행"]
    return []
