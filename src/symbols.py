"""종목코드 형태로 시장을 가른다 — 한 곳에서만 판정한다.

KRX 단축코드는 6자리 숫자였지만 신규 상장분은 영문이 섞인다(예: 0126Z0). 첫 자리는 항상
숫자이고 미국 티커는 숫자로 시작하지 않아 형태만으로 갈린다. 원장·유니버스가 시장을 아는
자리에서는 그 값이 먼저다 — 이 함수는 시장 정보가 없을 때의 폴백이다.
"""
from __future__ import annotations

import re

_KR_CODE = re.compile(r"\d[0-9A-Z]{5}")


def is_kr_code(symbol: object) -> bool:
    """KRX 단축코드 형태인가(005930, 0126Z0)."""
    return _KR_CODE.fullmatch(str(symbol or "").strip()) is not None


def market_of_code(symbol: object) -> str:
    """코드 형태로 본 시장 — KR | US."""
    return "KR" if is_kr_code(symbol) else "US"
