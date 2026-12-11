#!/usr/bin/env bash
# ffmpeg on a GitHub runner. The runner's apt mirror sometimes fails for a minute: «apt-get update» still
# exits 0, only without the universe list, and then «Unable to locate package ffmpeg» kills the whole run
# (reposts.yml, 10.12 21:43). So: up to four tries with a growing pause before giving up.
set -u
for i in 1 2 3 4; do
  if sudo apt-get update -qq >/dev/null && sudo apt-get install -y -qq ffmpeg >/dev/null; then
    exit 0
  fi
  [ "$i" -lt 4 ] || break
  echo "ffmpeg из apt не встал (попытка $i) — жду $((i * 20)) с и пробую ещё раз"
  sleep $((i * 20))
done
echo "ffmpeg так и не встал: зеркало apt на этом сервере GitHub не отвечает"
exit 1
