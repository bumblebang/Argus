"""쟁점 장부 — 여러 날에 걸쳐 시장·업종·종목을 움직이는 '원인'의 기록. AI 가 낸 초안을 규칙으로 거른다.

AI 는 어떤 사건이 같은 원인인지와 문장을 쓰고, 나머지는 여기서 코드가 정한다.
- 근거 번호가 실제로 있고 날짜가 맞는가. 문장 속 숫자가 근거에 있는가.
- 하루치 근거뿐인 새 원인은 '후보'. 7일 안에 다른 날 근거가 오면 승격한다.
- 소식이 끊기면 '조용함'. 열린 쟁점 수도 제한한다.
- 고치지 않고 쌓는다: 예전 문장은 유효 기간이 닫힐 뿐 남는다.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from .store import FlowStore

COMMON, SECTOR, SYMBOL = "common", "sector", "symbol"
LAYER_KO = {COMMON: "공통", SECTOR: "업종", SYMBOL: "종목"}
LIVE = ("진행", "완화", "반전")                 # 화면과 판단 재료에 쓰는 상태
OPEN = (*LIVE, "후보")
QUIET, CLOSED, EXPIRED, MERGED = "조용함", "종료", "만료", "합침"
QUIET_DAYS = {COMMON: 14, SECTOR: 14, SYMBOL: 21}
LIMIT = {COMMON: 8, SECTOR: 4, SYMBOL: 3}
CANDIDATE_DAYS = 7
RESUME_DAYS = 60                 # 조용해진 지 이 안이면 같은 번호로 다시 이어 쓸 수 있다
TITLE_MAX, TEXT_MAX = 60, 240    # 넘으면 한 번 다시 쓰게 한다
SAME_CAUSE = 0.5                 # 업종 초안의 근거가 이만큼 공통 쟁점의 근거와 겹치면 같은 원인으로 본다

# 이 공시가 새로 나온 종목은 '조용함'으로 둘 수 없다
MUST = re.compile("증자|사채|합병|분할|영업양[수도]|취득결정|처분결정|실적|감자|최대주주변경|거래정지|상장폐지"
                  "|횡령|배임|회생|부도|생산중단")


# 결과일 뿐인 주가 움직임. 문장이 이것으로 끝나면 원인을 쓴 것이 아니다
PRICE_MOVE = re.compile(r"(주가|증시|코스피|코스닥|나스닥|다우|S&P|지수|관련주|[가-힣A-Z]주|삼전닉스|삼성전자|하이닉스)(?:[^.]|\.\d){0,40}"
                        r"(급락|급등|폭락|폭등|하락|상승|반등|강세|약세|신고가|신저가)[^.]{0,12}(마감|했다|였다|보였다|기록했다|됐다)\.?\s*$")
# 일어난 일이 아니라 누군가의 말 — 전환점으로는 조용히 뺀다
COMMENT = re.compile(r"(분석|전망|기대|평가|관측|지적|해석|의견|주장)(이|가|도)?\s*(나왔|제기|이어졌|거론|잇따)[^.]{0,8}\.?\s*$|(주목|부각)(받았|됐|되었)다\.?\s*$")
# '근거에는 수치가 없다' 처럼 사건이 아니라 기록에 대해 하는 말
META = re.compile(r"제목만으로|제공된 (근거|자료)|(근거|자료)(에는|에서는|만으로)[^.]{0,20}(없|않|알 수|모르)|(수치|내용|규모|방향)[은는이가]? [^.]{0,12}(알 수 없|확인되지 않|드러나지 않|공개되지 않)")
FOREIGN = re.compile("[\u3040-\u30ff\u0400-\u04ff\u0e00-\u0e7f\u0600-\u06ff]")      # 가나·키릴·태국·아랍


def must_cover(fact: dict) -> bool:
    return fact["kind"] == "disclosure" and bool(MUST.search(fact["title"]))


def ref_id(fact_id: int) -> str:
    return f"f{fact_id}"


# ── 문장 속 숫자 대조 ───────────────────────────────────────────────────
_NUM = re.compile(r"(?<![A-Za-z0-9.,])([+\-−]?)(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
                  r"(조|억|만|천|%p|%포인트|%|베이시스포인트|(?:bp|trillion|billion|million|thousand|tn|bn|mn|[TBMK])(?![A-Za-z]))?",
                  re.IGNORECASE)
_MULT = {"조": 1e12, "억": 1e8, "만": 1e4, "천": 1e3, "trillion": 1e12, "billion": 1e9, "million": 1e6, "thousand": 1e3,
         "tn": 1e12, "bn": 1e9, "mn": 1e6, "t": 1e12, "b": 1e9, "m": 1e6, "k": 1e3}
_CALENDAR = re.compile(r"^\s*(월|일|년|분기|개월|주\b|주간|주년|차|번째|번|회|시|H\b|Q\b|나노|나노미터|nm|단|세대|층|대\b)", re.IGNORECASE)
_DAYS = re.compile(r"(\s*[·,~/\-]\s*\d{1,2})+\s*(일|월|분기)")        # '29·30일' 처럼 이어 쓴 날짜
_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _numbers(text: str) -> list[tuple[str, float, str]]:
    """(적힌 모양, 환산값, 종류). 날짜·차례를 나타내는 숫자는 뺀다. '1조 2,345억' 은 하나로 합친다."""
    out: list[tuple[str, float, str]] = []
    prev_end, prev_unit = -1, 0.0
    for m in _NUM.finditer(text.replace("％", "%")):
        raw, unit = m.group(2).replace(",", "").rstrip("."), (m.group(3) or "").lower()
        tail = text[m.end():]
        if not unit and (_CALENDAR.match(tail) or _DAYS.match(tail) or re.match(r"\s*[/\-.~]\s*\d", tail) and len(raw) <= 4):
            continue
        v = float(raw)
        kind = "pct" if unit in ("%", "%p", "%포인트") else "pct" if unit in ("bp", "베이시스포인트") else "num"
        v = v / 100 if unit in ("bp", "베이시스포인트") else v * _MULT.get(unit, 1.0)
        mult = _MULT.get(unit, 0.0)
        if out and kind == "num" and prev_unit > mult > 0 and not text[prev_end:m.start()].strip():
            out[-1] = (out[-1][0] + " " + m.group(0).strip(), out[-1][1] + v, "num")
        else:
            out.append((m.group(0).strip(), v, kind))
        prev_end, prev_unit = m.end(), mult or prev_unit
    return out


def unsupported_numbers(text: str, sources: list[str]) -> list[str]:
    """근거에 없는 숫자. 단위를 바꿔 쓴 것(150B → 1,500억)은 환산해 맞춰 본다."""
    have = [v for s in sources for _, v, _ in _numbers(s)]
    joined = " ".join(sources).lower()
    have += [n for w, n in _WORDS.items() if re.search(rf"\b{w}\b", joined)]
    bad = []
    for raw, v, kind in _numbers(text):
        if kind == "num" and v < 10:             # '2곳', '3사' 같은 작은 개수는 근거의 나열에서 나온다
            continue
        # 환산 대조: 1% 안쪽이거나, 근거 숫자를 반올림·버림한 값이면 맞다고 본다
        if not any(abs(v - h) <= max(abs(h) * 0.01, 0.051 if kind == "pct" else 0.5) for h in have):
            bad.append(raw)
    return bad


# ── 초안 검사 ───────────────────────────────────────────────────────────
@dataclass
class Draft:
    """AI 가 낸 쟁점 하나(형식만 맞춘 상태)."""
    id: str
    title: str
    status: str
    side: str
    now: str
    refs: list[str]
    affects: list[str] = field(default_factory=list)
    points: list[dict] = field(default_factory=list)    # {"date","text","refs"}


def drop_meta(text: str) -> str:
    """기록에 대한 군말이 든 문장만 뺀다."""
    return " ".join(s for s in re.split(r"(?<=[다음됨함]\.)\s+", text.strip()) if not META.search(s)).strip()


def check_point(p: dict, facts: dict[str, dict], prior_text: str = "") -> tuple[dict | None, str]:
    """(쓸 수 있는 전환점, 걸린 이유)."""
    refs = [r for r in dict.fromkeys(p["refs"]) if r in facts]
    days = {facts[r]["event_date"] for r in refs}
    if not refs:
        return None, "근거 번호가 없다"
    if p["date"] not in days:
        return None, f"날짜 {p['date']} 가 근거의 날짜({', '.join(sorted(days)[:4])})와 다르다"
    if bad := unsupported_numbers(p["text"], [source_text(facts[r]) for r in refs] + [prior_text]):
        return None, f"숫자 {', '.join(bad[:4])} 가 근거에 없다"
    if PRICE_MOVE.search(p["text"]):
        return None, "주가·지수의 등락은 전환점이 아니다. 그것을 일으킨 일을 쓰거나 뺀다"
    if not p["text"].strip() or len(p["text"]) > TEXT_MAX or FOREIGN.search(p["text"]):
        return None, "문장이 비었거나 너무 길거나 다른 나라 글자가 섞였다"
    return {"date": p["date"], "text": p["text"].strip(), "refs": refs}, ""


def check(d: Draft, facts: dict[str, dict], prior_text: str = "", *,
          max_points: int = 2) -> tuple[Draft | None, list[str]]:
    """(쓸 수 있는 부분만 남긴 초안, 문제 목록). 근거가 하나도 없으면 초안을 버린다."""
    problems = []
    d = replace(d, now=drop_meta(d.now) or d.now)
    refs = [r for r in dict.fromkeys(d.refs) if r in facts]
    if lost := [r for r in d.refs if r not in facts]:
        problems.append(f"'{d.title}' 의 근거 번호 {', '.join(lost[:5])} 는 new 에 없다")
    points = []
    for p in d.points[:max_points]:
        ok, why = check_point(p, facts, prior_text)
        if ok and COMMENT.search(ok["text"]):
            continue
        if ok:
            points.append(ok)
            refs += [r for r in ok["refs"] if r not in refs]
        else:
            problems.append(f"'{d.title}' 의 point {p['date']}: {why}")
    if not refs:
        return None, problems + [f"'{d.title}' 에 쓸 수 있는 근거가 없다"]
    if bad := unsupported_numbers(d.now, [source_text(facts[r]) for r in refs] + [prior_text]):
        return None, problems + [f"'{d.title}' 의 now: 숫자 {', '.join(bad[:4])} 가 근거에 없다"]
    if (not d.title.strip() or not d.now.strip() or len(d.now) > TEXT_MAX or len(d.title) > TITLE_MAX
            or FOREIGN.search(d.title + d.now)):
        return None, problems + [f"'{d.title[:30]}' 의 title 이나 now 가 비었거나 너무 길거나 다른 나라 글자가 섞였다"]
    return Draft(d.id, d.title.strip(), d.status, d.side, d.now.strip(), refs, d.affects, points), problems


def source_text(f: dict) -> str:
    return f"{f['title']} {f.get('summary') or ''}"


# ── 장부 읽기 ───────────────────────────────────────────────────────────
def load(st: FlowStore, layer: str, subject: str | None = None, *, states: tuple[str, ...] = OPEN) -> list[dict]:
    """쟁점과 지금 문장. 최근 소식 순."""
    q = ("SELECT i.*, v.now, v.refs, v.asof FROM issues i LEFT JOIN issue_versions v"
         " ON v.issue_id=i.id AND v.valid_to IS NULL WHERE i.layer=?")
    args: list = [layer]
    if subject is not None:
        q += " AND i.subject=?"
        args.append(subject)
    q += f" AND i.state IN ({','.join('?' * len(states))}) ORDER BY i.last_event DESC, i.id"
    return [{**dict(r), "affects": json.loads(r["affects"] or "[]"), "refs": json.loads(r["refs"] or "[]")}
            for r in st.conn.execute(q, (*args, *states))]


def points(st: FlowStore, issue_id: int, *, stage: str | None = None) -> list[dict]:
    q = "SELECT * FROM issue_points WHERE issue_id=? AND ended_at IS NULL"
    args: list = [issue_id]
    if stage:
        q += " AND stage=?"
        args.append(stage)
    return [{**dict(r), "refs": json.loads(r["refs"])} for r in st.conn.execute(q + " ORDER BY date, id", args)]


def prior(st: FlowStore, layer: str, subject: str, *, day: date, quiet: int = 4) -> list[dict]:
    """AI 에게 보여줄 이전 기록: 열린 쟁점 전부와 최근에 조용해진 몇 개."""
    rows = load(st, layer, subject)
    old = (day - timedelta(days=RESUME_DAYS)).isoformat()
    rows += [r for r in load(st, layer, subject, states=(QUIET,)) if r["last_event"] >= old][:quiet]
    return [{"id": f"i{r['id']}", "title": r["title"], "status": r["state"], "since": r["since"],
             "last": r["last_event"], "now": r["now"],
             "points": [{"date": p["date"], "text": p["text"]} for p in points(st, r["id"])[-4:]]} for r in rows]


# ── 장부 쓰기 ───────────────────────────────────────────────────────────
def _version(st: FlowStore, iid: int, *, state: str, side: str, now_text: str, refs: list[str], affects: list[str],
             asof: str, ts: float, run_id: int | None) -> None:
    """지금 문장을 새 판으로. 바뀐 것이 없으면 판을 늘리지 않는다."""
    cur = st.conn.execute("SELECT * FROM issue_versions WHERE issue_id=? AND valid_to IS NULL", (iid,)).fetchone()
    aff = json.dumps(affects, ensure_ascii=False)
    if cur and (cur["state"], cur["side"], cur["now"], cur["affects"]) == (state, side, now_text, aff):
        return
    st.conn.execute("UPDATE issue_versions SET valid_to=? WHERE issue_id=? AND valid_to IS NULL", (ts, iid))
    st.conn.execute("INSERT INTO issue_versions(issue_id,asof,valid_from,state,side,now,refs,affects,run_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?)", (iid, asof, ts, state, side, now_text, json.dumps(refs), aff, run_id))


def set_state(st: FlowStore, row: dict, state: str, *, asof: str, ts: float) -> None:
    """문장은 그대로 두고 상태만 바꾼다(조용함·만료·합침)."""
    st.conn.execute("UPDATE issues SET state=?, updated_at=? WHERE id=?", (state, ts, row["id"]))
    _version(st, row["id"], state=state, side=row["side"], now_text=row["now"] or "", refs=row["refs"],
             affects=row["affects"], asof=asof, ts=ts, run_id=None)


def _add_point(st: FlowStore, iid: int, p: dict, *, ts: float, run_id: int | None, stage: str = "가안") -> int:
    """같은 날의 가안은 하나만 둔다 — 하루에 두 번 돌아도 줄이 늘지 않게."""
    new = st.conn.execute("INSERT INTO issue_points(issue_id,date,text,refs,stage,learned_at,run_id)"
                          " VALUES(?,?,?,?,?,?,?)",
                          (iid, p["date"], p["text"].strip(), json.dumps(p["refs"]), stage, ts, run_id)).lastrowid
    st.conn.execute("UPDATE issue_points SET ended_at=?, ended_why='고쳐 씀', replaced_by=? WHERE issue_id=? AND date=?"
                    " AND stage='가안' AND ended_at IS NULL AND id<>?", (ts, new, iid, p["date"], new))
    return new


def _sure(layer: str, fs: list[dict]) -> bool:
    """하루치 근거여도 바로 쟁점으로 받아들일 만한가. 회사가 직접 밝힌 일이거나 두 곳 이상이 쓴 종목 소식."""
    return layer == SYMBOL and (any(f["important"] for f in fs) or len({f["source"] for f in fs}) >= 2)


def apply(st: FlowStore, layer: str, subject: str, drafts: list[Draft], facts: dict[str, dict], *,
          asof: str, ts: float, run_id: int | None = None, backfill: bool = False, stage: str = "가안") -> list[int]:
    """검사를 통과한 초안을 장부에 반영하고 바뀐 쟁점 번호를 돌려준다."""
    known = {f"i{r['id']}": r for r in load(st, layer, subject, states=(*OPEN, QUIET))}
    by_title = {r["title"]: r for r in known.values()}
    touched = []
    with st.conn:
        for d in drafts:
            fs = [facts[r] for r in d.refs]
            days = sorted({f["event_date"] for f in fs})
            row = known.get(d.id) or by_title.get(d.title)
            if row is None:
                state = d.status if len(days) >= 2 or _sure(layer, fs) else "후보"
                if state == CLOSED:              # 처음 보는 원인이 이미 끝난 일이면 남길 것이 없다
                    continue
                iid = st.conn.execute(
                    "INSERT INTO issues(layer,subject,title,state,side,affects,since,last_event,learned_at,updated_at,"
                    "backfill) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (layer, subject, d.title, state, d.side, json.dumps(d.affects, ensure_ascii=False), days[0],
                     days[-1], ts, ts, int(backfill))).lastrowid
            else:
                iid = row["id"]
                seen = {row["since"], row["last_event"], *days}
                state = d.status if row["state"] != "후보" or len(seen) >= 2 or _sure(layer, fs) else "후보"
                st.conn.execute("UPDATE issues SET state=?, side=?, affects=?, since=min(since,?),"
                                " last_event=max(last_event,?), updated_at=? WHERE id=?",
                                (state, d.side, json.dumps(d.affects or row["affects"], ensure_ascii=False), days[0],
                                 days[-1], ts, iid))
            _version(st, iid, state=state, side=d.side, now_text=d.now, refs=d.refs,
                     affects=d.affects or (row["affects"] if row else []), asof=asof, ts=ts, run_id=run_id)
            for p in d.points:
                _add_point(st, iid, p, ts=ts, run_id=run_id, stage=stage)
            touched.append(iid)
    return touched


def sweep(st: FlowStore, *, day: date, ts: float) -> dict[str, int]:
    """소식이 끊긴 쟁점은 조용함으로, 승격하지 못한 후보는 만료로. 수가 넘치면 오래된 것부터 조용함으로."""
    n = {QUIET: 0, EXPIRED: 0}
    asof = day.isoformat()
    with st.conn:
        for layer, limit in LIMIT.items():
            by: dict[str, list[dict]] = {}
            for r in load(st, layer):
                age = (day - date.fromisoformat(r["last_event"])).days
                if r["state"] == "후보":
                    if age > CANDIDATE_DAYS:
                        set_state(st, r, EXPIRED, asof=asof, ts=ts)
                        n[EXPIRED] += 1
                elif age > QUIET_DAYS[layer]:
                    set_state(st, r, QUIET, asof=asof, ts=ts)
                    n[QUIET] += 1
                else:
                    by.setdefault(r["subject"], []).append(r)
            for rows in by.values():
                for r in rows[limit:]:
                    set_state(st, r, QUIET, asof=asof, ts=ts)
                    n[QUIET] += 1
    return n


def link_common(st: FlowStore, sector: str, links: list[dict], *, ts: float, run_id: int | None) -> int:
    """공통 쟁점이 이 업종에 어떻게 닿는가. 이유가 바뀌면 예전 줄을 닫고 새로 쓴다."""
    n = 0
    with st.conn:
        for x in links:
            cur = st.conn.execute("SELECT * FROM issue_links WHERE common_id=? AND sector=? AND valid_to IS NULL",
                                  (x["common_id"], sector)).fetchone()
            if cur and cur["how"] == x["how"]:
                continue
            if cur:
                st.conn.execute("UPDATE issue_links SET valid_to=? WHERE id=?", (ts, cur["id"]))
            st.conn.execute("INSERT INTO issue_links(common_id,sector,how,refs,valid_from,maker,run_id)"
                            " VALUES(?,?,?,?,?,'ai',?)", (x["common_id"], sector, x["how"], json.dumps(x["refs"]), ts, run_id))
            n += 1
    return n


def merge(st: FlowStore, src: dict, dst: dict, *, asof: str, ts: float) -> None:
    """같은 원인으로 드러난 두 쟁점을 합친다. 전환점은 남는 쪽으로 옮겨 적고 원래 줄은 닫는다."""
    with st.conn:
        for p in points(st, src["id"]):
            new = st.conn.execute("INSERT INTO issue_points(issue_id,date,text,refs,stage,learned_at,run_id)"
                                  " VALUES(?,?,?,?,?,?,?)", (dst["id"], p["date"], p["text"], json.dumps(p["refs"]),
                                                             p["stage"], ts, p["run_id"])).lastrowid
            st.conn.execute("UPDATE issue_points SET ended_at=?, ended_why='합침', replaced_by=? WHERE id=?",
                            (ts, new, p["id"]))
        set_state(st, src, MERGED, asof=asof, ts=ts)
        st.conn.execute("UPDATE issues SET merged_into=? WHERE id=?", (dst["id"], src["id"]))
        st.conn.execute("UPDATE issue_links SET valid_to=? WHERE common_id=? AND valid_to IS NULL", (ts, src["id"]))
        st.conn.execute("UPDATE issues SET since=min(since,?), last_event=max(last_event,?) WHERE id=?",
                        (src["since"], src["last_event"], dst["id"]))


def confirm(st: FlowStore, issue_id: int, chosen: list[dict], *, until: str, ts: float, run_id: int | None) -> None:
    """한 주의 가안을 확정 전환점으로 바꾼다. 뽑히지 않은 가안은 닫는다."""
    with st.conn:
        for p in chosen:
            _add_point(st, issue_id, p, ts=ts, run_id=run_id, stage="확정")
        st.conn.execute("UPDATE issue_points SET ended_at=?, ended_why='주간 확정' WHERE issue_id=? AND stage='가안'"
                        " AND date<=? AND ended_at IS NULL", (ts, issue_id, until))


def correct(st: FlowStore, old: dict, new: dict, *, ts: float, run_id: int | None) -> None:
    """앞서 확정한 전환점이 틀렸을 때. 지우지 않고 '정정'으로 닫은 뒤 새 줄과 잇는다."""
    with st.conn:
        nid = _add_point(st, old["issue_id"], new, ts=ts, run_id=run_id, stage="확정")
        st.conn.execute("UPDATE issue_points SET ended_at=?, ended_why='정정', replaced_by=? WHERE id=?",
                        (ts, nid, old["id"]))


def known_then(st: FlowStore, ts: float) -> list[dict]:
    """그 시각에 봇이 알고 있던 쟁점과 전환점. 3단계 비교에서 그때의 흐름을 되살릴 때 쓴다."""
    out = []
    for v in st.conn.execute(
            "SELECT v.*, i.layer, i.subject, i.title, i.since FROM issue_versions v JOIN issues i ON i.id=v.issue_id"
            " WHERE v.valid_from<=? AND (v.valid_to IS NULL OR v.valid_to>?) ORDER BY i.id", (ts, ts)):
        pts = st.conn.execute("SELECT date, text, stage FROM issue_points WHERE issue_id=? AND learned_at<=?"
                              " AND (ended_at IS NULL OR ended_at>?) ORDER BY date, id", (v["issue_id"], ts, ts))
        out.append({**dict(v), "points": [dict(p) for p in pts]})
    return out
