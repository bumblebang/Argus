"""테스트 공통 설정.

운영 config.yaml(실계좌 모드·경로)과 data/universe.yaml 을 테스트가 읽지 않게 한다.
ARGUS_CONFIG 는 config.example.yaml, 동적 유니버스는 끈다.
"""
import os
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("ARGUS_DISABLE_DYNAMIC_UNIVERSE", "1")
os.environ.setdefault("ARGUS_CONFIG", str(_ROOT / "config.example.yaml"))


@pytest.fixture(autouse=True)
def _isolate_fear_history(tmp_path, monkeypatch):
    """공포지수 이력 적재의 기본 경로를 tmp 로 돌린다.

    assess() 를 타는 테스트(live_slice 등)가 운영 data/fear_history.json 을 덮어쓰지
    않게 막는다. record_history 를 path= 로 직접 부르는 테스트는 영향받지 않는다.
    """
    import src.datasources.fear_greed as fg
    monkeypatch.setattr(fg, "HISTORY_PATH", str(tmp_path / "fear_history.json"))


@pytest.fixture(autouse=True)
def _isolate_holiday_cache(tmp_path, monkeypatch):
    """토스 통보 휴장일 목록을 tmp 로 돌린다 — 세션 갱신 테스트가 운영 파일을 쓰지 않게."""
    monkeypatch.setattr("src.market_hours._HOLIDAY_CACHE", tmp_path / "market_holidays.json")


@pytest.fixture(autouse=True)
def _sod_snap_when_closed(monkeypatch):
    """SoD 첫 스냅은 장중에 거부된다 — PaperAccount 경로만 휴장으로 고정.

    market_hours.current_session 은 건드리지 않는다(세션/거래가능 테스트 보호).
    장중 거부 회귀는 paper_account.current_session 을 'regular' 로 덮어쓴다.
    """
    monkeypatch.setattr("src.paper_account.current_session",
                        lambda market, now=None: "closed")


def agents_test_cfg(cfg):
    """pipeline/통합 테스트 — 도시에·scan shortlist·운영 gap 풀 간섭 최소화."""
    agents = cfg.raw.setdefault("agents", {})
    agents["require_dossier"] = False
    agents.setdefault("serve", {})["scan_enabled"] = False
    # 데이 트랙은 운영 기본이 꺼짐(09-27) — 진입대기(arm) 배선 회귀는 켠 상태로 검증.
    cfg.raw["day_track"] = {"enabled": True}
    return cfg


@pytest.fixture(autouse=True)
def _isolate_operational_gap_pool(request, monkeypatch):
    """당일 gap_decline 풀(005930 등)이 pipeline·trailing 회귀를 오염시키지 않게.

    test_gap_decline_pool 은 load/refresh 자체를 검증하므로 제외.
    """
    if request.module.__name__ == "test_gap_decline_pool":
        return
    monkeypatch.setattr("src.gap_decline_pool.load_gap_decline_pool", lambda *a, **k: {})
    monkeypatch.setattr("src.gap_decline_pool.fresh_gap_symbols", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _no_live_athena_inputs(request, monkeypatch):
    """Athena 입력 보강(KRX·Finnhub 네트워크)을 테스트에서 끈다 — .env 가 있으면 실접속하므로.

    보강 자체를 검증하는 테스트는 `athena_inputs_live` 마커 대신 직접 주입한다.
    """
    if request.module.__name__ == "test_athena_inputs":
        return
    monkeypatch.setattr("src.agents.athena._athena_inputs", lambda cfg: None)
