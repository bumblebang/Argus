"""연결 — 금리·유가·신용·반도체가 움직일 때 어느 업종이 얼마나 움직였나(최근 2년 주간 수익률).

2027-01-02 에 지난 5년 가격으로 '이번 해 추정치가 다음 해에도 맞나'를 재고 정했다.
- 미국: 시장·금리·유가·신용은 업종 순위가 다음 해에도 이어졌다(상관 0.4~0.8). 달러는 아니었다.
- 한국: 시장과 미국 반도체만 이어졌다(0.6~0.7). 금리·환율·유가·구리는 다음 해와 거의 무관해서 쓰지 않는다.
- 종목 하나하나의 값은 잘 이어지지 않는다(0.2~0.3). 그래서 업종 묶음을 먼저 보고, 종목은 뚜렷한 것만 쓴다.
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

WEEKS = 104
MIN_WEEKS = 80                   # 상장한 지 얼마 안 된 종목은 계산하지 않는다
MIN_SECTOR = 5
CLEAR_T = 2.0                    # |t| 가 이보다 커야 '뚜렷하다'고 쓴다
CLIP = 0.5                       # 한 주 ±50% 를 넘는 값은 잘라 한두 번의 급등락에 끌려가지 않게 한다
SECTOR_MARK = "@"                # links 표에서 업종 묶음은 '@금융' 처럼 적는다

# 요인: 이름 → (지표, 방식, 화면 단위의 크기, 단위 설명)
FACTORS: dict[str, dict[str, tuple[str, str, float, str]]] = {
    "US": {"시장": ("sp500", "ret", 0.01, "S&P500 +1%"), "금리": ("us_10y", "diff", 0.1, "미국 10년 금리 +0.1%p"),
           "유가": ("oil", "ret", 0.1, "유가 +10%"), "신용": ("hy_bond_etf", "ret", 0.01, "투기등급 채권 +1%")},
    "KR": {"시장": ("kospi", "ret", 0.01, "코스피 +1%"), "반도체": ("semis_etf", "ret", 0.01, "미국 반도체 ETF +1%")},
}


def weekly(points: dict[str, float] | list[tuple[str, float]], *, today: date) -> pd.Series:
    """금요일 기준 주간 값. 아직 끝나지 않은 이번 주는 뺀다."""
    items = sorted(points.items() if isinstance(points, dict) else points)
    if not items:
        return pd.Series(dtype=float)
    s = pd.Series([v for _, v in items], index=pd.to_datetime([d for d, _ in items]))
    s = s.resample("W-FRI").last()
    return s[s.index <= pd.Timestamp(today)]


def factor_returns(series: dict[str, dict[str, float]], market: str, *, today: date) -> pd.DataFrame:
    cols = {}
    for name, (key, how, _, _) in FACTORS[market].items():
        w = weekly(series.get(key) or {}, today=today).ffill(limit=1)
        cols[name] = w.diff() if how == "diff" else w.pct_change(fill_method=None)
    return pd.DataFrame(cols).dropna().tail(WEEKS)


def _fit(y: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    a = np.column_stack([np.ones(len(x)), x])
    coef, *_ = np.linalg.lstsq(a, y, rcond=None)
    resid = y - a @ coef
    var = float(resid @ resid) / (len(y) - a.shape[1]) * np.diag(np.linalg.inv(a.T @ a))
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(var > 0, coef / np.sqrt(var), 0.0)
    return coef[1:], t[1:]


def sensitivities(closes: dict[str, list[tuple[str, float]]], factors: pd.DataFrame,
                  sector_of: dict[str, str], *, market: str, today: date) -> list[dict]:
    """종목과 업종 묶음(같은 비중)의 민감도. 값은 화면 단위당 수익률 변화(0.01 = 1%)."""
    if len(factors) < MIN_WEEKS:
        return []
    rets = {}
    for sym, pts in closes.items():
        r = weekly(pts, today=today).pct_change(fill_method=None).reindex(factors.index)
        if r.notna().sum() >= MIN_WEEKS:
            rets[sym] = r.clip(-CLIP, CLIP)
    subjects = dict(rets)
    groups: dict[str, list[str]] = {}
    for sym in rets:
        if (sec := sector_of.get(sym)) and sec != "ETF":
            groups.setdefault(sec, []).append(sym)
    sizes = {}
    for sec, syms in groups.items():
        if len(syms) >= MIN_SECTOR:
            subjects[SECTOR_MARK + sec] = pd.DataFrame({s: rets[s] for s in syms}).mean(axis=1)
            sizes[SECTOR_MARK + sec] = len(syms)
    out = []
    for sub, r in subjects.items():
        ok = r.notna()
        coef, t = _fit(r[ok].to_numpy(float), factors[ok].to_numpy(float))
        for (name, spec), c, tv in zip(FACTORS[market].items(), coef, t):
            out.append({"symbol": sub, "market": market, "factor": name, "beta": float(c) * spec[2],
                        "t": float(tv), "weeks": int(ok.sum()), "members": sizes.get(sub, 1)})
    return out


def stale(last_ok: float | None, now: float, *, days: float = 6.5) -> bool:
    """한 주에 한 번만 다시 잰다."""
    return last_ok is None or now - last_ok >= timedelta(days=days).total_seconds()
