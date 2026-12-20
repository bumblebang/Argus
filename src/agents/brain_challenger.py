"""1-B 뇌 도전자(challenger) 프롬프트 — 그림자 A/B 전용.

현 결정 프롬프트(decision_agent.SYSTEM, PROTECTED)를 **수정하지 않고**, 그 문구 중 분석에서
손해로 나온 판단 습관 4곳만 정확히 치환한 변형(SYSTEM_B)을 만든다. 치환 대상 문구가 원본에서
사라지거나 두 번 나오면 생성이 실패한다(조용히 어긋난 프롬프트로 실험하지 않게).

- b1 ① 공포 역행 기본값 삭제 — 국면은 비중 근거, 방향은 종목 근거(위험회피 BUY 는 고유 근거 2개+)
     ② 뉴스·공시 추격 금지 — 신규 BUY 의 주 근거로 쓰지 않음
     ③ 셋업 승률(base_rates) 진입 근거 제외
     ④ 진입 자리 — 얕은 눌림(고점 −5~−10%) 우선, 깊은 낙폭 역행은 별도 근거

실행 조건은 cycle_runner 가 정한다: 뇌 신규 매수 동결(new_buys=shadow) **이고**
agents.brain_decision.challenger 가 켜졌을 때만 사이클을 A/B 교대. 동결을 풀면 A 만.
"""
from __future__ import annotations

from . import decision_agent as _da
from .decision_agent import DecisionAgent
from .schemas import DecisionOutput
from ..logging_setup import get_logger

log = get_logger("agents.challenger")

CHALLENGERS = ("b1",)

_B1_EDITS: list[tuple[str, str]] = [
    # ① 공포 역행 — 원칙 줄
    ("- 위험회피(risk_off) 국면에서는 **비중을 낮춰라. 다만 진입 자체를 봉인하지는 마라** —\n"
     "  리스크는 포지션 크기로 관리하고, 방향은 근거로 결정하라(아래 '공포 국면' 항목 참조).",
     "- 국면(regime)·공포 지표는 **비중의 근거일 뿐 방향의 근거가 아니다.** 위험회피(risk_off)·\n"
     "  공포 국면의 신규 BUY 는 그 종목 고유의 근거(실적·수급 전환·도시에 진입존 등) 2개 이상을\n"
     "  수치로 대지 못하면 HOLD 하라(아래 '공포 국면' 항목 참조)."),
    # ① 공포 역행 — 기본값 문단
    ("- **공포는 매수 금지 신호가 아니다.** 좋은 자산이 공포에 싸게 팔리는 국면이 수익의\n"
     "  원천이다. risk_off·fear 라는 이유만으로 기계적으로 HOLD 하거나 비중을 깎지 마라.\n"
     "  반대로 greed/extreme_greed 에서는 추격 매수를 경계하고 이익 실현·비중 축소를 적극\n"
     "  검토하라. **공포에 사고 탐욕에 파는 방향이 기본값이다.**",
     "- **공포는 매수 신호도 매도 신호도 아니다.** 이 시스템 실측에서 위험회피 국면의 역행 BUY 는\n"
     "  HOLD 보다 성과가 나빴다. 공포를 이유로 사지 마라 — 공포 국면에서는 종목 고유 근거의\n"
     "  기준을 높이고 비중을 낮춰라. greed/extreme_greed 에서는 추격 매수를 경계하라."),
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
     "- 뉴스·공시·실적은 보유 thesis 점검(SELL)과 진입 회피 근거로만 써라.\n\n"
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
    if cid == "b1":
        return build_prompt(_da.SYSTEM, _B1_EDITS)
    raise ValueError(f"unknown challenger {cid}")


class ChallengerAgent(DecisionAgent):
    """DecisionAgent 와 같은 인터페이스 — 시스템 프롬프트만 SYSTEM_B."""

    AB_ARM = "B"

    def __init__(self, llm, cid: str = "b1"):
        super().__init__(llm)
        self.cid = cid
        self.SYSTEM = challenger_prompt(cid)   # manager prompt_hash 도 자동 분리

    def decide(self, context_json: str) -> DecisionOutput:
        out = self.llm.structured(self.SYSTEM, context_json, DecisionOutput)
        log.info("결정[도전자 %s]: %s | 제안 %d건", self.cid, out.market_view[:60],
                 len(out.proposals))
        return out


def make_decision_agent(llm, arm: str | None, cid: str | None = None):
    """arm None = A/B 꺼짐(현 뇌). 'A' = 현 뇌(arm 표시). 'B' = 도전자."""
    if arm == "B" and cid:
        return ChallengerAgent(llm, cid)
    agent = DecisionAgent(llm)
    if arm:
        agent.AB_ARM = "A"
    return agent


def challenger_id(v) -> str | None:
    s = str(v or "").strip().lower()
    return s if s in CHALLENGERS else None


def next_arm(last: str | None) -> str:
    return "B" if last == "A" else "A"
