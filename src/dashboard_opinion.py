"""'지도' 탭 맨 위의 투자 의견서와 채점표 — data/state/flow_opinion.json 한 장을 그린다(읽기 전용)."""
from __future__ import annotations

from datetime import datetime
from html import escape

MARKET_KO = {"US": "미국", "KR": "한국"}
OUT = {"내림": "neg", "보합": "muted", "오름": "pos"}


def _pct(v, digits: int = 1) -> str:
    return "–" if v is None else f"{v * 100:+.{digits}f}%"


def _refs(ids: list[str], names: dict) -> str:
    """근거 id 를 사람이 읽는 이름으로."""
    out = []
    for r in ids:
        if r.startswith("L:"):
            out.append("민감도 " + r[2:].replace("US|", "미국 ").replace("KR|", "한국 "))
        elif "|" in r:
            out.append("이익 전망 " + r.replace("US|", "미국 ").replace("KR|", "한국 "))
        else:
            out.append(names.get(r, r))
    return f"<div class=map-note>근거: {escape(' · '.join(dict.fromkeys(out)))}</div>" if out else ""


def _probs(d: dict) -> str:
    rows = []
    for m, p in d["probs"].items():
        u, ix = d["body"]["usual"][m], d["index"][m]
        rows.append(f"<tr><td>{escape(ix['label'])}<div class=map-note>±{ix['cut'] * 100:.0f}% 기준</div></td>" + "".join(
            f"<td class='mono r'><span class={OUT[o]}>{p[o]:.0%}</span><div class=map-note>평소 {u[o]:.0%}</div></td>" for o in OUT)
            + "</tr>")
    return ("<table class=map-tb><tr><th>20거래일 뒤</th><th class=r>내림</th><th class=r>보합</th><th class=r>오름</th></tr>"
            + "".join(rows) + "</table>")


def _opinion(d: dict) -> str:
    b, names = d["body"], d["names"]
    p = [f"<div class=sec>투자 의견서 — {escape(d['asof'])}</div><div class='panel map-wrap'>"
         f"<div style='line-height:1.6'>{escape(b['summary'])}</div>"]
    if b["changed"].strip() not in ("", "없음"):
        p.append(f"<div class=map-note style='margin-top:4px'>지난 의견과 달라진 점: {escape(b['changed'])}</div>")
    p.append("<div style='margin-top:12px'>" + _probs(d) + "</div>")
    p.append("<table class=map-tb style='margin-top:12px'><tr><th class=r>확률</th><th>시나리오</th><th>S&P500</th><th>코스피</th></tr>")
    for s in sorted(b["scenarios"], key=lambda s: -s["prob"]):
        p.append(f"<tr><td class='mono r'><b>{s['prob']}%</b></td><td class=l2><b>{escape(s['name'])}</b>"
                 f"<div style='font-size:12px;line-height:1.5'>{escape(s['story'])}</div>{_refs(s['refs'], names)}</td>"
                 f"<td class={OUT[s['us']]}>{s['us']}</td><td class={OUT[s['kr']]}>{s['kr']}</td></tr>")
    p.append("</table></div><div class=map-cols style='margin-top:12px'>")
    for m, ko in MARKET_KO.items():
        p.append(f"<div class='panel map-wrap'><table class=map-tb><tr><th>{ko} 업종</th><th></th></tr>")
        for side, cls, word in (("good", "b-bull", "나을 것"), ("bad", "b-bear", "못할 것")):
            for x in b[m.lower()][side]:
                p.append(f"<tr><td><b>{escape(x['sector'])}</b><div><span class={cls}>{word}</span></div></td>"
                         f"<td class=l2 style='font-size:12px;line-height:1.5'>{escape(x['why'])}{_refs(x['refs'], names)}</td></tr>")
        p.append("</table></div>")
    p.append("</div>")
    if d.get("watch"):
        p.append("<div class='panel map-wrap' style='margin-top:12px'><table class=map-tb><tr><th>생각이 바뀔 조건</th>"
                 "<th class=r>지금</th><th>닿으면</th></tr>")
        for w in d["watch"]:
            n = w["digits"]
            hit = " <span class=b-bear>닿음</span>" if w["met"] else ""
            sign = "이상" if w["op"] == "위로" else "이하"
            p.append(f"<tr><td>{escape(w['label'])} {w['level']:,.{n}f} {sign}{hit}</td><td class='mono r'>{w['now']:,.{n}f}</td>"
                     f"<td class=l2 style='font-size:12px'>{escape(w['then'])}</td></tr>")
        p.append("</table></div>")
    return "".join(p)


def _score(d: dict) -> str:
    s, enough = d["score"], d["score"]["enough_weeks"]
    p = ["<div class=sec>채점표</div><div class='panel map-wrap'>"]
    if not s["opinions"] and not s["signals"]:
        p.append(f"<span class=muted>아직 채점할 수 있는 예측이 없습니다. 20거래일이 지나면 첫 점수가 나옵니다"
                 f"(첫 의견서 {escape(d['first'] or '')}, 기다리는 의견서 {d['waiting']}장).</span></div>")
        return "".join(p)
    if s["opinions"]:
        p.append("<table class=map-tb><tr><th>의견서</th><th class=r>채점</th><th class=r>겹치지 않는 기간</th><th>지수 확률</th>"
                 "<th class=r>좋게 − 나쁘게 본 업종</th><th class=r>단순 규칙</th></tr>")
        for m, v in s["opinions"].items():
            better = v["rps"] < v["rps_usual"]
            early = f"<div class=map-note>{enough}주가 되어야 판단합니다(지금 {v['weeks']:.0f}주)</div>" if v["weeks"] < enough else ""
            hit = f"<div class=map-note>맞은 비율 {v['spread_hit']:.0%}</div>" if v["spread_hit"] is not None else ""
            p.append(f"<tr><td>{MARKET_KO[m]}{early}</td><td class='mono r'>{v['n']}장</td><td class='mono r'>{v['separate']}개</td>"
                     f"<td>평소 비율보다 {'나음' if better else '못함'}<div class=map-note>{v['rps']:.3f} 대 {v['rps_usual']:.3f}, 작을수록 좋음</div></td>"
                     f"<td class='mono r'>{_pct(v['spread'])}{hit}</td><td class='mono r'>{_pct(v['spread_momentum'])}</td></tr>")
        p.append("</table>")
    if s["signals"]:
        p.append("<table class=map-tb style='margin-top:12px'><tr><th>신호가 켜진 종목은 그 뒤 더 나빴나</th><th class=r>기간</th>"
                 "<th class=r>비교한 주</th><th class=r>겹치지 않는 기간</th><th class=r>평균 차이</th><th class=r>가운데값 차이</th><th class=r>더 나빴던 주</th></tr>")
        for r in s["signals"]:
            p.append(f"<tr><td>{escape(r['signal'])} · {MARKET_KO[r['market']]}<div class=map-note>주마다 평균 {r['on_n']:.0f}종목</div></td>"
                     f"<td class='mono r'>{r['days']}일</td><td class='mono r'>{r['n']}</td><td class='mono r'>{r['separate']}</td>"
                     f"<td class='mono r'>{_pct(r['gap'])}</td><td class='mono r'>{_pct(r['mid'])}</td><td class='mono r'>{r['worse']:.0%}</td></tr>")
        p.append("</table>")
    p.append("<div class=map-note style='margin-top:8px'>매일 쓰는 20거래일 예측은 서로 겹칩니다. 겹치지 않는 기간이 몇 개인지가 실제 증거의 양입니다. "
             "단순 규칙은 최근 3개월 가장 오른 업종 3개를 고르고 가장 내린 3개를 피하는 방법입니다.</div></div>")
    return "".join(p)


def render(d: dict | None, now: float) -> str:
    """지도 탭 안에 넣을 조각. 자료가 없으면 빈 문자열."""
    if not d:
        return ""
    try:
        old = now - float(d["made_at"]) > 54 * 3600
        stale = ("<div class=map-note style='margin-top:10px'><span class=b-bear>갱신 멈춤</span> 마지막 의견서 "
                 f"{datetime.fromtimestamp(d['made_at']).strftime('%m-%d %H:%M')}</div>") if old else ""
        return stale + _opinion(d) + _score(d)
    except Exception as e:  # noqa: BLE001 — 이 조각의 오류가 지도 탭을 막지 않게
        return f"<div class=panel><span class=muted>의견서 표시 오류: {escape(type(e).__name__)}</span></div>"
