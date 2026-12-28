"""How fast is this runner, before the job has done anything?

A job that takes twice its usual time looks the same whether its tests grew,
its neighbour is busy or the machine under it is slow. ``ci start`` therefore
runs the same small piece of work on every runner and notes how it went:

* ``loops_per_second``: the work done per second, the one number to compare;
* ``cpu_share``: CPU time over wall time. Well below 1, the process was kept
  waiting for a CPU (a neighbour, a quota, a host that is oversold);
* ``chunk_best_us``: the fastest of the many equal chunks. That one was
  hardly disturbed, so a slow *best* chunk is a slow CPU, and a good best
  chunk with a slow median (``chunk_p50_us``) is a disturbed one.

It is bounded by time, not by work: a slow runner does fewer loops, it does
not take longer. One thread, no files, no network, nothing outside the
standard library. Plain interpreter loops, so compare only runners with the
same Python (``python`` says which).
"""

from __future__ import annotations

import math
import platform
import time
from collections.abc import Callable
from typing import Any

#: Wall seconds the probe takes, and the most a caller can ask for: the
#: variable can shorten the probe or turn it off, never hold a job up longer.
SECONDS = 2.0
MAX_SECONDS = 2.0

#: Interpreter loops in a chunk: around a millisecond, so that a chunk is
#: short next to a scheduler's time slice and the clock is read often.
CHUNK_LOOPS = 10_000

_NUMBERS = ("seconds", "loops_per_second", "cpu_share", "chunk_best_us", "chunk_p50_us")
_TEXTS = ("python", "cpu_model")


def seconds(env: dict[str, str]) -> float:
    """``MIRA_VITALS_CI_PROBE_SECONDS``, clamped; 0 turns the probe off."""
    try:
        value = float(env.get("MIRA_VITALS_CI_PROBE_SECONDS") or SECONDS)
    except ValueError:
        return SECONDS
    return min(max(value, 0.0), MAX_SECONDS) if math.isfinite(value) else SECONDS


def _chunk() -> int:
    x = 1
    for _ in range(CHUNK_LOOPS):
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
    return x


def cpu_model(path: str = "/proc/cpuinfo") -> str | None:
    """The CPU as this runner sees it (a sandbox may show a generic name)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle.read(65536).splitlines():
                key, _, value = line.partition(":")
                if key.strip() == "model name" and value.strip():
                    return value.strip()[:120]
    except OSError:
        pass
    return None


def run(
    budget: float,
    *,
    clock: Callable[[], float] = time.perf_counter,
    cpu_clock: Callable[[], float] = time.process_time,
    chunk: Callable[[], object] = _chunk,
) -> dict[str, Any]:
    """Work for ``budget`` wall seconds (at least one chunk) and describe it."""
    took: list[float] = []
    cpu_start = cpu_clock()
    start = previous = clock()
    while previous - start < budget or not took:
        chunk()
        now = clock()
        took.append(now - previous)
        previous = now
    wall = previous - start
    cpu = cpu_clock() - cpu_start
    took.sort()
    return {
        "seconds": round(wall, 3),
        "loops_per_second": round(len(took) * CHUNK_LOOPS / wall) if wall > 0 else None,
        "cpu_share": round(cpu / wall, 3) if wall > 0 else None,
        "chunk_best_us": round(took[0] * 1e6, 1),
        "chunk_p50_us": round(took[len(took) // 2] * 1e6, 1),
        "python": platform.python_version(),
        "cpu_model": cpu_model(),
    }


def clean(value: Any) -> dict[str, Any] | None:
    """A probe read back from the job's own directory: known fields of the
    right type only. The job could have written anything there."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in _NUMBERS:
        number = value.get(key)
        ok = isinstance(number, (int, float)) and not isinstance(number, bool) and 0 <= number < 1e15
        out[key] = number if ok else None
    for key in _TEXTS:
        text = value.get(key)
        out[key] = text[:120] if isinstance(text, str) and text else None
    return out if out["loops_per_second"] is not None else None


def describe(result: dict[str, Any]) -> str:
    """One line for a person: ``8.4 M loops/s, 99% of a core, ...``."""
    parts = [f"{result['loops_per_second'] / 1e6:.1f} M loops/s"]
    if result.get("cpu_share") is not None:
        parts.append(f"{round(result['cpu_share'] * 100)}% of a core")
    if result.get("chunk_best_us") is not None and result.get("chunk_p50_us") is not None:
        parts.append(f"chunk best {result['chunk_best_us']:.0f} us, median {result['chunk_p50_us']:.0f} us")
    if result.get("cpu_model"):
        parts.append(result["cpu_model"])
    return ", ".join(parts)
