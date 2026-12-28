"""측정 푸시(신호 채점·주간 리포트)용 쉬운 말 — 용어·표기를 한곳에서 정한다.

상세 리포트(md)와 저장 JSON 은 원래 용어를 그대로 쓴다. 여기는 폰으로 가는 줄만 다룬다.
"""
from __future__ import annotations

from email.header import Header

MARKET_KO = {"KR": "한국", "US": "미국"}
STATUS_KO = {"effective": "도움 됨", "harmful": "역효과", "inconclusive": "판단 보류",
             "no_data": "데이터 없음"}
_STATUS_WHY = {"effective": "기대대로 맞고 있어요", "harmful": "기대와 반대로 가고 있어요",
               "inconclusive": "아직 차이가 뚜렷하지 않아요"}
# (신호 id, 비교 이름) → 무엇을 묻는 신호인가. 없는 조합은 원래 이름으로 나간다.
SIGNAL_KO = {
    ("athena.stance", "bullish − neutral"): "Athena '강세' 종목이 '중립'보다 나은가",
    ("athena.stance", "neutral − bearish"): "Athena '중립' 종목이 '약세'보다 나은가",
    ("athena.conviction", "bullish 내 상위 − 하위 절반"): "Athena 확신이 클수록 더 나은가",
    ("brain.selection", "buy − hold"): "뇌가 사자고 한 종목이 관망 종목보다 나은가",
    ("validator.verdict", "approved − vetoed"): "검증 통과 종목이 거부 종목보다 나은가",
    ("value.stance", "undervalued − fair"): "'저평가' 종목이 '적정'보다 나은가",
    ("value.stance", "fair − value_trap"): "'적정' 종목이 '가치함정'보다 나은가",
    ("value.timing_gate", "pass − fail"): "밸류 타이밍 통과 종목이 탈락 종목보다 나은가",
    ("strategy.fit", "fit − other"): "종목에 맞는 전략을 쓴 제안이 나머지보다 나은가",
}


def market(m: str) -> str:
    return MARKET_KO.get(m, m)


def signal_change(sid: str, mkt: str, name: str, before: str, after: str) -> str:
    what = SIGNAL_KO.get((sid, name)) or f"{sid} {name}"
    why = _STATUS_WHY.get(after)
    return (f"{market(mkt)} · {what}: {STATUS_KO.get(before, before)} → "
            f"{STATUS_KO.get(after, after)}" + (f" ({why})" if why else ""))


def vs_index(ret: float | None, bench: float | None) -> str:
    """수익률(비율)과 지수 비교. 표시한 숫자끼리 빼서 눈으로 검산이 맞게 한다."""
    if ret is None:
        return "데이터 없음"
    r = round(ret * 100, 1)
    if bench is None:
        return f"{r:+.1f}%"
    b = round(bench * 100, 1)
    d = round(r - b, 1)
    cmp_ = "지수와 같음" if d == 0 else f"지수({b:+.1f}%)보다 {abs(d):.1f}%p {'좋음' if d > 0 else '나쁨'}"
    return f"{r:+.1f}% · {cmp_}"


def progress(n: int, need: int, judge: str | None) -> str:
    """표본이 모자라면 진행 건수, 다 모이면 결론."""
    return f"아직 판단하기 일러요 ({n}/{need}건)" if n < need else f"결론: {judge}"


def title_header(title: str) -> str:
    """HTTP 헤더는 latin-1 만 — 한글 제목은 RFC 2047 로 싼다(ntfy 가 풀어 준다)."""
    return title if title.isascii() else Header(title, "utf-8", maxlinelen=0).encode()
