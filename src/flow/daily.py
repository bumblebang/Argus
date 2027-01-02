"""쟁점 쓰기의 한 회차 — 무엇을 읽힐지 고르고, 순서대로 부르고, 어디까지 읽었는지 남긴다."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from ..logging_setup import get_logger
from . import issues as I
from . import writer as W
from .llm import Caller, day_start, spent
from .store import FlowStore
from .universe import Sym

log = get_logger("src.flow")
_KST = ZoneInfo("Asia/Seoul")
WEEK_KEY = "week"                # 마지막으로 확정한 금요일


def pick_symbols(st: FlowStore, syms: list[Sym], w: dict[str, W.Window], *, held: set[str], limit: int,
                 cuts: frozenset[str] = frozenset()) -> dict[str, list[dict]]:
    """새 소식이 있는 종목을 중요한 순서로. 보유 → 중요 공시 → 전망 하향 → 이미 쓰는 쟁점 → 기사가 많은 순."""
    openn = {r["subject"] for r in I.load(st, I.SYMBOL)}
    scored = []
    for s in syms:
        rows = W.symbol_facts(st, s.symbol, w[s.symbol])
        must = any(I.must_cover(r) for r in rows)
        # 기사 한 줄뿐인 종목은 쟁점이 되기 어렵다 — 다음에 더 모이면 읽는다
        if not rows or len(rows) < 2 and not (must or s.symbol in held | openn | cuts):
            continue
        scored.append(((s.symbol not in held, not must, s.symbol not in cuts, s.symbol not in openn, -len(rows), s.symbol), s.symbol, rows))
    return {sym: rows for _, sym, rows in sorted(scored, key=lambda x: x[0])[:limit]}


def _batches(picked: dict[str, list[dict]], size: int) -> list[dict[str, list[dict]]]:
    """기사가 많은 종목끼리 몰리지 않게 나눠 담는다."""
    n = math.ceil(len(picked) / size)
    out: list[dict] = [{} for _ in range(n)]
    for i, (s, rows) in enumerate(sorted(picked.items(), key=lambda kv: -len(kv[1]))):
        out[i % n][s] = rows
    return out


def run_day(db: Path, call: Caller, *, now: float, syms: list[Sym], held: set[str], sector_of: dict[str, str],
            markets: set[str], macro: bool = True) -> dict:
    """한 회차. markets 는 이번에 볼 종목의 시장, macro 는 공통·업종까지 볼지."""
    day = datetime.fromtimestamp(now, _KST).date()
    since, until = (day - timedelta(days=W.LOOKBACK_D)).isoformat(), day.isoformat()
    wr = W.Writer(db, call, day, now, sector_of=sector_of, names={s.symbol: s.name for s in syms})
    errors = wr.stats["errors"]
    with FlowStore(db) as st:
        wr.stats["closed"] = I.sweep(st, day=day, ts=now)
        cur = {k: st.cursor(k) for k in ("common", *(f"sector:{'·'.join(g)}" for g in W.GROUPS))}
        wsym = {s.symbol: W.Window(since, until, st.cursor(f"symbol:{s.symbol}"), now) for s in syms}
        wr.cuts = frozenset(st.active_marks("eps_cut"))
        picked = pick_symbols(st, [s for s in syms if s.core and s.market in markets], wsym, held=held,
                              limit=W.MAX_SYMBOLS, cuts=wr.cuts)
    done: list[str] = []
    if macro:                                    # 업종은 오늘의 공통 쟁점을 보고 써야 해서 먼저 끝낸다
        got = W.run_parallel({"common": partial(wr.common, W.Window(since, until, cur["common"], now))}, errors)
        done += list(got)
    jobs = {}
    if macro:
        for g in W.GROUPS:
            k = f"sector:{'·'.join(g)}"
            jobs[k] = partial(wr.sectors, g, W.Window(since, until, cur[k], now))
    batches = _batches(picked, W.BATCH) if picked else []
    for i, b in enumerate(batches):
        jobs[f"symbols:{i}"] = partial(wr.symbols, b, W.Window(since, until))
    got = W.run_parallel(jobs, errors)
    done += [k for k in got if not k.startswith("symbols:")]
    for i, b in enumerate(batches):
        if f"symbols:{i}" in got:
            done += [f"symbol:{s}" for s in b]
    with FlowStore(db) as st:
        st.move_cursors(done, now)
        I.sweep(st, day=day, ts=now)             # 새로 늘어난 쟁점까지 수 제한을 적용
    return {**wr.stats, "symbols": len(picked), "calls": int(macro) + len(jobs), "capped": call.capped}


PARTS = {"macro": True, "KR": True, "US": False}     # 오전에 할 일인가(미국 종목은 저녁, 개장 전)
AGAIN_H, LATE_H = 6, 20          # 방금 했으면 거르고, 하루 가까이 밀렸으면 때가 아니어도 한다


def due_parts(st: FlowStore, now: float) -> list[str]:
    """이번 회차에 할 몫. PC 가 꺼져 아침을 놓쳤으면 저녁에 함께 한다."""
    morning = datetime.fromtimestamp(now, _KST).hour < 14
    gap = {p: (now - st.cursor(f"part:{p}")) / 3600 for p in PARTS}
    return [p for p, am in PARTS.items() if gap[p] >= AGAIN_H and (am is morning or gap[p] >= LATE_H)]


def run(db: Path, call: Caller, *, now: float, syms: list[Sym], held: set[str], sector_of: dict[str, str]) -> dict:
    """정해진 시각의 한 회차: 이번 몫을 쓰고, 끝난 주가 있으면 전환점을 확정한다."""
    with FlowStore(db) as st:
        parts = due_parts(st, now)
    markets = [p for p in parts if p != "macro"]
    got: dict = {"kept": 0, "rejected": 0, "symbols": 0, "errors": [], "calls": 0}
    if parts:
        got = run_day(db, call, now=now, syms=syms, held=held, sector_of=sector_of, markets=set(markets),
                      macro="macro" in parts)
        # 절반 넘게 끝났으면 한 것으로 친다. 빠진 몫은 읽은 자리가 움직이지 않아 다음 회차가 읽는다
        if len(got["errors"]) * 2 <= got["calls"]:
            with FlowStore(db) as st:
                st.move_cursors([f"part:{p}" for p in parts], now)
    week = None if call.capped else run_week(db, call, now=now)
    if week:
        got["week"] = {k: week[k] for k in ("symbols", "errors")}
        got["errors"] = got["errors"] + week["errors"]
    got["parts"] = parts
    with FlowStore(db) as st:
        got["cost_today"] = round(spent(st, day_start(now)), 3)
    got["ok"] = not call.capped and len(got["errors"]) * 2 <= max(1, got["calls"])
    return got


def last_friday(day: date) -> date:
    """한 주(토~금)가 끝난 가장 최근 금요일. 토요일부터 그 주를 확정할 수 있다."""
    return day - timedelta(days=(day.weekday() - 4) % 7 or 7)


def run_week(db: Path, call: Caller, *, now: float) -> dict | None:
    """아직 확정하지 않은 주가 있으면 확정한다. 토요일에 못 돌았으면 다음 회차가 이어서 한다."""
    day = datetime.fromtimestamp(now, _KST).date()
    until = last_friday(day)
    end = datetime(until.year, until.month, until.day, tzinfo=_KST).timestamp()
    with FlowStore(db) as st:
        if st.cursor(WEEK_KEY) >= end:
            return None
    wr = W.Writer(db, call, day, now)
    errors = wr.stats["errors"]
    jobs = {"common": partial(wr.week, I.COMMON, ("",), until)}
    jobs |= {"·".join(g): partial(wr.week, I.SECTOR, g, until) for g in W.GROUPS}
    W.run_parallel(jobs, errors)
    wr.stats["symbols"] = wr.week_symbols(until)
    if not errors:
        with FlowStore(db) as st:
            st.move_cursors([WEEK_KEY], end)
    return wr.stats


def run_backfill(db: Path, call: Caller, *, now: float, start: date, syms: list[Sym], held: set[str],
                 sector_of: dict[str, str], max_symbols: int) -> dict:
    """과거분을 한 주씩 차례로 읽혀 장부의 출발점을 만든다. 채점에는 쓰지 않는다(backfill 표시)."""
    today = datetime.fromtimestamp(now, _KST).date()
    weeks = []
    a = start
    while a <= today:
        b = min(a + timedelta(days=6), today)
        weeks.append((a, b))
        a = b + timedelta(days=1)
    names = {s.symbol: s.name for s in syms}
    stats: dict = {"kept": 0, "rejected": 0, "fixed": 0, "auto": 0, "errors": []}

    def writer(day: date) -> W.Writer:
        w = W.Writer(db, call, day, now, sector_of=sector_of, names=names, backfill=True)
        w.stats = stats
        return w

    def macro() -> bool:
        for a, b in weeks:
            w = W.Window(a.isoformat(), b.isoformat())
            wr = writer(b)
            W.run_parallel({f"공통 {b}": partial(wr.common, w, cap=130)}, stats["errors"])
            W.run_parallel({f"업종 {b} {g[0]}": partial(wr.sectors, g, w, cap=30) for g in W.GROUPS},
                           stats["errors"], workers=3)
            with FlowStore(db) as st:
                I.sweep(st, day=b, ts=now)
            if call.capped:
                return False
        return True

    def symbols() -> bool:
        win = W.Window((today - timedelta(days=90)).isoformat(), today.isoformat())
        with FlowStore(db) as st:
            picked = pick_symbols(st, [s for s in syms if s.core], {s.symbol: win for s in syms}, held=held, limit=max_symbols)
        wr = writer(today)
        batches = _batches(picked, 8) if picked else []
        got = W.run_parallel({f"종목 {i}": partial(wr.symbols, b, win) for i, b in enumerate(batches)},
                             stats["errors"], workers=3)
        stats["symbols"] = len(picked)
        stats["read"] = list(picked) if len(got) == len(batches) else []
        return len(got) > 0

    W.run_parallel({"macro": macro, "symbols": symbols}, stats["errors"], workers=2)
    with FlowStore(db) as st:
        I.sweep(st, day=today, ts=now)
        if not call.capped:
            until = last_friday(today)
            keys = ["common", *(f"part:{p}" for p in PARTS), *(f"sector:{'·'.join(g)}" for g in W.GROUPS), *(f"symbol:{s}" for s in stats.pop("read", []))]
            st.move_cursors(keys, now)
            st.move_cursors([WEEK_KEY], datetime(until.year, until.month, until.day, tzinfo=_KST).timestamp())
    stats.pop("read", None)
    return {**stats, "weeks": len(weeks), "capped": call.capped}
