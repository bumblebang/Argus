"""claude 인증 만료 감지·사전 경보 (2026-12-01 사고 회귀).

사고: CLI 2.1.33x 가 stdout 에 "Login expired · Run /login", stderr 에 "the claude.ai login on
this machine has ended …" 를 냈는데 봇은 stderr 만 실어 인증 문구를 놓쳤다 → 뇌 모드가 ok 로
남아 '인증 만료' 즉시 경보 대신 몇 시간 뒤 일반 'LLM 정지' 로만 알렸다.
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import alert_check as ac  # noqa: E402

from src.agents import llm as L  # noqa: E402
from src.engine import brain_mode as bm  # noqa: E402

STDOUT_233 = "Login expired · Run /login to sign in again, or re-authenticate your Anthropic profile\n"
STDERR_233 = ("Warning: the claude.ai login on this machine has ended. This run uses the sign-in "
              "from ant auth login instead, and its usage is billed to the Console org. "
              "Run claude auth login to sign in again.\n")
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ── 판별 문구 ──────────────────────────────────────────────

@pytest.mark.parametrize("msg", [STDOUT_233, STDERR_233,
                                 "Failed to authenticate. API Error: 401 OAuth access token is invalid."])
def test_2_1_33x_인증문구_판별(msg):
    assert bm.is_auth_error(msg)


def test_한도문구는_인증아님():
    assert not bm.is_auth_error("You've hit your session limit · resets 5pm (Asia/Seoul)")


def test_alert_check_와_뇌모드_같은_목록():
    assert ac._AUTH_MARKERS is bm.AUTH_MARKERS


# ── CLI 오류 메시지에 stdout·stderr 둘 다 ─────────────────────

def test_cli_오류에_stdout_stderr_모두_실림(monkeypatch):
    def fake_run(*a, **k):
        return subprocess.CompletedProcess(a[0], 1, stdout=STDOUT_233, stderr=STDERR_233)
    monkeypatch.setattr(L.subprocess, "run", fake_run)
    cli = L.ClaudeCLIClient(command=sys.executable, error_dump_path=None)
    with pytest.raises(L.ClaudeCLIError) as ei:
        cli._invoke("hi", None)
    msg = str(ei.value)
    assert "Login expired" in msg and "has ended" in msg
    assert bm.is_auth_error(ei.value)


# ── 공유 실패 덤프(밸류·Athena 포함) ─────────────────────────

def _dump(tmp_path, ts, stdout=STDOUT_233, stderr=STDERR_233):
    p = tmp_path / "claude_cli_error.json"
    p.write_text(json.dumps({"ts": ts, "rc": 1, "stdout": stdout, "stderr": stderr}), encoding="utf-8")
    return p


def test_덤프_최근_인증오류(tmp_path):
    p = _dump(tmp_path, NOW - 120)
    assert ac._cli_auth_dump_recent(NOW, path=p) == NOW - 120


def test_덤프_오래되면_무시(tmp_path):
    p = _dump(tmp_path, NOW - 7200)
    assert ac._cli_auth_dump_recent(NOW, path=p) is None


def test_덤프_한도는_무시(tmp_path):
    p = _dump(tmp_path, NOW - 60, stdout="You've hit your session limit · resets 5pm", stderr="")
    assert ac._cli_auth_dump_recent(NOW, path=p) is None


def test_덤프_없으면_None(tmp_path):
    assert ac._cli_auth_dump_recent(NOW, path=tmp_path / "none.json") is None


# ── 만료 임박 사전 경보 ──────────────────────────────────────

def test_만료_멀면_조용():
    st = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": _iso(NOW + 20 * 86400)}
    assert ac.auth_expiry_reasons(st, NOW) == ([], False)


def test_만료_3일이내_사전경보():
    st = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": _iso(NOW + 2.5 * 86400)}
    reasons, expired = ac.auth_expiry_reasons(st, NOW)
    assert not expired
    assert len(reasons) == 1 and "D-2" in reasons[0]
    assert "인증" in reasons[0]          # ops_playbook·푸시 제목이 '인증'으로 묶는다
    assert "claude_login.bat" in reasons[0]


def test_만료_지남이면_만료판정():
    st = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": _iso(NOW - 60)}
    assert ac.auth_expiry_reasons(st, NOW) == ([], True)


def test_미로그인이면_만료판정():
    assert ac.auth_expiry_reasons({"loggedIn": False}, NOW) == ([], True)


def test_조회실패면_판정안함():
    assert ac.auth_expiry_reasons(None, NOW) == ([], False)


def test_장기토큰_만료일_env():
    st = {"loggedIn": True, "authMethod": "oauth_token", "loginExpiresAt": None}
    near = (datetime.fromtimestamp(NOW, timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    reasons, expired = ac.auth_expiry_reasons(st, NOW, token_expires=near)
    assert not expired and reasons and "장기 토큰" in reasons[0]
    assert ac.auth_expiry_reasons(st, NOW, token_expires=None) == ([], False)


# ── auth status 캐시 ─────────────────────────────────────────

def test_auth_status_캐시(tmp_path):
    calls = []
    out = json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                      "loginExpiresAt": _iso(NOW + 20 * 86400), "email": "x"})

    def runner():
        calls.append(1)
        return out

    cache = tmp_path / "s.json"
    st = ac._claude_auth_status(NOW, cache=cache, runner=runner)
    assert st["authMethod"] == "claude.ai" and "email" not in st   # 개인정보 미보관
    ac._claude_auth_status(NOW + 60, cache=cache, runner=runner)
    assert len(calls) == 1
    ac._claude_auth_status(NOW + ac.AUTH_STATUS_TTL_SEC + 1, cache=cache, runner=runner)
    assert len(calls) == 2


def test_auth_status_실패해도_None(tmp_path):
    def runner():
        raise OSError("boom")
    assert ac._claude_auth_status(NOW, cache=tmp_path / "s.json", runner=runner) is None


# ── bare 'claude' 가 PATH 에 없으면 앱 내장 CLI 탐색 ───────────

def test_bare_claude_PATH없으면_앱설치_탐색(tmp_path, monkeypatch):
    local = tmp_path / "Local"
    base = local / "Claude-Data" / "claude_x" / "claude-code"
    exe = base / "2.1.330" / "abc" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(L.shutil, "which", lambda c: None)
    assert L.resolve_claude_command("claude") == str(exe)
    assert L.resolve_claude_command("") == str(exe)


def test_bare_claude_PATH에_있으면_그대로(monkeypatch):
    monkeypatch.setattr(L.shutil, "which", lambda c: "/usr/bin/claude")
    assert L.resolve_claude_command("claude") == "claude"


# ── 재로그인 뒤 지난 에러 오탐 방지(#110 배포 직후 사고) ─────────

_OK = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": "2026-12-30T21:47:09.913Z"}


def test_조회가_에러보다_나중이고_정상이면_만료아님():
    assert ac.auth_expired_decision(mode="ok", status=_OK, status_expired=False,
                                    status_fetched_at=NOW, error_ts=[NOW - 2000, None]) is False


def test_에러가_조회보다_나중이면_만료():
    assert ac.auth_expired_decision(mode="ok", status=_OK, status_expired=False,
                                    status_fetched_at=NOW - 3000, error_ts=[None, NOW - 60]) is True


def test_조회실패면_에러만으로_만료():
    assert ac.auth_expired_decision(mode="ok", status=None, status_expired=False,
                                    status_fetched_at=None, error_ts=[NOW - 60, None]) is True


def test_에러없으면_정상():
    assert ac.auth_expired_decision(mode="ok", status=_OK, status_expired=False,
                                    status_fetched_at=NOW, error_ts=[None, None]) is False


def test_뇌모드_auth_needed_나_status_만료는_항상_만료():
    assert ac.auth_expired_decision(mode="auth_needed", status=_OK, status_expired=False,
                                    status_fetched_at=NOW, error_ts=[None]) is True
    assert ac.auth_expired_decision(mode="ok", status=_OK, status_expired=True,
                                    status_fetched_at=NOW, error_ts=[None]) is True


def test_뇌에러_시각_반환(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "bot.db"
    con = sqlite3.connect(db)
    con.execute("create table events(ts real, kind text, symbol text, payload text)")
    con.execute("insert into events values(?,?,?,?)", (NOW - 100, "error", None,
                json.dumps({"where": "brain", "err": "claude CLI 오류(rc=1): " + STDOUT_233})))
    con.commit(); con.close()
    monkeypatch.setattr(ac, "DB", db)
    assert ac._auth_error_last_ts(NOW) == NOW - 100
    assert ac._auth_expired_recent(NOW) is True
