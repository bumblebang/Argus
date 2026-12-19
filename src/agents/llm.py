"""LLM 클라이언트 래퍼 (Anthropic) + 테스트용 MockLLM.

structured(system, user, schema) -> schema 인스턴스. 에이전트는 이 인터페이스에만
의존하므로 MockLLM 으로 API 없이 전체 파이프라인을 테스트할 수 있다.

인증 두 가지 모두 지원:
  - API 키 (ANTHROPIC_API_KEY, 종량제)
  - 구독 로그인 (`ant auth login` 프로필 → bare 클라이언트, oauth 헤더). subscription=True.

구조화 출력은 output_config 대신 '프롬프트로 JSON 요청 + 파싱' 방식이라, 구독 OAuth 등
어떤 인증/모델에서도 동작한다.

클코 구독 한도 소진 시(옵선) FileInboxLLM — Cursor Auto 가 data/llm_inbox 로
Decision/Validation JSON 을 채워 주는 3단 폴백. 브릿지는 bridge.heartbeat 가
신선할 때만(armed) 진입하고, 미준비면 BrainQuotaError 로 즉시 회로차단한다.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence, Type, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..logging_setup import get_logger
from .. import paths as _paths

log = get_logger("agents.llm")

T = TypeVar("T", bound=BaseModel)

# 클코 사용량/세션 한도 — Cursor 브리지로 넘길 때만 매칭(타임아웃·경로오류는 제외).
_USAGE_LIMIT_MARKERS = (
    "session limit",
    "weekly limit",
    "limit resets",
    "usage limit",
    "usage limit reached",
)

# 한도 메시지 리셋 시각 파싱 실패 시 보수적 대기(초).
_DEFAULT_QUOTA_COOLDOWN_SEC = 6 * 3600
_BRIDGE_HEARTBEAT_NAME = "bridge.heartbeat"
_SEOUL = ZoneInfo("Asia/Seoul")
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    s, e = text.find("{"), text.rfind("}")
    if s >= 0 and e > s:
        try:
            return json.loads(text[s:e + 1])
        except json.JSONDecodeError:
            return None
    return None


class LLMClient:
    def __init__(self, model: str = "claude-opus-4-8", api_key: str | None = None,
                 max_tokens: int = 8000, subscription: bool = False, thinking: bool = True):
        import anthropic  # 지연 import (없어도 MockLLM 으로 동작)
        kwargs: dict = {}
        if api_key:
            kwargs["api_key"] = api_key
        if subscription:
            # 빈 ANTHROPIC_API_KEY/AUTH_TOKEN 이 환경에 있으면 OAuth 프로필보다 우선해
            # 인증이 깨진다 → 비어있으면 제거해서 ant 로그인 프로필을 쓰게 한다.
            for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
                if not os.environ.get(k):
                    os.environ.pop(k, None)
            # 구독(OAuth) 인증은 /v1/messages 에 이 베타 헤더가 필요
            kwargs["default_headers"] = {"anthropic-beta": "oauth-2025-04-20"}
        self.client = anthropic.Anthropic(**kwargs)
        self.model = model
        self.max_tokens = max_tokens
        self.thinking = thinking
        self.last_model: str | None = model
        self.used_fallback: bool = False
        self.last_source: str | None = "api"

    def structured(self, system: str, user: str, schema: Type[T]) -> T:
        self.last_model = self.model
        self.used_fallback = False
        self.last_source = "api"
        sys_prompt = (system + "\n\n출력 형식: 아래 JSON 스키마에 정확히 맞는 JSON 객체 "
                      "하나만 출력하라. 코드블록·설명·머리말 없이 순수 JSON만.\n스키마:\n"
                      + json.dumps(schema.model_json_schema(), ensure_ascii=False))
        kwargs: dict = {"model": self.model, "max_tokens": self.max_tokens,
                        "system": sys_prompt, "messages": [{"role": "user", "content": user}]}
        if self.thinking:
            kwargs["thinking"] = {"type": "adaptive"}

        last_err = ""
        for attempt in range(2):
            resp = self.client.messages.create(**kwargs)
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            data = _extract_json(text)
            if data is not None:
                try:
                    return schema.model_validate(data)
                except Exception as e:  # 스키마 불일치 -> 재시도
                    last_err = str(e)
            else:
                last_err = "JSON 추출 실패"
            kwargs["messages"] = [{"role": "user", "content":
                                   user + "\n\n(직전 출력이 유효한 JSON이 아니었다. 순수 JSON만 다시 출력)"}]
        raise ValueError(f"LLM 구조화 출력 실패: {last_err}")


def _build_user_prompt(user: str, schema: Type[BaseModel], retry: bool = False) -> str:
    """입력 데이터 + 출력 지시(스키마). 경량 모드에선 이것만 stdin 으로, 지시문은 시스템 프롬프트로."""
    p = ("--- 입력 데이터(JSON) ---\n" + user
         + "\n\n--- 출력 지시 ---\n아래 JSON 스키마에 정확히 맞는 JSON 객체 하나만 출력하라. "
         "코드블록·설명·머리말 없이 순수 JSON만.\n스키마:\n"
         + json.dumps(schema.model_json_schema(), ensure_ascii=False))
    if retry:
        p += "\n\n(직전 출력이 유효한 JSON이 아니었다. 순수 JSON만 다시 출력하라.)"
    return p


def _build_prompt(system: str, user: str, schema: Type[BaseModel], retry: bool = False) -> str:
    return system + "\n\n" + _build_user_prompt(user, schema, retry)


# 경량 CLI 호출 — `claude -p` 가 매번 싣는 Claude Code 기본 시스템 프롬프트·내장 도구·MCP
# 도구·스킬 목록(~48k 토큰)을 뺀다. 10-06 실측: 같은 질문 입력 47,956 → 840 토큰.
# 구독(OAuth) 인증은 유지된다(--bare 는 API 키 전용이라 못 쓴다). 우리 호출은 도구를
# 쓰지 않는 순수 JSON 응답이라 기능 손실이 없다.
LEAN_ARGS = ("--tools", "", "--strict-mcp-config", "--disable-slash-commands",
             "--no-session-persistence")
LEAN_COMPONENTS = ("brain", "value_trade", "athena", "value_scan", "public_brief")


def claude_lean_for(agents_cfg: dict | None, component: str) -> bool:
    """agents.claude_lean — true(전체) | {component: bool} | [component, ...]."""
    v = (agents_cfg or {}).get("claude_lean")
    if isinstance(v, bool):
        return v
    if isinstance(v, dict):
        return bool(v.get(component, False))
    if isinstance(v, (list, tuple)):
        return component in v
    return False


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def cli_json_output_for(agents_cfg: dict | None) -> bool:
    """agents.cli_json_output — CLI 를 --output-format json 으로 불러 실제 응답 모델·토큰 기록(0-B).

    기본 off. 켜도 파싱 실패 시 텍스트 경로로 폴백하므로 판단 동작은 같다.
    """
    return bool((agents_cfg or {}).get("cli_json_output", False))


def normalize_effort(value: Any) -> str | None:
    """config 의 effort 값 → CLI `--effort` 인자. 비면 None(CLI 기본값).

    오타는 조용히 기본값으로 떨어지면 안 된다(11-01 별칭 drift 와 같은 무증상 품질 저하) →
    허용값 밖이면 ValueError.
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s not in EFFORT_LEVELS:
        raise ValueError(f"알 수 없는 effort={value!r} (허용: {', '.join(EFFORT_LEVELS)})")
    return s


def _ver_key(name: str) -> list[int]:
    """'2.1.187' -> [2,1,187] (버전 내림차순 정렬용). 숫자 아닌 토큰은 0."""
    return [int(p) if p.isdigit() else 0 for p in name.split(".")]


def _latest_claude_in(claude_code_dir: Path) -> Path | None:
    """claude-code/<ver>/claude.exe 중 가장 높은 버전의 실재 exe 경로를 반환.

    2.1.308 부터 데스크톱 앱이 `<ver>/<해시>/claude.exe` 로 한 단계 깊게 깐다 →
    버전 폴더 바로 아래와 그 하위 1단계를 모두 본다. 같은 버전에 여러 개면 최신 mtime.
    """
    if not claude_code_dir.is_dir():
        return None
    found = []
    for vdir in claude_code_dir.iterdir():
        if not vdir.is_dir():
            continue
        for exe in (vdir / "claude.exe", *vdir.glob("*/claude.exe")):
            if exe.is_file():
                found.append((_ver_key(vdir.name), exe.stat().st_mtime, exe))
    if not found:
        return None
    found.sort(key=lambda t: (t[0], t[1]))
    return found[-1][2]


def resolve_claude_command(command: str) -> str:
    """설정된 claude 경로를 데몬 컨텍스트에서도 보이는 실제 경로 + 최신 버전으로 해석.

    이유: config 의 `AppData/Roaming/Claude/...` 는 MSIX **가상화** 경로라 대화형
    세션에선 보이지만 작업스케줄러가 띄운 pythonw 데몬에선 FileNotFoundError 가 난다.
    실제 패키지 경로(`AppData/Local/Packages/Claude_*/LocalCache/...`)는 비가상화라
    모든 프로세스에서 보인다. 동시에 버전 폴더를 스캔해 핀(2.1.187) 의존도 제거한다.
    2026-11-06 부터 앱이 데이터를 `AppData/Local/Claude-Data/claude_*/` 로 옮겨 그곳을 최우선으로 본다.
    """
    # bare 명령(예: 'claude')은 PATH 에 맡긴다. 단 PATH 에 없으면(데스크톱 앱 내장 CLI 만
    # 있는 PC — 앱은 PATH 에 등록하지 않는다) 앱 설치 위치를 스캔한다. 이러면 config 에
    # 버전·해시가 박힌 절대경로를 핀으로 둘 필요가 없다(업데이트마다 낡는 값).
    if not command or ("/" not in command and os.path.sep not in command):
        bare = command or "claude"
        if bare.lower() not in ("claude", "claude.exe") or shutil.which(bare):
            return bare
        for base in _claude_code_bases():
            exe = _latest_claude_in(base)
            if exe is not None:
                return str(exe)
        return bare
    # Claude Code 설치 경로처럼 생긴 것만 건드린다(테스트의 가짜 명령·임의 인터프리터는 그대로).
    low = command.replace("\\", "/").lower()
    if "claude-code/" not in low and Path(command).name.lower() not in ("claude.exe", "claude"):
        return command
    bases = _claude_code_bases(include_roaming=False)
    # 설정 경로에서 유추한 claude-code 디렉터리(…/claude-code/<ver>[/<해시>]/claude.exe)
    p = Path(command)
    if p.name.lower() == "claude.exe":
        for anc in (p.parent.parent, p.parent.parent.parent):
            if anc.name == "claude-code":
                bases.append(anc)
                break
    bases += _claude_code_bases(only_roaming=True)  # 가상화 Roaming(최후순위)
    for base in bases:
        exe = _latest_claude_in(base)
        if exe is not None:
            return str(exe)
    return command  # 못 찾으면 설정값 그대로(에러 메시지로 드러나게)


def _claude_code_bases(*, include_roaming: bool = True,
                       only_roaming: bool = False) -> list[Path]:
    """데스크톱 앱 내장 claude-code 설치 루트 후보(우선순위 순)."""
    bases: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local and not only_roaming:
        # 0) 데스크톱 앱 데이터 이전 위치(2026-11-06~): `AppData/Local/Claude-Data/claude_*/claude-code`.
        #    앱이 옛 Packages/…/Roaming/Claude 를 비우고(`.user-data-left.*` 표식) 여기로 옮겼다.
        #    비가상화 경로라 데몬에서도 보인다. 옛 위치에 잔재가 남아도 새 위치를 먼저 본다.
        for d in glob.glob(os.path.join(local, "Claude-Data", "claude_*", "claude-code")):
            bases.append(Path(d))
        # 1) 실제 MSIX 패키지 경로(비가상화, 데몬에서도 보임) — 패밀리명 변해도 글롭으로 잡음.
        for d in glob.glob(os.path.join(
                local, "Packages", "Claude_*", "LocalCache",
                "Roaming", "Claude", "claude-code")):
            bases.append(Path(d))
    appdata = os.environ.get("APPDATA", "")
    if appdata and (include_roaming or only_roaming):
        # 3) 가상화 Roaming 경로(최후순위)
        bases.append(Path(appdata) / "Claude" / "claude-code")
    return bases


class ClaudeCLIError(RuntimeError):
    """claude CLI 가 실행은 됐으나 실패(rc!=0 또는 timeout). 모델 폴백 대상."""

    def __init__(self, msg: str, rc=None):
        super().__init__(msg)
        self.rc = rc


class BrainQuotaError(RuntimeError):
    """클코 한도 소진 + (브릿지 미준비/거부). BrainWorker 가 회로 OPEN 으로 올린다.

    reset_at: 예상 한도 리셋 epoch(초). None 이면 호출측이 now+6h 등으로 채운다.
    bridge_armed: 게이트 판정 당시 heartbeat 신선 여부(진단용).
    """

    def __init__(self, msg: str, *, reset_at: float | None = None,
                 bridge_armed: bool = False):
        super().__init__(msg)
        self.reset_at = reset_at
        self.bridge_armed = bridge_armed


def is_usage_limit(err: BaseException) -> bool:
    """클코 구독 세션/주간 한도 메시지인지. 타임아웃(rc='timeout')·비 CLI 오류는 False."""
    if not isinstance(err, ClaudeCLIError):
        return False
    if err.rc == "timeout":
        return False
    text = str(err).lower()
    return any(m in text for m in _USAGE_LIMIT_MARKERS)


def parse_reset_at(text: str, *, now: float | None = None) -> float | None:
    """한도 메시지에서 리셋 epoch 을 뽑는다. 못 찾으면 None(호출측이 +6h 폴백).

    예: 'resets Aug 10, 6pm (Asia/Seoul)' · 'resets 5:20am' · 'resets 6pm'
    """
    if not text:
        return None
    now = time.time() if now is None else float(now)
    base = datetime.fromtimestamp(now, tz=_SEOUL)
    low = text.lower().replace("\u00b7", " ").replace("·", " ")

    # resets Aug 10, 6pm / resets Aug 10 6:00pm
    m = re.search(
        r"resets\s+([a-z]{3})\s+(\d{1,2}),?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)",
        low)
    if m:
        mon = _MONTHS.get(m.group(1)[:3])
        if mon:
            day = int(m.group(2))
            hour = int(m.group(3)) % 12
            if m.group(5) == "pm":
                hour += 12
            minute = int(m.group(4) or 0)
            year = base.year
            cand = datetime(year, mon, day, hour, minute, tzinfo=_SEOUL)
            if cand.timestamp() <= now - 60:
                cand = datetime(year + 1, mon, day, hour, minute, tzinfo=_SEOUL)
            return cand.timestamp()

    # resets 5:20am / resets 6pm (다음 도래 시각, 서울)
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)", low)
    if m:
        hour = int(m.group(1)) % 12
        if m.group(3) == "pm":
            hour += 12
        minute = int(m.group(2) or 0)
        cand = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand.timestamp() <= now:
            cand = cand + timedelta(days=1)
        return cand.timestamp()

    return None


def bridge_heartbeat_path(inbox_dir: str | Path) -> Path:
    return Path(inbox_dir) / _BRIDGE_HEARTBEAT_NAME


def write_bridge_heartbeat(inbox_dir: str | Path, *, now: float | None = None) -> Path:
    """Cursor /loop 가 매 틱 호출 — 브릿지 armed 신호."""
    ts = time.time() if now is None else float(now)
    path = bridge_heartbeat_path(inbox_dir)
    _atomic_write_json(path, {"ts": ts, "source": "cursor_loop"})
    return path


def is_bridge_armed(inbox_dir: str | Path, *, max_age_sec: float = 90.0,
                    now: float | None = None) -> bool:
    """bridge.heartbeat 의 ts 가 max_age_sec 이내면 armed."""
    path = bridge_heartbeat_path(inbox_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        hb = float(data.get("ts", 0))
    except (OSError, ValueError, TypeError):
        return False
    now = time.time() if now is None else float(now)
    return hb > 0 and (now - hb) <= float(max_age_sec)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _notify_cursor_bridge_once(schema_name: str) -> None:
    """첫 Cursor 폴백 진입 시 ntfy 1회(프로세스당). NTFY_TOPIC 없으면 no-op."""
    topic = (os.getenv("NTFY_TOPIC") or "").strip()
    if not topic:
        return
    try:
        import requests
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=(f"Claude CLI usage limit — Cursor bridge handling {schema_name}"
                  ).encode("utf-8"),
            headers={"Title": "Argus cursor_bridge"},
            timeout=5,
        )
    except Exception:
        pass


class FileInboxLLM:
    """파일 inbox LLM — Cursor Auto(/loop)가 request.json 을 읽고 response.json 을 씀.

    데몬(BrainWorker 스레드)만 블로킹한다. 감시 루프·하트비트는 그대로 돈다.
    응답 형식: {"id": "<request id>", "result": { ... schema ... }}
    """

    def __init__(self, inbox_dir: str | Path = "data/llm_inbox",
                 timeout_sec: float = 240, poll_sec: float = 1.0,
                 *, sleep_fn: Callable[[float], None] = time.sleep,
                 now_fn: Callable[[], float] = time.time,
                 notify_fn: Callable[[str], None] | None = None):
        self.inbox_dir = _paths.resolve("inbox", configured=inbox_dir)
        self.timeout_sec = float(timeout_sec)
        self.poll_sec = float(poll_sec)
        self._sleep = sleep_fn
        self._now = now_fn
        self._notify = notify_fn if notify_fn is not None else _notify_cursor_bridge_once
        self._notified = False
        self.last_request_id: str | None = None

    @property
    def request_path(self) -> Path:
        return self.inbox_dir / "request.json"

    @property
    def response_path(self) -> Path:
        return self.inbox_dir / "response.json"

    def structured(self, system: str, user: str, schema: Type[T]) -> T:
        req_id = uuid.uuid4().hex
        self.last_request_id = req_id
        schema_name = schema.__name__
        payload = {
            "id": req_id,
            "schema": schema_name,
            "system": system,
            "user": user,
            "ts": self._now(),
            "source": "cursor_bridge",
            "hint": ("Respond with JSON file response.json: "
                     '{"id":"<same id>","result":{...}}. '
                     "BUY thesis must start with [CURSOR_FALLBACK]."),
        }
        # 이전 응답이 새 요청과 섞이지 않게 지운다.
        try:
            self.response_path.unlink(missing_ok=True)
        except OSError:
            pass
        _atomic_write_json(self.request_path, payload)
        log.warning("cursor_bridge: inbox 요청 id=%s schema=%s timeout=%ss",
                    req_id, schema_name, int(self.timeout_sec))
        if not self._notified:
            self._notified = True
            try:
                self._notify(schema_name)
            except Exception:
                pass

        deadline = self._now() + self.timeout_sec
        last = "응답 없음"
        while self._now() < deadline:
            try:
                raw = self.response_path.read_text(encoding="utf-8")
            except OSError:
                self._sleep(self.poll_sec)
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                last = f"response.json 파싱 실패: {e}"
                self._sleep(self.poll_sec)
                continue
            if data.get("id") != req_id:
                last = f"id 불일치(want={req_id}, got={data.get('id')})"
                self._sleep(self.poll_sec)
                continue
            result = data.get("result")
            if result is None and isinstance(data.get("data"), dict):
                result = data["data"]
            if not isinstance(result, dict):
                # result 래퍼 없이 스키마 본문만 온 경우(id 제외)
                result = {k: v for k, v in data.items() if k != "id"}
            try:
                out = schema.model_validate(result)
            except Exception as e:
                last = f"스키마 검증 실패: {e}"
                self._sleep(self.poll_sec)
                continue
            log.info("cursor_bridge: 응답 수신 id=%s schema=%s", req_id, schema_name)
            try:
                self.request_path.unlink(missing_ok=True)
            except OSError:
                pass
            return out
        raise TimeoutError(
            f"cursor_bridge 타임아웃({self.timeout_sec}s) schema={schema_name}: {last}")


# ── --output-format json 응답 파싱 (0-B) ─────────────────────────────
# 2.1.353 실측: {"type":"result","subtype":"success","is_error":false,"result":"<본문>",
#   "modelUsage":{"claude-sonnet-5-5":{...,"canonicalModel":"claude-sonnet-5-5"}},
#   "usage":{"input_tokens":..,"output_tokens":..,"cache_read_input_tokens":..,
#            "cache_creation_input_tokens":..}, "duration_ms":.., "total_cost_usd":..}
MODEL_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable", "default", "best"})


def parse_cli_json(stdout: str) -> dict | None:
    """CLI JSON 응답 → {text, is_error, model_resolved, usage}. JSON 이 아니면 None.

    본문(result)이 없으면 None — 호출부는 원문 텍스트 경로로 폴백한다(동작 불변).
    """
    s = (stdout or "").strip()
    if not s.startswith("{"):
        return None
    try:
        env = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(env, dict) or not isinstance(env.get("result"), str):
        return None
    mu = env.get("modelUsage") if isinstance(env.get("modelUsage"), dict) else {}
    resolved = None
    if mu:
        # 여러 모델이 섞이면(내부 보조 호출) 출력 토큰이 가장 많은 쪽이 본 응답 모델.
        def _out(item):
            v = item[1] if isinstance(item[1], dict) else {}
            return float(v.get("outputTokens") or 0)
        name, info = max(mu.items(), key=_out)
        resolved = (info.get("canonicalModel") if isinstance(info, dict) else None) or name
    u = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    usage = {
        "tokens_in": u.get("input_tokens"),
        "tokens_out": u.get("output_tokens"),
        "cache_read": u.get("cache_read_input_tokens"),
        "cache_creation": u.get("cache_creation_input_tokens"),
        "duration_ms": env.get("duration_ms"),
        "cost_usd": env.get("total_cost_usd"),
    }
    return {
        "text": env["result"],
        "is_error": bool(env.get("is_error")) or env.get("subtype") not in (None, "success"),
        "model_resolved": str(resolved) if resolved else None,
        "usage": {k: v for k, v in usage.items() if v is not None},
    }


def _llm_models_path() -> Path:
    return _paths.data_root() / "data" / "state" / "llm_models.json"


def note_resolved_model(model_cfg: str | None, resolved: str | None, *,
                        path: Path | None = None, now: float | None = None,
                        notify: bool = True) -> str | None:
    """설정 모델 문자열이 가리키는 실제 모델을 기록하고, 바뀌었으면 직전 값을 반환.

    별칭 drift(설정은 그대로인데 응답 모델이 바뀜) 감시용. 첫 관측은 None.
    I/O 실패는 삼킨다 — 기록이 매매/판단 경로를 막으면 안 된다.
    """
    if not resolved:
        return None
    key = model_cfg or "default"
    p = path or _llm_models_path()
    try:
        state = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    cur = state.get(key) if isinstance(state.get(key), dict) else {}
    prev = cur.get("resolved")
    t = time.time() if now is None else now
    if prev == resolved:
        if t - float(cur.get("seen_at") or 0) < 3600:
            return None     # 같은 값 — 시간당 1회만 갱신(디스크 쓰기 절약)
        changed = None
    else:
        changed = prev
    hist = list(cur.get("history") or [])
    if changed:
        hist.append({"from": prev, "to": resolved, "ts": t})
    state[key] = {"resolved": resolved, "seen_at": t, "history": hist[-20:]}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(p, state)
    except OSError:
        pass
    if changed:
        log.warning("LLM 모델 drift: 설정=%s 응답모델 %s → %s", key, prev, resolved)
        if notify:
            _ntfy("Argus LLM model drift", f"config={key}: {prev} -> {resolved}")
    return changed


def _ntfy(title: str, body: str) -> None:
    """NTFY_TOPIC 있을 때만 단발 알림. 실패는 무시."""
    topic = (os.getenv("NTFY_TOPIC") or "").strip()
    if not topic:
        return
    try:
        import requests
        requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                      headers={"Title": title}, timeout=5)
    except Exception:
        pass


def find_model_aliases(cfg_raw: dict | None, *, _prefix: str = "") -> list[tuple[str, str]]:
    """config 안의 `*model` 키 중 별칭 단독 값(opus·sonnet…) → [(키경로, 값)].

    별칭은 CLI 버전에 따라 가리키는 모델이 조용히 바뀐다(11-01 sonnet drift 사고).
    """
    out: list[tuple[str, str]] = []
    if not isinstance(cfg_raw, dict):
        return out
    for k, v in cfg_raw.items():
        path = f"{_prefix}{k}"
        if isinstance(v, dict):
            out += find_model_aliases(v, _prefix=path + ".")
        elif isinstance(v, str) and str(k).endswith("model") \
                and v.strip().lower() in MODEL_ALIASES:
            out.append((path, v))
    return out


class ClaudeCLIClient:
    """`claude` CLI(Claude Code) 를 호출하는 백엔드 — API 크레딧 대신 구독을 사용.

    봇의 뇌가 `claude -p <프롬프트>` 를 subprocess 로 실행해 판단을 받는다. 인터페이스는
    LLMClient 와 동일(.structured). 단, 구독 사용한도를 나눠 쓰고 CLI 스폰이라 느리다.

    폴백 체인: 주모델 → fallback_model(sonnet 등) → (한도성 실패만, bridge armed 시) cursor_bridge.
    한도인데 브릿지 미준비면 BrainQuotaError(즉시) — 240s 타임아웃 스팸 방지.
    """

    def __init__(self, command: str = "claude", base_args: Sequence[str] = ("-p",),
                 model: str | None = None, extra_args: Sequence[str] = (),
                 timeout: int = 120, cwd: str | None = None,
                 fallback_model: str | None = None,
                 error_dump_path: str | Path | None = "data/claude_cli_error.json",
                 cursor_bridge: Any | None = None,
                 *,
                 require_bridge_armed: bool = True,
                 bridge_armed_max_age_sec: float = 90.0,
                 lean: bool = False,
                 lean_dir: str | Path = "data/llm_lean",
                 effort: str | None = None,
                 json_output: bool = False):
        self._command_cfg = command
        self.command = resolve_claude_command(command)
        if self.command != command:
            log.info("claude 경로 해석: %s -> %s", command, self.command)
        self.base_args = list(base_args)
        self.model = model
        self.extra_args = list(extra_args)
        self.timeout = timeout
        self.cwd = cwd
        self.fallback_model = fallback_model
        self.error_dump_path = Path(error_dump_path) if error_dump_path else None
        self.cursor_bridge = cursor_bridge
        self.require_bridge_armed = bool(require_bridge_armed)
        self.bridge_armed_max_age_sec = float(bridge_armed_max_age_sec)
        # 직전 structured() 가 쓴 백엔드 — BrainWorker 가 mode=bridge|ok 판정에 사용.
        self.last_source: str | None = None
        self.last_model: str | None = model
        self.used_fallback: bool = False
        # 한도 폴백 직전 메시지(예산 계기판). CLI 성공 시 비움.
        self.last_quota_error: str | None = None
        self.last_quota_reset_at: float | None = None
        self.last_quota_kind: str | None = None
        # 추론 강도(--effort). None 이면 CLI 기본값 — CLI 버전 따라 조용히 바뀔 수 있어
        # 판정 품질이 effort 에 민감한 컴포넌트(Athena 등)는 config 로 명시한다.
        self.effort = normalize_effort(effort)
        # 0-B: --output-format json → 실제 응답 모델·토큰 기록. 파싱 실패 시 텍스트 경로.
        self.json_output = bool(json_output)
        self.last_model_resolved: str | None = None
        self.last_usage: dict = {}
        self.last_prompt_rev: str | None = None
        self.last_called_at: float | None = None
        self.lean = bool(lean)
        self.lean_dir = Path(lean_dir)
        if self.lean and self.cwd is None:
            # 빈 작업 폴더 — CLAUDE.md·메모리·git 상태 자동 로드를 피한다.
            lean_cwd = self.lean_dir / "cwd"
            lean_cwd.mkdir(parents=True, exist_ok=True)
            self.cwd = str(lean_cwd)

    def _system_file(self, system: str) -> Path:
        """지시문 → 내용 해시 이름의 파일(같은 지시문은 재사용). 명령줄 길이 제한 회피."""
        import hashlib
        d = self.lean_dir / "sys"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{hashlib.sha256(system.encode('utf-8')).hexdigest()[:16]}.txt"
        if not p.exists():
            p.write_text(system, encoding="utf-8")
        return p.resolve()

    def _invoke(self, prompt: str, model: str | None, extra: Sequence[str] = ()) -> str:
        def _args(cmd: str) -> list[str]:
            a = [cmd, *self.base_args]
            if model:
                a += ["--model", model]
            if self.effort:
                a += ["--effort", self.effort]
            if self.lean:
                a += list(LEAN_ARGS)
            if self.json_output:
                a += ["--output-format", "json"]
            a += self.extra_args
            a += list(extra)
            return a

        # Windows: pythonw(무콘솔) 데몬이 콘솔 앱(claude.exe)을 subprocess 로 부르면 매 호출마다
        # 콘솔 창이 깜빡인다 → CREATE_NO_WINDOW 로 숨긴다(무인 데몬 운영 시 창 튐 방지).
        _kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        command = self.command
        for attempt in range(2):
            try:
                proc = subprocess.run(_args(command), input=prompt, capture_output=True, text=True,
                                      timeout=self.timeout, cwd=self.cwd,
                                      encoding="utf-8", errors="replace", **_kw)
                break
            except subprocess.TimeoutExpired:
                raise ClaudeCLIError(f"claude CLI 응답 시간 초과({self.timeout}s)", rc="timeout")
            except FileNotFoundError:
                if attempt == 0:
                    fresh = resolve_claude_command(self._command_cfg)
                    if fresh == command:
                        raise RuntimeError(
                            f"`{command}` 실행 파일을 찾을 수 없습니다. "
                            "claude CLI 가 PATH 에 있는지 확인하세요.")
                    log.info("claude 경로 재탐색: %s -> %s", command, fresh)
                    command = fresh
                    self.command = fresh
                    continue
                raise RuntimeError(
                    f"`{command}` 실행 파일을 찾을 수 없습니다. "
                    "claude CLI 가 PATH 에 있는지 확인하세요.")
        if proc.returncode != 0:
            # 원인이 stderr 대신 stdout 으로 오는 경우가 많다(사용량 한도·로그인 만료 등) → 둘 다
            # 싣는다. stderr 만 쓰면 2.1.33x 의 "login on this machine has ended" 경고가 stdout 의
            # "Login expired" 를 가려 인증 만료가 일반 실패로 분류됐다(2026-12-01 사고).
            # JSON 모드면 본문(result)을 앞에 둔다 — 원문도 그대로 이어 붙여 한도·인증
            # 마커 판별(is_usage_limit·AUTH_MARKERS)이 텍스트 모드와 같은 결과를 내게 한다.
            parsed = parse_cli_json(proc.stdout) if self.json_output else None
            parts = ((parsed["text"].strip() if parsed else ""),
                     (proc.stdout or "").strip(), (proc.stderr or "").strip())
            detail = " | ".join(x for x in parts if x)
            self._dump_error(proc, model)
            raise ClaudeCLIError(
                f"claude CLI 오류(rc={proc.returncode}): {detail[:600] or '(빈 출력)'}",
                rc=proc.returncode)
        self._last_parsed = None
        if not self.json_output:
            return proc.stdout
        parsed = parse_cli_json(proc.stdout)
        if parsed is None:
            log.debug("claude CLI JSON 파싱 실패 — 텍스트 경로로 폴백")
            return proc.stdout
        if parsed["is_error"]:
            detail = " | ".join(x for x in (parsed["text"].strip(),
                                            (proc.stderr or "").strip()) if x)
            self._dump_error(proc, model)
            raise ClaudeCLIError(f"claude CLI 오류(is_error): {detail[:600] or '(빈 출력)'}",
                                 rc="is_error")
        self._last_parsed = parsed
        return parsed["text"]

    def _dump_error(self, proc, model: str | None) -> None:
        """데몬 진단용 전체 덤프(폴백 전 '주모델' 실패 원인이 남는다)."""
        if self.error_dump_path is None:
            return
        try:
            self.error_dump_path.write_text(json.dumps(
                {"ts": time.time(), "rc": proc.returncode, "model": model,
                 "stdout": (proc.stdout or "")[:3000], "stderr": (proc.stderr or "")[:3000]},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _record_call(self, model: str | None) -> None:
        """직전 성공 호출의 실제 응답 모델·토큰을 노출하고 drift 를 기록한다."""
        parsed = getattr(self, "_last_parsed", None)
        if not parsed:
            return
        self.last_model_resolved = parsed.get("model_resolved")
        self.last_usage = dict(parsed.get("usage") or {})
        try:
            note_resolved_model(model, self.last_model_resolved)
        except Exception as e:  # 기록 실패가 판단을 막지 않게
            log.debug("모델 drift 기록 실패: %s", e)

    def _run(self, prompt: str, extra: Sequence[str] = ()) -> str:
        try:
            out = self._invoke(prompt, self.model, extra)
            self.last_model = self.model
            self.used_fallback = False
            self._record_call(self.model)
            return out
        except ClaudeCLIError as e:
            if self.fallback_model and self.fallback_model != self.model:
                log.warning("claude(%s) 실패 → 폴백 모델 %s 재시도: %s",
                            self.model or "default", self.fallback_model, e)
                out = self._invoke(prompt, self.fallback_model, extra)
                self.last_model = self.fallback_model
                self.used_fallback = True
                self._record_call(self.fallback_model)
                return out
            raise

    def _bridge_inbox_dir(self) -> Path | None:
        b = self.cursor_bridge
        if b is None:
            return None
        d = getattr(b, "inbox_dir", None)
        return Path(d) if d is not None else None

    def structured(self, system: str, user: str, schema: Type[T]) -> T:
        import hashlib
        last = ""
        self.last_source = None
        # 호출마다 초기화 — 직전 호출 값이 이번 결과에 묻어 기록되지 않게.
        self.last_model_resolved = None
        self.last_usage = {}
        self.last_prompt_rev = hashlib.sha256((system or "").encode("utf-8")).hexdigest()[:12]
        self.last_called_at = time.time()
        try:
            for attempt in range(2):
                if self.lean:
                    out = self._run(_build_user_prompt(user, schema, retry=attempt > 0),
                                    extra=("--system-prompt-file", str(self._system_file(system))))
                else:
                    out = self._run(_build_prompt(system, user, schema, retry=attempt > 0))
                data = _extract_json(out)
                if data is not None:
                    try:
                        result = schema.model_validate(data)
                        self.last_source = "cli"
                        self.last_quota_error = None
                        self.last_quota_reset_at = None
                        self.last_quota_kind = None
                        return result
                    except Exception as e:
                        last = str(e)
                else:
                    last = "JSON 추출 실패"
            raise ValueError(f"claude CLI 구조화 출력 실패: {last}")
        except ClaudeCLIError as e:
            if self.cursor_bridge is not None and is_usage_limit(e):
                from ..ops_budget import classify_quota_kind
                reset_at = parse_reset_at(str(e))
                if reset_at is None:
                    reset_at = time.time() + _DEFAULT_QUOTA_COOLDOWN_SEC
                self.last_quota_error = str(e)[:300]
                self.last_quota_reset_at = reset_at
                self.last_quota_kind = classify_quota_kind(str(e)) or "unknown"
                inbox = self._bridge_inbox_dir()
                armed = True
                if self.require_bridge_armed:
                    if inbox is None:
                        armed = False
                    else:
                        armed = is_bridge_armed(
                            inbox, max_age_sec=self.bridge_armed_max_age_sec)
                if not armed:
                    log.warning("claude 한도 소진 + bridge 미무장 → BrainQuotaError: %s", e)
                    raise BrainQuotaError(
                        f"클코 한도 + Cursor 브릿지 미준비: {e}",
                        reset_at=reset_at, bridge_armed=False) from e
                log.warning("claude 한도 소진 → cursor_bridge 폴백: %s", e)
                out = self.cursor_bridge.structured(system, user, schema)
                self.last_source = "bridge"
                # 브릿지 모델은 외부 — 폴백 집계에 넣되 last_model 은 bridge 로 표기
                self.last_model = getattr(self.cursor_bridge, "model", None) or "cursor_bridge"
                self.used_fallback = True
                return out
            raise


class MockLLM:
    """테스트/드라이런용. responder(schema, system, user) -> schema 인스턴스."""

    def __init__(self, responder: Callable[[Type[BaseModel], str, str], BaseModel],
                 model: str = "mock"):
        self._responder = responder
        self.model = model
        self.last_model = model
        self.used_fallback = False
        self.last_source = "mock"

    def structured(self, system: str, user: str, schema: Type[T]) -> T:
        self.last_model = self.model
        self.used_fallback = False
        out = self._responder(schema, system, user)
        if not isinstance(out, schema):
            raise TypeError(f"MockLLM responder 가 {schema.__name__} 를 반환해야 합니다")
        return out
