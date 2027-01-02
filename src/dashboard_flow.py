"""대시보드 '흐름' 탭 — data/state/flow_story/날짜.json 한 장을 그린다.

대시보드는 매매 데몬 안에서 돈다. 수집 DB 나 수집 코드를 건드리지 않고 미리 만들어 둔 파일만 읽는다.
파일이 없거나 깨져도 다른 탭에 영향이 없어야 한다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html import escape
from pathlib import Path

STALE_H = 30
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
FLOW_CSS = """
.fl-card{padding:12px 0;border-top:1px solid #1d2535;}
.fl-card:first-child{border-top:none;padding-top:2px;}
.fl-h{font-weight:600;font-size:14px;margin-right:8px;}
.fl-meta{color:#6b7280;font-size:11px;margin-top:2px;}
.fl-now{margin-top:7px;line-height:1.55;}
.fl-pt{margin:6px 0 0 2px;padding-left:12px;border-left:2px solid #2a3548;line-height:1.5;}
.fl-pt>summary{cursor:pointer;list-style:none;}
.fl-pt>summary::-webkit-details-marker{display:none;}
.fl-pt .d{color:#8b94a3;font-family:ui-monospace,Consolas,monospace;font-size:12px;margin-right:8px;}
.fl-ev{margin:5px 0 2px;padding:0;list-style:none;font-size:12px;color:#8b94a3;line-height:1.55;}
.fl-ev a{color:#8fb4e0;text-decoration:none;}
.fl-sel{background:#141925;color:#cdd4e0;border:1px solid #2a3548;border-radius:7px;padding:4px 8px;font-size:12px;}
"""
SIDE = {"악재": "b-bear", "호재": "b-bull", "혼재": "b-neut"}
INDEX_KO = {"sp500": "S&P500", "kospi": "코스피"}


def days(folder: Path, limit: int = 90) -> list[str]:
    try:
        return sorted((p.stem for p in folder.glob("*.json") if _DAY.fullmatch(p.stem)), reverse=True)[:limit]
    except OSError:
        return []


def load(folder: Path, day: str | None = None) -> dict | None:
    """고른 날짜(없으면 가장 최근). 날짜 모양이 아닌 값은 무시한다."""
    have = days(folder)
    pick = day if day and _DAY.fullmatch(day) and day in have else have[0] if have else None
    if pick is None:
        return None
    try:
        d = json.loads((folder / f"{pick}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {**d, "days": have, "picked": pick, "latest": pick == have[0]} if isinstance(d, dict) else None


def _evidence(i: dict, idx: list[int]) -> str:
    out = []
    for n in idx:
        r = i["refs"][n] if n < len(i["refs"]) else None
        if not r:
            continue
        day, source, title, url = r
        text = escape(title)
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            text = f"<a href='{escape(url, quote=True)}' target=_blank rel='noopener noreferrer'>{text}</a>"
        out.append(f"<li>{escape(day[5:])} {text} <span class=map-dim>{escape(source)}</span></li>")
    return f"<ul class=fl-ev>{''.join(out)}</ul>"


def _after(p: dict) -> str:
    """전환점 뒤 지수의 움직임. 원인이라는 뜻은 아니라서 색을 쓰지 않는다."""
    bits = []
    for name, by in (p.get("after") or {}).items():
        n = "20" if "20" in by else "5"
        bits.append(f"{INDEX_KO.get(name, name)} {n}일 뒤 {by[n] * 100:+.1f}%")
    return f"<div class=map-note>{escape(' · '.join(bits))}</div>" if bits else ""


def _issue(i: dict) -> str:
    tags = f"<span class={SIDE.get(i['side'], 'b-neut')}>{escape(i['side'])}</span> "
    if i["state"] != "진행":
        tags += f"<span class=b-neut>{escape(i['state'])}</span> "
    meta = f"{i['since'][5:]}부터 · 마지막 소식 {i['last'][5:]}"
    if i.get("affects"):
        meta += " · " + "·".join(i["affects"])
    p = [f"<div class=fl-card><span class=fl-h>{escape(i['title'])}</span>{tags}<div class=fl-meta>{escape(meta)}</div>"]
    for pt in i.get("points") or []:
        tent = " <span class=map-dim>(가안)</span>" if pt["stage"] != "확정" else ""
        p.append(f"<details class=fl-pt><summary><span class=d>{escape(pt['date'][5:])}</span>{escape(pt['text'])}{tent}"
                 f"{_after(pt)}</summary>{_evidence(i, pt['refs'])}</details>")
    p.append(f"<details class=fl-pt style='border-color:#5aa9ff'><summary><span class=d>지금</span>{escape(i['now'] or '')}"
             f"</summary>{_evidence(i, i['now_refs'])}</details></div>")
    return "".join(p)


def _symbol(s: dict) -> str:
    return (f"<div class=sub style='margin-top:12px'><b style='color:#e6e9ef'>{escape(s['name'])}</b> "
            f"<span class=map-dim>{escape(s['symbol'])}</span></div>" + "".join(_issue(i) for i in s["issues"]))


def _fold(key: str, title: str, body: str) -> str:
    return (f"<details class='dos-card' data-sym='flow:{escape(key, quote=True)}' style='margin-bottom:8px'>"
            f"<summary style='cursor:pointer;padding:10px 14px'>{title}</summary>"
            f"<div style='padding:0 14px 12px'>{body}</div></details>")


def _head(d: dict, now: float) -> str:
    made = float(d.get("generated_at") or 0)
    old = (f" <span class=b-bear>{STALE_H}시간 넘게 갱신되지 않음</span>"
           if d.get("latest") and now - made > STALE_H * 3600 else "")
    opts = "".join(f"<option value='{x}'{' selected' if x == d['picked'] else ''}>{x}</option>" for x in d["days"])
    return (f"<div class=sub style='margin-top:14px'><form method=get action='/' style='display:inline'>"
            f"<select class=fl-sel name=flow onchange='this.form.submit()'>{opts}</select></form> "
            f"{datetime.fromtimestamp(made).strftime('%m-%d %H:%M')}에 봇이 알고 있던 내용 · "
            f"기록용이라 뇌와 밸류의 판단에는 들어가지 않습니다{old}</div>")


def render(d: dict | None, now: float) -> str:
    p = ['<div class="tabpage page-flow">']
    if not d:
        p.append("<div class=panel style='margin-top:18px'><span class=muted>흐름 기록이 아직 없습니다. "
                 "06:30과 20:30에 만들어집니다.</span></div></div>")
        return "".join(p)
    try:
        body = [_head(d, now)]
        held = [s for s in d["symbols"] if s["held"]]
        rest = [s for s in d["symbols"] if not s["held"]]
        body.append("<div class=sec>보유 종목</div><div class=panel>")
        body.append("".join(_symbol(s) for s in held) or "<span class=muted>이어지는 쟁점이 있는 보유 종목 없음.</span>")
        if d.get("quiet_held"):
            body.append("<div class=map-note style='margin-top:10px'>최근 쟁점이 없는 보유 종목: "
                        f"{escape(', '.join(d['quiet_held']))}. 좋은 소식이라는 뜻은 아닙니다.</div>")
        body.append("</div><div class=sec>시장 공통</div><div class=panel>")
        body.append("".join(_issue(i) for i in d["common"]) or "<span class=muted>없음</span>")
        body.append("<div class=map-note style='margin-top:10px'>문장을 누르면 근거 기사가 나옵니다. 지수의 움직임은 "
                    "사건 직전 종가와 비교한 것이며, 그 사건 때문이라는 뜻은 아닙니다.</div></div>")
        body.append("<div class=sec>업종</div>")
        for s in d["sectors"]:
            links = "".join(f"<div class=fl-card><span class=map-dim>시장 공통 ›</span> {escape(x['title'])}"
                            f"<div class=map-note>{escape(x['how'])}</div></div>" for x in s["common"])
            title = f"<b>{escape(s['sector'])}</b> <span class=map-dim>{escape(' · '.join(i['title'] for i in s['issues']))}</span>"
            body.append(_fold("sec:" + s["sector"], title, links + "".join(_issue(i) for i in s["issues"])))
        if rest:
            body.append(_fold("rest", f"<b>그 밖의 종목 {len(rest)}개</b> <span class=map-dim>후보·저평가 목록</span>",
                              "".join(_symbol(s) for s in rest)))
        p += body
    except Exception as e:  # noqa: BLE001 — 이 탭의 오류가 관제 화면 전체를 막지 않게
        p.append(f"<div class=panel><span class=muted>흐름 표시 오류: {escape(type(e).__name__)}</span></div>")
    p.append("</div>")
    return "".join(p)
