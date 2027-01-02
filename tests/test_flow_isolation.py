"""투자 지도는 매매와 떨어져 있어야 한다 — 뇌·밸류 입력이 바뀌면 b2 비교가 무너진다."""
import ast
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = {"scripts/flow_collect.py", "scripts/alert_check.py", "scripts/db_backup.py", "src/cli/main.py",
           "src/ops_playbook.py", "src/ops_db_backup.py"}


def _imports_flow(tree: ast.AST) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, ast.Import) and any(a.name.startswith("src.flow") for a in n.names):
            return True
        if isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            if re.search(r"(^|\.)flow(\.|$)", mod) or (not mod.strip(".") or mod == "src") and any(
                    a.name == "flow" for a in n.names):
                return True
    return False


def test_trading_code_never_reads_the_flow_store():
    bad = []
    for base in ("src", "scripts"):
        for p in (ROOT / base).rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if rel.startswith("src/flow/") or rel in ALLOWED:
                continue
            text = p.read_text(encoding="utf-8")
            if _imports_flow(ast.parse(text)) or "flow.db" in text:
                bad.append(rel)
    assert bad == []


def test_board_file_is_read_by_the_dashboard_only():
    """화면용 파일이 뇌·밸류 입력으로 새어 들어가지 않는다."""
    users = {p.relative_to(ROOT).as_posix() for base in ("src", "scripts") for p in (ROOT / base).rglob("*.py")
             if "flow_board" in p.read_text(encoding="utf-8")}
    assert users == {"src/flow/board.py", "src/dashboard_map.py", "scripts/dashboard.py"}


def test_alert_check_touches_only_health():
    text = (ROOT / "scripts" / "alert_check.py").read_text(encoding="utf-8")
    assert re.findall(r"src\.flow[\w.]*", text) == ["src.flow.health"]


def test_collector_does_not_call_ai_or_orders():
    for p in (ROOT / "src" / "flow").glob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"agents|toss_client|broker\b.*import|import.*\bbroker\b|anthropic", text), p.name


def test_backup_keeps_flow_db_separately(tmp_path):
    from src import ops_db_backup as B
    for name in ("bot", "flow"):
        c = sqlite3.connect(tmp_path / f"{name}.db")
        c.execute("CREATE TABLE t(x)")
        c.commit()
        c.close()
    out = tmp_path / "bk"
    for i in range(3):
        B.run_backup(tmp_path / "bot.db", out, keep=2, now=1_800_000_000 + i * 60)
        B.run_backup(tmp_path / "flow.db", out, keep=2, now=1_800_000_000 + i * 60, prefix="flow")
    assert len(list(out.glob("bot_*.db"))) == 2 and len(list(out.glob("flow_*.db"))) == 2
    assert B.latest_backup(out).name.startswith("bot_")


def test_cli_is_off_by_default(capsys, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    import flow_collect
    from src.flow import collect as C
    monkeypatch.setattr(C, "run_jobs", lambda *a, **k: 1 / 0)
    assert flow_collect.main(["news"]) == 0 and "꺼져 있음" in capsys.readouterr().out
    assert flow_collect.main(["nope"]) == 2
