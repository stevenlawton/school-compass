#!/usr/bin/env bash
# Real end-to-end smoke for the renderer: needs Docker and internet. Not part of the unit tests.
# Builds the image, runs it on a throwaway network with the same restrictions as docker-compose.yml,
# renders the real Sway newsletter, checks the server allowlist, then runs the confinement check.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=school-compass-renderer-smoke
NET=school-compass-renderer-smoke
NAME=school-compass-renderer-smoke
HOSTS="${RENDER_HOSTS:-sway.cloud.microsoft,sway.static.microsoft}"
SWAY="${SMOKE_URL:-https://sway.cloud.microsoft/EX3HfLAzHakKoPQa?ref=Link}"
RESTRICT=(--init --read-only --tmpfs /tmp:size=256m,mode=1777,noexec,nosuid,nodev
          --cap-drop ALL --security-opt no-new-privileges:true
          --security-opt "seccomp=$PWD/seccomp.json"
          --pids-limit 256 --memory 1g --cpus 1.5 --user 10001:10001)

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker build -q -t "$IMAGE" . >/dev/null
docker network create "$NET" >/dev/null
docker run -d --name "$NAME" --network "$NET" "${RESTRICT[@]}" -e RENDER_HOSTS="$HOSTS" "$IMAGE" >/dev/null
sleep 1

call() {
  docker run --rm --network "$NET" --entrypoint python "$IMAGE" -c '
import json, sys, urllib.parse, urllib.request, urllib.error
target = "http://'"$NAME"':8080/render?url=" + urllib.parse.quote(sys.argv[1], safe="")
try:
    r = urllib.request.urlopen(target, timeout=40); status, body = r.status, r.read()
except urllib.error.HTTPError as e:
    status, body = e.code, e.read()
data = json.loads(body)
print("HTTP", status, "keys", sorted(data), "chars", len(data.get("text", "")))
text = data.get("text", "")
print(text[:600] or data.get("error"))
if text:
    print("-- \"Diary Dates\" occurrences:", text.count("Diary Dates"))
    print("-- last 600 chars:")
    print(text[-600:])
' "$1"
}

echo "== render $SWAY"
call "$SWAY"
echo "== server allowlist: https://example.com/"
call "https://example.com/"
echo "== server allowlist: http://169.254.169.254/"
call "http://169.254.169.254/latest/meta-data/"
echo "== renderer log (blocked hosts)"
docker logs "$NAME" 2>&1 | tail -n 5

echo "== confinement check"
docker run --rm --network "$NET" "${RESTRICT[@]}" -v "$PWD/confine_check.py:/app/renderer/confine_check.py:ro" \
  "$IMAGE" python -m renderer.confine_check
