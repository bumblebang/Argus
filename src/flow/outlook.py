"""전망판 — 내년 이익 전망과 목표가가 어느 쪽으로 움직이나. 계산만 하고 AI 는 쓰지 않는다.

목표가는 '이익 전망 × 배수'다. 목표가가 내려가도 이익 전망이 그대로면 뜻이 다르므로 둘로 나눈다.
여기서 나온 하향 표시는 알림일 뿐 매매에 쓰이지 않는다.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from statistics import fmean, median

from .store import FlowStore

FRESH_D = 7                      # 이보다 오래된 전망은 쓰지 않는다
CUT = -0.10                      # 하향 알림: 90일 새 10% 이상
CUT_CLEAR = -0.07                # 이 위로 회복하면 알림 상태를 끝낸다
MIN_ANALYSTS = 3
SUSPECT_MOVE, SUSPECT_SHARE = 0.20, 0.30   # 한 달 새 20% 넘게 바뀌었는데 움직인 분석가가 30% 미만
TINY_YIELD = 0.005               # 기준 이익이 주가의 0.5%도 안 되면 변화율이 의미를 잃는다
WINDOW_D = 90
RAISE = 0.03
SPLIT_RATIO = 0.35               # 목표가가 한 번에 이보다 줄면 주식 분할로 보고 뺀다


@dataclass
class Revision:
    symbol: str
    market: str
    source: str
    asof: str
    fiscal_end: str
    eps: float
    chg7: float | None = None
    chg30: float | None = None
    chg90: float | None = None
    eps_90d: float | None = None
    analysts: int | None = None
    up30: int | None = None
    down30: int | None = None
    suspect: bool = False        # 집계 오류로 보임
    tiny: bool = False           # 기준 이익이 너무 작음

    @property
    def usable(self) -> bool:
        return (self.chg90 is not None and not self.suspect and not self.tiny
                and (self.analysts or 0) >= MIN_ANALYSTS)

    @property
    def cut(self) -> bool:
        return self.usable and self.chg90 <= CUT


def change(now: float | None, then: float | None) -> float | None:
    """적자에서도 부호가 뒤집히지 않게 절댓값으로 나눈다."""
    return (now - then) / abs(then) if now is not None and then else None


def _suspect(eps: float, month_ago: float | None, moved: int, analysts: int | None) -> bool:
    c = change(eps, month_ago)
    return c is not None and abs(c) >= SUSPECT_MOVE and moved < SUSPECT_SHARE * (analysts or 0)


def _yahoo(st: FlowStore, since: str, today: str) -> dict[str, Revision]:
    price = {r["symbol"]: r["price"] for r in st.conn.execute(
        "SELECT symbol, price, max(asof) FROM consensus WHERE asof BETWEEN ? AND ? GROUP BY symbol", (since, today))}
    out = {}
    for r in st.conn.execute(
            "SELECT * FROM estimates WHERE source='yahoo' AND horizon='Y' AND rel='+1y' AND eps IS NOT NULL"
            " AND asof BETWEEN ? AND ? ORDER BY asof", (since, today)):
        base, p = r["eps_90d"], price.get(r["symbol"])
        out[r["symbol"]] = Revision(
            r["symbol"], r["market"], "yahoo", r["asof"], r["fiscal_end"], r["eps"],
            change(r["eps"], r["eps_7d"]), change(r["eps"], r["eps_30d"]), change(r["eps"], base), base,
            r["analysts"], r["up_30d"], r["down_30d"],
            _suspect(r["eps"], r["eps_30d"] or r["eps_60d"], (r["up_30d"] or 0) + (r["down_30d"] or 0), r["analysts"]),
            bool(p and base is not None and abs(base) < TINY_YIELD * p))
    return out


def _wise(st: FlowStore, since: str, today: date) -> dict[str, Revision]:
    """와이즈리포트는 과거 값을 주지 않는다. 우리가 매일 저장한 값끼리 비교한다."""
    firms = {r["symbol"]: r["n"] for r in st.conn.execute(
        "SELECT symbol, count(DISTINCT firm) n FROM targets WHERE source='wise' AND date BETWEEN ? AND ? GROUP BY symbol",
        ((today - timedelta(days=WINDOW_D)).isoformat(), today.isoformat()))}
    latest: dict[str, tuple[str, list]] = {}
    for r in st.conn.execute(
            "SELECT symbol, asof, fiscal_end, eps FROM estimates WHERE source='wise' AND horizon='Y' AND eps IS NOT NULL"
            " AND asof BETWEEN ? AND ? ORDER BY asof, fiscal_end", (since, today.isoformat())):
        if latest.get(r["symbol"], ("",))[0] != r["asof"]:
            latest[r["symbol"]] = (r["asof"], [])
        latest[r["symbol"]][1].append(r)
    out = {}
    for sym, (asof, rows) in latest.items():
        if len(rows) < 2:                        # 첫 줄은 아직 발표 전인 올해, 둘째 줄이 내년
            continue
        nxt = rows[1]

        def ago(days: int) -> float | None:
            lo, hi = ((date.fromisoformat(asof) - timedelta(days=d)).isoformat() for d in (days + 10, days))
            got = st.conn.execute(
                "SELECT eps FROM estimates WHERE source='wise' AND horizon='Y' AND symbol=? AND fiscal_end=?"
                " AND eps IS NOT NULL AND asof BETWEEN ? AND ? ORDER BY asof DESC LIMIT 1",
                (sym, nxt["fiscal_end"], lo, hi)).fetchone()
            return got["eps"] if got else None
        base = ago(WINDOW_D)
        out[sym] = Revision(sym, "KR", "wise", asof, nxt["fiscal_end"], nxt["eps"], change(nxt["eps"], ago(7)),
                            change(nxt["eps"], ago(30)), change(nxt["eps"], base), base, firms.get(sym))
    return out


def revisions(st: FlowStore, *, today: date) -> dict[str, Revision]:
    """종목 → 내년 EPS 전망의 변화. 야후에 없으면 와이즈리포트."""
    since = (today - timedelta(days=FRESH_D)).isoformat()
    return {**_wise(st, since, today), **_yahoo(st, since, today.isoformat())}


@dataclass
class TargetMove:
    firms: int
    change: float                # 증권사별 (지금 ÷ 90일 전) 의 기하평균 − 1
    cuts: int
    raises: int


def target_moves(st: FlowStore, *, today: date) -> dict[str, TargetMove]:
    """최근 90일 목표가 변화. 같은 증권사의 처음과 끝을 비교한다."""
    start = (today - timedelta(days=WINDOW_D)).isoformat()
    chain: dict[tuple[str, str], list[float | None]] = {}      # (종목, 증권사) → [시작, 끝]
    before: dict[tuple[str, str], float] = {}
    for r in st.conn.execute(
            "SELECT symbol, firm, date, prior, current FROM targets WHERE date<=?"
            " AND (source='wise' OR market='US') ORDER BY date, learned_at", (today.isoformat(),)):
        k = (r["symbol"], r["firm"])
        if r["date"] < start:
            before[k] = r["current"]
        elif k not in chain:
            chain[k] = [r["prior"] or before.get(k), r["current"]]
        else:
            chain[k][1] = r["current"]
    logs: dict[str, list[float]] = {}
    for (sym, _), (a, b) in chain.items():
        if a and b and SPLIT_RATIO < b / a < 1 / SPLIT_RATIO:
            logs.setdefault(sym, []).append(math.log(b / a))
    return {s: TargetMove(len(v), math.exp(fmean(v)) - 1, sum(x < -0.001 for x in v), sum(x > 0.001 for x in v))
            for s, v in logs.items()}


def split_target(rev: Revision | None, tm: TargetMove | None) -> dict | None:
    """목표가 변화를 이익 전망 몫과 배수 몫으로 나눈다. 적자이거나 증권사가 1곳뿐이면 나누지 않는다."""
    if tm is None or tm.firms < 2:
        return None
    out = {"firms": tm.firms, "target": tm.change, "cuts": tm.cuts, "raises": tm.raises,
           "eps": None, "multiple": None, "label": None}
    if (rev is None or rev.suspect or rev.tiny or rev.chg90 is None
            or rev.eps <= 0 or not rev.eps_90d or rev.eps_90d <= 0):
        return out
    t, e = math.log1p(tm.change), math.log(rev.eps / rev.eps_90d)
    out["eps"], out["multiple"] = math.exp(e) - 1, math.exp(t - e) - 1
    down = t < 0
    if abs(t) < 0.03:
        label = "목표가 거의 그대로"
    elif (e > 0.03) if down else (e < -0.03):
        label = "이익 전망은 올랐는데 목표가는 내려감" if down else "이익 전망은 내려갔는데 목표가는 올라감"
    elif abs(e) < 0.02:
        label = "이익은 그대로, 배수만 " + ("낮춤" if down else "높임")
    elif abs(e) >= abs(t) / 2:
        label = "이익 전망이 " + ("내려감" if down else "올라감")
    else:
        label = "이익과 배수를 함께 " + ("낮춤" if down else "높임")
    out["label"] = label
    return out


def sector_table(revs: dict[str, Revision], sector_of: dict[str, str], *, min_n: int = 5) -> list[dict]:
    """업종별로 이익 전망이 오르는 종목이 많은가. 5종목이 안 되는 업종은 뺀다."""
    groups: dict[tuple[str, str], list[Revision]] = {}
    for r in revs.values():
        sec = sector_of.get(r.symbol)
        if r.usable and sec and sec != "ETF":
            groups.setdefault((r.market, sec), []).append(r)
    out = []
    for (market, sec), rs in groups.items():
        if len(rs) < min_n:
            continue
        up, down = sum(r.up30 or 0 for r in rs), sum(r.down30 or 0 for r in rs)
        out.append({"market": market, "sector": sec, "n": len(rs), "median90": median(r.chg90 for r in rs),
                    "raised": sum(r.chg90 >= RAISE for r in rs) / len(rs),
                    "cut": sum(r.chg90 <= CUT for r in rs) / len(rs),
                    "breadth30": (up - down) / (up + down) if up + down else None})
    return sorted(out, key=lambda x: (x["market"], -x["median90"]))


def as_row(rev: Revision, split: dict | None, **extra) -> dict:
    d = asdict(rev)
    d.pop("eps_90d")
    return {**d, "usable": rev.usable, "cut": rev.cut, "split": split, **extra}
