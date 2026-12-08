#!/usr/bin/env bash
# Start the music bot in a locked-down container.
#   ./run.sh            build (if needed) and start
#   ./run.sh rebuild    rebuild the image first (after editing bot.py or requirements.lock)
# Logs:  podman logs -f music-bot      Stop:  podman stop music-bot
set -euo pipefail
cd "$(dirname "$0")"

if [[ "${1:-}" == "rebuild" ]] || ! podman image exists localhost/music-bot; then
  podman build --pull=never -t localhost/music-bot .
fi

# What each flag does:
#   --read-only                container's own filesystem can't be modified
#   --tmpfs /tmp               small scratch space in RAM only, nothing runnable from it, wiped on stop
#   --cap-drop=ALL             no special Linux privileges at all
#   no-new-privileges          can't regain privileges via setuid programs
#   --pids-limit/--memory/--cpus  can't fork-bomb or eat the whole machine
#   --network=pasta:--no-map-gw   internet access only; can't reach services running on this PC via the gateway
#   --env-file .env            token is passed in at start; it is NOT baked into the image
#   --init                     tiny init process: clean shutdown, and leftover helper processes get reaped
#   (no -v mounts)             the bot can't see any of your files, not even this folder
#   SELinux (on by default on Bazzite) confines the container further
podman run -d --replace --name music-bot --init \
  --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --pids-limit=256 --memory=768m --cpus=1.5 \
  --network=pasta:--no-map-gw \
  --env-file .env ${VOICE_DEBUG:+-e VOICE_DEBUG=1} \
  localhost/music-bot

echo "Started. Watch it with: podman logs -f music-bot"
