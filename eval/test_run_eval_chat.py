"""통계 함수 검증. 실행: pytest eval/test_run_eval_chat.py (또는 python으로 직접)"""
from run_eval_chat import wilson, mcnemar_exact


def test_wilson():
    lo, hi = wilson(13, 20)
    assert round(lo, 3) == 0.433 and round(hi, 3) == 0.819
    lo, hi = wilson(10, 10)
    assert hi == 1.0 and 0.72 < lo < 0.73  # 10/10이어도 하한은 72%


def test_mcnemar_exact():
    assert mcnemar_exact(3, 1) == 0.625   # 55%→65% 실제 사례: +3/-1
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(6, 0) == 0.03125  # 한쪽으로 6건이 몰려야 비로소 p<0.05


if __name__ == "__main__":
    test_wilson()
    test_mcnemar_exact()
    print("ok")
