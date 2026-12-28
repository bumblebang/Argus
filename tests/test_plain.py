"""측정 푸시 쉬운 말(eval.plain) 테스트."""
from email.header import decode_header

from src.eval import plain as P
from src.eval import signals as S


def test_every_registered_signal_has_plain_name():
    for sig in S.SIGNALS:
        names = ([f"{t} − {b}" for t, b in sig.comparisons] if sig.kind == "spread"
                 else [f"{sig.ic_label or '전체'} 내 상위 − 하위 절반"])
        for n in names:
            assert (sig.id, n) in P.SIGNAL_KO


def test_vs_index_and_progress():
    assert P.vs_index(0.0236, 0.0159) == "+2.4% · 지수(+1.6%)보다 0.8%p 좋음"
    assert P.vs_index(-0.0294, 0.0151) == "-2.9% · 지수(+1.5%)보다 4.4%p 나쁨"
    assert P.vs_index(0.01, 0.01).endswith("지수와 같음")
    assert P.vs_index(None, 0.01) == "데이터 없음" and P.vs_index(0.01, None) == "+1.0%"
    assert P.progress(2, 8, "x") == "아직 판단하기 일러요 (2/8건)"
    assert P.progress(8, 8, "기준 충족") == "결론: 기준 충족"


def test_title_header_roundtrip():
    h = P.title_header("Argus 주간 성적표")
    assert h.isascii() and "\n" not in h
    assert "".join(b.decode(c or "ascii") if isinstance(b, bytes) else b
                   for b, c in decode_header(h)) == "Argus 주간 성적표"
    assert P.title_header("Argus") == "Argus"
