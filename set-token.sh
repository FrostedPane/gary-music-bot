#!/usr/bin/env bash
# Safely put a new Discord bot token into .env and restart the bot.
# The token is typed hidden (nothing shows on screen) and never printed.
set -euo pipefail
cd "$(dirname "$0")"

read -rsp "Paste the new bot token (it won't show), then press Enter: " TOKEN
echo
TOKEN="${TOKEN//[[:space:]]/}"   # strip stray spaces/newlines from copy-paste

# A bot token is three dot-separated parts of letters, digits, - and _
if [[ ! "$TOKEN" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]]; then
  echo "That doesn't look like a bot token (expected three parts separated by dots). Nothing changed."
  exit 1
fi

# Rewrite .env with only the DISCORD_TOKEN line replaced; keep everything else
tmp="$(mktemp .env.XXXXXX)"
chmod 600 "$tmp"
found=0
while IFS= read -r line || [[ -n "$line" ]]; do
  if [[ "$line" == DISCORD_TOKEN=* ]]; then
    printf 'DISCORD_TOKEN=%s\n' "$TOKEN" >> "$tmp"; found=1
  else
    printf '%s\n' "$line" >> "$tmp"
  fi
done < .env
(( found )) || printf 'DISCORD_TOKEN=%s\n' "$TOKEN" >> "$tmp"
mv "$tmp" .env
unset TOKEN
echo "Saved to .env."

./run.sh >/dev/null
echo "Restarting bot..."
for _ in $(seq 1 30); do
  if podman logs music-bot 2>&1 | grep -q "Logged in as"; then
    podman logs music-bot 2>&1 | grep "Logged in as" | tail -1
    echo "Done. The bot is running with the new token."
    exit 0
  fi
  if podman logs music-bot 2>&1 | grep -qiE "Improper token|LoginFailure|401"; then
    echo "Discord rejected that token. Copy it again from the Developer Portal and rerun this script."
    exit 1
  fi
  sleep 1
done
echo "Couldn't confirm login yet. Check with: podman logs music-bot"
