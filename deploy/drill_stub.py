"""A stand-in for the program, for trying the guard and the watcher on a throwaway copy: it answers the health address,
adds a numbered line to the journal every second and a row to a database every five, and says at start how much it
found. It holds no keys and talks to nobody."""
import http.server
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

data = Path(os.environ.get("ODYSSEUS_DATA_DIR", "/data"))
journal = data / "journal.jsonl"
lines = journal.read_text().splitlines() if journal.exists() else []
last = json.loads(lines[-1]) if lines else {}
db = sqlite3.connect(data / "schedule.db", isolation_level=None)
db.execute("create table if not exists t (ts real)")
rows = db.execute("select count(*), max(ts) from t").fetchone()
print(f"stub: machine {os.environ.get('FLY_MACHINE_ID')} found {len(lines)} lines, last n={last.get('n')} written {round(time.time() - last.get('ts', time.time()))}s ago; "
      f"database rows {rows[0]}, last {round(time.time() - (rows[1] or time.time()))}s ago", flush=True)


class Door(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/health"
        self.send_response(200 if ok else 404)
        self.end_headers()
        self.wfile.write(b"ok" if ok else b"")

    def log_message(self, *a):
        pass


threading.Thread(target=http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Door).serve_forever, daemon=True).start()
n = last.get("n", 0)
while True:
    n += 1
    with open(journal, "a") as f:
        f.write(json.dumps({"ts": time.time(), "n": n, "machine": os.environ.get("FLY_MACHINE_ID")}) + chr(10))
    if n % 5 == 0:
        db.execute("insert into t values (?)", (time.time(),))
    time.sleep(1)
