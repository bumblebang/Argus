"""경보 판정 — 뇌 모드 전이 기반(슬라이딩 창 플리핑 제거)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import alert_check as ac  # noqa: E402

NOW = 1_000_000.0


def test_healthy_ok_mode():
    assert ac.evaluate(NOW, hb_age=2.0, market_open=True,
                       brain_mode="ok") == []


def test_heartbeat_missing():
    r = ac.evaluate(NOW, hb_age=None, market_open=True, brain_mode="ok")
    assert any("하트비트 없음" in x for x in r)


def test_heartbeat_stale():
    r = ac.evaluate(NOW, hb_age=400, market_open=False, brain_mode="ok")
    assert any("하트비트 끊김" in x for x in r)


def test_heartbeat_path_prefers_state_layout(tmp_path, monkeypatch):
    """레거시가 stale 여도 state/ 실파일을 본다(오탐 하트비트 끊김 방지)."""
    import time as _t
    root = tmp_path
    legacy = root / "data" / "watch.heartbeat"
    state = root / "data" / "state" / "watch.heartbeat"
    legacy.parent.mkdir(parents=True)
    state.parent.mkdir(parents=True)
    now = _t.time()
    legacy.write_text(json.dumps({"ts": now - 9999}), encoding="utf-8")
    state.write_text(json.dumps({"ts": now - 5}), encoding="utf-8")
    monkeypatch.setattr(ac._paths, "ROOT", root)
    age = ac._read_heartbeat_age(now)
    assert age is not None and age < 60


def test_sliding_window_ignored():
    """옛 20분 에러/40분 무완주는 더 이상 경보를 만들지 않는다."""
    r = ac.evaluate(NOW, hb_age=2.0, market_open=True,
                    brain_errors_recent=9, last_brain_done_age=99999,
                    brain_mode="ok")
    assert r == []
    assert not any("브레인 에러" in x for x in r)
    assert not any("무완주" in x for x in r)


def test_circuit_open_alerts_even_when_market_closed():
    """휴장이라도 회로차단은 유지 — '정상 복구' 거짓 신호 방지."""
    r = ac.evaluate(NOW, hb_age=2.0, market_open=False,
                    brain_mode="circuit_open", reset_at=NOW + 3600,
                    mode_reason="quota_no_bridge")
    assert any("회로차단" in x for x in r)


def test_bridge_mode_alert():
    r = ac.evaluate(NOW, hb_age=2.0, market_open=True,
                    brain_mode="bridge", reset_at=NOW + 3600,
                    quota_kind="weekly")
    assert any("브릿지 운용" in x for x in r)
    assert any("주간" in x for x in r)


def test_auth_mode_alert():
    r = ac.evaluate(NOW, hb_age=2.0, market_open=False,
                    brain_mode="auth_needed")
    assert any("인증 만료" in x for x in r)
    assert any("claude_login" in x for x in r)


def test_auth_expired_flag_when_mode_ok():
    r = ac.evaluate(NOW, hb_age=2.0, market_open=False,
                    brain_mode="ok", auth_expired=True)
    assert any("인증 만료" in x for x in r)


def test_mode_reasons_helper():
    assert ac.mode_reasons("ok") == []
    assert "브릿지" in ac.mode_reasons("bridge", reset_at=NOW)[0]
    assert "회로차단" in ac.mode_reasons("circuit_open", reset_at=NOW)[0]
    assert "세션" in ac.mode_reasons(
        "bridge", reset_at=NOW + 600, quota_kind="session")[0]


def test_인증에러_문구_판별(tmp_path, monkeypatch):
    import sqlite3, json as _json
    db = tmp_path / "bot.db"
    con = sqlite3.connect(db)
    con.execute("create table events(ts real, kind text, symbol text, payload text)")
    con.execute("insert into events values(?,?,?,?)",
                (NOW - 60, "error", None,
                 _json.dumps({"where": "brain",
                              "err": "API Error: Access token ... has expired"})))
    con.commit(); con.close()
    monkeypatch.setattr(ac, "DB", db)
    assert ac._auth_expired_recent(NOW) is True

    db2 = tmp_path / "bot2.db"
    con = sqlite3.connect(db2)
    con.execute("create table events(ts real, kind text, symbol text, payload text)")
    con.execute("insert into events values(?,?,?,?)",
                (NOW - 60, "error", None,
                 _json.dumps({"where": "brain", "err": "You've hit your session limit"})))
    con.commit(); con.close()
    monkeypatch.setattr(ac, "DB", db2)
    assert ac._auth_expired_recent(NOW) is False


def test_bridge_armed_true_no_disarm_reason():
    r = ac.evaluate(NOW, hb_age=2.0, market_open=True,
                    brain_mode="bridge", reset_at=NOW + 3600,
                    bridge_armed=True)
    assert any("브릿지 운용" in x for x in r)
    assert not any("미무장" in x for x in r)


def test_bridge_armed_false_adds_disarm_reason():
    r = ac.evaluate(NOW, hb_age=2.0, market_open=True,
                    brain_mode="bridge", reset_at=NOW + 3600,
                    bridge_armed=False)
    assert any("브릿지 운용" in x for x in r)
    assert any("미무장" in x for x in r)
    assert any("circuit" in x for x in r)


def test_bridge_armed_none_skips_disarm_check():
    """하위호환: bridge_armed 미전달 시 미무장 사유 없음."""
    r = ac.evaluate(NOW, hb_age=2.0, market_open=True,
                    brain_mode="bridge", reset_at=NOW + 3600)
    assert any("브릿지 운용" in x for x in r)
    assert not any("미무장" in x for x in r)


def test_actions_for_heartbeat_auth_circuit():
    from src.ops_playbook import actions_for, format_push_body
    hb = actions_for(["데몬 하트비트 끊김 400s (>300s) — 죽음/행 의심"],
                     brain_mode="ok")
    assert hb and any("데몬" in a or "heartbeat" in a.lower() for a in hb)
    auth = actions_for(["claude 인증 만료 — 뇌 전면 정지"], brain_mode="auth_needed")
    assert auth and any("claude_login" in a for a in auth)
    circuit = actions_for(
        ["뇌 회로차단 — 브릿지 미준비, 리셋 ?까지 정지"],
        brain_mode="circuit_open")
    assert circuit and any("serve" in a or "브릿지" in a for a in circuit)
    body = format_push_body(
        ["브릿지 모드인데 미무장 — bridge.heartbeat 만료/없음 → circuit 위험"],
        actions_for(
            ["브릿지 모드인데 미무장 — bridge.heartbeat 만료/없음 → circuit 위험"],
            brain_mode="bridge"))
    assert "다음:" in body
    assert "미무장" in body


def test_quarantine_renotify_is_3h_not_5min():
    """격리 잔존 재푸시는 3시간. 첫 발화·사유 변경은 호출측 should_fire 가 담당."""
    reasons = ["격리(QUARANTINED) 주문 심볼: 103590"]
    due0, has_q, has_o = ac.unresolved_renotify_due(
        reasons, NOW, last_quarantine_push=0)
    assert due0 and has_q and not has_o
    due_soon, _, _ = ac.unresolved_renotify_due(
        reasons, NOW + 600, last_quarantine_push=NOW)
    assert due_soon is False
    due_later, _, _ = ac.unresolved_renotify_due(
        reasons, NOW + 3 * 3600, last_quarantine_push=NOW)
    assert due_later is True
    # HALT 등 기타 미해소는 300s 유지
    halt = ["전역 HALT 활성 — BUY/SELL 전부 차단"]
    assert ac.unresolved_renotify_due(
        halt, NOW + 299, last_unresolved_push=NOW)[0] is False
    assert ac.unresolved_renotify_due(
        halt, NOW + 300, last_unresolved_push=NOW)[0] is True


def test_ops_card_html_renders():
    import dashboard as dash
    html = dash._ops_card_html({
        "brain_mode": "bridge",
        "bridge_armed": False,
        "ops_reasons": ["브릿지 모드인데 미무장 — bridge.heartbeat 만료/없음 → circuit 위험"],
        "ops_actions": ["브릿지 재무장: argus bridge --serve 60"],
        "budget": {
            "line": "주간 한도 · 브릿지 운용 · 최근 5h 출력 1.5K · 캐시 포함 22.0K · 3회",
            "quota_label": "주간 한도",
            "countdown": "2시간",
        },
        "alert": {},
    })
    assert "Ops" in html
    assert "미무장" in html
    assert "다음" in html
    assert "예산" in html
    assert "주간" in html
    assert "출력 1.5K" in html


# ── sync 불량: 토스 정기점검(code=maintenance)이면 경보 억제 ──
_MAINT = ('Toss API error 500: {"error":{"requestId":"","code":"maintenance",'
          '"message":"점검 중입니다. 잠시 후 다시 시도해 주세요."}}')


def _th(errors, *, cash_ok=False, holdings_ok=False, failed=("KR", "US")):
    return {"sync_health": {"cash_ok": cash_ok, "holdings_ok": holdings_ok,
                            "failed_markets": list(failed), "errors": errors}}


def test_sync_maintenance_only_is_silent():
    th = _th({"KR": _MAINT, "US": _MAINT, "holdings": _MAINT})
    assert ac._trading_health_reasons(th) == []


def test_sync_maintenance_dict_repr_is_silent():
    err = "Toss API error 500: {'error': {'code': 'maintenance'}}"
    assert ac._trading_health_reasons(_th({"KR": err}, failed=("KR",))) == []


def test_sync_mixed_maintenance_and_other_still_alerts():
    th = _th({"KR": _MAINT, "holdings": "ConnectionError: timed out"})
    assert any("sync 불량" in r for r in ac._trading_health_reasons(th))


def test_sync_failure_without_errors_still_alerts():
    assert any("sync 불량" in r for r in ac._trading_health_reasons(_th({})))


def test_sync_non_maintenance_500_still_alerts():
    err = 'Toss API error 500: {"error":{"code":"internal-error"}}'
    assert any("sync 불량" in r
               for r in ac._trading_health_reasons(_th({"KR": err})))


# ── 밸류 실행 실패·해제 문구 ────────────────────────────────────────────
def _value_db(tmp_path, monkeypatch, rows):
    import sqlite3
    db = tmp_path / "v.db"
    con = sqlite3.connect(db)
    con.execute("create table events(ts real, kind text, symbol text, payload text)")
    con.executemany("insert into events values(?,?,null,?)",
                    [(t, k, json.dumps(p)) for t, k, p in rows])
    con.commit()
    con.close()
    monkeypatch.setattr(ac, "DB", db)


def test_value_gave_up_alerts_until_next_success(tmp_path, monkeypatch):
    rows = [(1, "value_market_done", {"market": "KR"}),
            (2, "value_error", {"market": "KR", "retry": True}),
            (3, "value_gave_up", {"market": "KR", "day": "2026-12-28", "tries": 3}),
            (4, "value_market_done", {"market": "US"})]
    _value_db(tmp_path, monkeypatch, rows)
    assert ac._value_run_reasons() == ["밸류 실행 실패: KR 2026-12-28 — 3회 시도 모두 실패"]
    (tmp_path / "v.db").unlink()
    _value_db(tmp_path, monkeypatch, rows + [(5, "value_market_done", {"market": "KR"})])
    assert ac._value_run_reasons() == []


def test_value_order_phase_failure_alerts(tmp_path, monkeypatch):
    _value_db(tmp_path, monkeypatch, [
        (1, "value_error", {"market": "US", "day": "20261228", "retry": False})])
    out = ac._value_run_reasons()
    assert len(out) == 1 and "주문 단계" in out[0]
    from src.ops_playbook import actions_for, format_push_body
    acts = actions_for(out)
    assert any("[value_trade]" in x for x in acts)
    assert "[value_trade]" in format_push_body(out, acts)          # 푸시 본문까지 만들어진다
    assert not any("[value_trade]" in x for x in actions_for(["다른 경보"]))


def test_cleared_message_names_what_cleared():
    title, body = ac.cleared_message(["실계좌 sync 불량(failed=KR)"], "ok")
    assert "뇌" not in body and "sync 불량" in body and "brain" not in title
    title, body = ac.cleared_message(["뇌 회로차단"], "circuit_open")
    assert body.startswith("뇌 정상 재개") and "brain" in title
    assert ac.cleared_message([f"{ac.LLM_STALL_TAG}: 뇌 — 10:00 부터 성공 없음"], "ok")[1].startswith("뇌 정상")
