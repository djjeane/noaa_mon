#!/usr/bin/env bash
# First-run setup: make a config with a private topic, then prove it works.
# Safe to re-run; it won't clobber an existing config.
set -euo pipefail

cd "$(dirname "$0")"

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "Need Python 3.11+ (found: $(python3 --version 2>&1 || echo none))" >&2
  exit 1
fi

if [[ -f config.toml ]]; then
  echo "config.toml already exists, leaving it alone."
  TOPIC=$(python3 - <<'PY'
import tomllib
with open("config.toml", "rb") as f:
    print(tomllib.load(f).get("notify", {}).get("ntfy", {}).get("topic", ""))
PY
)
else
  # The topic name is the only thing keeping strangers out, so make it unguessable.
  TOPIC="canyon-lake-$(python3 -c 'import secrets; print(secrets.token_hex(5))')"
  sed "s|^topic = .*|topic = \"$TOPIC\"|" config.example.toml > config.toml
  chmod 600 config.toml
  echo "Created config.toml with a private topic."
fi

cat <<EOF

  Your topic:  $TOPIC

  1. Install ntfy:  https://ntfy.sh/app  (or App Store / Play Store)
  2. Subscribe to that exact topic name.
     On your phone, this link does it:  https://ntfy.sh/$TOPIC
  3. Come back and press enter.

  Anyone who knows this topic name can read your alerts and send you fake
  ones. Don't post it anywhere public.

EOF

read -rp "  Subscribed? [enter to send a test push] " _

if ./gauge_alert.py --test-notify; then
  cat <<EOF

  If your phone buzzed, you're done. Current reading:

EOF
  ./gauge_alert.py --dry-run -v
  cat <<EOF

  Next:
    - Set thresholds in config.toml (they're at NOAA's reference marks for now)
    - Run it on a timer: see "Running it on a timer" in README.md

EOF
else
  echo "Test push failed -- see the error above." >&2
  exit 1
fi
