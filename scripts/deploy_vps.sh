#!/usr/bin/env bash
# Put one named commit on a server of your own that runs the image under Docker, behind a web server on the same machine.
#
#   ODYSSEUS_VPS=user@address ODYSSEUS_VPS_KEY=~/.ssh/key scripts/deploy_vps.sh <commit> [--build-only] [--even-if-busy]
#
# What runs is a clean export of the commit, never the working folder. The image is built on the server. The program
# is replaced only when nothing is in progress (deploy/quiet.py reads the journals), and the script then checks that
# the new copy answers, that its code is the commit's, and that it wrote its start record.
#
# The server needs: Docker, a user allowed to use it, the settings in /srv/odysseus/env (readable by root only), and
# the data folder /srv/odysseus/data. The door is published on this machine only (127.0.0.1:8080): a port Docker
# publishes to the world goes around the firewall, so the web server in front is the only way in.
set -euo pipefail

sha=$(git rev-parse --short "${1:?which commit}")
shift || true
build_only=0; even_if_busy=0
for a in "$@"; do
  case "$a" in --build-only) build_only=1 ;; --even-if-busy) even_if_busy=1 ;; *) echo "unknown: $a" >&2; exit 2 ;; esac
done
: "${ODYSSEUS_VPS:?set ODYSSEUS_VPS to user@address}"
on() { ssh ${ODYSSEUS_VPS_KEY:+-i "$ODYSSEUS_VPS_KEY"} -o BatchMode=yes -o ConnectTimeout=15 "$ODYSSEUS_VPS" "$@"; }
py=${PYTHON:-python3}         # on Windows: PYTHON=.venv/Scripts/python
hash_of='find odysseus -name "*.py" | LC_ALL=C sort | xargs cat | sha256sum | cut -c1-12'

echo "== export and build $sha"
git -c core.autocrlf=false archive "$sha" | on "rm -rf ~/build && mkdir -p ~/build && tar -x -C ~/build"
want=$(on "cd ~/build && $hash_of")
on "cd ~/build && docker build -q -t odysseus:d$sha . >/dev/null && docker images odysseus:d$sha --format 'image {{.Tag}} {{.Size}}'"
echo "code $want"
[ "$build_only" = 1 ] && exit 0

echo "== is anything in progress"
if on "sudo test -s /srv/odysseus/data/journal.jsonl"; then
  busy=0
  for j in $(on "sudo sh -c 'ls /srv/odysseus/data/journal.jsonl /srv/odysseus/data/people/*/journal.jsonl 2>/dev/null'"); do
    on "sudo tail -n 400 $j" | "$py" deploy/quiet.py || busy=1
  done
  if [ "$busy" = 1 ] && [ "$even_if_busy" = 0 ]; then echo "busy: not replaced (the image is built; run again)"; exit 1; fi
else
  echo "no journal yet: a first start"
fi

echo "== replace"
on "docker stop -t 30 odysseus >/dev/null 2>&1; docker rm odysseus >/dev/null 2>&1; \
    sudo docker run -d --name odysseus --restart always --stop-signal SIGINT --stop-timeout 30 \
      --env-file /srv/odysseus/env -v /srv/odysseus/data:/data -p 127.0.0.1:8080:8080 odysseus:d$sha >/dev/null"

echo "== check"
for i in $(seq 1 30); do
  on "curl -fsS -o /dev/null --max-time 5 http://127.0.0.1:8080/health" 2>/dev/null && break
  sleep 5
done
on "curl -fsS -o /dev/null -w 'health %{http_code}\n' --max-time 5 http://127.0.0.1:8080/health"
have=$(on "docker exec odysseus sh -c 'cd /app && $hash_of'")
echo "code on the server $have"
[ "$have" = "$want" ] || { echo "the code running is not the commit's"; exit 1; }
on "docker logs odysseus 2>&1 | grep '^guard:' | tail -5"
on "sudo tail -n 50 /srv/odysseus/data/journal.jsonl" | "$py" -c "
import json, sys, time
rows = [json.loads(l) for l in sys.stdin if l.startswith('{')]
starts = [r for r in rows if r.get('kind') == 'start']
print('start record', round(time.time() - starts[-1]['ts']), 's ago' if starts else '', '' if starts else 'MISSING')
sys.exit(0 if starts and time.time() - starts[-1]['ts'] < 600 else 1)"
