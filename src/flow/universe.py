"""수집 대상 — 보유 + 뇌 후보 풀 + 밸류 지도. 매매 쪽 파일은 읽기만 한다."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..logging_setup import get_logger
from ..security_filter import is_kr_etf_name
from ..symbols import is_kr_code

log = get_logger("src.flow")

POOLS = ("universe.yaml", "day_pool.yaml", "gap_decline_pool.yaml")


@dataclass(frozen=True)
class Sym:
    symbol: str
    market: str
    name: str = ""
    core: bool = False          # 보유·후보·저평가 — 뉴스까지 모은다. 나머지는 숫자만


def _held(db: Path) -> list[tuple[str, str]]:
    from ..engine.store import Store
    store = None
    try:
        store = Store(db, readonly=True)
        return [(str(r["symbol"]), str(r["market"] or "")) for r in store.get_open_positions()]
    except Exception as e:                       # 보유를 못 읽어도 나머지는 모은다
        log.warning("보유 종목 조회 실패(후보·밸류만 수집): %s", type(e).__name__)
        return []
    finally:
        if store is not None:
            store.conn.close()


def _watchlist(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _pool(path: Path) -> list[tuple[str, str, str, str]]:
    try:
        d = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    return [(str(r["symbol"]), m, str(r.get("name") or ""), str(r.get("sector") or ""))
            for m in ("KR", "US") for r in d.get(m) or [] if isinstance(r, dict) and r.get("symbol")]


def roles(data_dir: Path, db: Path | None = None) -> tuple[set[str], set[str]]:
    """(보유 종목, 밸류가 저평가로 본 종목)."""
    held = {s for s, _ in _held(db or data_dir / "state" / "bot.db")}
    under = {s for s, e in _watchlist(data_dir / "value_watchlist.json").items()
             if isinstance(e, dict) and e.get("stance") == "undervalued"}
    return held, under


def sectors(data_dir: Path) -> dict[str, str]:
    """종목 → 업종(11개 표준 분류). 매매 쪽이 모아 둔 캐시를 읽기만 한다."""
    return {s: e["sector"] for by in _watchlist(data_dir / "sector_cache.json").values() if isinstance(by, dict)
            for s, e in by.items() if isinstance(e, dict) and e.get("sector")}


def load_universe(data_dir: Path, db: Path | None = None) -> list[Sym]:
    """종목 목록(중복 없이). ETF 는 이익 전망도 회사 뉴스도 없어 뺀다."""
    rows: dict[str, dict] = {}

    def put(symbol: str, market: str, name: str = "", core: bool = False) -> None:
        r = rows.setdefault(symbol, {"market": "", "name": "", "core": False})
        r["market"] = r["market"] or market or ("KR" if is_kr_code(symbol) else "US")
        if name and name != symbol and not r["name"]:
            r["name"] = name
        r["core"] = r["core"] or core

    etf: set[str] = set()
    for s, e in _watchlist(data_dir / "value_watchlist.json").items():
        if isinstance(e, dict):
            put(s, str(e.get("market") or ""), str(e.get("name") or ""),
                e.get("stance") == "undervalued")
    for f in POOLS:
        for s, m, name, sector in _pool(data_dir / f):
            if sector == "ETF":
                etf.add(s)
            put(s, m, name, True)
    for s, m in _held(db or data_dir / "state" / "bot.db"):
        put(s, m, core=True)
    return [Sym(s, r["market"], r["name"], r["core"]) for s, r in sorted(rows.items())
            if s not in etf and not (r["market"] == "KR" and is_kr_etf_name(r["name"]))]


# ── 회사 이름 확인 ──────────────────────────────────────────────────────
# 종목 뉴스의 상당수는 시황 기사다. 제목에 회사가 나오는 것만 그 회사의 사건으로 친다.
_KR_PREF = re.compile(r"\d*우[A-Z]?$")
_US_SUFFIX = re.compile(
    r"[,.]|\b(inc|corp|corporation|corporatio|company|co|ltd|limited|plc|group|holdings?|"
    r"the|sa|nv|ag|se|lp|llc|pbc|class [a-c]|american depo.*)\b", re.IGNORECASE)
# 첫 낱말만으로는 회사를 특정할 수 없는 이름 — 두 낱말까지 맞춰 본다
_GENERIC = frozenset(
    "advanced air allied american analog applied atlantic bank best black blue capital central "
    "charles city cloud community consolidated constellation core crown digital dollar eagle east "
    "eastern edwards electronic energy enterprise equity essential extra federal fidelity first "
    "general global gold golden great green hamilton healthcare home independence interactive "
    "international johnson lincoln live louisiana marathon martin micro monolithic national new "
    "north northern old pacific palo pan parker penn philip pinnacle planet power precision "
    "principal public pure quest regal republic rocket royal simon sun super surgery texas "
    "taiwan korea china chinese brazil japan canadian canada british deutsche australia israel "
    "toll trade tractor ultra united universal vertex virtu vulcan western white world zebra".split())
ALIASES: dict[str, tuple[str, ...]] = {
    "005930": ("삼전",), "000660": ("하이닉스",), "005380": ("현대차",), "035420": ("네이버",),
    "005490": ("포스코홀딩스",), "015760": ("한전",), "373220": ("LG엔솔",), "207940": ("삼바",),
    "012330": ("모비스",), "096770": ("SK이노",), "034020": ("두산에너빌",), "0126Z0": ("에피스홀딩스",),
    "GOOGL": ("Google",), "GOOG": ("Google",), "META": ("Facebook",), "TSM": ("TSMC",),
    "MMM": ("3M",), "T": ("AT&T",), "JNJ": ("J&J", "Johnson & Johnson"), "PG": ("P&G",),
    "IBM": ("IBM",), "GE": ("GE",), "GM": ("GM",), "HPQ": ("HP",), "KEP": ("KEPCO",),
    "BRK-B": ("Berkshire",), "BRK.B": ("Berkshire",), "AMD": ("AMD",), "SKHY": ("SK hynix", "SK Hynix"),
}


def name_keys(sym: Sym) -> list[re.Pattern]:
    """제목에서 찾을 이름 무늬."""
    words: list[str] = list(ALIASES.get(sym.symbol, ()))
    if sym.market == "KR":
        base = _KR_PREF.sub("", sym.name).strip()
        words += [base] if len(base) >= 2 else []
        return [re.compile(re.escape(w)) for w in words]
    parts = [p for p in _US_SUFFIX.sub(" ", sym.name).split() if p not in ("&", "-")]
    if parts:
        first = parts[0]
        if first.lower() in _GENERIC or len(first) < 3:
            if len(parts) > 1:
                words.append(" ".join(parts[:2]))
        else:
            words.append(first)
    out = [re.compile(r"(?<![\w&])" + re.escape(w) + r"(?![\w])", re.IGNORECASE if len(w) > 3 else 0)
           for w in words]
    t = re.escape(sym.symbol)
    # 짧은 코드(T·IT·ON)는 낱말과 겹친다 → '(T)'·'$T'·'NYSE: T' 꼴만 인정
    out.append(re.compile(rf"(?<!\w){t}(?!\w)" if len(sym.symbol) >= 3
                          else rf"[($]{t}\b|(?:NYSE|NASDAQ|Nasdaq):\s*{t}\b"))
    return out


def names_company(title: str, keys: list[re.Pattern]) -> bool:
    return any(k.search(title) for k in keys)
