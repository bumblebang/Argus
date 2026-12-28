"""밸류 매도 추적 — 새 트레일 규칙(#126)이 이익을 얼마나 지키고, 너무 일찍 팔지는 않는지.

12-22 에 밸류 트레일을 12%×국면배수에서 7% 고정 + 최고수익 50% 보전으로 조였다. 이 모듈은
청산마다 세 가지를 매주 다시 계산한다(측정 전용 — 주문·DB 쓰기 없음, 상태 파일 없음).

- 이익 보전율 = 청산 수익 / 최고 수익(손실 청산은 0). 최고 = 기록된 trail_peak, 없으면 보유 중 일봉 고가.
- 청산 후 5·20 거래일 수익(청산가 대비 종가). +면 팔고 나서 올랐다는 뜻.
- 이전 규칙이었다면: 트레일 청산에 한해 폭 12%(중립)·19.2%(위험선호)로 계속 들고 갔을 때의
  결과. 청산 다음 거래일부터 HORIZON 봉까지 굴리고, 안 팔렸으면 마지막 종가로 평가한다.
  차이 = 실제 − 이전 규칙(+면 새 규칙이 나았음).

일봉 한계: 청산 당일 남은 시간은 보지 못하고, 하루 안의 고가·저가 순서를 모르므로 저가를 먼저
본다. 갭 하락으로 선을 건너뛰면 시가에 판 것으로 본다. 시간손절 등 다른 청산은 넣지 않는다.
- 소급분: 배포 직후 기존 포지션에 규칙을 다시 적용해 나간 청산(BACKFILL_UNTIL 까지)은 새 규칙
  으로 굴린 결과가 아니라 판정에서 뺀다.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Callable, Iterable

from . import plain
from .value_noprog import _local_date, _pct, _pp

RULE_START = date(2026, 12, 22)
BACKFILL_UNTIL = date(2026, 12, 23)
OLD_WIDTHS: list[tuple[str, float]] = [("w12", 0.12), ("w19", 0.192)]   # 중립 / risk_on(×1.6)
HORIZON = 20
AFTER_DAYS = (5, 20)
JUDGE_MIN_N = 8
LATEST_JSON = "value_exits_latest.json"
LATEST_MD = "value_exits_latest.md"

Bar = tuple[date, float, float, float, float]    # (거래일, 시가, 고가, 저가, 종가)
BarsFn = Callable[[str, str], list[Bar]]


def _num(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def old_rule(peak: float, width: float, after: list[Bar]) -> dict:
    """청산 다음 봉부터 이전 트레일 폭으로 굴린 결과 {price, sold, date, final}."""
    for d, o, h, lo, _c in after[:HORIZON]:
        stop = peak * (1 - width)
        if lo <= stop:
            return {"price": min(o, stop), "sold": True, "date": str(d), "final": True}
        peak = max(peak, h)
    last = after[:HORIZON][-1]
    return {"price": last[4], "sold": False, "date": str(last[0]),
            "final": len(after) >= HORIZON}


def evaluate(pos: dict, bars: list[Bar]) -> dict:
    """포지션 하나 → 최고·청산·보전율·청산 후 수익·이전 규칙 비교. 보유 중이면 현재 상태."""
    sym, mkt = pos["symbol"], pos["market"]
    avg = _num(pos.get("avg_price"))
    opened = _local_date(pos["opened_at"], mkt)
    closed = (_local_date(pos["closed_at"], mkt)
              if pos.get("state") == "closed" and pos.get("closed_at") else None)
    out = {"symbol": sym, "market": mkt, "opened": str(opened),
           "closed": str(closed) if closed else None, "reason": pos.get("exit_reason")}
    if avg is None:
        return {**out, "status": "no_data"}

    held = [b for b in bars if b[0] > opened and (closed is None or b[0] < closed)]
    peak = _num(pos.get("trail_peak")) or max((b[2] for b in held), default=None)

    if closed is None:
        if not bars:
            return {**out, "status": "no_data"}
        last = bars[-1][4]
        peak = max(p for p in (peak, avg, last) if p)
        stop = _num(pos.get("stop_price"))
        return {**out, "status": "open", "peak": round(peak / avg - 1, 4),
                "ret": round(last / avg - 1, 4), "trail": bool(pos.get("trail_active")),
                "stop": None if stop is None else round(stop / avg - 1, 4)}

    ep = _num(pos.get("exit_price"))
    if ep is None:                                  # live_sync 등 체결가 미기록
        return {**out, "status": "no_price"}
    peak = max(p for p in (peak, avg, ep) if p)
    gain = peak / avg - 1
    ret = ep / avg - 1
    after = [b for b in bars if b[0] > closed]
    out.update(status="closed", peak=round(gain, 4), ret=round(ret, 4),
               giveback=round(gain - ret, 4),
               keep=round(max(0.0, ret / gain), 3) if gain > 0.0005 else None,
               backfill=RULE_START <= closed <= BACKFILL_UNTIL,
               new_rule=closed >= RULE_START,
               after={str(n): (round(after[n - 1][4] / ep - 1, 4) if len(after) >= n else None)
                      for n in AFTER_DAYS})
    if pos.get("exit_reason") == "trail_stop" and closed >= RULE_START and after:
        out["old"] = {}
        for k, w in OLD_WIDTHS:
            r = old_rule(peak, w, after)
            shadow = r["price"] / avg - 1
            out["old"][k] = {"ret": round(shadow, 4), "delta": round(ret - shadow, 4),
                             "sold": r["sold"], "date": r["date"], "final": r["final"]}
    return out


def _mean(xs: Iterable[float | None]) -> float | None:
    v = [x for x in xs if x is not None]
    return round(sum(v) / len(v), 4) if v else None


def judge(old: dict, n: int) -> str:
    if n < JUDGE_MIN_N:
        return f"표본 부족 (확정 {n}/{JUDGE_MIN_N})"
    ds = [v["mean_delta"] for v in old.values()]
    if all(d is not None and d > 0 for d in ds):
        return "새 규칙 유지 (이전 규칙보다 나음)"
    if all(d is not None and d < 0 for d in ds):
        return "너무 일찍 파는 것으로 보임 → 폭 재검토 브리핑"
    return "엇갈림 (폭에 따라 결론이 다름)"


def build(positions: list[dict], bars_fn: BarsFn) -> dict:
    rows = []
    for p in positions:
        try:
            bars = bars_fn(p["symbol"], p["market"]) or []
        except Exception:  # noqa: BLE001 — 한 종목 실패가 전체 측정을 막지 않게
            bars = []
        rows.append(evaluate(p, bars))
    closed = [r for r in rows if r["status"] == "closed"]
    trail = [r for r in closed if r["new_rule"] and r["reason"] == "trail_stop"]
    fresh = [r for r in trail if not r["backfill"]]
    # 두 폭이 모두 확정된 청산만 — 폭마다 표본이 달라지면 비교가 안 된다.
    done = [r for r in fresh if r.get("old") and all(v["final"] for v in r["old"].values())]
    old = {k: {"width": w, "mean_delta": _mean(r["old"][k]["delta"] for r in done)}
           for k, w in OLD_WIDTHS}
    return {"rule_start": str(RULE_START), "judge_min_n": JUDGE_MIN_N,
            "trail": {"n": len(fresh), "backfill": len(trail) - len(fresh), "final": len(done),
                      "mean_keep": _mean(r["keep"] for r in fresh),
                      "after": {str(n): _mean(r["after"][str(n)] for r in fresh)
                                for n in AFTER_DAYS},
                      "old": old},
            "judge": judge(old, len(done)),
            "closed_rows": sorted(closed, key=lambda r: r["closed"], reverse=True),
            "open_rows": [r for r in rows if r["status"] == "open"],
            "no_price": sum(r["status"] == "no_price" for r in rows),
            "no_data": sum(r["status"] == "no_data" for r in rows)}


def default_bars_fn(max_age_hours: float | None = None) -> BarsFn:
    """history 캐시(Yahoo) 일봉. max_age_hours=None 이면 캐시 무기한."""
    from ..datasources.history import fetch_history

    def f(sym: str, mkt: str) -> list[Bar]:
        df = fetch_history(sym, interval="1d", range_="1y", market=mkt,
                           max_age_hours=max_age_hours)
        if df is None or len(df) == 0:
            return []
        rows: list[Bar] = []
        for t, o, h, lo, c in zip(df["time"], df["open"], df["high"], df["low"], df["close"]):
            try:
                d = t.date() if hasattr(t, "date") else date.fromisoformat(str(t)[:10])
                bar = (d, float(o), float(h), float(lo), float(c))
            except (TypeError, ValueError):
                continue
            if all(x > 0 for x in bar[1:]):         # NaN·0 봉 제외
                rows.append(bar)
        rows.sort(key=lambda r: r[0])
        return rows
    return f


def load_value_positions(conn) -> list[dict]:
    """store DB 의 밸류 포지션(보유+청산) — strategy 또는 meta.source 로 식별."""
    cur = conn.execute(
        "SELECT symbol, market, state, avg_price, opened_at, closed_at, exit_price, exit_reason, "
        "stop_price, strategy, meta FROM positions WHERE state IN ('open','closed') "
        "ORDER BY opened_at")
    keys = ("symbol", "market", "state", "avg_price", "opened_at", "closed_at", "exit_price",
            "exit_reason", "stop_price")
    out = []
    for row in cur.fetchall():
        strat, raw = row[9], row[10]
        try:
            meta = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if str(strat or "").lower() != "value" and meta.get("source") != "value":
            continue
        out.append({**dict(zip(keys, row[:9])), "trail_peak": meta.get("trail_peak"),
                    "trail_active": meta.get("trail_active")})
    return out


def _keep(x) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def to_markdown(res: dict) -> str:
    t = res["trail"]
    md = [f"# 밸류 매도 추적 — 새 트레일 규칙 {res['rule_start']}~", "",
          "이익 보전 = 청산 수익 ÷ 최고 수익. 차이 = 실제 − 이전 규칙(+면 새 규칙이 나음), "
          f"청산 다음 날부터 최대 {HORIZON}거래일. 소급 = 배포 직후 기존 포지션에 재적용돼 나간 건"
          "(판정 제외). 측정 전용.", "",
          f"**판정:** {res['judge']}", "",
          f"새 규칙 트레일 청산 {t['n']}건(소급 {t['backfill']}건 별도) · 평균 이익 보전 "
          f"{_keep(t['mean_keep'])} · 청산 후 5일 {_pct(t['after']['5'])} / 20일 {_pct(t['after']['20'])} · "
          + " · ".join(f"이전 폭 {v['width'] * 100:g}% 대비 {_pp(v['mean_delta'])}"
                       for v in t["old"].values()), "",
          "## 청산", "",
          "| 종목 | 청산일 | 사유 | 최고 | 청산 | 이익 보전 | 5일 후 | 20일 후 | 이전 12% 대비 | 이전 19.2% 대비 |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in res["closed_rows"]:
        def old(k):
            v = (r.get("old") or {}).get(k)
            return "—" if v is None else _pp(v["delta"]) + ("" if v["final"] else " (진행)")
        md.append(f"| {r['symbol']} | {r['closed']} | {r['reason'] or '—'}{' (소급)' if r['backfill'] and r['reason'] == 'trail_stop' else ''} | "
                  f"{_pct(r['peak'])} | {_pct(r['ret'])} | {_keep(r['keep'])} | {_pct(r['after']['5'])} | "
                  f"{_pct(r['after']['20'])} | {old('w12')} | {old('w19')} |")
    if res["no_price"] or res["no_data"]:
        md += ["", f"제외: 체결가 미기록 {res['no_price']}건 · 가격 자료 없음 {res['no_data']}건"]
    if res["open_rows"]:
        md += ["", "## 보유 중", "", "| 종목 | 진입 | 최고 | 현재 | 손절선 | 트레일 |", "|---|---|---|---|---|---|"]
        for r in res["open_rows"]:
            md.append(f"| {r['symbol']} | {r['opened']} | {_pct(r['peak'])} | {_pct(r['ret'])} | "
                      f"{_pct(r['stop'])} | {'켜짐' if r['trail'] else '—'} |")
    return "\n".join(md) + "\n"


def weekly_lines(res: dict) -> list[str]:
    t = res["trail"]
    head = "고점에서 밀릴 때 팔기(밸류 실제 매도)"
    if not t["n"]:
        what = "아직 매도 없음"
    else:
        what = f"{t['n']}건"
        if t["mean_keep"] is not None:
            what += f", 최고 수익의 {_keep(t['mean_keep'])} 지킴"
        if t["after"]["20"] is not None:
            what += f", 판 뒤 20거래일간 {_pct(t['after']['20'])}"
    return [f"{head}: {what} · {plain.progress(t['final'], JUDGE_MIN_N, res['judge'])}"]


def save(res: dict, data_dir: Path | str) -> None:
    d = Path(data_dir)
    (d / LATEST_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str),
                                 encoding="utf-8")
    (d / LATEST_MD).write_text(to_markdown(res), encoding="utf-8")
