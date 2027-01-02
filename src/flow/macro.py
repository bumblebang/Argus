"""환경판 — 금리·신용·환율·물가를 '지금 값 + 방향 + 위치'로 읽는다. 계산만 하고 AI 는 쓰지 않는다.

값 하나만 주면 '금리 5%'가 오르는 중인지 꺾였는지 알 수 없다. 그래서 늘 1·3·12개월 변화와 지난
10년 중 위치를 함께 낸다. 여기 나온 경고는 기록일 뿐 매매 신호가 아니다.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import pstdev
from typing import Callable

from .store import FlowStore

Points = list[tuple[date, float]]
YEARS = 10
HORIZONS = {"m1": 30, "m3": 91, "m12": 365}
MOVE_Z = 0.5                     # 평소 변동의 절반을 넘어야 '움직였다'고 부른다
TURN_Z = 0.25                    # 3개월 방향과 반대로 이만큼 움직이면 '꺾임'
CREDIT_WARN_PCT = 80


@dataclass(frozen=True)
class Row:
    key: str
    group: str
    label: str
    kind: str                    # rate(%) | spread(%p) | index | price | yoy(%) | count
    inputs: tuple[str, ...]
    fn: Callable[..., Points]
    note: str                    # 오르면 무슨 뜻인가
    monthly: bool = False
    digits: int = 2


def _raw(a: Points) -> Points:
    return a


def _minus(a: Points, b: Points) -> Points:
    other = dict(b)
    return [(d, v - other[d]) for d, v in a if d in other]


def _ratio(a: Points, b: Points) -> Points:
    other = dict(b)
    return [(d, v / other[d]) for d, v in a if other.get(d)]


def _implied(a: Points) -> Points:
    return [(d, 100.0 - v) for d, v in a]


def _yoy(a: Points) -> Points:
    have = dict(a)
    out = []
    for d, v in a:
        base = have.get(d.replace(year=d.year - 1)) if (d.month, d.day) != (2, 29) else None
        if base:
            out.append((d, (v / base - 1) * 100))
    return out


def _step(a: Points) -> Points:
    return [(d, v - a[i][1]) for i, (d, v) in enumerate(a[1:])]


BOARD: tuple[Row, ...] = (
    Row("us_10y", "금리", "미국 10년 금리", "rate", ("us_10y",), _raw, "주식 전체, 특히 비싼 성장주에 부담"),
    Row("us_2y", "금리", "미국 2년 금리", "rate", ("us_2y",), _raw, "시장이 기준금리 인상(또는 늦은 인하)을 예상"),
    Row("us_real_10y", "금리", "미국 10년 실질금리", "rate", ("us_real_10y",), _raw, "먼 미래 이익의 가치가 줄어 성장주에 부담"),
    Row("us_infl_10y", "금리", "미국 기대물가(10년)", "rate", ("us_infl_10y",), _raw, "물가 걱정이 커짐"),
    Row("us_curve", "금리", "미국 장단기 금리차", "spread", ("us_10y_2y",), _raw, "은행 수익에 유리. 마이너스면 경기 둔화 걱정"),
    Row("fed_implied", "금리", "금리 선물이 보는 미국 기준금리", "rate", ("fed_futures",), _implied, "이번 달 기준금리가 오른다고 봄"),
    Row("kr_base", "금리", "한국 기준금리", "rate", ("kr_base",), _raw, "대출이 많은 기업·부동산에 부담"),
    Row("kr_3y", "금리", "한국 국고채 3년", "rate", ("kr_3y",), _raw, "한국은행이 금리를 올리거나 늦게 내린다고 봄"),
    Row("kr_10y", "금리", "한국 국고채 10년", "rate", ("kr_10y",), _raw, "국내 주식의 할인율이 올라감"),
    Row("us_baa_spread", "신용", "미국 BAA 회사채 금리차", "spread", ("us_baa_spread",), _raw, "기업 부도 걱정이 커짐"),
    Row("us_hy_spread", "신용", "미국 투기등급 회사채 금리차", "spread", ("us_hy_spread",), _raw, "약한 기업의 자금줄이 조여짐"),
    Row("us_ig_spread", "신용", "미국 투자등급 회사채 금리차", "spread", ("us_ig_spread",), _raw, "튼튼한 기업까지 걱정이 번짐"),
    Row("us_fin_cond", "신용", "미국 금융여건 지수", "index", ("us_fin_cond",), _raw, "돈 구하기가 어려워짐(0보다 크면 평소보다 빡빡)"),
    Row("kr_credit", "신용", "한국 회사채(AA-) 금리차", "spread", ("kr_aa_3y", "kr_3y"), _minus, "국내 기업의 자금줄이 조여짐"),
    Row("kr_credit_low", "신용", "한국 BBB-와 AA- 금리차", "spread", ("kr_bbb_3y", "kr_aa_3y"), _minus, "약한 국내 기업부터 어려워짐"),
    Row("usdkrw", "환율·원자재", "원/달러", "price", ("usdkrw",), _raw, "외국인 매도 압력. 수출 기업엔 일부 도움", digits=1),
    Row("dollar_index", "환율·원자재", "달러지수", "price", ("dollar_index",), _raw, "신흥국 자금 이탈, 원자재에 부담"),
    Row("oil", "환율·원자재", "국제유가(WTI)", "price", ("oil",), _raw, "에너지에 유리, 항공·화학과 물가에 부담"),
    Row("copper", "환율·원자재", "구리", "price", ("copper",), _raw, "세계 제조업 수요가 좋아짐"),
    Row("gold", "환율·원자재", "금", "price", ("gold",), _raw, "안전자산 선호 또는 실질금리 하락 기대", digits=0),
    Row("vix", "주가·변동성", "미국 공포지수", "index", ("vix",), _raw, "주가가 크게 흔들릴 것으로 봄", digits=1),
    Row("vix_term", "주가·변동성", "공포지수 1개월÷3개월", "index", ("vix", "vix_3m"), _ratio, "1보다 크면 당장의 충격이 더 크다는 뜻"),
    Row("bond_vol", "주가·변동성", "미국 채권 변동성", "index", ("bond_vol",), _raw, "금리 전망이 엇갈려 시장이 불안", digits=1),
    Row("sp500", "주가·변동성", "S&P500", "price", ("sp500",), _raw, "", digits=0),
    Row("nasdaq", "주가·변동성", "나스닥", "price", ("nasdaq",), _raw, "", digits=0),
    Row("semis_etf", "주가·변동성", "미국 반도체 ETF", "price", ("semis_etf",), _raw, "국내 반도체에 가장 꾸준히 이어지는 바깥 지표"),
    Row("kospi", "주가·변동성", "코스피", "price", ("kospi",), _raw, "", digits=0),
    Row("kosdaq", "주가·변동성", "코스닥", "price", ("kosdaq",), _raw, "", digits=0),
    Row("us_cpi", "실물·물가", "미국 소비자물가(1년 전 대비)", "yoy", ("us_cpi",), _yoy, "기준금리를 내리기 어려워짐", True, 1),
    Row("us_unemployment", "실물·물가", "미국 실업률", "rate", ("us_unemployment",), _raw, "경기가 식는 중", True, 1),
    Row("us_payrolls", "실물·물가", "미국 취업자 증가(천 명)", "count", ("us_payrolls",), _step, "경기가 좋음", True, 0),
    Row("us_jobless", "실물·물가", "미국 신규 실업수당(건)", "count", ("us_jobless",), _raw, "해고가 늘어남", digits=0),
    Row("kr_exports", "실물·물가", "한국 수출(1년 전 대비)", "yoy", ("kr_exports",), _yoy, "국내 수출 기업의 매출이 늘어남", True, 1),
)


def _at(pts: Points, day: date, slack: int) -> float | None:
    """그날 또는 직전의 값. 너무 오래된 값뿐이면 없음."""
    i = bisect_right(pts, (day, math.inf)) - 1
    return pts[i][1] if i >= 0 and (day - pts[i][0]).days <= slack else None


def _change(kind: str, now: float, then: float | None) -> float | None:
    if then is None:
        return None
    if kind != "price":
        return now - then
    return (now / then - 1) * 100 if then else None


def _usual_move(pts: Points, kind: str, slack: int) -> float | None:
    """지난 5년의 한 달 변화가 보통 얼마나 되나(표준편차)."""
    last = pts[-1][0]
    moves = []
    for k in range(1, 61):
        a, b = _at(pts, last - timedelta(days=30 * k), slack), _at(pts, last - timedelta(days=30 * (k - 1)), slack)
        if a is not None and b is not None and (c := _change(kind, b, a)) is not None:
            moves.append(c)
    return pstdev(moves) if len(moves) >= 12 else None


def _trend(m1: float | None, m3: float | None, sd: float | None) -> str:
    if m1 is None or m3 is None or not sd:
        return "–"
    z1, z3 = m1 / sd, m3 / (sd * math.sqrt(3))
    if abs(z3) <= MOVE_Z:
        return "최근 오르기 시작" if z1 > MOVE_Z else "최근 내리기 시작" if z1 < -MOVE_Z else "제자리"
    if z3 > 0:
        return "오르다 최근 꺾임" if z1 < -TURN_Z else "오르는 중"
    return "내리다 최근 반등" if z1 > TURN_Z else "내리는 중"


def read_row(row: Row, inputs: list[Points], *, today: date) -> dict | None:
    """지표 한 줄. 자료가 없으면 None."""
    pts = [p for p in row.fn(*inputs) if p[0] <= today]
    if len(pts) < 2:
        return None
    day, now = pts[-1]
    slack = 45 if row.monthly else 14
    ch = {k: _change(row.kind, now, _at(pts, day - timedelta(days=n), slack)) for k, n in HORIZONS.items()}
    past = [(d, v) for d, v in pts if d > day - timedelta(days=int(365.25 * YEARS))]
    years = (day - past[0][0]).days / 365.25
    out = {"key": row.key, "group": row.group, "label": row.label, "kind": row.kind, "digits": row.digits,
           "note": row.note, "date": day.isoformat(), "value": now, **ch,
           "trend": _trend(ch["m1"], ch["m3"], _usual_move(pts, row.kind, slack)),
           "pct": None, "from_high": None, "years": int(years + 0.1)}
    if row.kind == "price":                       # 길게 오르는 가격은 '10년 중 위치'가 늘 높게 나온다
        high = max(v for d, v in past if d > day - timedelta(days=365))
        out["from_high"] = (now / high - 1) * 100 if high else None
    elif years >= 2:
        out["pct"] = round(100 * sum(v <= now for _, v in past) / len(past))
    year = [v for d, v in past if d > day - timedelta(days=400 if row.monthly else 365)]
    step = max(1, len(year) // 52)
    out["spark"] = [round(v, 4) for v in year[::-1][::step][::-1]]
    return out


def read_board(st: FlowStore, *, today: date, known_at: float | None = None) -> list[dict]:
    """환경판 전체. known_at 을 주면 그 시각에 알고 있던 값만으로 만든다."""
    cache: dict[str, Points] = {}

    def get(name: str) -> Points:
        if name not in cache:
            cache[name] = [(date.fromisoformat(d), v) for d, v in sorted(st.series(name, known_at=known_at).items())]
        return cache[name]

    rows = (read_row(r, [get(n) for n in r.inputs], today=today) for r in BOARD)
    return [r for r in rows if r]


def warnings(rows: list[dict]) -> list[dict]:
    """과거 자료로 직접 확인한 것만 경고로 쓴다. 지금은 회사채 금리차 하나."""
    out = []
    for r in rows:
        if r["key"] == "us_baa_spread" and r["pct"] is not None and r["pct"] >= CREDIT_WARN_PCT:
            out.append({"kind": "env_credit", "subject": r["key"], "value": r["value"],
                        "text": f"{r['label']}가 최근 {r['years']}년 중 상위 {max(1, 100 - r['pct'])}%로 높습니다.",
                        "basis": "1988년 이후 이럴 때 60거래일 안에 S&P500이 10% 넘게 빠진 비율은 30%, "
                                 "평소는 7%였습니다. 다만 2013년 이후에는 효과가 없었습니다."})
    return out
