"""채점표 — 의견서의 예측과 전망판·쟁점의 신호가 실제로 맞았는지 센다. 계산만 하고 AI 는 쓰지 않는다.

비교 상대가 있어야 '맞았다'는 말에 뜻이 생긴다.
- 지수 확률: 평소 비율을 그대로 말한 것보다 나았나(RPS, 작을수록 좋다).
- 업종: 좋게 본 업종이 나쁘게 본 업종보다 나았나. 최근 3개월 오른 업종을 고르는 단순한 규칙보다도 나았나.
- 신호: 전망이 하향된 종목·악재가 진행 중인 종목이 그렇지 않은 종목보다 못했나.
판단한 뒤 처음 닫히는 종가부터 잰다. 직전 종가부터 재면, 밤사이 미국장을 보고 쓴 아침 의견서가 이미 아는
한국장 시초가의 차이까지 맞힌 것으로 계산된다.
매일 쓴 20거래일 예측은 서로 겹친다. 그래서 '몇 번 맞았나'보다 겹치지 않는 기간이 몇 개인지를 함께 적는다.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta
from statistics import fmean, median
from zoneinfo import ZoneInfo

from . import issues as I
from . import opinion as O
from . import outlook
from .sources import SECTOR_ETF
from .store import FlowStore

_KST = ZoneInfo("Asia/Seoul")
# 장이 닫히는 한국 시각(날짜+일, 시). 미국은 서머타임 때의 이른 쪽으로 둔다 — 이미 본 종가를 기준으로 삼지 않게
CLOSE_KST = {"US": (1, 5.0), "KR": (0, 15.5)}
FILE = "flow_opinion.json"
ENOUGH_WEEKS = 12                # 이보다 짧으면 판단하지 않는다(설계 6번)
MOMENTUM_D = 63
SIGNAL_DAYS = (20, 60)
MIN_GROUP = 5                    # 한쪽이 이보다 적으면 비교하지 않는다


def close_ts(market: str, day: str) -> float:
    d, h = CLOSE_KST[market]
    return datetime.fromisoformat(day).replace(tzinfo=_KST).timestamp() + d * 86400 + h * 3600


def base_at(days: list[str], market: str, ts: float) -> int | None:
    """그 시각 뒤에 처음 닫히는 장의 자리. 아직 없으면 None."""
    day = datetime.fromtimestamp(ts, _KST).date()
    i = bisect_right(days, (day - timedelta(days=3)).isoformat())       # 전부 환산하지 않고 근처부터 본다
    while i < len(days) and close_ts(market, days[i]) <= ts:
        i += 1
    return i if i < len(days) else None


def rps(probs: dict[str, float], got: str) -> float:
    """순서가 있는 세 결과의 확률 점수. 0이면 완벽, 1이면 정반대."""
    total = acc = 0.0
    for o in O.OUTCOMES[:-1]:
        acc += probs[o] - (o == got)
        total += acc * acc
    return total / 2


def _sector_moves(st: FlowStore, market: str, start: str, end: str) -> dict[str, float]:
    out = {}
    for sec, name in SECTOR_ETF[market].items():
        s = st.series(name)
        if start in s and end in s:
            out[sec] = s[end] / s[start] - 1
    return out


def score_opinions(st: FlowStore, *, now: float) -> int:
    """20거래일이 지난 의견서를 채점해 남긴다. 이미 채점한 것은 다시 세지 않는다."""
    done = {(r["opinion_id"], r["market"]) for r in st.conn.execute("SELECT opinion_id, market FROM opinion_scores")}
    added = 0
    for market, (name, _, cut) in O.INDEX.items():
        idx = st.series(name)
        days = list(idx)
        for op in O.load(st, limit=400):
            if (op["id"], market) in done or (i := base_at(days, market, op["made_at"])) is None or i + O.DAYS >= len(days):
                continue
            start, end = days[i], days[i + O.DAYS]
            if close_ts(market, end) > now:
                continue
            move = idx[end] / idx[start] - 1
            got = O.outcome(move, cut)
            secs = _sector_moves(st, market, start, end)
            side = op["body"][market.lower()]
            good, low = ([secs[p["sector"]] for p in side[k] if p["sector"] in secs] for k in ("good", "bad"))
            past = _sector_moves(st, market, days[i - MOMENTUM_D], start) if i >= MOMENTUM_D else {}
            rank = sorted((s for s in past if s in secs), key=past.get)
            row = {"opinion_id": op["id"], "market": market, "base_date": start, "end_date": end, "scored_at": now,
                   "move": move, "outcome": got, "rps": rps(O.probabilities(op["body"], market), got),
                   "rps_usual": rps(op["body"]["usual"][market], got),
                   "spread": fmean(good) - fmean(low) if good and low else None,
                   "spread_momentum": fmean(secs[s] for s in rank[-3:]) - fmean(secs[s] for s in rank[:3])
                   if len(rank) >= 6 else None}
            added += st.insert("opinion_scores", [row], "INSERT OR IGNORE")
    return added


def watch_state(st: FlowStore, op: dict, *, today: date) -> list[dict]:
    """의견서의 '생각이 바뀔 조건'에 닿았는가. 의견서를 쓴 뒤의 값만 본다."""
    from . import macro
    env = {r["key"]: r for r in macro.read_board(st, today=today)}
    out = []
    for w in op["body"]["watch"]:
        r = env.get(w["key"])
        if r:
            out.append({**w, "label": r["label"], "kind": r["kind"], "digits": r["digits"], "now": r["value"],
                        "then_value": op["body"]["env_then"].get(w["key"]), "met": O.met(w["op"], w["level"], r["value"])})
    return out


# ── 신호 ────────────────────────────────────────────────────────────────
def _groups(st: FlowStore, day: date) -> dict[tuple[str, str], tuple[set[str], set[str]]]:
    """(신호, 시장) → (신호가 켜진 종목, 비교 종목). 그날 알던 것만 쓴다."""
    out: dict = {}
    revs = [r for r in outlook.revisions(st, today=day).values() if r.usable]
    for m in ("US", "KR"):
        out[("전망 하향", m)] = {r.symbol for r in revs if r.market == m and r.cut}, \
                             {r.symbol for r in revs if r.market == m and not r.cut}
    bad, other = set(), set()
    for v in I.known_then(st, _end_of(day)):
        if v["layer"] == I.SYMBOL and v["state"] in I.LIVE:
            (bad if v["side"] == "악재" else other).add(v["subject"])
    other -= bad
    for m in ("US", "KR"):
        kr = lambda s, m=m: s[:1].isdigit() is (m == "KR")       # noqa: E731
        out[("악재 진행", m)] = {s for s in bad if kr(s)}, {s for s in other if kr(s)}
    return out


def score_signals(st: FlowStore, *, now: float) -> int:
    """매주 금요일을 기준으로, 신호가 켜진 종목과 아닌 종목의 이후 수익을 비교한다."""
    first = st.conn.execute("SELECT min(asof) FROM estimates").fetchone()[0]
    if first is None:
        return 0
    today = datetime.fromtimestamp(now, _KST).date()
    done = {(r["asof"], r["signal"], r["market"], r["days"]) for r in st.conn.execute("SELECT * FROM signal_scores")}
    d = date.fromisoformat(first)
    d += timedelta(days=(4 - d.weekday()) % 7)
    added, prices = 0, None
    while d <= today - timedelta(days=min(SIGNAL_DAYS)):
        need = [(n, s, m) for n in SIGNAL_DAYS for s in ("전망 하향", "악재 진행") for m in ("US", "KR")
                if (d.isoformat(), s, m, n) not in done]
        if need:
            prices = prices or _prices(st)
            groups = _groups(st, d)
            for n, sig, m in need:
                on, off = ([r for s in g if (r := _ahead(prices.get(s), m, _end_of(d), n)) is not None] for g in groups[(sig, m)])
                if len(on) >= MIN_GROUP and len(off) >= MIN_GROUP:
                    added += st.insert("signal_scores", [{
                        "asof": d.isoformat(), "signal": sig, "market": m, "days": n, "n_on": len(on), "n_off": len(off),
                        "mean_on": fmean(on), "mean_off": fmean(off), "median_on": median(on), "median_off": median(off),
                        "scored_at": now}], "INSERT OR IGNORE")
        d += timedelta(days=7)
    return added


def _prices(st: FlowStore) -> dict[str, tuple[list[str], list[float]]]:
    out: dict[str, tuple[list[str], list[float]]] = {}
    for r in st.conn.execute("SELECT symbol, date, close FROM closes ORDER BY symbol, date"):
        a = out.setdefault(r["symbol"], ([], []))
        a[0].append(r["date"])
        a[1].append(r["close"])
    return out


def _end_of(day: date) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=_KST).timestamp() + 86400


def _ahead(price: tuple[list[str], list[float]] | None, market: str, ts: float, n: int) -> float | None:
    """ts 뒤 첫 종가에서 n거래일 뒤까지의 수익. 거래가 멈췄던 종목은 뺀다."""
    if price is None:
        return None
    days, vals = price
    i = base_at(days, market, ts)
    if i is None or i + n >= len(days) or close_ts(market, days[i]) - ts > 10 * 86400 or not vals[i]:
        return None
    return vals[i + n] / vals[i] - 1


# ── 요약 ────────────────────────────────────────────────────────────────
def summary(st: FlowStore) -> dict:
    """화면과 다음 의견서에 쓰는 성적. 같은 기준일의 의견서가 여럿이면 마지막 것만 센다."""
    out: dict = {"opinions": {}, "signals": [], "enough_weeks": ENOUGH_WEEKS}
    for m in O.INDEX:
        rows = [dict(r) for r in st.conn.execute(
            "SELECT * FROM opinion_scores WHERE market=? AND opinion_id IN (SELECT max(opinion_id) FROM opinion_scores"
            " WHERE market=? GROUP BY base_date) ORDER BY base_date", (m, m))]
        if not rows:
            continue
        weeks = (date.fromisoformat(rows[-1]["base_date"]) - date.fromisoformat(rows[0]["base_date"])).days / 7
        sp = [r for r in rows if r["spread"] is not None]
        mo = [r for r in sp if r["spread_momentum"] is not None]
        out["opinions"][m] = {
            "n": len(rows), "weeks": round(weeks, 1), "separate": 1 + (len(rows) - 1) // O.DAYS,
            "rps": fmean(r["rps"] for r in rows), "rps_usual": fmean(r["rps_usual"] for r in rows),
            "spread": fmean(r["spread"] for r in sp) if sp else None,
            "spread_hit": sum(r["spread"] > 0 for r in sp) / len(sp) if sp else None,
            "spread_momentum": fmean(r["spread_momentum"] for r in mo) if mo else None}
    for r in st.conn.execute(
            "SELECT signal, market, days, count(*) n, avg(mean_on-mean_off) gap, avg(median_on-median_off) mid,"
            " sum(mean_on<mean_off)*1.0/count(*) worse, avg(n_on) on_n, min(asof) a, max(asof) b"
            " FROM signal_scores GROUP BY signal, market, days ORDER BY signal DESC, market DESC, days"):
        weeks = (date.fromisoformat(r["b"]) - date.fromisoformat(r["a"])).days / 7
        out["signals"].append({**{k: r[k] for k in ("signal", "market", "days", "n", "gap", "mid", "worse", "on_n")},
                               "separate": 1 + int(weeks * 5 // r["days"])})
    return out


def track(st: FlowStore) -> dict | None:
    """의견서를 쓰는 AI 에게 보여줄 성적. 겹치지 않는 기간이 2개는 되어야 준다."""
    s = summary(st)["opinions"]
    return {m: {"비교": "평소 비율보다 " + ("나음" if v["rps"] < v["rps_usual"] else "못함"), "겹치지 않는 기간": v["separate"],
                "좋게 본 업종 − 나쁘게 본 업종": f"{v['spread']:+.1%}" if v["spread"] is not None else None}
            for m, v in s.items() if v["separate"] >= 2} or None


def page(st: FlowStore, *, now: float) -> dict | None:
    """화면용 한 장."""
    ops = O.load(st, limit=2)
    if not ops:
        return None
    today = datetime.fromtimestamp(now, _KST).date()
    op, ids = ops[0], {r["key"]: r["label"] for r in _labels(st, today)}
    titles = {f"i{r['id']}": r["title"] for r in st.conn.execute("SELECT id, title FROM issues")}
    return {"generated_at": now, "asof": op["asof"], "made_at": op["made_at"], "body": op["body"],
            "probs": {m: O.probabilities(op["body"], m) for m in O.INDEX},
            "index": {m: {"label": label, "cut": cut} for m, (_, label, cut) in O.INDEX.items()},
            "watch": watch_state(st, op, today=today), "names": {**ids, **titles}, "score": summary(st),
            "waiting": st.conn.execute("SELECT count(*) FROM opinions WHERE id NOT IN (SELECT opinion_id FROM opinion_scores)")
            .fetchone()[0], "first": st.conn.execute("SELECT min(asof) FROM opinions").fetchone()[0]}


def _labels(st: FlowStore, today: date) -> list[dict]:
    from . import macro
    return [{"key": r["key"], "label": r["label"]} for r in macro.read_board(st, today=today)]
