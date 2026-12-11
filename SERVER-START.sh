#!/bin/sh
# SERVER-START.sh -- run RPS Arena on a linux server with docker. one command:   sh SERVER-START.sh
# builds the image, starts it (it restarts by itself after crashes and reboots), finds a free port if 5000 is taken,
# waits until the page answers, then prints the address for players and the host password.
#   PORT=8080 sh SERVER-START.sh                 start looking from another port
#   RPS_HOST_PASSWORD=... sh SERVER-START.sh     pick the host password yourself (else one is made up and kept)
set -u
cd "$(dirname "$0")"
NAME=rps-arena
PORT="${PORT:-5000}"

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is not installed on this server. install it (https://docs.docker.com/engine/install/) and run this again."
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "docker is installed but this user can't use it. try: sudo sh SERVER-START.sh   (or add the user to the docker group)"
  exit 1
fi

echo "building the game image..."
docker build -q -t "$NAME" . >/dev/null || { echo "the build failed: run  docker build -t $NAME .  to see why"; exit 1; }
docker rm -f "$NAME" >/dev/null 2>&1

# is something on this machine already answering on a port? (docker alone doesn't always notice: on windows two
# programs can share a port). checks with whatever tool this server has: ss, nc, or curl
PY=$(command -v python3 || command -v python)
port_busy() {
  if command -v ss >/dev/null 2>&1; then
    ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$1\$"
  elif [ -n "$PY" ]; then
    "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1', $1)) == 0 else 1)"
  elif command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "$1" >/dev/null 2>&1
  else
    curl -s -m 2 -o /dev/null "http://127.0.0.1:$1/"
    case $? in 0|22|52|56) return 0 ;; *) return 1 ;; esac   # something answered = busy
  fi
}
tries=0
while port_busy "$PORT"; do
  tries=$((tries + 1))
  if [ "$tries" -ge 10 ]; then echo "no free port between $((PORT - 9)) and $PORT"; exit 1; fi
  echo "port $PORT is already in use here, trying $((PORT + 1))"
  PORT=$((PORT + 1))
done

# docker can still refuse a port (another container): then keep counting up
tries=0
until docker run -d --name "$NAME" --restart unless-stopped -p "$PORT:5000" -v "$NAME-data:/data" \
      ${RPS_HOST_PASSWORD:+-e RPS_HOST_PASSWORD="$RPS_HOST_PASSWORD"} "$NAME" >/dev/null 2>&1; do
  docker rm -f "$NAME" >/dev/null 2>&1
  tries=$((tries + 1))
  if [ "$tries" -ge 10 ]; then echo "no free port between $((PORT - 9)) and $PORT"; exit 1; fi
  echo "port $PORT is taken, trying $((PORT + 1))"
  PORT=$((PORT + 1))
done

printf "starting"
i=0
while [ "$i" -lt 45 ]; do
  state=$(docker inspect -f '{{.State.Health.Status}}' "$NAME" 2>/dev/null)
  [ "$state" = healthy ] && break
  printf "."
  sleep 2
  i=$((i + 1))
done
echo
docker logs "$NAME" 2>&1 | grep -E "setup:|game running" | tail -6
if [ "${state:-}" != healthy ]; then
  echo "the game didn't come up healthy. see:  docker logs $NAME"
  exit 1
fi
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "RPS Arena is running."
echo "  players:   http://${ip:-THIS-SERVER}:$PORT"
echo "  host:      open the same page, scroll down, log in with the host password shown above"
echo "  logs:      docker logs -f $NAME        stop: docker stop $NAME        remove everything: sh SERVER-REMOVE.sh"
