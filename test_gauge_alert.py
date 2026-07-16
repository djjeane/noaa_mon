#!/usr/bin/env python3
"""Smoke test for the notify-on-transition logic. Run: ./test_gauge_alert.py

Feeds a sequence of fake readings through run_check() and asserts we notify on
exactly the transitions and nothing else. No network, no config file.
"""

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import gauge_alert as g

sent: list[str] = []


def stub_reading(value: float) -> dict:
    return {
        "gauge_id": "TEST",
        "name": "Test Gauge",
        "value": value,
        "unit": "ft",
        "valid_time": "2026-01-01T00:00:00Z",
        "age_hours": 0.5,
        "flood_category": "no_flooding",
    }


def make_cfg(**notify) -> dict:
    return {
        "gauge": {"id": "TEST"},
        "thresholds": {"low": 880.0, "high": 909.0, "hysteresis": 0.5},
        "notify": {"method": "ntfy", "ntfy": {"topic": "x"}, **notify},
    }


def feed(cfg: dict, state_path: pathlib.Path, value: float) -> bool:
    """One run at `value`. Returns whether it notified."""
    g.fetch_reading = lambda gid, timeout=30.0: stub_reading(value)
    before = len(sent)
    g.run_check(cfg, state_path, dry_run=False, verbose=False)
    return len(sent) > before


def main() -> int:
    g.NOTIFIERS["ntfy"] = lambda cfg, t, b, p: sent.append(t)
    failures = 0

    with tempfile.TemporaryDirectory() as tmp:
        state = pathlib.Path(tmp) / "state.json"
        cfg = make_cfg(on_return_to_normal=True)

        # (reading, should_notify, description)
        for value, want, why in [
            (890.0, False, "first run, inside range -> quiet"),
            (895.0, False, "still inside -> quiet"),
            (910.0, True, "crosses high -> alert"),
            (915.0, False, "still high -> no repeat"),
            (908.9, False, "under high but inside hysteresis -> still above"),
            (908.4, True, "clears hysteresis -> back to normal"),
            (908.6, False, "wobbling near the line -> quiet"),
            (879.0, True, "crosses low -> alert"),
            (879.9, False, "still low, inside hysteresis -> quiet"),
            (881.0, True, "recovers past hysteresis -> back to normal"),
        ]:
            got = feed(cfg, state, value)
            ok = got == want
            failures += not ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {value:6.1f} ft  notify={got!s:5}  {why}")

        # on_return_to_normal = false suppresses only the recovery message.
        sent.clear()
        state.unlink(missing_ok=True)
        quiet = make_cfg(on_return_to_normal=False)
        feed(quiet, state, 910.0)
        feed(quiet, state, 890.0)
        ok = len(sent) == 1
        failures += not ok
        print(f"  [{'PASS' if ok else 'FAIL'}] on_return_to_normal=false -> {len(sent)} sent, want 1")

        # A failed push must not advance state, so the next run retries it.
        sent.clear()
        state.unlink(missing_ok=True)
        feed(cfg, state, 890.0)
        g.NOTIFIERS["ntfy"] = lambda *a: (_ for _ in ()).throw(g.GaugeAlertError("boom"))
        try:
            feed(cfg, state, 910.0)
        except g.GaugeAlertError:
            pass
        g.NOTIFIERS["ntfy"] = lambda cfg, t, b, p: sent.append(t)
        ok = feed(cfg, state, 910.0)
        failures += not ok
        print(f"  [{'PASS' if ok else 'FAIL'}] push failure -> alert retried on next run")

    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
