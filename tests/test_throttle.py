import pytest

from social_listening_pipeline.throttle import Throttle


def make(min_s, max_s):
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    return Throttle(min_s, max_s, sleep=sleep, clock=lambda: now[0]), slept, now


def test_first_call_does_not_wait():
    t, slept, _ = make(3, 10)
    assert t.wait() == 0 and slept == []


def test_waits_within_range():
    t, slept, _ = make(3, 10)
    t.wait()
    for _ in range(50):
        t.wait()
    assert len(slept) == 50 and all(3 <= s <= 10 for s in slept)


def test_time_already_spent_counts():
    t, slept, now = make(3, 3)
    t.wait()
    now[0] += 2  # 上一次请求本身花了2秒
    t.wait()
    assert slept == [pytest.approx(1)]


def test_bad_range():
    with pytest.raises(ValueError):
        Throttle(5, 1)
