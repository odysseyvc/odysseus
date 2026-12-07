"""A small second machine, in another region, that looks at the first one every minute.

The host does not move a machine with a disk off a host that has failed, and its own health check only reports. So
without this, a failed host is noticed when the owner next writes and gets no answer. The watcher does three things,
in code, with no model:

  notice    It asks the program's health address once a minute, and asks the host whether the machine's own host can
            be reached. After a few minutes of failure it tells the owner on Telegram, once, and once more when it is
            back. It only sends: it never asks Telegram for messages.
  replace   Only when the host itself says the machine's host is unreachable, and has said so for longer, it makes a
            new machine: it removes the old machine's record, makes an empty disk on other hardware, makes the machine
            from the description it kept while things were well, names the new machine in the fence, and starts it.
            The new machine's guard restores the newest backup before the program starts. A program that is merely
            failing is never replaced: a new machine would fail the same way.
  backups   It reads the note the guard leaves after each backup, and tells the owner if backups have stopped.

What is held by code:

  once              each thing is told once, and a replacement is tried at most once in six hours.
  the fence first   the new machine is created stopped, named in the fence, and only then started. If the fence was
                    written by someone else in the meantime, the new machine is removed and nothing is started.
  off by default    WATCH_FAILOVER must be "1" for a replacement to happen; without it the watcher says what it would
                    have done.

Without WATCH_APP there is no host to ask and nothing to replace: the watcher then only notices and tells, which is
what it does for a server at a provider whose machines it cannot make.

Settings: WATCH_APP, WATCH_URL, FLY_API_TOKEN, the bucket's four, TELEGRAM_BOT_TOKEN and OWNER_TELEGRAM_ID (optional),
WATCH_FAILOVER, WATCH_ALERT_AFTER_S (180), WATCH_FAILOVER_AFTER_S (600), WATCH_EVERY_S (60), and for trials
WATCH_DEAD_WHEN_STOPPED and WATCH_KEEP_OLD.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).parent))
from bucket import Bucket, BucketError, tell  # noqa: E402

FENCE, STATUS, MACHINE, STATE = "fence.json", "status.json", "machine.json", "watch.json"
API = "https://api.machines.dev/v1/apps/"
AGAIN_AFTER_S = 6 * 3600
BACKUP_LATE_S = 20 * 60


def mins(seconds: float) -> str:
    return f"{round(seconds / 60)} min"


def step(state: dict, seen: dict, now: float, cfg: dict) -> tuple[dict, list[tuple]]:
    """One minute's decision. `seen` is what was observed: health (bool), dead (the host says the machine's host is
    unreachable), backup_age (seconds or None). Returns the new state and what to do: ("tell", text) and ("replace",)."""
    s = dict(state)
    acts: list[tuple] = []
    if seen["health"]:
        if s.get("told_down"):
            acts.append(("tell", f"Odysseus is answering again, after {mins(now - s['down_since'])}."))
        for k in ("down_since", "told_down", "dead_since", "told_would"):
            s.pop(k, None)
        age = seen.get("backup_age")
        if age is not None and age > BACKUP_LATE_S:
            if not s.get("told_backup"):
                s["told_backup"] = True
                acts.append(("tell", f"Odysseus is running, but its last backup is {mins(age)} old. Backups should be five minutes apart."))
        elif age is not None:
            s.pop("told_backup", None)
        return s, acts
    s.setdefault("down_since", now)
    if seen.get("dead"):
        s.setdefault("dead_since", now)
    else:
        s.pop("dead_since", None)
    if now - s["down_since"] >= cfg["alert_after"] and not s.get("told_down"):
        s["told_down"] = True
        why = "" if seen.get("asked") is False else (" The host says the machine's own host cannot be reached." if seen.get("dead")
                                                     else " The host says the machine itself is reachable, so the program is failing or restarting.")
        acts.append(("tell", f"Odysseus has not answered for {mins(now - s['down_since'])}.{why}"))
    if "dead_since" in s and now - s["dead_since"] >= cfg["failover_after"]:
        recent = "replaced_at" in s and now - s["replaced_at"] < AGAIN_AFTER_S
        if cfg["failover"] and not recent:
            s["replaced_at"] = now
            acts.append(("replace",))
        elif not s.get("told_would"):
            s["told_would"] = True
            acts.append(("tell", "A replacement was already made in the last six hours, so no second one is tried. This needs a person."
                         if recent else "The machine's host has been unreachable long enough that a new machine would be made now, but automatic replacement is switched off."))
    return s, acts


class HostError(OSError):
    """The host refused a call. The words say which call and what it answered."""


class Host:
    """The few calls to the host's machines API."""

    def __init__(self, app: str, token: str, opener: Any = None):
        self.app, self.token = app, token
        self._open = opener or urllib.request.urlopen

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 60) -> Any:
        token = self.token if self.token.startswith(("FlyV1 ", "Bearer ")) else "Bearer " + self.token
        req = urllib.request.Request(API + self.app + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": token, "Content-Type": "application/json"})
        try:
            with self._open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            # Say which call was refused and why: "making a new machine failed" with nothing more cannot be acted on.
            raise HostError(f"{method} {path.split('?')[0]}: {e.code} {e.read()[:200].decode('utf-8', 'replace')}") from e
        return json.loads(raw) if raw else {}

    def machines(self) -> list[dict]:
        return self.call("GET", "/machines")

    def volume(self, vid: str) -> dict:
        return self.call("GET", f"/volumes/{vid}")


class Watcher:
    def __init__(self, env: dict[str, str], bucket: Any = None, host: Any = None, opener: Any = None,
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep, say: Callable[[str], Any] | None = None):
        self.env = env
        self.url = env["WATCH_URL"].rstrip("/") + "/health"
        self.bucket = bucket if bucket is not None else Bucket(env)
        self.host = host if host is not None else (Host(env["WATCH_APP"], env.get("FLY_API_TOKEN", "")) if env.get("WATCH_APP") else None)
        self._open = opener or urllib.request.urlopen
        self.now, self.sleep = now, sleep
        self.say = say or (lambda text: tell(text, env))
        self.cfg = {"alert_after": float(env.get("WATCH_ALERT_AFTER_S", 180)), "failover_after": float(env.get("WATCH_FAILOVER_AFTER_S", 600)),
                    "failover": env.get("WATCH_FAILOVER", "") == "1"}
        self.every = float(env.get("WATCH_EVERY_S", 60))
        self.dead_when_stopped = env.get("WATCH_DEAD_WHEN_STOPPED", "") == "1"
        self.keep_old = env.get("WATCH_KEEP_OLD", "") == "1"
        self.state: dict = {}
        self.kept = ""              # the description last written to the bucket, as text, so it is written only when it changes

    # -- looking --

    def healthy(self) -> bool:
        for _ in range(2):
            try:
                with self._open(urllib.request.Request(self.url), timeout=10) as r:
                    if r.status == 200:
                        return True
            except OSError:
                pass
        return False

    def the_machine(self, machines: list[dict], fence: dict | None) -> dict | None:
        named = (fence or {}).get("machine")
        for m in machines:
            if m.get("id") == named:
                return m
        return machines[0] if len(machines) == 1 and not named else None

    def look(self) -> tuple[dict, dict | None, dict | None]:
        seen: dict = {"health": self.healthy(), "dead": False, "backup_age": None}
        fence = machine = None
        try:
            fence, _ = self.bucket.read(FENCE)
            status, _ = self.bucket.read(STATUS)
            if status and status.get("ok"):
                seen["backup_age"] = self.now() - status["at"]
        except BucketError as e:
            print("watch: bucket:", e, flush=True)
        if self.host is None:
            seen["asked"] = False       # no host to ask: nothing is known about the machine beyond its not answering
            return seen, fence, None
        try:
            machine = self.the_machine(self.host.machines(), fence)
        except (OSError, ValueError) as e:
            print("watch: host api:", type(e).__name__, flush=True)
        if machine:
            seen["dead"] = machine.get("host_status") == "unreachable" or (self.dead_when_stopped and machine.get("state") in ("stopped", "suspended"))
            seen["machine"] = machine.get("id")
        return seen, fence, machine

    def keep(self, machine: dict) -> None:
        """While things are well, keep what a new machine would be made from. A machine on an unreachable host cannot be
        asked for it."""
        config = machine.get("config")
        if not config or not config.get("image") or machine.get("host_status", "ok") != "ok":
            return
        text = json.dumps({"region": machine.get("region"), "config": config}, sort_keys=True)
        if text == self.kept:
            return
        mounts = config.get("mounts") or []
        volume = {}
        if mounts:
            v = self.host.volume(mounts[0]["volume"])
            volume = {"name": v.get("name"), "size_gb": v.get("size_gb"), "snapshot_retention": v.get("snapshot_retention")}
        self.bucket.write(MACHINE, {"region": machine.get("region"), "config": config, "volume": volume, "from": machine.get("id"), "at": round(self.now())})
        self.kept = text

    # -- replacing --

    def replace(self, old: dict | None) -> bool:
        say = self.say
        fence, tag = self.bucket.read(FENCE)
        kept, _ = self.bucket.read(MACHINE)
        if not kept or not kept.get("config"):
            say("Odysseus: no description of the machine was kept, so a new one cannot be made. This needs a person.")
            return False
        if not tag:
            say("Odysseus: there is no fence in the bucket, so a new machine is not made. This needs a person.")
            return False
        old_id = (old or {}).get("id") or fence.get("machine")
        say(f"Odysseus: the machine's host has been unreachable for {mins(self.cfg['failover_after'])}. Making a new machine and restoring the newest backup.")
        if old_id and not self.keep_old:
            try:
                self.host.call("DELETE", f"/machines/{old_id}?force=true")
            except (OSError, ValueError) as e:
                print("watch: old machine not removed:", type(e).__name__, flush=True)
        config = json.loads(json.dumps(kept["config"]))
        new_volume = None
        if config.get("mounts"):
            v = kept.get("volume") or {}
            body = {"name": v.get("name") or config["mounts"][0].get("name") or "data", "region": kept["region"], "size_gb": v.get("size_gb") or 1,
                    "require_unique_zone": True}
            if v.get("snapshot_retention"):
                body["snapshot_retention"] = v["snapshot_retention"]
            new_volume = self.host.call("POST", "/volumes", body)["id"]
            config["mounts"][0] = {"volume": new_volume, "path": config["mounts"][0]["path"]}
        new = self.host.call("POST", "/machines", {"region": kept["region"], "config": config, "skip_launch": True})["id"]
        mine = {"generation": int(fence.get("generation", 0)) + 1, "machine": new, "at": round(self.now()), "by": "watcher", "previous": old_id}
        if self.bucket.write(FENCE, mine, if_match=tag) is None:
            self.host.call("DELETE", f"/machines/{new}?force=true")
            if new_volume:
                try:
                    self.host.call("DELETE", f"/volumes/{new_volume}")
                except (OSError, ValueError):
                    pass
            say("Odysseus: the fence was changed by someone else while a new machine was being made. The new machine was removed and nothing was started.")
            return False
        self.start(new)
        began = self.now()
        while self.now() - began < 900:
            self.sleep(10)
            if self.healthy():
                say(f"Odysseus is answering on a new machine ({new}), {mins(self.now() - began)} after it was started. "
                    "It has what was backed up; at most the last few minutes before the failure are missing. The old disk was kept.")
                return True
        say(f"Odysseus: a new machine ({new}) was made and started but has not answered in 15 minutes. This needs a person.")
        return False

    def start(self, machine: str) -> None:
        """Start a machine that was created stopped. The host refuses a start for the first moments after a machine is
        made, so the refusal is waited out; the fence already names this machine, so nothing else can run meanwhile."""
        last: Exception | None = None
        for _ in range(12):
            try:
                self.host.call("POST", f"/machines/{machine}/start")
                return
            except HostError as e:
                last = e
                self.sleep(10)
        raise last or HostError("start refused")

    # -- the loop --

    def load(self) -> None:
        try:
            self.state = (self.bucket.read(STATE)[0]) or {}
        except BucketError:
            self.state = {}

    def once(self) -> None:
        seen, fence, machine = self.look()
        if seen["health"] and machine:
            try:
                self.keep(machine)
            except (OSError, ValueError, BucketError) as e:
                print("watch: description not kept:", type(e).__name__, flush=True)
        new, acts = step(self.state, seen, self.now(), self.cfg)
        changed = new != self.state
        self.state = new
        if changed:
            try:
                self.bucket.write(STATE, self.state)        # before acting, so a watcher restarted mid-replacement does not start a second one
            except BucketError as e:
                print("watch: state not written:", e, flush=True)
        for act in acts:
            if act[0] == "tell":
                self.say(act[1])
            elif act[0] == "replace":
                try:
                    self.replace(machine)
                except (OSError, ValueError, KeyError, BucketError) as e:
                    self.say(f"Odysseus: making a new machine failed ({type(e).__name__}: {str(e)[:300]}). This needs a person.")

    def run(self) -> None:
        self.load()
        print("watch: started; replacement is", "on" if self.cfg["failover"] else "off", flush=True)
        while True:
            began = self.now()
            try:
                self.once()
            except Exception as e:      # the watcher must outlive anything it meets
                print("watch: round failed:", type(e).__name__, flush=True)
            self.sleep(max(1, self.every - (self.now() - began)))


if __name__ == "__main__":
    Watcher(dict(os.environ)).run()
