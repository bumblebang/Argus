"""국내 실적 공시 읽기 + 예상치(네이버 컨센서스)와 비교.

같은 회사·같은 기간·같은 기준일 때만 비교한다. 2026-08~12 에 기록한 서프라이즈 108건 중
31건이 틀린 값이었다: 자회사 실적(15), 별도 기준(9), 한 달 실적(4), '조원'을 '원'으로 읽음(3).

기준이 같은지는 공시에 함께 적힌 **직전 기간 숫자**로 확인한다 — 네이버의 직전 기간 실적과
같으면 두 자료가 같은 회사·같은 재무제표라는 뜻이다.

모든 금액은 억원으로 맞춰 내보낸다(예상치가 억원이라 단위가 섞이면 읽는 쪽이 헷갈린다).
"""
from __future__ import annotations

import re
from datetime import date
from typing import Callable

UNIT_EOK = {"조원": 1e4, "십억원": 10.0, "억원": 1.0, "백만원": 1e-2, "천원": 1e-5, "원": 1e-8}
LABELS = (("revenue", "매출액"), ("op_profit", "영업이익"), ("net_income", "당기순이익"))
METRICS = tuple(k for k, _ in LABELS)
_TOL, _TOL_EOK = 0.03, 1.0          # 같은 숫자로 볼 오차 — 비율 또는 반올림 1억원
_AMOUNT = r"([△\-]?\(?[\d,]+(?:\.\d+)?\)?|-)"
_DAY = r"(\d{4})-(\d{2})-(\d{2})"


def clean_amount(s: str | None) -> float | None:
    """'1,234' · '(500)' · '△430' → float. '-' 은 결측."""
    t = re.sub(r"[,\s\xa0]", "", str(s or "")).replace("\u2212", "-").replace("\uff0d", "-")
    neg = t.startswith(("-", "△")) or (t.startswith("(") and t.endswith(")"))
    try:
        v = float(t.strip("-△()"))
    except ValueError:
        return None
    return -v if neg else v


def read_form(text: str) -> dict | None:
    """공시 원문(태그 제거) → 표준형. 아는 서식이 아니면 None.

    {kind: quarter|month|year|other, start, end, subsidiary, scope, unit:"억원",
     revenue·op_profit·net_income, prev:{직전 기간(연간은 전년) 값}}
    정정 공시는 앞에 '정정전/정정후' 표가 붙으므로 본 서식이 시작하는 곳부터 읽는다.
    """
    t = re.sub(r"\s+", " ", text)
    title = re.sub(r"\s", "", t[:400])
    yearly = list(re.finditer(r"재무제표의 종류 (연결|별도|개별)", t))
    interim = list(re.finditer(rf"실적기간 당기실적 {_DAY} ?~ ?{_DAY}", t))
    if interim:
        m = interim[-1]
        body, days = t[m.start():], m.groups()
        pat = rf"(?:^|\s){{}} 당해실적 {_AMOUNT} {_AMOUNT}(?= )"
        scope = "consolidated" if "연결실적내용" in body or "연결재무제표기준" in title else "separate"
    elif yearly:
        m = yearly[-1]
        body = t[m.start():]
        d = re.search(rf"시작일 {_DAY}.{{0,40}}?종료일 {_DAY}", body)
        if not d:
            return None
        days = d.groups()
        pat = rf"- {{}}(?: ?\([^)]*\))? {_AMOUNT} {_AMOUNT}(?= )"
        scope = "consolidated" if m.group(1) == "연결" else "separate"
    else:
        return None
    unit = re.search(r"단위 ?[:：]? ?(조원|십억원|억원|백만원|천원|원)", body)
    try:
        start, end = date(*map(int, days[:3])), date(*map(int, days[3:]))
    except ValueError:
        return None
    if not unit or end < start:
        return None
    months = round((end - start).days / 30.4)
    k = UNIT_EOK[unit.group(1)]
    sub = re.search(r"자회사인 (.{1,40}?) ?의 ?주요경영사항", t)
    out: dict = {
        "kind": ({12: "year"} if not interim else {1: "month", 3: "quarter"}).get(months, "other"),
        "start": start.isoformat(), "end": end.isoformat(),
        "subsidiary": sub.group(1).strip() if sub else ("자회사" if "자회사의주요경영사항" in title else None),
        "scope": scope, "unit": "억원", "prev": {}}
    for key, label in LABELS:
        m = re.search(pat.format(label), body)
        cur, prev = (clean_amount(m.group(1)), clean_amount(m.group(2))) if m else (None, None)
        out[key] = None if cur is None else round(cur * k, 2)
        out["prev"][key] = None if prev is None else round(prev * k, 2)
    return out


def same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= max(abs(b) * _TOL, _TOL_EOK)


def prev_quarter(yyyymm: str) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[4:6])
    return f"{y - 1}12" if m == 3 else f"{y}{m - 3:02d}"


def _matching(form: dict, known: dict | None, period: str) -> set[str]:
    """직전 기간 숫자가 네이버와 같은 항목. 별도 기준은 매출·영업이익이 모두 같아야 한다."""
    known = known or {}
    if known.get("period") != period:
        return set()
    hit = {k for k in METRICS if same((form.get("prev") or {}).get(k), known.get(k))}
    return hit if form["scope"] == "consolidated" or {"revenue", "op_profit"} <= hit else set()


def compare(form: dict, consensus: dict | None, basis: dict | None,
            nine_months_fn: Callable[[int, str], dict | None] | None = None) -> dict:
    """→ {is_result, period, scope, revenue·op_profit·net_income(억원), estimates, surprises, note}.

    is_result 는 '그 회사 본인의 분기 실적'인가다. 거짓이면 공시로만 전달하고 실적 결과로
    기록하지 않는다. note 는 비교하지 않은 이유나 계산해 낸 값이라는 설명이다.
    nine_months_fn(연도, scope) -> 1~3분기 누적 {revenue, op_profit}(억원).
    """
    kind, scope = form.get("kind"), form.get("scope")
    end = str(form.get("end") or "")
    period = end[:4] + end[5:7]
    values = {k: form.get(k) for k in METRICS}
    out = {"is_result": False, "period": period, "scope": scope, **values,
           "estimates": {}, "surprises": {}, "note": None}
    span = {"month": f"{end[:4]}년 {int(end[5:7] or 0)}월 한 달", "year": f"{end[:4]}년 한 해",
            "quarter": f"{end[:4]}년 {int(end[5:7] or 0)}월로 끝난 분기"}.get(
                kind, f"{form.get('start')}~{end}")
    if form.get("subsidiary"):
        who = form["subsidiary"]
        out["note"] = (f"{'자회사 ' + who if who != '자회사' else who}의 {span} 실적이다. "
                       "이 종목의 실적이 아니라 예상치와 비교하지 않았다.")
        return out
    if kind not in ("quarter", "year"):
        out["note"] = f"{span} 실적이다. 분기 예상치와 비교하지 않았다."
        return out

    est = consensus if (consensus or {}).get("period") == period else None
    if kind == "year":
        out["note"] = f"{span} 실적이다. 4분기 예상치와 비교하지 않았다."
        usable = _matching(form, (basis or {}).get("last_year"), f"{int(end[:4]) - 1}12")
        if not est or not period.endswith("12") or not nine_months_fn or not usable:
            return out
        nine = nine_months_fn(int(end[:4]), scope) or {}
        q4 = {k: round(values[k] - nine[k], 2) for k in ("revenue", "op_profit")
              if k in usable and values[k] is not None and nine.get(k) is not None}
        if (q4.get("revenue") or 0) <= 0:
            return out
        out.update(dict.fromkeys(METRICS), **q4)
        out["note"] = f"{span} 실적에서 1~3분기 누적을 뺀 4분기 계산값이다."
        usable = set(q4)
    else:
        usable = _matching(form, (basis or {}).get("prev_quarter"), prev_quarter(period))
        if est and not usable:
            out["note"] = (f"{'별도' if scope == 'separate' else '연결'} 기준 실적이다. 직전 분기 숫자가 "
                           "예상치 자료와 같은지 확인되지 않아 비교하지 않았다.")
    out["is_result"] = True
    for k in METRICS:
        e, a = (est or {}).get(k), out[k]
        if k in usable and e and a is not None:
            out["estimates"][k] = e
            out["surprises"][f"{k}_surprise_pct"] = round((a - e) / abs(e) * 100, 2)
    return out
