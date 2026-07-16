# gauge-alert

Watches a NOAA [National Water Prediction Service](https://water.noaa.gov) gauge and
pushes a notification to your phone when the water level leaves a range you pick.

Built for [SMCT2 — Guadalupe River at Canyon Lake](https://water.noaa.gov/gauges/SMCT2),
but it works with any NWPS gauge: grab the ID from the URL.

No screen-scraping — it reads NOAA's public JSON API. No `pip install` — Python 3.11+
standard library only.

## Setup

```sh
./setup.sh
```

It generates a config with a private topic, walks you through subscribing on your
phone, and sends a test push to prove the whole loop works. Re-running it won't
clobber an existing config.

Then set your `high`/`low` in `config.toml` and put it on a timer (below).

### How the notifications work

[ntfy](https://ntfy.sh) is a message bus where the topic name is the address. The
script POSTs to `https://ntfy.sh/<your-topic>`; every phone subscribed to that topic
gets a push. No account, no API key, free.

Install the app ([iOS](https://apps.apple.com/us/app/ntfy/id1625396347) /
[Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)), subscribe to
the topic `setup.sh` printed, done.

> **The topic name is the only access control.** Anyone who knows it can read your
> alerts and push fake ones to you. Don't paste it into a public repo or a group chat.

Two gotchas worth knowing:

- Publishing to a topic nobody is subscribed to **succeeds silently** — ntfy accepts the
  message and drops it. The test push is the only proof the loop is actually closed.
- The topic is matched as a literal string. A typo means silence, not an error.

Pushover and SMTP email are also supported — see `config.example.toml`.

### Sharing it with someone else

`config.toml` is gitignored (it can hold an email password), so cloning this repo does
**not** carry your topic across. That gives you two options:

- **Both of you on the same alerts:** send them your `config.toml` directly, out of band.
  Same topic, both phones buzz, one script run. Only do this over something private.
- **They want their own:** they just run `./setup.sh` and get a fresh topic and their own
  thresholds. Nothing shared.

## Running it on a timer

The script checks once and exits, so something else has to call it. NOAA updates this
gauge roughly every 15–30 minutes; every 15 minutes is plenty.

**systemd** (Linux, survives reboots):

```sh
mkdir -p ~/.config/systemd/user
cp systemd/gauge-alert.* ~/.config/systemd/user/
$EDITOR ~/.config/systemd/user/gauge-alert.service   # fix the path to this directory
systemctl --user daemon-reload
systemctl --user enable --now gauge-alert.timer
loginctl enable-linger $USER    # keep the timer running when logged out
```

Check on it: `systemctl --user list-timers gauge-alert.timer`,
logs via `journalctl --user -u gauge-alert.service`.

**cron**, if you'd rather:

```cron
*/15 * * * * /path/to/gauge_alert.py --config /path/to/config.toml
```

## How it decides to notify

It notifies on *transitions*, not on every reading. Crossing from normal to above sends
one alert; staying above sends nothing further. That's why `state.json` exists — it
remembers which side of the range the gauge was on last run. Delete it to reset.

`hysteresis` keeps a gauge parked right on the threshold from alerting every run: once
above, it must fall back that many units *below* the line before it counts as normal
again.

If a push fails, the state file isn't updated, so the next run retries rather than
silently swallowing the alert.

## Options

| Flag | What it does |
| --- | --- |
| `-c, --config PATH` | Config file (default: `config.toml` beside the script) |
| `-s, --state PATH` | State file (default: `state.json` beside the config) |
| `-n, --dry-run` | Check and print; never notify, never save state |
| `-v, --verbose` | Show the reading and the decision |
| `--test-notify` | Send a test notification and exit |

## Notes

- The gauge's `flow` field reads `-999` (unavailable) at SMCT2, so this tracks **pool
  elevation in feet**. That's the number on the NOAA page.
- If NOAA is unreachable or the sensor is dead, the script exits non-zero with a message
  and doesn't touch the state file.
- `stale_hours` in the config warns you when readings stop arriving — worth keeping on,
  since a dead sensor otherwise looks exactly like calm water.
