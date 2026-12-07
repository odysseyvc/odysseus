"""Is anything in progress on the server? Reads the tail of one journal on stdin; prints QUIET or BUSY with the reasons
(kinds and ages only). Exit code 0 when quiet, 1 when busy, 2 when the journal could not be read."""
import json
import sys
import time

rows = []
for line in sys.stdin:
    if line.startswith("{"):
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
if not rows:
    print("UNREADABLE")
    sys.exit(2)
now = time.time()
busy = []
open_tasks = []      # the start time of each task begun and not yet ended; several can be open at once
asked = {}
queued = {}
jobs = []            # jobs begun on a person's computer and not yet reported as ended; they outlive a restart of the program
for r in rows:
    k = r.get("kind")
    if k == "start":
        open_tasks, asked, queued = [], {}, {}      # a restart ended whatever was open
    elif k == "task_start":
        open_tasks.append(r["ts"])
    elif k == "task_end" and not any(r.get(s) for s in ("routine", "brief", "leads")):
        if open_tasks:
            open_tasks.pop(0)
    elif k == "gate" and r.get("approval"):
        if r.get("verdict") == "asked":
            asked[r["approval"]] = r["ts"]
        else:
            asked.pop(r["approval"], None)
    elif k == "job_start":
        jobs.append(r["ts"])
    elif k == "job":
        if jobs:
            jobs.pop(0)
    elif k == "queued":
        queued[r.get("q")] = r["ts"]
    elif k == "dequeued":
        queued.pop(r.get("q"), None)
for ts in open_tasks:
    if now - ts < 3600:
        busy.append(f"task running for {round(now - ts)}s")
for ts in jobs:
    if now - ts < 3600:
        busy.append(f"job on a computer running for {round(now - ts)}s")
for ts in asked.values():
    if now - ts < 2100:
        busy.append(f"approval waiting for {round(now - ts)}s")
for ts in queued.values():
    if now - ts < 1800:
        busy.append(f"message queued for {round(now - ts)}s")
last = rows[-1]
if now - last["ts"] < 20 and last.get("kind") not in ("people", "start"):
    busy.append(f"something was written {round(now - last['ts'])}s ago ({last.get('kind')})")
print(("BUSY: " + "; ".join(busy)) if busy else f"QUIET (last record {round(now - last['ts'])}s ago, kind {last.get('kind')})")
sys.exit(1 if busy else 0)
