"""대시보드 '지도' 탭 — data/state/flow_board.json 한 장을 그린다.

대시보드는 매매 데몬 안에서 돈다. 그래서 수집 DB 나 수집 코드를 건드리지 않고, 수집 쪽이 미리
만들어 둔 파일만 읽는다. 파일이 없거나 깨져도 다른 탭에 영향이 없어야 한다.
"""
from __future__ import annotations

import json
from datetime import datetime
from html import escape
from pathlib import Path

from . import dashboard_opinion

STALE_H = 30
MAP_CSS = """
.map-wrap{overflow-x:auto;}
.map-tb td,.map-tb th{white-space:nowrap;padding:6px 8px;}
.map-tb td.r,.map-tb th.r{text-align:right;}
.map-tb td.l2{white-space:normal;min-width:150px;}
.map-tb tr.g td{color:#8b94a3;font-size:11px;padding-top:14px;letter-spacing:.4px;border-bottom:1px solid #2a3548;}
.map-note{color:#6b7280;font-size:11px;line-height:1.45;margin-top:1px;}
.map-dim{color:#5a6373;}
.map-bar{display:inline-block;position:relative;width:64px;height:6px;border-radius:3px;background:#1c2433;vertical-align:middle;margin-right:6px;}
.map-bar i{position:absolute;top:-2px;width:3px;height:10px;border-radius:2px;background:#5aa9ff;}
.map-cols{display:grid;grid-template-columns:1fr 1fr;gap:12px;}
@media(max-width:820px){.map-cols{grid-template-columns:1fr;}}
"""


def load(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _pct(v, digits: int = 0) -> str:
    """0.123 → +12%. 색은 오르면 초록, 내리면 빨강."""
    if not isinstance(v, (int, float)):
        return "<span class=map-dim>–</span>"
    s = f"{v * 100:+.{digits}f}%"
    cls = "pos" if v > 0.0005 else "neg" if v < -0.0005 else "muted"
    return f"<span class={cls}>{s}</span>"


def _level(r: dict) -> str:
    v, d = r["value"], r.get("digits", 2)
    unit = {"rate": "%", "spread": "%p", "yoy": "%"}.get(r["kind"], "")
    sign = "+" if r["kind"] == "yoy" and v > 0 else ""
    return f"{sign}{v:,.{d}f}{unit}"


def _delta(r: dict, key: str) -> str:
    """지표의 변화. 오르내림이 곧 좋고 나쁨은 아니라서 색을 쓰지 않는다."""
    v = r.get(key)
    if v is None:
        return "<span class=map-dim>–</span>"
    if r["kind"] == "price":
        return f"{v:+.1f}%"
    unit = "%p" if r["kind"] in ("rate", "spread", "yoy") else ""
    return f"{v:+,.{r.get('digits', 2)}f}{unit}"


def _place(r: dict) -> str:
    if r.get("pct") is not None:
        p = r["pct"]
        side = f"상위 {max(1, 100 - p)}%" if p >= 50 else f"하위 {max(1, p)}%"
        return f"<span class=map-bar><i style='left:{p * 0.61:.0f}px'></i></span>{r['years']}년 중 {side}"
    if r.get("from_high") is not None:
        return "1년 최고가" if r["from_high"] > -0.05 else f"1년 최고가보다 {r['from_high']:.0f}%"
    return "–"


def _spark(vals, w: int = 84, h: int = 22) -> str:
    vals = [v for v in vals or [] if isinstance(v, (int, float))]
    if len(vals) < 3:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    xs = [1 + i * (w - 5) / (len(vals) - 1) for i in range(len(vals))]
    ys = [h - 3 - (v - lo) / span * (h - 6) for v in vals]
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    return (f"<svg viewBox='0 0 {w} {h}' width={w} height={h} style='display:block'>"
            f"<polyline fill=none stroke='#5f7ea6' stroke-width='1.4' stroke-linejoin=round points='{pts}'/>"
            f"<circle cx='{xs[-1]:.1f}' cy='{ys[-1]:.1f}' r=2 fill='#5aa9ff'/></svg>")


def _env_html(board: dict) -> str:
    p = ["<div class=sec>환경판 — 금리 · 신용 · 환율</div><div class='panel map-wrap'>"]
    for w in board.get("warnings") or []:
        p.append(f"<div style='margin-bottom:12px'><span class=b-bear>경고</span> {escape(w['text'])}"
                 f"<div class=map-note>{escape(w['basis'])} 기록용이며 매매에는 쓰지 않습니다.</div></div>")
    if not board.get("warnings"):
        p.append("<div class=map-note style='margin-bottom:6px'>켜진 경고 없음. 지금 쓰는 경고는 BAA 회사채 금리차가 "
                 "10년 중 상위 20%일 때 하나뿐입니다.</div>")
    p.append("<table class=map-tb><tr><th>지표</th><th class=r>지금</th><th class=r>1개월</th><th class=r>3개월</th>"
             "<th class=r>1년</th><th>방향</th><th>위치</th><th>1년 흐름</th></tr>")
    group = None
    for r in board.get("env") or []:
        if r["group"] != group:
            group = r["group"]
            p.append(f"<tr class=g><td colspan=8>{escape(group)}</td></tr>")
        note = f"<div class=map-note>오르면: {escape(r['note'])}</div>" if r.get("note") else ""
        p.append(f"<tr><td class=l2>{escape(r['label'])}{note}</td>"
                 f"<td class='mono r' title='{escape(r['date'])}'>{_level(r)}</td>"
                 f"<td class='mono r'>{_delta(r, 'm1')}</td><td class='mono r'>{_delta(r, 'm3')}</td>"
                 f"<td class='mono r'>{_delta(r, 'm12')}</td><td>{escape(r['trend'])}</td>"
                 f"<td>{_place(r)}</td><td>{_spark(r.get('spark'))}</td></tr>")
    p.append("</table></div>")
    return "".join(p)


def _status(r: dict) -> str:
    if r.get("cut"):
        since = f" {r['cut_since'][5:].replace('-', '/')}~" if r.get("cut_since") else ""
        return f"<span class=b-bear>하향{escape(since)}</span>"
    if r.get("suspect"):
        return "<span class=b-neut>집계 오류 의심</span>"
    if r.get("tiny"):
        return "<span class=b-neut>이익이 너무 작음</span>"
    if r.get("chg90") is None:
        return "<span class=b-neut>비교할 과거 없음</span>"
    if not r.get("usable"):
        return "<span class=b-neut>분석가 부족</span>"
    return "<span class=b-bull>상향</span>" if r["chg90"] >= 0.03 else ""


def _rows_html(rows: list[dict]) -> str:
    p = ["<table class=map-tb><tr><th>종목</th><th class=r>7일</th><th class=r>30일</th><th class=r>90일</th>"
         "<th class=r>분석가 30일</th><th class=r>목표가 90일</th><th>목표가가 바뀐 이유</th><th></th></tr>"]
    for r in rows:
        s = r.get("split") or {}
        n = r.get("analysts")
        moved = f"↑{r.get('up30') or 0} ↓{r.get('down30') or 0} / {n}" if n and r["source"] == "yahoo" else f"{n or '–'}곳"
        why = escape(s.get("label") or "–")
        if s.get("eps") is not None:
            why += (f"<div class=map-note>이익 {s['eps']:+.0%} · 배수 {s['multiple']:+.0%}</div>")
        target = f"{_pct(s['target'])}<div class=map-note>{s['firms']}곳</div>" if s else _pct(None)
        p.append(f"<tr><td class=l2>{escape(str(r.get('name') or r['symbol']))}"
                 f"<div class=map-note>{escape(r.get('sector') or '')}</div>"
                 + (f"<div class=map-note>쟁점: {escape(r['issue'])}</div>" if r.get("issue") else "") + "</td>"
                 f"<td class='mono r'>{_pct(r.get('chg7'))}</td><td class='mono r'>{_pct(r.get('chg30'))}</td>"
                 f"<td class='mono r'><b>{_pct(r.get('chg90'))}</b></td><td class='mono r'>{moved}</td>"
                 f"<td class='mono r'>{target}</td><td>{why}</td><td>{_status(r)}</td></tr>")
    p.append("</table>")
    return "".join(p)


def _outlook_html(board: dict) -> str:
    o = board.get("outlook") or {}
    rows = o.get("rows") or []
    held = [r for r in rows if r.get("held")]
    cuts = [r for r in rows if r.get("cut") and not r.get("held")]
    n_under = sum(bool(r.get("undervalued")) and bool(r.get("usable")) for r in rows)
    p = ["<div class=sec>전망판 — 보유 종목의 내년 이익 전망</div><div class='panel map-wrap'>"]
    p.append(_rows_html(held) if held else "<span class=muted>전망 자료가 있는 보유 종목 없음.</span>")
    notes = ["'하향'은 90일 새 10% 넘게 내려가고 분석가가 3명 이상인 경우입니다. 알림일 뿐 매매에는 쓰지 않습니다."]
    if o.get("missing_held"):
        notes.append("전망 자료가 없는 보유 종목: " + ", ".join(o["missing_held"]))
    mk = o.get("markets") or {}
    if mk:
        notes.append("같은 기간 전체 종목 중 하향 비율: " + ", ".join(
            f"{ko} {mk[m]['cut']:.0%}({mk[m]['n']}종목)" for m, ko in (("US", "미국"), ("KR", "국내")) if m in mk))
    p.append("".join(f"<div class=map-note style='margin-top:6px'>{escape(t)}</div>" for t in notes) + "</div>")
    if cuts:
        p.append(f"<div class=sec>저평가 목록 중 이익 전망이 내려간 종목 {len(cuts)}개 / {n_under}개</div>"
                 "<details class='dos-card' data-sym='map:cuts'><summary style='cursor:pointer'>목록 펼치기</summary>"
                 f"<div class=map-wrap>{_rows_html(cuts)}</div></details>")
    return "".join(p)


def _sector_html(board: dict) -> str:
    secs = (board.get("outlook") or {}).get("sectors") or []
    if not secs:
        return ""
    p = ["<div class=sec>업종별 이익 전망 (내년, 90일 변화)</div><div class=map-cols>"]
    for m, ko in (("US", "미국"), ("KR", "국내")):
        p.append(f"<div class='panel map-wrap'><table class=map-tb><tr><th>{ko}</th><th class=r>종목</th><th class=r>가운데값</th>"
                 "<th class=r>3%↑ 오름</th><th class=r>10%↓ 내림</th><th class=r>분석가 쏠림</th></tr>")
        for s in (x for x in secs if x["market"] == m):
            p.append(f"<tr><td>{escape(s['sector'])}</td><td class='mono r'>{s['n']}</td>"
                     f"<td class='mono r'>{_pct(s['median90'], 1)}</td><td class='mono r'>{s['raised']:.0%}</td>"
                     f"<td class='mono r'>{s['cut']:.0%}</td><td class='mono r'>{_pct(s['breadth30'])}</td></tr>")
        p.append("</table></div>")
    p.append("</div><div class=map-note style='margin-top:6px'>분석가 쏠림: 최근 30일에 전망을 올린 분석가와 내린 분석가의 차이. "
             "+100%면 모두 올림, −100%면 모두 내림입니다. 5종목이 안 되는 업종은 뺐습니다.</div>")
    return "".join(p)


def _links_html(board: dict) -> str:
    ln = board.get("links") or {}
    if not ln.get("sectors"):
        return ""
    p = [f"<div class=sec>무엇에 민감한가 — 업종별, 최근 2년 ({escape(str(ln.get('asof') or ''))} 계산)</div><div class=map-cols>"]
    for m, ko in (("US", "미국"), ("KR", "국내")):
        facs = (ln.get("factors") or {}).get(m) or {}
        rows = {k.split("|", 1)[1]: v for k, v in ln["sectors"].items() if k.startswith(m + "|")}
        p.append(f"<div class='panel map-wrap'><table class=map-tb><tr><th>{ko}</th>"
                 + "".join(f"<th class=r>{escape(t)}</th>" for t in facs.values()) + "</tr>")
        for sec in sorted(rows, key=lambda s: -(rows[s].get("시장") or {}).get("beta", 0)):
            cells = []
            for f in facs:
                v = rows[sec].get(f)
                clear = v is not None and abs(v.get("t") or 0) >= 2
                cells.append("<td class='mono r'>" + (_pct(v["beta"], 1) if clear else
                             f"<span class=map-dim>{v['beta'] * 100:+.1f}%</span>" if v else "–") + "</td>")
            p.append(f"<tr><td>{escape(sec)}</td>{''.join(cells)}</tr>")
        p.append("</table></div>")
    p.append("</div><div class=map-note style='margin-top:6px'>다른 요인이 그대로일 때 업종 평균이 얼마나 움직였는지입니다. "
             "흐린 숫자는 우연과 구별되지 않습니다. 국내 종목의 금리·환율 민감도는 다음 해에 이어지지 않아 넣지 않았습니다.</div>")
    return "".join(p)


def render(board: dict | None, now: float, opinion: dict | None = None) -> str:
    p = ['<div class="tabpage page-map">']
    if not board:
        p.append("<div class=panel style='margin-top:18px'><span class=muted>투자 지도 자료가 아직 없습니다. "
                 "06:30과 20:30에 만들어집니다.</span></div></div>")
        return "".join(p)
    try:
        made = float(board.get("generated_at") or 0)
        when = datetime.fromtimestamp(made).strftime("%m-%d %H:%M")
        old = f" <span class=b-bear>{STALE_H}시간 넘게 갱신되지 않음</span>" if now - made > STALE_H * 3600 else ""
        body = [f"<div class=sub style='margin-top:14px'>{when} 기준 · 06:30과 20:30에 갱신 · "
                f"기록용이라 뇌와 밸류의 판단에는 들어가지 않습니다{old}</div>",
                dashboard_opinion.render(opinion, now), _env_html(board), _outlook_html(board), _sector_html(board), _links_html(board)]
        p += body
    except Exception as e:  # noqa: BLE001 — 이 탭의 오류가 관제 화면 전체를 막지 않게
        p.append(f"<div class=panel><span class=muted>지도 표시 오류: {escape(type(e).__name__)}</span></div>")
    p.append("</div>")
    return "".join(p)
