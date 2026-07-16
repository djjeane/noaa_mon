#!/usr/bin/env python3
"""Watch a NOAA NWPS river/lake gauge and push a notification when it leaves a range.

Run it on a timer (systemd/cron). It only notifies on a *transition* -- crossing
out of the configured range, or coming back in -- so a five-minute timer during a
week-long flood sends one alert, not two thousand.

Stdlib only. Python 3.11+ (tomllib).
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

API_ROOT = "https://api.water.noaa.gov/nwps/v1"
USER_AGENT = "gauge-alert/1.0 (+https://github.com/)"

# NOAA sends these instead of null when a sensor has no value.
MISSING_SENTINELS = (-999, -9999, -999.0, -9999.0)

# State machine values. Which side of the range the gauge was on last run.
BELOW, NORMAL, ABOVE = "below", "normal", "above"


class GaugeAlertError(Exception):
    """Anything wrong that the user can fix: bad config, bad gauge id, API down."""


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


def load_config(path: Path) -> dict:
    try:
        with path.open("rb") as fh:
            cfg = tomllib.load(fh)
    except FileNotFoundError:
        raise GaugeAlertError(
            f"No config at {path}\nCopy config.example.toml to {path.name} and edit it."
        )
    except tomllib.TOMLDecodeError as exc:
        raise GaugeAlertError(f"{path} is not valid TOML: {exc}")

    gauge_id = cfg.get("gauge", {}).get("id")
    if not gauge_id:
        raise GaugeAlertError("Config needs a [gauge] section with an id, e.g. id = \"SMCT2\"")

    thresholds = cfg.get("thresholds", {})
    low, high = thresholds.get("low"), thresholds.get("high")
    if low is None and high is None:
        raise GaugeAlertError(
            "Set at least one of low/high under [thresholds], otherwise nothing can fire."
        )
    if low is not None and high is not None and low >= high:
        raise GaugeAlertError(f"thresholds.low ({low}) must be below thresholds.high ({high})")

    hysteresis = thresholds.get("hysteresis", 0.0)
    if hysteresis < 0:
        raise GaugeAlertError("thresholds.hysteresis cannot be negative")

    method = cfg.get("notify", {}).get("method")
    if method not in NOTIFIERS:
        raise GaugeAlertError(
            f"notify.method must be one of {', '.join(sorted(NOTIFIERS))} (got {method!r})"
        )

    return cfg


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------


def http_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise GaugeAlertError(f"Gauge not found (404): {url}")
        raise GaugeAlertError(f"NOAA returned HTTP {exc.code} for {url}")
    except urllib.error.URLError as exc:
        raise GaugeAlertError(f"Could not reach NOAA: {exc.reason}")
    except json.JSONDecodeError:
        raise GaugeAlertError(f"NOAA returned something that isn't JSON: {url}")


def fetch_reading(gauge_id: str, timeout: float = 30.0) -> dict:
    """Current observed reading plus the metadata we want in the alert text."""
    payload = http_json(f"{API_ROOT}/gauges/{urllib.parse.quote(gauge_id)}", timeout)

    observed = payload.get("status", {}).get("observed") or {}
    value = observed.get("primary")
    if value is None or value in MISSING_SENTINELS:
        raise GaugeAlertError(
            f"Gauge {gauge_id} has no current observed value "
            f"(NOAA reports {value!r}). The sensor may be offline."
        )

    valid_time = observed.get("validTime")
    return {
        "gauge_id": gauge_id,
        "name": payload.get("name") or gauge_id,
        "value": float(value),
        "unit": observed.get("primaryUnit") or "",
        "valid_time": valid_time,
        "age_hours": reading_age_hours(valid_time),
        "flood_category": observed.get("floodCategory"),
    }


def reading_age_hours(valid_time: str | None) -> float | None:
    if not valid_time:
        return None
    try:
        stamp = datetime.fromisoformat(valid_time.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - stamp).total_seconds() / 3600


# --------------------------------------------------------------------------
# state machine
# --------------------------------------------------------------------------


def classify(value: float, low: float | None, high: float | None) -> str:
    if high is not None and value > high:
        return ABOVE
    if low is not None and value < low:
        return BELOW
    return NORMAL


def classify_with_hysteresis(value: float, previous: str, cfg: dict) -> str:
    """Same as classify(), but require the gauge to come back a margin *inside* the
    range before we call it normal again. Stops a gauge bobbing across the line
    from firing an alert on every single run."""
    thresholds = cfg["thresholds"]
    low, high = thresholds.get("low"), thresholds.get("high")
    margin = thresholds.get("hysteresis", 0.0)

    raw = classify(value, low, high)
    if margin and raw == NORMAL:
        # Still within the margin of the line we crossed? Hold the old state.
        if previous == ABOVE and high is not None and value > high - margin:
            return ABOVE
        if previous == BELOW and low is not None and value < low + margin:
            return BELOW
    return raw


def load_state(path: Path) -> dict:
    try:
        with path.open() as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        # A missing or corrupt state file means "start fresh", not a crash.
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    tmp.replace(path)  # atomic; a killed run can't leave a half-written state file


# --------------------------------------------------------------------------
# message text
# --------------------------------------------------------------------------


def describe(reading: dict) -> str:
    return f"{reading['value']:g} {reading['unit']}".strip()


def build_message(reading: dict, state: str, previous: str, cfg: dict) -> tuple[str, str, int]:
    """Returns (title, body, priority)."""
    thresholds = cfg["thresholds"]
    low, high = thresholds.get("low"), thresholds.get("high")
    name, unit = reading["name"], reading["unit"]
    now = describe(reading)

    if state == ABOVE:
        title = f"{name} is high: {now}"
        body = f"Rose above the {high:g} {unit} threshold.\nNow reading {now}."
        priority = 4
    elif state == BELOW:
        title = f"{name} is low: {now}"
        body = f"Dropped below the {low:g} {unit} threshold.\nNow reading {now}."
        priority = 4
    else:
        title = f"{name} back to normal: {now}"
        crossed = "high" if previous == ABOVE else "low"
        body = f"Back inside the normal range after being {crossed}.\nNow reading {now}."
        priority = 3

    if reading["flood_category"] and reading["flood_category"] != "no_flooding":
        body += f"\nNOAA flood category: {reading['flood_category'].replace('_', ' ')}."
    if reading["valid_time"]:
        body += f"\nReading taken {reading['valid_time']}."
    body += f"\nhttps://water.noaa.gov/gauges/{reading['gauge_id']}"
    return title, body, priority


# --------------------------------------------------------------------------
# notifiers
# --------------------------------------------------------------------------


def notify_ntfy(cfg: dict, title: str, body: str, priority: int) -> None:
    opts = cfg.get("notify", {}).get("ntfy", {})
    topic = opts.get("topic")
    if not topic:
        raise GaugeAlertError("[notify.ntfy] needs a topic")

    server = opts.get("server", "https://ntfy.sh").rstrip("/")
    headers = {
        "User-Agent": USER_AGENT,
        "Title": title,
        "Priority": str(priority),
        "Tags": opts.get("tags", "ocean"),
        "Content-Type": "text/plain; charset=utf-8",
    }
    if opts.get("token"):  # only needed for protected/self-hosted topics
        headers["Authorization"] = f"Bearer {opts['token']}"
    if opts.get("click"):
        headers["Click"] = opts["click"]

    req = urllib.request.Request(
        f"{server}/{urllib.parse.quote(topic)}",
        data=body.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as exc:
        raise GaugeAlertError(f"ntfy rejected the push: HTTP {exc.code} {exc.reason}")
    except urllib.error.URLError as exc:
        raise GaugeAlertError(f"Could not reach ntfy at {server}: {exc.reason}")


def notify_pushover(cfg: dict, title: str, body: str, priority: int) -> None:
    opts = cfg.get("notify", {}).get("pushover", {})
    for key in ("user_key", "app_token"):
        if not opts.get(key):
            raise GaugeAlertError(f"[notify.pushover] needs {key}")

    # Pushover's scale is -2..2, ours is ntfy's 1..5.
    data = urllib.parse.urlencode(
        {
            "token": opts["app_token"],
            "user": opts["user_key"],
            "title": title,
            "message": body,
            "priority": 1 if priority >= 4 else 0,
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.pushover.net/1/messages.json",
        data=data,
        headers={"User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as exc:
        raise GaugeAlertError(f"Pushover rejected the push: HTTP {exc.code} {exc.reason}")
    except urllib.error.URLError as exc:
        raise GaugeAlertError(f"Could not reach Pushover: {exc.reason}")


def notify_email(cfg: dict, title: str, body: str, priority: int) -> None:
    import smtplib  # local: only email users pay the import

    opts = cfg.get("notify", {}).get("email", {})
    for key in ("smtp_host", "from", "to"):
        if not opts.get(key):
            raise GaugeAlertError(f"[notify.email] needs {key}")

    recipients = opts["to"] if isinstance(opts["to"], list) else [opts["to"]]
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = opts["from"]
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    port = int(opts.get("smtp_port", 587))
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(opts["smtp_host"], port, timeout=30)
        else:
            server = smtplib.SMTP(opts["smtp_host"], port, timeout=30)
        with server:
            if port != 465:
                server.starttls()
            if opts.get("username"):
                server.login(opts["username"], opts.get("password", ""))
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise GaugeAlertError(
            "SMTP login rejected. For Gmail you need an app password "
            "(myaccount.google.com/apppasswords), not your normal password."
        )
    except (smtplib.SMTPException, OSError) as exc:
        raise GaugeAlertError(f"Could not send mail via {opts['smtp_host']}: {exc}")


NOTIFIERS = {"ntfy": notify_ntfy, "pushover": notify_pushover, "email": notify_email}


def send(cfg: dict, title: str, body: str, priority: int) -> None:
    NOTIFIERS[cfg["notify"]["method"]](cfg, title, body, priority)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def run_check(cfg: dict, state_path: Path, *, dry_run: bool, verbose: bool) -> int:
    reading = fetch_reading(cfg["gauge"]["id"], cfg.get("gauge", {}).get("timeout", 30.0))
    state = load_state(state_path)
    previous = state.get("status", NORMAL)
    current = classify_with_hysteresis(reading["value"], previous, cfg)

    if verbose or dry_run:
        thresholds = cfg["thresholds"]
        low, high = thresholds.get("low"), thresholds.get("high")
        window = f"{low if low is not None else '-inf':g}..{high if high is not None else 'inf':g}"
        age = reading["age_hours"]
        print(f"{reading['name']} ({reading['gauge_id']})")
        print(f"  reading:  {describe(reading)}" + (f"  ({age:.1f}h old)" if age else ""))
        print(f"  range:    {window} {reading['unit']}")
        print(f"  was:      {previous}")
        print(f"  now:      {current}")

    stale_after = cfg.get("gauge", {}).get("stale_hours")
    if stale_after and reading["age_hours"] and reading["age_hours"] > stale_after:
        print(
            f"warning: newest reading is {reading['age_hours']:.1f}h old "
            f"(stale_hours = {stale_after})",
            file=sys.stderr,
        )

    if current == previous:
        if verbose or dry_run:
            print("  action:   nothing (no change since last run)")
        return 0

    if current == NORMAL and not cfg.get("notify", {}).get("on_return_to_normal", True):
        if verbose or dry_run:
            print("  action:   state changed to normal, but on_return_to_normal is off")
    else:
        title, body, priority = build_message(reading, current, previous, cfg)
        if dry_run:
            print(f"  action:   would send via {cfg['notify']['method']}")
            print(f"\n--- {title}\n{body}")
            return 0
        send(cfg, title, body, priority)
        print(f"sent [{previous} -> {current}] {title}")

    # Only recorded once the notification is actually out the door: if the push
    # fails we keep the old state and retry next run rather than silently drop it.
    state["status"] = current
    state["value"] = reading["value"]
    state["valid_time"] = reading["valid_time"]
    state["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save_state(state_path, state)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Alert when a NOAA gauge leaves a configured range.",
        epilog="Example: gauge_alert.py --config config.toml --dry-run",
    )
    here = Path(__file__).resolve().parent
    parser.add_argument("-c", "--config", type=Path, default=here / "config.toml")
    parser.add_argument("-s", "--state", type=Path, help="default: state.json beside the config")
    parser.add_argument(
        "-n", "--dry-run", action="store_true", help="check and print, never notify or save state"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--test-notify", action="store_true", help="send a test notification and exit"
    )
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
        if args.test_notify:
            send(
                cfg,
                "gauge-alert test",
                f"If you can read this, notifications work.\n"
                f"Watching gauge {cfg['gauge']['id']}.",
                3,
            )
            print(f"test notification sent via {cfg['notify']['method']}")
            return 0
        state_path = args.state or args.config.resolve().parent / "state.json"
        return run_check(cfg, state_path, dry_run=args.dry_run, verbose=args.verbose)
    except GaugeAlertError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
