"""1-B 뇌 도전자(challenger) — 같은 입력으로 한 번 더 부르는 그림자 비교 전용.

현 결정 프롬프트(decision_agent.SYSTEM, PROTECTED)를 **수정하지 않고**, 그 문구 중 분석에서
손해로 나온 **신규 매수** 습관 4곳만 정확히 치환한 변형을 만든다. 매도 문구는 A 와 같다 —
매수만 비교한다. 치환 대상 문구가 원본에서 사라지거나 두 번 나오면 생성이 실패한다.

- b2 ① 공포 역행 기본값 삭제 — 위험회피 국면의 신규 BUY 는 종목 고유 근거 2개+
     ② 뉴스·공시 추격 금지 — 신규 BUY 의 주 근거로 쓰지 않음
     ③ 셋업 승률(base_rates) 진입 근거 제외
     ④ 진입 자리 — 얕은 눌림(고점 −5~−10%) 우선, 깊은 낙폭 역행은 별도 근거
  (b1 은 2026-12-20~28 교대 방식으로 쓰던 이전 판. 매도 문구도 달라 종료)

본선은 항상 A 다. 사이클이 끝난 뒤 ShadowRunner 가 같은 입력으로 B 를 부르고 별도 파일에만
적는다. 실행 조건은 cycle_runner 가 정한다: 뇌 신규 매수 동결(new_buys=shadow) **이고**
agents.brain_decision.challenger 가 켜졌을 때만. 동결을 풀면 B 는 꺼진다.
"""
from __future__ import annotations

import copy
import hashlib
import json
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import decision_agent as _da
from .conviction import apply_buy_conviction
from .decision_agent import DecisionAgent
from .manager_id import llm_meta, prompt_hash
from .schemas import DecisionOutput
from ..logging_setup import get_logger

log = get_logger("agents.challenger")

CHALLENGERS = ("b2",)
B_JOURNAL = "brain_ab_b.jsonl"       # decisions.jsonl 옆. 본선 저널과 섞지 않는다
QUEUE_MAX = 8                        # 밀린 B 호출 상한 — 넘치면 버린다(그 사이클은 채점 제외)

_B2_EDITS: list[tuple[str, str]] = [
    # ① 공포 역행 — 원칙 줄
    ("- 위험회피(risk_off) 국면에서는 **비중을 낮춰라. 다만 진입 자체를 봉인하지는 마라** —\n"
     "  리스크는 포지션 크기로 관리하고, 방향은 근거로 결정하라(아래 '공포 국면' 항목 참조).",
     "- 위험회피(risk_off) 국면에서는 **비중을 낮춰라** — 리스크는 포지션 크기로 관리하고, 방향은\n"
     "  근거로 결정하라. 이 국면의 **신규 BUY** 는 그 종목 고유의 근거(실적·수급 전환·도시에 진입존\n"
     "  등) 2개 이상을 수치로 대지 못하면 HOLD 하라(아래 '공포 국면' 항목 참조)."),
    # ① 공포 역행 — 기본값 문단
    ("- **공포는 매수 금지 신호가 아니다.** 좋은 자산이 공포에 싸게 팔리는 국면이 수익의\n"
     "  원천이다. risk_off·fear 라는 이유만으로 기계적으로 HOLD 하거나 비중을 깎지 마라.\n"
     "  반대로 greed/extreme_greed 에서는 추격 매수를 경계하고 이익 실현·비중 축소를 적극\n"
     "  검토하라. **공포에 사고 탐욕에 파는 방향이 기본값이다.**",
     "- **공포는 매수 신호가 아니다.** 이 시스템 실측에서 위험회피 국면의 역행 BUY 는 HOLD 보다\n"
     "  성과가 나빴다. 공포를 이유로 사지 마라 — 공포 국면의 신규 BUY 는 종목 고유 근거의 기준을\n"
     "  높이고 비중을 낮춰라. 보유분은 risk_off·fear 라는 이유만으로 기계적으로 비중을 깎지 마라.\n"
     "  반대로 greed/extreme_greed 에서는 추격 매수를 경계하고 이익 실현·비중 축소를 적극\n"
     "  검토하라. **탐욕에 파는 방향이 기본값이다.**"),
    # ① 공포 역행 — 강도 문단
    ("- 공포가 깊을수록 **태도는 덜 회피적으로, 종목 선별과 손절 규율은 더 엄격하게** 가라.",
     "- 공포가 깊을수록 **종목 선별과 손절 규율을 더 엄격하게** 가라."),
    # ④ 진입 자리 + ② 뉴스 추격 — 새 절(오늘의 렌즈 앞)
    ("\n\n오늘의 렌즈(focus — 있으면 최우선으로 읽어라):",
     "\n\n진입 자리(이 시스템 실측 — 신규 BUY):\n"
     "- 추세가 살아 있는 종목의 **얕은 눌림**(drawdown_pct 고점 대비 −5~−10%, 20일선 근처)을\n"
     "  우선하라. 이 자리가 실측 성과가 가장 좋았다.\n"
     "- −15% 이상 깊은 낙폭의 역행 매수는 구조적 하락이 아니라는 **별도 근거**(실적 확인·수급 전환)\n"
     "  를 thesis 에 수치로 대지 못하면 HOLD 하라.\n\n"
     "뉴스·공시 추격 금지(신규 BUY — 아래 공시·실적 항목의 진입 문구보다 우선):\n"
     "- 당일 뉴스·공시·실적 반응이 **주 근거**인 신규 BUY 는 하지 마라. 이 시스템 실측에서 뉴스가\n"
     "  붙은 종목의 BUY 는 승률이 매우 낮았다(이미 가격에 반영).\n"
     "- 신규 BUY 에서 뉴스·공시·실적은 진입 회피 근거로만 써라. 보유 종목 점검은 이 절과 무관하게\n"
     "  아래 공시·실적·보유 재평가 항목을 그대로 따른다.\n\n"
     "오늘의 렌즈(focus — 있으면 최우선으로 읽어라):"),
    # ② 뉴스 추격 — 후보 공시 문단
    ("- 후보 종목의 공시(route=queue)는 새 재료다: 유상증자·감자·소송 등 희석·리스크 공시는\n"
     "  진입 회피 근거로, 대규모 공급계약·호실적 등은 진입 근거로 반영하라.",
     "- 후보 종목의 공시(route=queue)는 새 재료다: 유상증자·감자·소송 등 희석·리스크 공시는\n"
     "  진입 회피 근거로 반영하라. 대규모 공급계약·호실적 등 호재 공시만으로는 진입하지 마라\n"
     "  (뉴스·공시 추격 금지)."),
    # ③ 셋업 승률
    ("베이스레이트(base_rates — 후보에 있으면 진입 판단의 1차 근거):\n"
     "- 후보의 base_rates 는 \"그 종목이 지금 어떤 셋업 상태이고, 과거 같은 셋업에서 N봉 뒤\n"
     "  승률/평균수익이 어땠는지\"다(예: pullback_reversal 승률 0.62, 평균 +4.1%). 느낌이 아니라\n"
     "  그 종목의 실측 통계이니, 활성 셋업의 승률·수익폭이 좋으면 진입 근거로 적극 인용하고\n"
     "  thesis 에 수치를 명시하라. 승률이 낮거나 평균수익이 음수인 셋업이면 진입을 삼가라.",
     "베이스레이트(base_rates — 참고 정보):\n"
     "- 후보의 base_rates 는 \"그 종목이 지금 어떤 셋업 상태이고, 과거 같은 셋업에서 N봉 뒤\n"
     "  승률/평균수익이 어땠는지\"다. **이 시스템 실측에서 셋업 승률이 좋다고 산 BUY 는 오히려\n"
     "  성과가 나빴다** — 진입 근거로 쓰지 말고 참고만 하라. 평균수익이 음수인 셋업은 회피 근거로\n"
     "  써도 된다."),
]


def build_prompt(base: str, edits: list[tuple[str, str]]) -> str:
    out = base
    for old, new in edits:
        n = out.count(old)
        if n != 1:
            raise ValueError(f"도전자 프롬프트 치환 대상이 {n}회 나옴(1회여야 함): {old[:40]!r}")
        out = out.replace(old, new)
    return out


def challenger_prompt(cid: str) -> str:
    if cid == "b2":
        return build_prompt(_da.SYSTEM, _B2_EDITS)
    raise ValueError(f"unknown challenger {cid}")


class ChallengerAgent(DecisionAgent):
    """DecisionAgent 와 같은 인터페이스 — 시스템 프롬프트만 도전자 판."""

    def __init__(self, llm, cid: str):
        super().__init__(llm)
        self.cid = cid
        self.SYSTEM = challenger_prompt(cid)

    def decide(self, context_json: str) -> DecisionOutput:
        out = self.llm.structured(self.SYSTEM, context_json, DecisionOutput)
        log.info("결정[도전자 %s]: %s | 제안 %d건", self.cid, out.market_view[:60],
                 len(out.proposals))
        return out


def challenger_id(v) -> str | None:
    s = str(v or "").strip().lower()
    return s if s in CHALLENGERS else None


# ---------------------------------------------------------------- 그림자 호출


def shadow_client(llm):
    """본선 LLM 의 복사본 — 같은 모델, 폴백·브릿지·오류 덤프 없음.

    본선 클라이언트를 그대로 쓰면 B 의 한도 오류가 last_source·last_quota_* 에 남아
    뇌 모드(bridge/circuit) 판정을 바꾼다. 다른 모델로 답한 B 는 비교도 안 된다.
    """
    c = copy.copy(llm)
    for attr in ("cursor_bridge", "fallback_model", "error_dump_path"):
        if hasattr(c, attr):
            setattr(c, attr, None)
    return c


@dataclass
class ShadowJob:
    """B 호출 1건 — 전부 A 가 본 시점의 값이다(나중에 다시 조회하지 않는다)."""
    cid: str
    llm: object
    ts: str                                   # A 사이클의 cycle_ts_iso = 짝 키
    context: str
    prices: dict = field(default_factory=dict)
    briefs: dict = field(default_factory=dict)
    features: dict = field(default_factory=dict)
    markets: dict = field(default_factory=dict)
    value_held: list = field(default_factory=list)


class ShadowRunner:
    """도전자를 별도 스레드에서 한 건씩 부르고 파일에만 적는다.

    broker·store 참조가 없어 주문·원장에 닿을 수 없다. 실패하면 오류 행을 남긴다 —
    조용히 빠지면 짝이 안 맞는 이유를 나중에 알 수 없다.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def submit(self, job: ShadowJob) -> bool:
        try:
            self._q.put_nowait(job)
        except queue.Full:
            log.warning("도전자 호출이 밀려 이번 사이클은 건너뜀(%s)", job.ts)
            self._append({**self._head(job), "error": "queue_full"})
            return False
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="brain_challenger",
                                            daemon=True)
            self._thread.start()
        return True

    def _loop(self) -> None:
        while True:
            job = self._q.get()
            try:
                self.run_job(job)
            except Exception as e:
                log.warning("도전자 기록 실패(본선 무관): %s", e)
            finally:
                self._q.task_done()

    @staticmethod
    def _head(job: ShadowJob) -> dict:
        return {"ts": job.ts, "challenger": job.cid,
                "context_sha256": hashlib.sha256(job.context.encode("utf-8")).hexdigest(),
                "value_held": sorted(job.value_held)}

    def run_job(self, job: ShadowJob) -> dict:
        row = self._head(job)
        try:
            agent = ChallengerAgent(job.llm, job.cid)
            out = agent.decide(job.context)
            for p in out.proposals:               # 시장은 코드 권위(본선과 같은 규칙)
                p.market = job.markets.get(p.symbol, p.market)
            audit = apply_buy_conviction(out, job.prices, job.briefs.get,
                                         features_by_sym=job.features)
            row.update({"manager": {"decision": {**llm_meta(job.llm),
                                                 "prompt_hash": prompt_hash(agent.SYSTEM)}},
                        "market_view": out.market_view,
                        "proposals": [p.model_dump() for p in out.proposals],
                        "conviction_code": audit})
        except Exception as e:
            log.warning("도전자 호출 실패(본선 무관): %s", e)
            row["error"] = str(e)[:300]
        row["done_at"] = datetime.now(timezone.utc).isoformat()
        self._append(row)
        return row

    def _append(self, row: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
