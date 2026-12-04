from types import SimpleNamespace

import pytest

from app import memory

MIB = 1024**2


@pytest.mark.parametrize(
    "elapsed,before,after,interval_seconds,logged",
    [
        (0.999, 10 * MIB, 18 * MIB - 1, 299, False),
        (1.0, 10 * MIB, 10 * MIB, 5, True),
        (0.01, 10 * MIB, 18 * MIB, 5, True),
        (0.01, 18 * MIB, 10 * MIB, 5, True),
        (0.01, 10 * MIB, 10 * MIB, 300, True),
        (0.01, None, 100 * MIB, 5, False),
        (0.01, 100 * MIB, None, 5, False),
        (1.0, None, None, 5, True),
    ],
)
def test_measure_job_thresholds(monkeypatch, capsys, elapsed, before, after, interval_seconds, logged):
    clock = iter((0.0, elapsed))
    readings = iter((before, after))
    monkeypatch.setattr(memory, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    monkeypatch.setattr(memory, "rss_bytes", lambda: next(readings))

    with memory.measure_job("sample", interval_seconds=interval_seconds):
        pass

    output = capsys.readouterr().out
    if logged:
        assert output == (f"[job] sample rss_before_bytes={before} rss_after_bytes={after} "
                          f"elapsed_seconds={elapsed:.4f}\n")
    else:
        assert output == ""
