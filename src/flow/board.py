"""환경판·전망판·민감도를 한 장으로 묶어 화면용 파일을 만들고, 새로 켜진 경고를 가려낸다.

뇌·밸류·주문은 이 파일을 읽지 않는다. 읽는 곳은 대시보드의 '지도' 탭과 알림뿐이다.
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

from . import issues as I
from . import links as L
from . import macro, outlook
from .store import FlowStore

FILE = "flow_board.json"
ESCALATE = 0.10                  # 지난 알림보다 10%p 더 내려가면 다시 알린다


def latest_links(st: FlowStore) -> dict:
    """가장 최근에 잰 민감도. 업종은 전부, 종목은 뚜렷한 것만."""
    asof = st.conn.execute("SELECT max(asof) FROM links").fetchone()[0]
    out: dict = {"asof": asof, "sectors": {}, "symbols": {}}
    for r in st.conn.execute("SELECT * FROM links WHERE asof=?", (asof,)):
        sector = r["symbol"].startswith(L.SECTOR_MARK)
        if not sector and abs(r["t"] or 0) < L.CLEAR_T:
            continue
        key = f"{r['market']}|{r['symbol'][1:]}" if sector else r["symbol"]
        out["sectors" if sector else "symbols"].setdefault(key, {})[r["factor"]] = {
            "beta": r["beta"], "t": r["t"], **({"n": r["members"]} if sector else {})}
    return out


def _cut_marks(st: FlowStore, rows: dict[str, dict], *, asof: str, now: float) -> list[dict]:
    """전망 하향 알림의 켜짐·꺼짐을 기록하고 새로 알릴 것만 돌려준다.

    rows 는 보유·저평가 종목만. 하향이 풀리거나(−7% 위) 대상에서 빠지면 끈다. 자료가 잠깐 빠진
    종목은 그대로 둔다 — 하루 못 받았다고 껐다 켜면 같은 알림이 되풀이된다.
    """
    active = st.active_marks("eps_cut")
    fresh = []
    for sym, r in rows.items():
        old = active.get(sym)
        if r["cut"]:
            event = None
            if old is None:
                event = "on"
            elif r["chg90"] <= (old["value"] or 0) - ESCALATE or (r["held"] and not old["detail"].get("held")):
                event = "more"
            if event:
                st.add_mark("eps_cut", sym, event, asof=asof, now=now, market=r["market"], value=r["chg90"],
                            detail={"held": r["held"], "source": r["source"], "fiscal_end": r["fiscal_end"]})
                fresh.append({**r, "event": event})
        elif old and r["usable"] and r["chg90"] > outlook.CUT_CLEAR:
            st.add_mark("eps_cut", sym, "off", asof=asof, now=now, market=r["market"], value=r["chg90"])
    return fresh


def _env_marks(st: FlowStore, warns: list[dict], *, asof: str, now: float) -> list[dict]:
    active, on = st.active_marks("env_credit"), {w["subject"]: w for w in warns}
    for sub in active.keys() - on.keys():
        st.add_mark("env_credit", sub, "off", asof=asof, now=now)
    fresh = [w for s, w in on.items() if s not in active]
    for w in fresh:
        st.add_mark("env_credit", w["subject"], "on", asof=asof, now=now, value=w["value"])
    return fresh


def build(st: FlowStore, *, today: date, now: float, held: set[str], undervalued: set[str],
          sector_of: dict[str, str], names: dict[str, str]) -> tuple[dict, dict]:
    """(화면용 자료, 새 알림). 처음 만드는 날은 기준선만 잡고 알리지 않는다."""
    asof = today.isoformat()
    first = st.conn.execute("SELECT 1 FROM runs WHERE job='boards' AND ok=1 LIMIT 1").fetchone() is None
    env = macro.read_board(st, today=today)
    warns = macro.warnings(env)
    revs = outlook.revisions(st, today=today)
    moves = outlook.target_moves(st, today=today)
    rows = {}
    for sym in held | undervalued:
        if (rev := revs.get(sym)) is not None:
            rows[sym] = outlook.as_row(rev, outlook.split_target(rev, moves.get(sym)), held=sym in held,
                                       undervalued=sym in undervalued, name=names.get(sym) or sym,
                                       sector=sector_of.get(sym))
    for sym in st.active_marks("eps_cut").keys() - held - undervalued:
        st.add_mark("eps_cut", sym, "off", asof=asof, now=now, detail={"reason": "대상에서 빠짐"})
    cuts = _cut_marks(st, rows, asof=asof, now=now)
    env_new = _env_marks(st, warns, asof=asof, now=now)
    since = {s: m["asof"] for s, m in st.active_marks("eps_cut").items()}
    why: dict[str, str] = {}
    for i in I.load(st, I.SYMBOL):               # 최근 소식 순 — 악재가 있으면 그것을 먼저
        if i["subject"] not in why or i["side"] == "악재" and not why[i["subject"]].startswith("악재"):
            why[i["subject"]] = f"{i['side']} · {i['title']}"
    for s, r in rows.items():
        r["cut_since"], r["issue"] = since.get(s), why.get(s)
    order = sorted(rows.values(), key=lambda r: (not r["held"], r["chg90"] if r["chg90"] is not None else 9))
    usable = [r for r in revs.values() if r.usable]
    board = {
        "asof": asof, "generated_at": now, "env": env, "warnings": warns,
        "outlook": {"rows": order, "sectors": outlook.sector_table(revs, sector_of),
                    "missing_held": sorted(names.get(s) or s for s in held if s not in revs),
                    "markets": {m: {"n": len(v), "cut": sum(r.cut for r in v) / len(v)} for m in ("US", "KR")
                                if (v := [r for r in usable if r.market == m])}},
        "links": {**latest_links(st), "factors": {m: {k: f[3] for k, f in fs.items()} for m, fs in L.FACTORS.items()}},
    }
    return board, {"cuts": [] if first else cuts, "env": [] if first else env_new, "first": first}


def write(board: dict, path: Path) -> None:
    """읽는 쪽이 반쪽짜리 파일을 보지 않게 다 쓴 뒤 바꿔치기한다."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def message(fresh: dict, *, limit: int = 8) -> str | None:
    """휴대폰 알림 문구. 새로 알릴 것이 없으면 None."""
    lines = [w["text"] + " 기록용이며 매매는 바뀌지 않습니다." for w in fresh["env"]]
    for head, want in (("보유", True), ("저평가 목록", False)):
        rs = sorted((r for r in fresh["cuts"] if r["held"] is want), key=lambda r: r["chg90"])
        if not rs:
            continue
        txt = ", ".join(f"{r['name']} {r['chg90']:+.0%}" for r in rs[:limit])
        lines.append(f"{head}: {txt}" + (f" 외 {len(rs) - limit}종목" if len(rs) > limit else ""))
    if fresh["cuts"]:
        lines.insert(len(fresh["env"]), "내년 이익 전망이 90일 새 10% 넘게 내려간 종목입니다.")
        lines.append("알림일 뿐 매매는 바뀌지 않습니다.")
    return "\n".join(lines) or None
