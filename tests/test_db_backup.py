"""bot.db 온라인 백업·신선도 경보(argus db-backup / alert_check B6)와 doctor claude 탐색."""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from src import ops_db_backup as B  # noqa: E402


def _make_db(p: Path, rows: int = 3) -> Path:
    con = sqlite3.connect(p)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT)")
    con.executemany("INSERT INTO events (kind) VALUES (?)", [("k",)] * rows)
    con.commit()
    con.close()
    return p


def test_backup_cfg_defaults_and_disabled():
    assert B.backup_cfg({})["dir"] is None
    c = B.backup_cfg({"db_backup": {"dir": "D:\\x", "keep": 3, "max_age_hours": 12}})
    assert c["dir"] == Path("D:\\x") and c["keep"] == 3 and c["max_age_hours"] == 12.0
    c = B.backup_cfg({"db_backup": {"dir": "  "}})
    assert c["dir"] is None and c["keep"] == B.DEFAULT_KEEP


def test_run_backup_copies_rows_and_leaves_no_part(tmp_path):
    db = _make_db(tmp_path / "bot.db", rows=5)
    # 데몬처럼 열린 쓰기 연결이 있어도 일관된 스냅샷
    live = sqlite3.connect(db)
    live.execute("INSERT INTO events (kind) VALUES ('live')")
    live.commit()
    res = B.run_backup(db, tmp_path / "bk", keep=14, now=time.mktime((2026, 12, 22, 4, 10, 0, 0, 0, -1)))
    live.close()
    assert res["ok"] and res["integrity"] == "ok"
    dest = Path(res["dest"])
    assert dest.name == "bot_20261222_0410.db"
    n = sqlite3.connect(dest).execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert n == 6
    assert sorted(p.name for p in (tmp_path / "bk").iterdir()) == ["bot_20261222_0410.db"]   # 부속 파일 없음
    assert sqlite3.connect(dest).execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_prune_cleans_orphan_sidecars(tmp_path):
    d = tmp_path / "bk"
    d.mkdir()
    (d / "bot_20261221_2323.db").write_bytes(b"x")
    for n in ("bot_20261221_2323.db-shm", "bot_20261221_2323.db-wal",
              "bot_20261222_0004.db.part-shm", "bot_20261222_0004.db.part-wal",
              "bot_20261222_0005.db.part", "bot_20261201_0410.db-wal"):
        (d / n).write_bytes(b"")
    B.prune(d, 14)
    # 본 파일이 있는 -shm/-wal 은 열린 연결일 수 있어 남기고, .part 잔재·고아 부속만 지운다
    assert sorted(p.name for p in d.iterdir()) == [
        "bot_20261221_2323.db", "bot_20261221_2323.db-shm", "bot_20261221_2323.db-wal"]


def test_prune_keeps_latest_n(tmp_path):
    d = tmp_path / "bk"
    d.mkdir()
    for s in ("20261218_0410", "20261219_0410", "20261220_0410", "20261221_0410"):
        (d / f"bot_{s}.db").write_bytes(b"x")
    (d / "other.txt").write_text("keep")
    removed = B.prune(d, 2)
    assert removed == ["bot_20261218_0410.db", "bot_20261219_0410.db"]
    assert sorted(p.name for p in d.iterdir()) == ["bot_20261220_0410.db", "bot_20261221_0410.db", "other.txt"]
    assert B.prune(d, 0) == []


def test_run_backup_missing_db_raises(tmp_path):
    import pytest
    with pytest.raises(FileNotFoundError):
        B.run_backup(tmp_path / "nope.db", tmp_path / "bk")


def test_freshness_reasons(tmp_path):
    now = time.time()
    assert B.freshness_reasons({"dir": None}, now) == []
    d = tmp_path / "bk"
    cfg = {"dir": d, "max_age_hours": 36}
    r = B.freshness_reasons(cfg, now)
    assert len(r) == 1 and "DB 백업 없음" in r[0]
    f = d / "bot_20261221_0410.db"
    d.mkdir()
    f.write_bytes(b"x")
    os.utime(f, (now - 3600, now - 3600))
    assert B.freshness_reasons(cfg, now) == []
    os.utime(f, (now - 40 * 3600, now - 40 * 3600))
    r1 = B.freshness_reasons(cfg, now)
    r2 = B.freshness_reasons(cfg, now + 300)          # 5분 뒤 재점검
    assert len(r1) == 1 and "bot_20261221_0410.db" in r1[0]
    assert r1 == r2                                   # 사유 불변 → 푸시 중복 없음


def test_cli_main_backup_and_check(tmp_path, monkeypatch, capsys):
    import db_backup as S
    db = _make_db(tmp_path / "bot.db")
    bk = tmp_path / "bk"
    assert S.main(["--db", str(db), "--dest", str(bk), "--keep", "5"]) == 0
    assert len(list(bk.glob("bot_*.db"))) == 1
    assert S.main(["--dest", str(bk), "--check"]) == 0
    monkeypatch.setattr("src.config.load_config", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no cfg")))
    assert S.main(["--db", str(db)]) == 2              # 폴더 미설정


def test_cli_registered():
    from src.cli.main import _COMMANDS
    assert _COMMANDS["db-backup"] == "db_backup.py"
    assert (ROOT / "scripts" / "db_backup.py").is_file()


def test_alert_check_backup_reasons_swallow_errors(tmp_path):
    import alert_check as A
    assert A._db_backup_reasons(time.time(), None) == []
    assert A._db_backup_reasons(time.time(), {"db_backup": {"dir": str(tmp_path / "none")}})[0].startswith("DB 백업 없음")
    assert A._db_backup_reasons(time.time(), {"db_backup": {"keep": "bad"}}) == []


def test_doctor_find_claude_uses_llm_resolver(tmp_path, monkeypatch):
    import doctor as doc
    exe = tmp_path / "claude-code" / "2.1.400" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    # PATH 에 없어도 앱 내장 exe 를 찾으면 OK (뇌와 같은 규칙)
    monkeypatch.setattr("src.agents.llm.resolve_claude_command", lambda c: str(exe))
    assert doc.find_claude("claude") == str(exe)
    monkeypatch.setattr("src.agents.llm.resolve_claude_command", lambda c: "claude")
    monkeypatch.setattr(doc.shutil, "which", lambda n: None)
    assert doc.find_claude("claude") is None
    monkeypatch.setattr(doc.shutil, "which", lambda n: "C:/bin/claude.exe")
    assert doc.find_claude("claude") == "C:/bin/claude.exe"
    monkeypatch.setattr("src.agents.llm.resolve_claude_command", lambda c: str(tmp_path / "gone.exe"))
    assert doc.find_claude(str(tmp_path / "gone.exe")) is None
