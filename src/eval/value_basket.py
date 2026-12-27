"""밸류 묶음 그림자 포트폴리오 — '집중이냐 분산이냐'를 표본 외 숫자로 정하기 위한 측정.

밸류 스캔 판정 이력(value_stance_history.jsonl)에서 시점별 '저평가' 묶음을 복원해, 매주
마지막 거래일 종가에 변형별로 재구성하고 다음 주 일봉으로 굴린다. 매매 경로와 무관한
순수 계산이다(주문·DB 쓰기 없음).

- 묶음: 시점 cut 까지의 종목별 마지막 판정이 undervalued 이고 MAX_AGE_DAYS 이내.
- cut(미래 정보 차단): KR = 재구성일 15:30 KST(장 마감), US = 재구성일 다음 날 06:00 KST.
- 변형: VARIANTS. 동일비중, 교체분에 편도 비용(COST)을 부과.
- 싼값 변형(12-23 추가): 판정 당시 재무(이력의 fundamentals)의 PBR·PER 순위 평균. 판정 이후
  주가 변동은 재구성일 종가로 보정한다. 재무 기록이 시작되기 전은 계산할 수
  없어 재연 칸을 비운다. SEED_FILE = 기록 시작 직전 워치리스트에서 한 번 떠 둔 당시 재무.
- 표본 외: OOS_START 이후 구간을 따로 요약한다. 결정은 이 숫자로만(재연 구간은 참고).
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import plain
from . import signals as S

KST = timezone(timedelta(hours=9))
OOS_START = date(2026, 12, 21)
MAX_AGE_DAYS = 30
COST = {"KR": 0.003, "US": 0.001}          # 교체 1회(매도+매수) 비용, 교체 비중에 곱함
TOP_N = 5
VARIANTS: list[tuple[str, str]] = [
    ("breadth", "전체 분산"),
    ("score5", "점수 상위 5"),
    ("conv5", "확신도 상위 5"),
    ("lowvol5", "저변동성 5"),
    ("lowvol10", "저변동성 10"),
    ("mixed5", "시장별 혼합 5"),    # KR=저변동성, US=확신도+저변동성 순위합
    ("cheap5", "싼값 5"),
    ("cheap10", "싼값 10"),
]
NO_REPLAY = {"cheap5", "cheap10"}        # 과거 재무 기록이 없어 재연 불가
_PLAIN = {"breadth": "전부 나눠 사기", "score5": "점수 상위 5종목", "conv5": "확신도 상위 5종목",
          "lowvol5": "덜 출렁이는 5종목", "lowvol10": "덜 출렁이는 10종목",
          "mixed5": "시장별 혼합 5종목", "cheap5": "가장 싼 5종목", "cheap10": "가장 싼 10종목"}
LATEST_JSON = "value_basket_latest.json"
LATEST_MD = "value_basket_latest.md"
HISTORY_FILE = "value_stance_history.jsonl"
SEED_FILE = "value_stance_seed.json"     # {"종목|ts": {"fundamentals": {...}}}

Closes = Callable[[str], dict]           # symbol -> {date: close}


def load_history(data_dir: Path | str) -> list[dict]:
    p = Path(data_dir) / HISTORY_FILE
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("symbol") and isinstance(r.get("ts"), (int, float)):
            out.append(r)
    out.sort(key=lambda r: r["ts"])
    _merge_seed(out, Path(data_dir) / SEED_FILE)
    return out


def _merge_seed(history: list[dict], path: Path) -> None:
    """이력에 재무가 없는 행만 시드(같은 종목·같은 판정 시각)로 채운다. 없으면 no-op."""
    try:
        seed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(seed, dict):
        return
    for r in history:
        s = seed.get(f"{r['symbol']}|{r['ts']}")
        if isinstance(s, dict):
            for k, v in s.items():
                r.setdefault(k, v)


def cut_ts(day: date, market: str) -> float:
    """재구성일 day 에 '이미 알던' 판정의 경계(epoch)."""
    if market == "US":
        return datetime.combine(day + timedelta(days=1), dtime(6, 0), KST).timestamp()
    return datetime.combine(day, dtime(15, 30), KST).timestamp()


def undervalued_at(history: list[dict], cut: float, market: str,
                   max_age_days: int = MAX_AGE_DAYS) -> dict[str, dict]:
    last: dict[str, dict] = {}
    for r in history:
        if r["ts"] > cut:
            break
        sym = str(r["symbol"])
        if (r.get("market") or S.symbol_market(sym)) != market:
            continue
        last[sym] = r
    return {s: r for s, r in last.items()
            if r.get("stance") == "undervalued" and cut - r["ts"] < max_age_days * 86400}


def vol60(closes: dict, day: date) -> float | None:
    ks = sorted(k for k in closes if k <= day)[-61:]
    if len(ks) < 41:
        return None
    r = [closes[ks[i]] / closes[ks[i - 1]] - 1 for i in range(1, len(ks))]
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / len(r))


def _num(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _rank_pct(vals: dict[str, float]) -> dict[str, float]:
    """값이 클수록 1 에 가까운 백분위 순위(동점은 평균)."""
    n = len(vals)
    out = {}
    for s, v in vals.items():
        lo = sum(x < v for x in vals.values())
        eq = sum(x == v for x in vals.values())
        out[s] = (lo + (eq + 1) / 2) / n
    return out


def cheapness(cand: dict[str, dict], day: date, closes_fn: Closes) -> dict[str, float]:
    """PBR·PER 역수 순위의 평균(클수록 쌈). 재무 기록이 없는 종목은 제외.

    배수가 없거나 0 이하(적자·자본잠식)면 '가장 비쌈'으로 둔다 — 음수 배수를 싸다고 읽지 않게.
    """
    inv: dict[str, dict[str, float]] = {"pb": {}, "pe_trailing": {}}
    for s, r in cand.items():
        f = r.get("fundamentals")
        if not isinstance(f, dict) or not f:
            continue
        judged, now = _num(r.get("price")), closes_fn(s).get(day)
        move = now / judged if judged and judged > 0 and now else 1.0
        for k, d in inv.items():
            v = _num(f.get(k))
            d[s] = 1 / (v * move) if v is not None and v > 0 else -math.inf
    ranks = [_rank_pct(d) for d in inv.values()]
    return {s: sum(r[s] for r in ranks) / len(ranks) for s in inv["pb"]}


def pick(variant: str, cand: dict[str, dict], market: str, day: date,
         closes_fn: Closes) -> list[str]:
    """변형별 종목 선택. 동점은 종목코드로 고정(재현성)."""
    syms = sorted(cand)
    if variant == "breadth":
        return syms

    def top(key, n=TOP_N, reverse=True):
        scored = [(k, s) for s in syms if (k := key(s)) is not None]
        scored.sort(key=lambda x: (-x[0], x[1]) if reverse else (x[0], x[1]))
        return [s for _, s in scored[:n]]

    conv = lambda s: _num(cand[s].get("conviction"))
    vol = lambda s: vol60(closes_fn(s), day)
    if variant == "score5":
        return top(lambda s: _num(cand[s].get("score")) if cand[s].get("score") is not None
                   else conv(s))
    if variant == "conv5":
        return top(conv)
    if variant == "lowvol5":
        return top(vol, reverse=False)
    if variant == "lowvol10":
        return top(vol, n=10, reverse=False)
    if variant == "mixed5":
        if market != "US":
            return top(vol, reverse=False)
        ok = [s for s in syms if conv(s) is not None and vol(s) is not None]
        rc = {s: i for i, s in enumerate(sorted(ok, key=lambda s: (-conv(s), s)))}
        rv = {s: i for i, s in enumerate(sorted(ok, key=lambda s: (vol(s), s)))}
        return sorted(ok, key=lambda s: (rc[s] + rv[s], s))[:TOP_N]
    if variant in ("cheap5", "cheap10"):
        cheap = cheapness(cand, day, closes_fn)
        return top(cheap.get, n=TOP_N if variant == "cheap5" else 10)
    raise ValueError(f"unknown variant {variant}")


def simulate(market: str, variant: str, history: list[dict], closes_fn: Closes, *,
             start: date, end: date | None = None,
             cand_cache: dict | None = None) -> dict:
    """주간 재구성 시뮬레이션 → {path:[(date, eq, bench_eq)], avg_n, turnover}."""
    bench = closes_fn(S.BENCHMARKS[market])
    days = sorted(d for d in bench if d >= start and (end is None or d <= end))
    cache = cand_cache if cand_cache is not None else {}
    eq = beq = 1.0
    hold: dict[str, float] = {}
    path, ns, turns = [], [], []
    for i in range(1, len(days)):
        prev, cur = days[i - 1], days[i]
        if i == 1 or prev.isocalendar()[:2] != cur.isocalendar()[:2]:
            key = (market, prev)
            if key not in cache:
                cache[key] = undervalued_at(history, cut_ts(prev, market), market)
            cand = {s: r for s, r in cache[key].items() if prev in closes_fn(s)}
            new = pick(variant, cand, market, prev, closes_fn)
            w = {s: 1 / len(new) for s in new} if new else {}
            turn = sum(abs(w.get(s, 0) - hold.get(s, 0)) for s in set(w) | set(hold)) / 2
            eq *= 1 - COST[market] * turn
            turns.append(turn)
            hold = w
        r = 0.0
        for s, w_ in hold.items():
            c = closes_fn(s)
            if prev in c and cur in c and c[prev] > 0:
                r += w_ * (c[cur] / c[prev] - 1)
        eq *= 1 + r
        beq *= bench[cur] / bench[prev]
        path.append((cur, eq, beq))
        ns.append(len(hold))
    return {"path": path, "ns": ns, "avg_n": (sum(ns) / len(ns)) if ns else 0.0,
            "turnover": (sum(turns) / len(turns)) if turns else 0.0}


def summarize(path: list[tuple], since: date | None = None) -> dict:
    """구간 요약(since 이후). 누적·지수·초과(%p)·최대낙폭."""
    pts = [p for p in path if since is None or p[0] >= since]
    if not pts:
        return {"days": 0, "cum": None, "bench": None, "excess_pp": None, "mdd": None}
    base = [p for p in path if since is not None and p[0] < since]
    e0, b0 = (base[-1][1], base[-1][2]) if base else (1.0, 1.0)
    peak, mdd = e0, 0.0
    for _, e, _b in pts:
        peak = max(peak, e)
        mdd = min(mdd, e / peak - 1)
    cum = pts[-1][1] / e0 - 1
    bench = pts[-1][2] / b0 - 1
    return {"days": len(pts), "from": str(pts[0][0]), "to": str(pts[-1][0]),
            "cum": cum, "bench": bench, "excess_pp": (cum - bench) * 100, "mdd": mdd}


def _default_closes(data_dir: Path) -> Closes:
    from ..shadow_ledger import load_daily_series

    cache: dict[str, dict] = {}

    def f(sym: str) -> dict:
        if sym not in cache:
            cache[sym] = {(dt.date() if hasattr(dt, "date") else dt): float(c)
                          for dt, c in load_daily_series(data_dir, sym) if c}
        return cache[sym]
    return f


def build(data_dir: Path | str, *, oos_start: date = OOS_START,
          closes_fn: Closes | None = None, history: list[dict] | None = None,
          actual: dict | None = None) -> dict:
    """전 변형 재연 + 표본 외 요약. actual = {market: {'replay':..., 'oos':...}} (실제 밸류 슬리브)."""
    data_dir = Path(data_dir)
    history = history if history is not None else load_history(data_dir)
    closes_fn = closes_fn or _default_closes(data_dir)
    out: dict = {"oos_start": str(oos_start), "variants": dict(VARIANTS), "markets": {}}
    if not history:
        return out
    start = datetime.fromtimestamp(history[0]["ts"], KST).date() + timedelta(days=7)
    cache: dict = {}
    for mkt in ("KR", "US"):
        rows = {}
        for vid, _ in VARIANTS:
            sim = simulate(mkt, vid, history, closes_fn, start=start, cand_cache=cache)
            avg_n = sim["avg_n"]
            if vid in NO_REPLAY:            # 재무 기록이 없던 과거의 빈 묶음은 평균에서 뺀다
                ns = [n for p, n in zip(sim["path"], sim["ns"]) if p[0] >= oos_start]
                avg_n = sum(ns) / len(ns) if ns else 0.0
            rows[vid] = {"replay": summarize([] if vid in NO_REPLAY else sim["path"]),
                         "oos": summarize(sim["path"], since=oos_start),
                         "avg_n": round(avg_n, 1), "turnover": round(sim["turnover"], 3)}
        latest = sorted(d for d in closes_fn(S.BENCHMARKS[mkt]))
        cur = undervalued_at(history, cut_ts(latest[-1], mkt), mkt) if latest else {}
        out["markets"][mkt] = {"variants": rows, "basket_now": len(cur),
                               "actual_value": (actual or {}).get(mkt)}
    return out


def symbols_to_refresh(history: list[dict], *, now: float, days: int = 120) -> set[str]:
    """최근 days 동안 한 번이라도 저평가였던 종목 + 벤치마크(일봉 갱신 대상)."""
    lo = now - days * 86400
    syms = {str(r["symbol"]) for r in history if r["ts"] >= lo and r.get("stance") == "undervalued"}
    return syms | set(S.BENCHMARKS.values())


def _p(x, pct=True) -> str:
    if x is None:
        return "—"
    return f"{x * 100:+.1f}%" if pct else f"{x:+.1f}%p"


def to_markdown(res: dict) -> str:
    md = [f"# 밸류 묶음 그림자 포트폴리오 — 표본 외 시작 {res.get('oos_start')}", "",
          "매주 재구성·동일비중·비용 포함. 결정은 표본 외 구간으로만(재연은 참고). 측정 전용.", ""]
    for mkt, m in (res.get("markets") or {}).items():
        md += [f"## {mkt} (현재 저평가 묶음 {m.get('basket_now')}종)", "",
               "| 변형 | 평균 종목 | 표본외 누적 | 지수 | 초과 | 최대낙폭 | 재연 누적 | 재연 초과 | 재연 MDD |",
               "|---|---|---|---|---|---|---|---|---|"]
        for vid, label in VARIANTS:
            r = m["variants"].get(vid) or {}
            o, rp = r.get("oos") or {}, r.get("replay") or {}
            md.append(f"| {label} | {r.get('avg_n')} | {_p(o.get('cum'))} | {_p(o.get('bench'))} | "
                      f"{_p(o.get('excess_pp'), False)} | {_p(o.get('mdd'))} | {_p(rp.get('cum'))} | "
                      f"{_p(rp.get('excess_pp'), False)} | {_p(rp.get('mdd'))} |")
        a = m.get("actual_value") or {}
        if a:
            md.append(f"| **실제 밸류 슬리브** | — | {_p((a.get('oos') or {}).get('roc'))} | | | | "
                      f"{_p((a.get('replay') or {}).get('roc'))} | | |")
            md.append("")
            md.append("실제 슬리브는 자본 대비 수익(roc) — 변형과 산식이 달라 참고용.")
        md.append("")
    return "\n".join(md)


def weekly_lines(res: dict) -> list[str]:
    """주간 리포트용 2줄 — 시장별 표본 외 초과 최상·최하 변형."""
    lines = []
    for mkt, m in (res.get("markets") or {}).items():
        rows = [(vid, (r.get("oos") or {}).get("excess_pp"))
                for vid, r in (m.get("variants") or {}).items()]
        rows = [x for x in rows if x[1] is not None]
        head = f"저평가주 고르는 법 모의 비교({plain.market(mkt)}, 지수 대비)"
        br = (m["variants"].get("breadth") or {}).get("oos") or {}
        if not rows:
            lines.append(f"{head}: 아직 데이터 없음({res.get('oos_start')} 시작)")
            continue
        rows.sort(key=lambda x: -x[1])
        lines.append(f"{head}: 1등 {_PLAIN[rows[0][0]]} {rows[0][1]:+.1f}%p · "
                     f"꼴찌 {_PLAIN[rows[-1][0]]} {rows[-1][1]:+.1f}%p · "
                     f"{_PLAIN['breadth']} {_p(br.get('excess_pp'), False)}")
    return lines


def save(res: dict, data_dir: Path | str) -> None:
    d = Path(data_dir)
    (d / LATEST_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str),
                                 encoding="utf-8")
    (d / LATEST_MD).write_text(to_markdown(res), encoding="utf-8")
