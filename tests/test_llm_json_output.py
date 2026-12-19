"""0-B: CLI --output-format json → 실제 응답 모델·토큰 기록, drift 감시, 별칭 가드."""
import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from src import paths as P
from src.agents import llm as L
from src.agents.manager_id import llm_meta


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(L.shutil, "which", lambda c: c)
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    prev = P.set_data_root(tmp_path)
    yield
    P.set_data_root(prev)


class _Out(BaseModel):
    ok: str


def _envelope(result='{"ok": "yes"}', model="claude-sonnet-5-5", **over):
    env = {
        "type": "result", "subtype": "success", "is_error": False, "result": result,
        "duration_ms": 1198, "total_cost_usd": 0.0136,
        "usage": {"input_tokens": 2, "output_tokens": 9,
                  "cache_read_input_tokens": 649, "cache_creation_input_tokens": 3374},
        "modelUsage": {model: {"outputTokens": 9, "canonicalModel": model}},
    }
    env.update(over)
    return json.dumps(env)


def _fake_run(cap, stdout, rc=0, stderr=""):
    def run(args, input=None, cwd=None, **kw):
        cap.append(list(args))
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)
    return run


# ── parse_cli_json ──────────────────────────────────────────────
def test_parse_success_envelope():
    p = L.parse_cli_json(_envelope())
    assert p["text"] == '{"ok": "yes"}'
    assert p["is_error"] is False
    assert p["model_resolved"] == "claude-sonnet-5-5"
    assert p["usage"] == {"tokens_in": 2, "tokens_out": 9, "cache_read": 649,
                          "cache_creation": 3374, "duration_ms": 1198, "cost_usd": 0.0136}


def test_parse_non_json_is_none():
    assert L.parse_cli_json('{"ok": "yes"}') is None          # result 키 없음 = 봉투 아님
    assert L.parse_cli_json("plain text") is None
    assert L.parse_cli_json("{broken") is None
    assert L.parse_cli_json("") is None


def test_parse_picks_main_model_by_output_tokens():
    env = json.loads(_envelope())
    env["modelUsage"] = {"claude-haiku-5-5": {"outputTokens": 3},
                         "claude-opus-5-5": {"outputTokens": 400}}
    assert L.parse_cli_json(json.dumps(env))["model_resolved"] == "claude-opus-5-5"


def test_parse_error_subtype_flags_error():
    assert L.parse_cli_json(_envelope(subtype="error_max_turns"))["is_error"] is True
    assert L.parse_cli_json(_envelope(is_error=True))["is_error"] is True


# ── ClaudeCLIClient ─────────────────────────────────────────────
def test_json_output_records_resolved_model_and_usage(monkeypatch):
    cap = []
    monkeypatch.setattr(L.subprocess, "run", _fake_run(cap, _envelope()))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", json_output=True, error_dump_path=None)
    out = c.structured("SYS", '{"x":1}', _Out)
    assert out.ok == "yes"
    assert cap[0][-2:] == ["--output-format", "json"]
    assert c.last_model == "sonnet"                       # 설정값은 그대로
    assert c.last_model_resolved == "claude-sonnet-5-5"   # 실제 응답 모델
    assert c.last_usage["tokens_out"] == 9
    assert len(c.last_prompt_rev) == 12
    st = json.loads((P.data_root() / "data/state/llm_models.json").read_text(encoding="utf-8"))
    assert st["sonnet"]["resolved"] == "claude-sonnet-5-5"


def test_json_output_off_is_unchanged(monkeypatch):
    cap = []
    monkeypatch.setattr(L.subprocess, "run", _fake_run(cap, '{"ok": "yes"}'))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", error_dump_path=None)
    c.structured("SYS", '{"x":1}', _Out)
    assert cap[0] == ["claude", "-p", "--model", "sonnet"]
    assert c.last_model_resolved is None and c.last_usage == {}
    assert not (P.data_root() / "data/state/llm_models.json").exists()


def test_json_output_falls_back_to_text_when_not_envelope(monkeypatch):
    monkeypatch.setattr(L.subprocess, "run", _fake_run([], '{"ok": "yes"}'))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", json_output=True, error_dump_path=None)
    assert c.structured("SYS", "{}", _Out).ok == "yes"
    assert c.last_model_resolved is None


def test_rc_error_keeps_usage_limit_markers(monkeypatch):
    stdout = _envelope(result="Claude AI usage limit reached · resets 3pm", is_error=True)
    monkeypatch.setattr(L.subprocess, "run", _fake_run([], stdout, rc=1))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", json_output=True, error_dump_path=None)
    with pytest.raises(L.ClaudeCLIError) as ei:
        c.structured("SYS", "{}", _Out)
    msg = str(ei.value)
    assert msg.startswith("claude CLI 오류(rc=1): Claude AI usage limit reached")
    assert L.is_usage_limit(ei.value)


def test_rc0_is_error_raises_cli_error(monkeypatch):
    stdout = _envelope(result="Login expired · Please run /login", is_error=True)
    monkeypatch.setattr(L.subprocess, "run", _fake_run([], stdout, rc=0))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", json_output=True, error_dump_path=None)
    with pytest.raises(L.ClaudeCLIError) as ei:
        c.structured("SYS", "{}", _Out)
    assert "Login expired" in str(ei.value) and ei.value.rc == "is_error"


def test_fallback_model_resolution_recorded(monkeypatch):
    calls = []

    def run(args, input=None, cwd=None, **kw):
        calls.append(list(args))
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr="overloaded")
        return SimpleNamespace(returncode=0, stdout=_envelope(model="claude-sonnet-5-5"), stderr="")
    monkeypatch.setattr(L.subprocess, "run", run)
    c = L.ClaudeCLIClient(command="claude", model="claude-opus-5-5", fallback_model="claude-sonnet-5-5",
                          json_output=True, error_dump_path=None)
    c.structured("SYS", "{}", _Out)
    assert c.used_fallback and c.last_model == "claude-sonnet-5-5"
    assert c.last_model_resolved == "claude-sonnet-5-5"


def test_resolved_resets_between_calls(monkeypatch):
    outs = [_envelope(), '{"ok": "yes"}']
    monkeypatch.setattr(L.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=outs.pop(0), stderr=""))
    c = L.ClaudeCLIClient(command="claude", model="sonnet", json_output=True, error_dump_path=None)
    c.structured("SYS", "{}", _Out)
    assert c.last_model_resolved == "claude-sonnet-5-5"
    c.structured("SYS", "{}", _Out)                    # 두 번째는 봉투 아님(텍스트 폴백)
    assert c.last_model_resolved is None                # 직전 값이 묻어 나오지 않는다


# ── drift 감시 ──────────────────────────────────────────────────
def test_note_resolved_model_detects_drift(tmp_path):
    p = tmp_path / "m.json"
    assert L.note_resolved_model("sonnet", "claude-sonnet-5", path=p, now=0, notify=False) is None
    assert L.note_resolved_model("sonnet", "claude-sonnet-5", path=p, now=10, notify=False) is None
    prev = L.note_resolved_model("sonnet", "claude-sonnet-5-5", path=p, now=20, notify=False)
    assert prev == "claude-sonnet-5"
    st = json.loads(p.read_text(encoding="utf-8"))["sonnet"]
    assert st["resolved"] == "claude-sonnet-5-5"
    assert st["history"] == [{"from": "claude-sonnet-5", "to": "claude-sonnet-5-5", "ts": 20}]
    assert L.note_resolved_model("sonnet", None, path=p, notify=False) is None


def test_note_resolved_model_survives_corrupt_state(tmp_path):
    p = tmp_path / "m.json"
    p.write_text("not json", encoding="utf-8")
    assert L.note_resolved_model("x", "claude-opus-5-5", path=p, now=0, notify=False) is None
    assert json.loads(p.read_text(encoding="utf-8"))["x"]["resolved"] == "claude-opus-5-5"


# ── 별칭 가드 ───────────────────────────────────────────────────
def test_find_model_aliases():
    raw = {"agents": {"claude_model": "claude-opus-5-5", "claude_fallback_model": "sonnet",
                      "brain_decision": {"opus_model": "Opus", "opus_reasons": ["opus"]},
                      "cli_json_output": False},
           "value_scan": {"model": "claude-sonnet-5-5", "timeout": 240},
           "public_page": {"brief_model": "sonnet", "out": "sonnet"}}
    hits = dict(L.find_model_aliases(raw))
    assert hits == {"agents.claude_fallback_model": "sonnet",
                    "agents.brain_decision.opus_model": "Opus",
                    "public_page.brief_model": "sonnet"}
    assert L.find_model_aliases(None) == []


def test_example_config_has_no_model_aliases():
    import yaml
    from pathlib import Path
    raw = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
    assert L.find_model_aliases(raw) == []
    assert raw["agents"]["cli_json_output"] is False       # 기본 off 로 머지


def test_cli_json_output_for():
    assert L.cli_json_output_for(None) is False
    assert L.cli_json_output_for({"cli_json_output": True}) is True


# ── 기록 위치 ───────────────────────────────────────────────────
def test_manager_llm_meta_includes_resolved_and_usage():
    llm = SimpleNamespace(last_model="claude-opus-5-5", last_source="cli", used_fallback=False,
                          last_model_resolved="claude-opus-5-5", effort="high",
                          last_usage={"tokens_out": 120})
    m = llm_meta(llm)
    assert m["model"] == "claude-opus-5-5" and m["model_resolved"] == "claude-opus-5-5"
    assert m["effort"] == "high" and m["usage"] == {"tokens_out": 120}


def test_manager_llm_meta_unchanged_for_mock():
    m = llm_meta(L.MockLLM(lambda *a: None, model="mock"))
    assert m == {"model": "mock", "source": "mock"}


def test_value_scan_llm_info():
    from src.value_scan import _llm_info
    llm = SimpleNamespace(last_model="claude-sonnet-5-5", last_model_resolved="claude-sonnet-5-5",
                          last_prompt_rev="abc123def456", effort=None, used_fallback=False)
    assert _llm_info(llm) == {"model_cfg": "claude-sonnet-5-5",
                              "model_resolved": "claude-sonnet-5-5",
                              "prompt_rev": "abc123def456"}
    assert _llm_info(L.MockLLM(lambda *a: None, model="mock")) == {"model_cfg": "mock"}


def test_athena_stance_meta_records_resolved_and_carries_forward():
    from src.agents import athena as A
    llm = SimpleNamespace(model="claude-sonnet-5-5", last_model="claude-sonnet-5-5", effort="high",
                          used_fallback=False, last_model_resolved="claude-sonnet-5-5")
    full = A._stance_llm_meta(llm, "full", None)
    assert full["llm_model_resolved"] == "claude-sonnet-5-5"
    prev_row = SimpleNamespace()
    orig = A._parse_evidence
    try:
        A._parse_evidence = lambda row: dict(full)
        carried = A._stance_llm_meta(None, "level_only", prev_row)
    finally:
        A._parse_evidence = orig
    assert carried == full
