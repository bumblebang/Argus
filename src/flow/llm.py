"""투자 지도의 AI 호출 — 비용 상한, 뇌 우선, 호출 기록. 도구를 주지 않는 순수 문장 작업만 한다."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..logging_setup import get_logger
from .store import FlowStore

log = get_logger("src.flow")
_KST = ZoneInfo("Asia/Seoul")
T = TypeVar("T", bound=BaseModel)
MODEL = "claude-sonnet-5-5"      # 2027-01-01 시험에서 쓴 모델. 바꾸려면 근거 대조 시험을 다시 한다
DAILY_CAP_USD = 2.0
GUESS_USD = 0.10                 # 아직 끝나지 않은 호출을 이만큼으로 잡아 상한을 넘지 않게 한다


class CapReached(RuntimeError):
    """오늘 쓸 수 있는 금액을 다 썼다."""


class BrainFirst(RuntimeError):
    """뇌가 한도·인증 문제로 정상이 아니다 → 구독 사용량을 뇌에 남긴다."""


def brain_ok(state_dir: Path) -> bool:
    from ..engine.brain_mode import load_mode
    return load_mode(state_dir / "brain_mode.json")["mode"] == "ok"


def day_start(now: float) -> float:
    return datetime.fromtimestamp(now, _KST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def spent(st: FlowStore, since: float, *, backfill: bool = False) -> float:
    return st.conn.execute("SELECT coalesce(sum(cost_usd),0) FROM ai_runs WHERE started_at>=? AND backfill=?",
                           (since, int(backfill))).fetchone()[0]


@dataclass
class Caller:
    """한 회차의 호출 창구. 여러 스레드가 함께 쓴다."""
    db: Path
    make: Callable[[], object]   # 호출마다 새 클라이언트(ClaudeCLIClient 는 마지막 호출 상태를 들고 있다)
    cap: float = DAILY_CAP_USD
    backfill: bool = False
    gate: Callable[[], bool] = lambda: True
    now: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _flying: int = 0
    capped: bool = False

    def _reserve(self) -> None:
        with self._lock, FlowStore(self.db) as st:
            # 과거분 채우기는 하루 상한과 따로 센다
            used = spent(st, 0.0 if self.backfill else day_start(self.now), backfill=self.backfill)
            if used + (self._flying + 1) * GUESS_USD > self.cap:
                self.capped = True
                raise CapReached(f"{used:.2f}달러 사용, 상한 {self.cap:.2f}달러")
            self._flying += 1

    def ask(self, task: str, system: str, payload: dict, schema: type[T], *, facts: int = 0) -> tuple[T, int]:
        """(응답, 기록 번호). 실패도 기록에 남긴다."""
        if not self.gate():
            raise BrainFirst("뇌가 정상 상태가 아님")
        self._reserve()
        t0, llm, err, out = time.time(), self.make(), None, None
        try:
            out = llm.structured(system, json.dumps(payload, ensure_ascii=False, separators=(",", ":")), schema)
        except Exception as e:
            err = e
        finally:
            u = dict(getattr(llm, "last_usage", None) or {})
            with self._lock, FlowStore(self.db) as st:
                self._flying -= 1
                with st.conn:
                    rid = st.conn.execute(
                        "INSERT INTO ai_runs(task,started_at,ended_at,ok,model,prompt_rev,cost_usd,tokens_in,tokens_out,"
                        "facts,backfill,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (task, t0, time.time(), int(err is None),
                         getattr(llm, "last_model_resolved", None) or getattr(llm, "model", None),
                         getattr(llm, "last_prompt_rev", None), u.get("cost_usd"), _tokens_in(u), u.get("tokens_out"),
                         facts, int(self.backfill),
                         json.dumps({"error": f"{type(err).__name__}: {err}"[:300]} if err else {}, ensure_ascii=False))
                    ).lastrowid
        if err is not None:
            raise err
        return out, rid


def _tokens_in(u: dict) -> int | None:
    vals = [u.get(k) for k in ("tokens_in", "cache_read", "cache_creation")]
    return sum(v for v in vals if v) if any(vals) else None


def note(db: Path, run_id: int, *, kept: int, rejected: int, problems: list[str]) -> None:
    """검사 결과를 호출 기록에 덧붙인다."""
    with FlowStore(db) as st, st.conn:
        st.conn.execute("UPDATE ai_runs SET kept=?, rejected=?, detail=? WHERE id=?",
                        (kept, rejected, json.dumps({"problems": problems[:12]}, ensure_ascii=False), run_id))


def client_factory(raw: dict, data_dir: Path, *, model: str | None = None, timeout: int = 240) -> Callable[[], object]:
    from ..agents.llm import ClaudeCLIClient
    cfg = (raw.get("flow") or {}).get("ai") or {}

    def make():
        return ClaudeCLIClient(command=(raw.get("agents") or {}).get("claude_command", "claude"),
                               model=model or cfg.get("model") or MODEL, effort=cfg.get("effort", "medium"),
                               lean=True, lean_dir=data_dir / "llm_lean", json_output=True, timeout=timeout,
                               error_dump_path=data_dir / "state" / "flow_cli_error.json")
    return make
