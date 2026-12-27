"""밸류 '무진전 정리' 그림자 — 진입 후 N 거래일 안에 최고수익이 +X% 미만이면 정리했을 때.

12-22 백테스트(밸류 24건)에서 손실 종목 대부분이 진입 후 거의 오르지 못했다(최고 +0~3%).
'20거래일 안에 +5% 도 못 가면 N일째 종가에 정리' 규칙이 모든 설정에서 개선됐지만 발동이
2~4건뿐이라 근거가 약하다 → 실제 매매 없이 규칙의 발동·결과만 매주 재계산해 쌓는다.

순수 계산이다(주문·DB 쓰기 없음). 매 실행 DB 의 밸류 포지션 + 일봉으로 처음부터 다시 판정하므로
상태 파일이 없고 재현 가능하다.

- 판정: 진입일(시장 로컬) 다음 거래일부터 N 봉. 그 N 봉의 최고 고가 / 평단 − 1 < X 이면 발동,
  그림자 청산가 = N 번째 봉 종가. N 봉 전에 실제로 청산됐으면 해당 없음.
- 비교: 그림자 수익 − 실제 수익(청산 = 실제 청산가, 보유 = 최근 종가 평가). +면 규칙이 나았음.
- 표본 외: OOS_START 이후 진입분만. 규칙을 찾은 구간(그 이전)은 재연 참고용.
- 판정 기준(≈3월 중순 다른 판정과 함께): 표본 외 발동·결과확정 ≥ JUDGE_MIN_N 이고 평균·합계
  차이 > 0 → 라이브 도입 브리핑.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import plain
from .labels import asof_local_date

OOS_START = date(2026, 12, 23)
MAIN = (20, 0.05)
VARIANTS: list[tuple[int, float]] = [(15, 0.03), (15, 0.05), (20, 0.03), (20, 0.05), (30, 0.05)]
JUDGE_MIN_N = 8
LATEST_JSON = "value_noprog_latest.json"
LATEST_MD = "value_noprog_latest.md"

Bar = tuple[date, float, float]                  # (거래일, 고가, 종가)
BarsFn = Callable[[str, str], list[Bar]]         # (symbol, market) -> 날짜순 일봉


def _local_date(ts: float, market: str) -> date:
    return asof_local_date(datetime.fromtimestamp(ts, timezone.utc), market)


def vkey(n: int, thresh: float) -> str:
    return f"{n}d_{round(thresh * 100)}pct"


def evaluate(pos: dict, bars: list[Bar], n: int, thresh: float) -> dict:
    """포지션 하나를 규칙(n 거래일, 최고수익 thresh 미만)으로 판정.

    status: pending(아직 n 봉 미만) / exited_before(n 봉 전에 실제 청산) / progressed(조건
    미충족 — 규칙 미발동) / fired(발동) / no_data.
    fired 면 shadow_ret·actual_ret·delta(그림자−실제)·final(실제 결과 확정 여부) 포함.
    """
    sym, mkt = pos["symbol"], pos["market"]
    avg = float(pos.get("avg_price") or 0)
    out = {"symbol": sym, "market": mkt, "opened": str(_local_date(pos["opened_at"], mkt))}
    if avg <= 0 or not bars:
        return {**out, "status": "no_data"}
    entry_d = _local_date(pos["opened_at"], mkt)
    after = [b for b in bars if b[0] > entry_d]
    closed_d = (_local_date(pos["closed_at"], mkt)
                if pos.get("state") == "closed" and pos.get("closed_at") else None)
    if len(after) < n:
        if closed_d is not None:
            return {**out, "status": "exited_before"}
        return {**out, "status": "pending", "days_left": n - len(after)}
    day_n, _, close_n = after[n - 1]
    if closed_d is not None and closed_d <= day_n:
        return {**out, "status": "exited_before"}
    peak = max(h for _, h, _ in after[:n]) / avg - 1
    if peak >= thresh:
        return {**out, "status": "progressed", "peak": round(peak, 4)}

    shadow = close_n / avg - 1
    if closed_d is not None:
        ep = pos.get("exit_price")
        actual = (float(ep) / avg - 1) if ep else None
        final = True
    else:
        actual = after[-1][2] / avg - 1
        final = False
    return {**out, "status": "fired", "fire_date": str(day_n), "peak": round(peak, 4),
            "shadow_ret": round(shadow, 4),
            "actual_ret": None if actual is None else round(actual, 4),
            "delta": None if actual is None else round(shadow - actual, 4),
            "final": final, "open": closed_d is None}


def summarize(rows: Iterable[dict]) -> dict:
    fired = [r for r in rows if r["status"] == "fired"]
    known = [r for r in fired if r.get("delta") is not None]
    final = [r for r in known if r.get("final")]
    ds = [r["delta"] for r in known]
    fds = [r["delta"] for r in final]
    return {
        "fired": len(fired), "known": len(known), "final": len(final),
        "better": sum(d > 0 for d in ds),
        "mean_delta": round(sum(ds) / len(ds), 4) if ds else None,
        "sum_delta": round(sum(ds), 4) if ds else None,
        "final_mean_delta": round(sum(fds) / len(fds), 4) if fds else None,
        "final_sum_delta": round(sum(fds), 4) if fds else None,
    }


def judge(oos: dict) -> str:
    n = oos.get("final") or 0
    if n < JUDGE_MIN_N:
        return f"표본 부족 (확정 {n}/{JUDGE_MIN_N})"
    if (oos.get("final_mean_delta") or 0) > 0 and (oos.get("final_sum_delta") or 0) > 0:
        return "기준 충족 → 라이브 도입 브리핑"
    return "기준 미충족 (규칙이 낫지 않음)"


def build(positions: list[dict], bars_fn: BarsFn, *, oos_start: date = OOS_START) -> dict:
    """밸류 포지션 목록 → 변형별 판정·요약. positions 는 store positions 행(dict)."""
    bars_cache: dict[tuple[str, str], list[Bar]] = {}

    def bars(sym: str, mkt: str) -> list[Bar]:
        k = (sym, mkt)
        if k not in bars_cache:
            try:
                bars_cache[k] = bars_fn(sym, mkt) or []
            except Exception:  # noqa: BLE001 — 한 종목 실패가 전체 측정을 막지 않게
                bars_cache[k] = []
        return bars_cache[k]

    out: dict = {"oos_start": str(oos_start), "main": vkey(*MAIN),
                 "judge_min_n": JUDGE_MIN_N, "positions": len(positions), "variants": {}}
    for n, th in VARIANTS:
        rows = [evaluate(p, bars(p["symbol"], p["market"]), n, th) for p in positions]
        oos_rows = [r for r in rows if r["opened"] >= str(oos_start)]
        out["variants"][vkey(n, th)] = {
            "n": n, "thresh": th,
            "oos": summarize(oos_rows), "replay": summarize(rows),
            "fired_rows": [r for r in rows if r["status"] == "fired"],
            "pending": sum(r["status"] == "pending" for r in oos_rows),
        }
    main = out["variants"][out["main"]]
    out["judge"] = judge(main["oos"])
    # 지금 보유 중인데 그림자상으론 이미 정리됐을 종목(참고 — 매매 경로엔 영향 없음)
    out["now_targets"] = [r for r in main["fired_rows"] if r.get("open")]
    return out


def default_bars_fn(max_age_hours: float | None = None) -> BarsFn:
    """history 캐시(Yahoo) 일봉. max_age_hours=None 이면 캐시 무기한."""
    from ..datasources.history import fetch_history

    def f(sym: str, mkt: str) -> list[Bar]:
        df = fetch_history(sym, interval="1d", range_="1y", market=mkt,
                           max_age_hours=max_age_hours)
        if df is None or len(df) == 0:
            return []
        rows: list[Bar] = []
        for t, h, c in zip(df["time"], df["high"], df["close"]):
            try:
                d = t.date() if hasattr(t, "date") else date.fromisoformat(str(t)[:10])
                rows.append((d, float(h), float(c)))
            except (TypeError, ValueError):
                continue
        rows.sort(key=lambda r: r[0])
        return rows
    return f


def load_value_positions(conn) -> list[dict]:
    """store DB 에서 밸류 포지션(보유+청산) — strategy 또는 meta.source 로 식별."""
    cur = conn.execute(
        "SELECT symbol, market, state, avg_price, opened_at, closed_at, exit_price, strategy, meta "
        "FROM positions WHERE state IN ('open','closed') ORDER BY opened_at")
    out = []
    for sym, mkt, st, ap, o, c, ep, strat, meta in cur.fetchall():
        try:
            src = (json.loads(meta) or {}).get("source") if meta else None
        except (ValueError, TypeError, AttributeError):
            src = None
        if str(strat or "").lower() != "value" and src != "value":
            continue
        out.append({"symbol": sym, "market": mkt, "state": st, "avg_price": ap,
                    "opened_at": o, "closed_at": c, "exit_price": ep})
    return out


def _pp(x) -> str:
    return "—" if x is None else f"{x * 100:+.1f}%p"


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:+.1f}%"


def to_markdown(res: dict) -> str:
    n, th = MAIN
    md = [f"# 밸류 무진전 정리 그림자 — 표본 외 시작 {res.get('oos_start')}", "",
          f"규칙: 진입 후 N 거래일 안에 최고수익 +X% 미만이면 N 일째 종가 정리. 주 변형 {n}일·+{th:.0%}. "
          "차이 = 그림자 − 실제(+면 규칙이 나음). 보유 중은 최근 종가 평가(미확정). 측정 전용.", "",
          f"**판정(주 변형·표본 외):** {res.get('judge')}", "",
          "| 변형 | 표본외 발동 | 확정 | 나음 | 평균 차이 | 합계 차이 | 확정 평균 | 대기 | 재연 발동 | 재연 합계 |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for k, v in (res.get("variants") or {}).items():
        o, r = v["oos"], v["replay"]
        lab = f"{v['n']}일·+{v['thresh']:.0%}" + (" (주)" if k == res.get("main") else "")
        md.append(f"| {lab} | {o['fired']} | {o['final']} | {o['better']} | {_pp(o['mean_delta'])} | "
                  f"{_pp(o['sum_delta'])} | {_pp(o['final_mean_delta'])} | {v['pending']} | "
                  f"{r['fired']} | {_pp(r['sum_delta'])} |")
    main = (res.get("variants") or {}).get(res.get("main")) or {}
    rows = main.get("fired_rows") or []
    if rows:
        md += ["", "## 주 변형 발동 내역", "",
               "| 종목 | 진입 | 발동일 | N일 최고 | 그림자 | 실제 | 차이 | 상태 |", "|---|---|---|---|---|---|---|---|"]
        for r in rows:
            stt = "보유(미확정)" if r.get("open") else "청산"
            md.append(f"| {r['symbol']} | {r['opened']} | {r['fire_date']} | {_pct(r['peak'])} | "
                      f"{_pct(r['shadow_ret'])} | {_pct(r['actual_ret'])} | {_pp(r['delta'])} | {stt} |")
    return "\n".join(md) + "\n"


def weekly_lines(res: dict) -> list[str]:
    main = (res.get("variants") or {}).get(res.get("main")) or {}
    o = main.get("oos") or {}
    tg = res.get("now_targets") or []
    tail = f" · 규칙대로면 지금 팔 보유 종목 {len(tg)}개" if tg else ""
    head = f"'{MAIN[0]}거래일 안에 {MAIN[1]:.0%} 못 오르면 팔기' 모의"
    d = o.get("mean_delta")
    if not o.get("fired"):
        what = "아직 해당 종목 없음"
    else:
        what = f"해당 {o['fired']}건" + (
            "" if d is None else f", 실제보다 평균 {abs(d) * 100:.1f}%p {'나음' if d >= 0 else '못함'}")
    return [f"{head}: {what} · "
            f"{plain.progress(o.get('final') or 0, JUDGE_MIN_N, res.get('judge'))}{tail}"]


def save(res: dict, data_dir: Path | str) -> None:
    d = Path(data_dir)
    (d / LATEST_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str),
                                 encoding="utf-8")
    (d / LATEST_MD).write_text(to_markdown(res), encoding="utf-8")
