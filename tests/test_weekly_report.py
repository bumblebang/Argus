"""주간 리포트 CLI — 산출물 경로, ntfy 제목은 HTTP 헤더(latin-1)로 보낼 수 있어야 한다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import weekly_report as W  # noqa: E402
from src.eval.plain import title_header  # noqa: E402


def test_weekly_main_writes_and_push_title_is_latin1(tmp_path, monkeypatch):
    from src.engine.store import Store
    (tmp_path / "data" / "state").mkdir(parents=True)
    Store(tmp_path / "data" / "state" / "bot.db")
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    sent = []
    monkeypatch.setattr(W, "_push", lambda title, msg, cfg: sent.append((title, msg)) or True)
    assert W.main(["--root", str(tmp_path)]) == 0
    assert (tmp_path / "data" / "weekly_report.md").is_file()
    assert list((tmp_path / "data" / "reports").glob("weekly_*.md"))
    assert (tmp_path / "data" / W.PREV_SIGNALS).is_file()
    title, msg = sent[0]
    title_header(title).encode("latin-1")         # 한글 제목이면 requests 가 전송 전에 예외
    assert len(msg.splitlines()) == 5
