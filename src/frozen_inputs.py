"""시황 입력의 '멈춘 값' 감지.

배치 성공·파일 갱신 시각이 정상이어도 안에 든 숫자가 몇 달째 같을 수 있다(2026-09~12:
chg_session +2.08%, 공포지수 백분위 99.6, 국내 시장폭 0%). 그래서 시각이 아니라 **값이
실제로 변하는지**를 평일 단위로 센다. 어떤 키가 고장날지 미리 알 수 없어 숫자 항목 전부를 본다.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterator
from zoneinfo import ZoneInfo

_KST = ZoneInfo("Asia/Seoul")
LIMIT_DAYS = 7           # 평일 기준 — 설·추석 연휴(최대 평일 4일)에는 울리지 않는다
MULTIPLES_LIMIT_DAYS = 5  # 밸류 스캔은 주 6일
# 매일 변해야 정상인 슬롯만. 월·분기 지표(macro·macro_kr·fundamentals)는 뺀다.
SLOTS = ("markets", "sentiment", "regime", "flows_market", "vkospi",
         "program_flows", "short_market", "fx")
# 정상이어도 오래 같을 수 있는 항목: 표본 수, 지수 2개 비율, CNN 이 50 으로 자주 고정하는 성분,
# 수급 기준선(90분위 — 새 극단값이 나와야 움직인다).
IGNORE = frozenset({"n", "n_all", "breadth_above_ma20", "market_volatility_vix",
                    "foreign_net_streak", "foreign_net_p90"})


def _leaves(x, path: str) -> Iterator[tuple[str, float | bool]]:
    if isinstance(x, dict):
        for k, v in x.items():
            if k not in IGNORE:
                yield from _leaves(v, f"{path}.{k}")
    elif x is True and path.endswith(".stale"):      # '낡음' 표시가 계속 켜진 것도 고장
        yield path, True
    elif isinstance(x, (int, float)) and not isinstance(x, bool):
        if ".components." in path and x in (0, 100):
            return                       # 0~100 으로 자른 성분은 급락·급등장에서 끝값에 머문다
        yield path, x


def observe(state: dict, market_state: dict, now: float) -> dict:
    """직전 관측(state)에 오늘 값을 반영한 새 상태. 주말엔 그대로 둔다."""
    t = datetime.fromtimestamp(float(now), _KST)
    if t.weekday() >= 5:
        return state
    day = t.strftime("%Y-%m-%d")
    out: dict = {}
    for slot in SLOTS:
        for path, v in _leaves(market_state.get(slot), slot):
            old = state.get(path)
            if not isinstance(old, dict) or old.get("v") != v:
                out[path] = {"v": v, "since": day, "last": day, "days": 1}
            elif old.get("last") == day:
                out[path] = old
            else:
                out[path] = {**old, "last": day, "days": int(old.get("days") or 0) + 1}
    return out


def frozen_reasons(state: dict, limit_days: int = LIMIT_DAYS) -> list[str]:
    """경보 문구(없으면 []). 날짜만 적어 같은 고장이 매일 새 경보로 울리지 않게 한다."""
    hit = sorted((p, s) for p, s in state.items()
                 if isinstance(s, dict) and int(s.get("days") or 0) >= limit_days)
    if not hit:
        return []
    shown = ", ".join(f"{p}={s['v']}({s['since'][5:]}부터)" for p, s in hit[:4])
    more = f" 외 {len(hit) - 4}개" if len(hit) > 4 else ""
    return [f"멈춘 시황 값: {shown}{more}"]


def multiples_reasons(watchlist: dict, now: float,
                      limit_days: int = MULTIPLES_LIMIT_DAYS) -> list[str]:
    """밸류 지도의 국내 배수(PBR·PER) 재계산이 끊겼는지. 기준일이 하나도 없으면 판단 보류."""
    days = [str((e.get("fundamentals") or {}).get("valued_at") or "")
            for e in (watchlist or {}).values()
            if isinstance(e, dict) and e.get("market") == "KR"]
    last = max(days, default="")
    if not last:
        return []
    age = (datetime.fromtimestamp(float(now), _KST).date()
           - datetime.strptime(last, "%Y-%m-%d").date()).days
    return [f"밸류 배수 낡음: PBR·PER 마지막 재계산 {last}"] if age > limit_days else []
