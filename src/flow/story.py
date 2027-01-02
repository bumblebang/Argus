"""'흐름' 화면 자료 — 쟁점 장부를 날짜별 파일 한 장으로 만든다. AI 호출 없음.

매일의 파일을 남겨 두므로, 날짜를 고르면 그날 봇이 알고 있던 내용이 그대로 나온다.
"""
from __future__ import annotations

import json
import os
from bisect import bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import issues as I
from .store import FlowStore

DIR = "flow_story"               # data/state/flow_story/2027-01-04.json
_KST = ZoneInfo("Asia/Seoul")
# 장이 닫히는 시각(날짜+일, 시). 전환점 '직전 종가'를 고를 때 쓴다 — 미국 종가는 한국 시각으로 다음 날 새벽
CLOSE_KST = {"sp500": (1, 6), "kospi": (0, 15.5)}
AFTER_DAYS = (5, 20)
POINTS_SHOWN = {I.COMMON: 12, I.SECTOR: 8, I.SYMBOL: 6}


def _close_ts(name: str, day: str) -> float:
    d, h = CLOSE_KST[name]
    return datetime.fromisoformat(day).replace(tzinfo=_KST).timestamp() + d * 86400 + h * 3600


class Moves:
    """전환점 뒤 지수가 얼마나 움직였나. 기준은 사건이 알려지기 직전 종가."""

    def __init__(self, st: FlowStore, since: str):
        self.by = {}
        for name in CLOSE_KST:
            s = st.series(name, since=since)
            self.by[name] = (list(s.values()), [_close_ts(name, d) for d in s])

    def after(self, event_ts: float) -> dict:
        out = {}
        for name, (vals, ts) in self.by.items():
            base = bisect_right(ts, event_ts) - 1
            got = {n: vals[base + n] / vals[base] - 1 for n in AFTER_DAYS if base >= 0 and base + n < len(vals)}
            if got:
                out[name] = {str(k): round(v, 4) for k, v in got.items()}
        return out


def _entry(st: FlowStore, r: dict, facts: dict[str, dict], moves: Moves | None) -> dict:
    pts = I.points(st, r["id"])[-POINTS_SHOWN[r["layer"]]:]
    ids = list(dict.fromkeys([x for p in pts for x in p["refs"]] + r["refs"]))
    at = {x: i for i, x in enumerate(ids)}
    out = {"id": r["id"], "title": r["title"], "state": r["state"], "side": r["side"], "since": r["since"],
           "last": r["last_event"], "now": r["now"], "affects": r["affects"],
           "now_refs": [at[x] for x in r["refs"]],
           "points": [{"date": p["date"], "text": p["text"], "stage": p["stage"], "refs": [at[x] for x in p["refs"]],
                       **({"after": moves.after(min(facts[x]["event_ts"] for x in p["refs"] if x in facts))}
                          if moves and any(x in facts for x in p["refs"]) else {})} for p in pts],
           "refs": [[f["event_date"], f["source"], f["title"], f["url"]] if (f := facts.get(x)) else None for x in ids]}
    return out


def build(st: FlowStore, *, now: float, held: set[str], undervalued: set[str], names: dict[str, str]) -> dict:
    today = datetime.fromtimestamp(now, _KST).date()
    live = {layer: I.load(st, layer) for layer in (I.COMMON, I.SECTOR, I.SYMBOL)}
    want = {int(x[1:]) for rows in live.values() for r in rows
            for x in [*r["refs"], *(y for p in I.points(st, r["id"]) for y in p["refs"])]}
    ids, facts = sorted(want), {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for f in st.conn.execute(f"SELECT id,event_ts,event_date,source,title,url FROM facts"
                                 f" WHERE id IN ({','.join('?' * len(part))})", part):
            facts[I.ref_id(f["id"])] = dict(f)
    moves = Moves(st, (today - timedelta(days=400)).isoformat())
    common = [_entry(st, r, facts, moves) for r in live[I.COMMON]]
    title = {r["id"]: r["title"] for r in live[I.COMMON]}
    sectors: dict[str, dict] = {}
    for r in live[I.SECTOR]:
        sectors.setdefault(r["subject"], {"issues": [], "common": []})["issues"].append(_entry(st, r, facts, None))
    for x in st.conn.execute("SELECT common_id, sector, how FROM issue_links WHERE valid_to IS NULL ORDER BY id DESC"):
        if x["common_id"] in title:
            sectors.setdefault(x["sector"], {"issues": [], "common": []})["common"].append(
                {"id": x["common_id"], "title": title[x["common_id"]], "how": x["how"]})
    symbols: dict[str, dict] = {}
    for r in live[I.SYMBOL]:
        s = r["subject"]
        symbols.setdefault(s, {"symbol": s, "name": names.get(s) or s, "held": s in held,
                               "undervalued": s in undervalued, "issues": []})["issues"].append(_entry(st, r, facts, None))
    last = max((r["last_event"] for rows in live.values() for r in rows), default=None)
    return {"asof": today.isoformat(), "generated_at": now, "common": common,
            "sectors": [{"sector": s, **sectors[s]} for s in sorted(sectors, key=lambda s: -len(sectors[s]["issues"]))],
            "symbols": sorted(symbols.values(), key=lambda s: (not s["held"], -max(
                date.fromisoformat(i["last"]).toordinal() for i in s["issues"]), s["name"])),
            "quiet_held": sorted(names.get(s) or s for s in held if s not in symbols),
            "counts": {k: len(v) for k, v in live.items()}, "last_event": last}


def write(story: dict, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{story['asof']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(story, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
    return path


def search(st: FlowStore, word: str, names: dict[str, str], *, at: float | None = None) -> list[dict]:
    """쟁점 찾기. 업종·종목 이름이나 제목·내용에 word 가 들어간 것. at 을 주면 그때 알던 내용."""
    w = word.strip().lower()
    out = []
    for v in I.known_then(st, 9e12 if at is None else at):
        who = f"{v['subject']} {names.get(v['subject'], '')}"
        text = " ".join([who, v["title"], v["now"] or "", *(p["text"] for p in v["points"])]).lower()
        if (not w or w in text) and v["state"] not in (I.EXPIRED, I.MERGED):
            out.append({**v, "who": who.strip()})
    rank = {I.COMMON: 0, I.SECTOR: 1, I.SYMBOL: 2}
    return sorted(out, key=lambda v: (rank[v["layer"]], v["state"] in (I.QUIET, I.CLOSED), v["subject"], v["id"]))
