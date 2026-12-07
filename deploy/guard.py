"""What starts first on the server, before the program, and stays beside it.

A machine with one disk on one host is lost with that host, and everything written since the host's last daily
photograph of the disk is lost with it. The guard does three things about that, in code, with no model:

  fence     One object in a bucket names the one machine that may run. The guard reads it before the program starts
            and every minute after. A machine that is not the one named never starts the program, and stops it if it
            was running. So when a failed host returns with the old machine still on it, that machine stands down by
            itself, whether or not anyone could reach it to remove it.
  restore   A machine that starts with an empty disk takes the newest backup from the bucket before the program
            starts. If there should be a backup and it cannot be had, the program is not started: starting with no
            memory and answering as if nothing were known is worse than staying down.
  backup    Every few minutes the disk is copied to the bucket, encrypted, by an existing backup tool (restic) that
            sends only what changed. The two small databases are copied first through the database's own backup
            call, because a database file read while it is being written may not open again.

Without a bucket in the settings the guard does nothing but start the program, exactly as before it existed.

Settings read here: BUCKET_NAME, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_ENDPOINT_URL_S3, RESTIC_PASSWORD
(all five, or the guard is off), GUARD_MACHINE or else FLY_MACHINE_ID (this machine's name in the fence; one host
sets the second by itself, on any other the first is set by hand), ODYSSEUS_DATA_DIR, and for trials GUARD_CMD,
GUARD_MARKER, GUARD_BACKUP_EVERY_S, GUARD_FENCE_EVERY_S.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).parent))
from bucket import Bucket, BucketError, tell  # noqa: E402

FENCE = "fence.json"
STATUS = "status.json"
STAGE = ".stage"                    # where the databases' copies are put, inside the data folder
HOST = "odysseus"                   # the name backups are filed under; the same on every machine, so a new one finds them
NEEDED = ("BUCKET_NAME", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "RESTIC_PASSWORD")
KEEP = ["--keep-within", "2d", "--keep-hourly", "168", "--keep-daily", "30"]


PROGRAM = ["python", "-W", "ignore", "-m", "odysseus"]
GUARD_SECRET_KEYS = frozenset({
    "BUCKET_NAME", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL_S3",
    "AWS_REGION", "AWS_DEFAULT_REGION", "RESTIC_PASSWORD", "FLY_API_TOKEN",
})


def _child_env(env: dict[str, str], extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the unprivileged program: strip backup/S3/Fly secrets and bypass supervise()."""
    clean = {k: v for k, v in env.items() if k not in GUARD_SECRET_KEYS and not k.startswith("GUARD_")}
    clean["ODYSSEUS_CHILD"] = "1"
    if extra:
        clean.update(extra)
    return clean


def as_app() -> dict[str, Any]:
    """How to start the program as the ordinary user: as the guard's own child, with nothing in between. A helper that
    switches user and then waits on the program does not hand an interrupt on to it, so a stop never reached the
    program: the helper was killed after the wait and the program went on running with no parent."""
    import pwd
    u = pwd.getpwnam("app")
    return {"user": u.pw_uid, "group": u.pw_gid, "extra_groups": os.getgrouplist("app", u.pw_gid),
            "env": _child_env(dict(os.environ), {"HOME": u.pw_dir, "USER": "app", "LOGNAME": "app", "SHELL": u.pw_shell})}


def named(env: dict[str, str]) -> str:
    """This machine's name in the fence."""
    return env.get("GUARD_MACHINE", "") or env.get("FLY_MACHINE_ID", "") or "unnamed"


def log(*words: Any) -> None:
    print("guard:", *words, flush=True)


# ---- the fence -------------------------------------------------------------------------------------------------------

def verdict(fence: dict | None, me: str) -> str:
    """claim: nobody is named yet, so this machine may name itself. run: this machine is named. stand_down: another is."""
    if not fence:
        return "claim"
    if not fence.get("machine"):
        return "stand_down"         # an object with no machine in it is a replacement half done: not ours to take
    return "run" if fence["machine"] == me else "stand_down"


def look(bucket: Any, me: str, now: Callable[[], float] = time.time) -> tuple[str, dict | None]:
    """Read the fence and, when nobody is named, try to name this machine. The write is conditional: of two machines
    trying at once, one is refused and reads again."""
    fence, _ = bucket.read(FENCE)
    v = verdict(fence, me)
    if v != "claim":
        return v, fence
    mine = {"generation": 1, "machine": me, "at": round(now()), "by": "first start"}
    if bucket.write(FENCE, mine, if_absent=True) is not None:
        return "run", mine
    fence, _ = bucket.read(FENCE)
    return ("run" if verdict(fence, me) == "run" else "stand_down"), fence


def claim(bucket: Any, me: str, now: Callable[[], float] = time.time) -> dict | None:
    """Name this machine as the one that may run, raising the generation. For a person to run by hand after replacing
    the machine themselves; the watcher does the same thing when it replaces one."""
    fence, tag = bucket.read(FENCE)
    mine = {"generation": int((fence or {}).get("generation", 0)) + 1, "machine": me, "at": round(now()), "by": "hand",
            "previous": (fence or {}).get("machine")}
    done = bucket.write(FENCE, mine, if_match=tag) if tag else bucket.write(FENCE, mine, if_absent=True)
    return mine if done is not None else None


# ---- the databases ---------------------------------------------------------------------------------------------------

def stage_databases(data: Path) -> list[str]:
    """Copy every SQLite database under the data folder (host + invited users) through SQLite's backup call."""
    done, _ = _stage_databases_checked(data)
    return done


def _stage_databases_checked(data: Path) -> tuple[list[str], int]:
    stage = data / STAGE
    if stage.is_symlink():
        log("refusing to follow symlink at", stage)
        return [], 1
    stage.mkdir(exist_ok=True)
    done: list[str] = []
    failed = 0
    for db in sorted(data.rglob("*.db")):
        if STAGE in db.relative_to(data).parts or db.is_symlink():
            continue
        rel = db.relative_to(data)
        target = stage / rel
        if any((stage / Path(*rel.parts[:i + 1])).is_symlink() for i in range(len(rel.parts))):
            log("refusing to follow symlink in stage path for", rel.as_posix())
            failed += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        if tmp.is_symlink():
            tmp.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        try:
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
            try:
                dst = sqlite3.connect(tmp)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            os.replace(tmp, target)
            done.append(rel.as_posix())
        except sqlite3.Error as e:
            log("could not copy", rel.as_posix(), type(e).__name__)
            failed += 1
            tmp.unlink(missing_ok=True)
    return done, failed


def unstage_databases(data: Path) -> list[str]:
    """After a restore: put each database's copy back where the program looks for it."""
    done: list[str] = []
    stage = data / STAGE
    if not stage.is_dir() or stage.is_symlink():
        return done
    for db in sorted(stage.rglob("*.db")):
        if db.is_symlink():
            continue
        rel = db.relative_to(stage)
        dest = data / rel
        if dest.is_symlink():
            log("refusing to overwrite symlink at", rel.as_posix())
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(db, dest)
        done.append(rel.as_posix())
    return done


def is_empty(data: Path, marker: str) -> bool:
    if (data / ".restoring").exists():
        return True          # an earlier restore was cut short: never boot on a half-restored disk
    return not (data / marker).exists()


# ---- the backup tool -------------------------------------------------------------------------------------------------

class Restic:
    def __init__(self, env: dict[str, str], run: Any = subprocess.run):
        endpoint = env.get("AWS_ENDPOINT_URL_S3", "https://fly.storage.tigris.dev").rstrip("/")
        self.env = {**env, "RESTIC_REPOSITORY": f"s3:{endpoint}/{env['BUCKET_NAME']}/restic", "RESTIC_CACHE_DIR": "/tmp/restic-cache",
                    "AWS_DEFAULT_REGION": env.get("AWS_DEFAULT_REGION") or env.get("AWS_REGION") or "auto",
                    "GOGC": env.get("GOGC", "20"), "GOMAXPROCS": env.get("GOMAXPROCS", "1")}
        self._run = run
        self.child: Any = None

    def __call__(self, *args: str, timeout: float = 900, quiet: bool = False) -> tuple[int, str]:
        cmd = ["nice", "-n", "10", "restic", "--retry-lock", "2m", *args]
        try:
            r = self._run(cmd, env=self.env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "timed out"
        except OSError as e:
            return 127, type(e).__name__
        if r.returncode and not quiet:
            log("restic", args[0], "ended", r.returncode, (r.stderr or "").strip()[-300:])
        return r.returncode, r.stdout or ""

    def snapshots(self) -> list[dict] | None:
        """The backups there are, oldest first. None means there is no repository yet (exit code 10)."""
        code, out = self("snapshots", "--json", "--host", HOST, timeout=120, quiet=True)
        if code == 10:
            return None
        if code:
            raise BucketError(f"restic snapshots ended {code}")
        return json.loads(out or "[]")

    def backup(self, data: Path, generation: int) -> bool:
        _, failed = _stage_databases_checked(data)
        code, _ = self("backup", str(data), "--host", HOST, "--tag", f"gen-{generation}", "--exclude", str(data / "*.db"),
                       "--exclude", str(data / "*.db-wal"), "--exclude", str(data / "*.db-shm"),
                       "--exclude", str(data / "people/*/*.db"), "--exclude", str(data / "people/*/*.db-wal"),
                       "--exclude", str(data / "people/*/*.db-shm"), "--exclude", str(data / "lost+found"),
                       "--exclude", str(data / ".fence"), "--exclude", str(data / ".restoring"), "--quiet")
        return failed == 0 and code == 0

    def restore(self, data: Path) -> bool:
        sentinel = data / ".restoring"
        try:
            sentinel.write_text("1", encoding="utf-8")
        except OSError:
            pass
        code, _ = self("restore", "latest", "--host", HOST, "--target", "/", "--path", str(data), timeout=1800)
        if code:
            return False
        unstage_databases(data)
        try:
            sentinel.unlink(missing_ok=True)
        except OSError:
            pass
        return True

    def forget(self) -> bool:
        return self("forget", "--host", HOST, *KEEP, "--prune", "--quiet", timeout=1800)[0] == 0


# ---- the guard -------------------------------------------------------------------------------------------------------

class Guard:
    def __init__(self, env: dict[str, str], bucket: Any = None, restic: Any = None, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time, say: Callable[[str], Any] | None = None):
        self.env = env
        self.me = named(env)
        self.data = Path(env.get("ODYSSEUS_DATA_DIR", "/data"))
        self.marker = env.get("GUARD_MARKER", "journal.jsonl")
        self.own = env.get("GUARD_CMD") is None      # the real program, as its own user; anything else is a trial's stand-in
        self.cmd = PROGRAM if self.own else shlex.split(env["GUARD_CMD"])
        self.backup_every = float(env.get("GUARD_BACKUP_EVERY_S", 300))
        self.fence_every = float(env.get("GUARD_FENCE_EVERY_S", 60))
        self.bucket = bucket if bucket is not None else Bucket(env)
        self.restic = restic if restic is not None else Restic(env)
        self.sleep, self.now = sleep, now
        self.say = say or (lambda text: tell(text, env))
        self.generation = 0
        self.child: Any = None
        self.stopping = threading.Event()
        self.fenced = False         # the guard itself stopped the program, because another machine is named
        self.told: set[str] = set()

    # -- before the program --

    def allowed(self, tries: int = 10, wait: float = 30) -> bool:
        """May this machine run? If the bucket cannot be reached at all, a machine that was the one named when it last
        looked goes on (a bucket that is down must not keep the only copy down); any other waits."""
        for attempt in range(tries):
            try:
                v, fence = look(self.bucket, self.me, self.now)
                self.generation = int((fence or {}).get("generation", 0))
                if v == "run":
                    self.remember(fence)
                return v == "run"
            except BucketError as e:
                log("fence not readable:", e, f"(try {attempt + 1} of {tries})")
                self.sleep(wait)
        known = self.remembered()
        if known.get("machine") == self.me:
            self.generation = int(known.get("generation", 0))
            log("bucket unreachable; this machine was the one named when last seen, so it goes on")
            return True
        return False

    def remember(self, fence: dict | None) -> None:
        path = self.data / ".fence"
        if path.is_symlink():
            log("refusing to write fence through symlink")
            return
        try:
            tmp = self.data / ".fence.tmp"
            if tmp.is_symlink():
                tmp.unlink(missing_ok=True)
            tmp.write_text(json.dumps(fence or {}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def remembered(self) -> dict:
        try:
            return json.loads((self.data / ".fence").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def prepare(self) -> bool:
        """Make the disk ready. False means the program must not be started."""
        try:
            snaps = self.restic.snapshots()
        except BucketError as e:
            if is_empty(self.data, self.marker):
                log("empty disk and the backups cannot be listed:", e)
                return False
            log("backups cannot be listed, the disk has data, going on:", e)
            return True
        if snaps is None:
            if is_empty(self.data, self.marker) and self.generation > 1:
                log("empty disk, a machine ran before this one, and there is no backup repository")
                return False
            if self.restic("init", timeout=120)[0]:
                log("could not create the backup repository; going on without it")
            return True
        if not is_empty(self.data, self.marker):
            return True
        if not snaps:
            if self.generation > 1:
                log("empty disk, a machine ran before this one, and there are no backups")
                return False
            return True
        began = self.now()
        log("empty disk: restoring the backup of", snaps[-1].get("time", "?")[:19])
        if not self.restic.restore(self.data):
            log("restore failed")
            return False
        log("restored in", round(self.now() - began), "s")
        return True

    # -- beside the program --

    def start(self) -> None:
        if self.own:
            subprocess.run(["chown", "-R", "app:app", str(self.data)], check=False)
        self.child = subprocess.Popen(self.cmd, **(as_app() if self.own else {}))
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self.passed_on)

    def passed_on(self, signum: int, frame: Any) -> None:
        """The host's stop signal goes to the program, which has its own way of closing."""
        self.stopping.set()
        if self.child and self.child.poll() is None:
            self.child.send_signal(signum)

    def stop_program(self) -> None:
        if self.child and self.child.poll() is None:
            self.child.send_signal(signal.SIGINT)
            try:
                self.child.wait(30)
            except subprocess.TimeoutExpired:
                self.child.kill()

    def still_allowed(self) -> bool:
        """The minute's look at the fence. Only a clear answer that another machine is named counts; a bucket that cannot
        be reached changes nothing."""
        try:
            fence, _ = self.bucket.read(FENCE)
        except BucketError as e:
            log("fence not readable:", e)
            return True
        if fence and fence.get("machine") and fence["machine"] != self.me:
            return False
        return True

    def back_up(self, last: bool = False) -> None:
        began = self.now()
        ok = self.restic.backup(self.data, self.generation)
        try:
            self.bucket.write(STATUS, {"at": round(self.now()), "ok": ok, "seconds": round(self.now() - began, 1),
                                       "generation": self.generation, "machine": self.me, **({"last": True} if last else {})})
        except BucketError as e:
            log("status not written:", e)

    def beside(self) -> None:
        """Runs in its own thread while the program runs. Heavy backup/prune work runs on a separate worker thread
        so a 15-30 minute restic call can never stall fence polling."""
        next_backup = self.now() + min(60, self.backup_every)
        next_forget = self.now() + 3600
        job: threading.Thread | None = None
        while not self.stopping.wait(self.fence_every):
            if self.child.poll() is not None:
                return
            if not self.still_allowed():
                log("another machine is named in the fence: stopping the program here")
                self.fenced = True
                self.say(f"Odysseus: machine {self.me} found another machine named as the one that may run, and stopped its own copy.")
                self.stop_program()
                if job is not None and job.is_alive():
                    job.join(30)
                # One last backup, of a disk nothing writes to any more: what the machine now named restores from, so
                # that handing over loses nothing. After it this copy takes no more.
                self.back_up(last=True)
                return
            if job is None or not job.is_alive():
                if self.now() >= next_backup:
                    job = threading.Thread(target=self.back_up, daemon=True)
                    job.start()
                    next_backup = self.now() + self.backup_every
                elif self.now() >= next_forget:
                    job = threading.Thread(target=self.restic.forget, daemon=True)
                    job.start()
                    next_forget = self.now() + 86400

    def stand_down(self, why: str) -> None:
        """Not allowed to run: stay up and do nothing, looking again each minute in case a person names this machine.
        Leaving instead would only have the host start the machine again, for ever."""
        log("standing down:", why)
        if why not in self.told:
            self.told.add(why)
            self.say(f"Odysseus: machine {self.me} is not running the program: {why}.")
        while not self.stopping.is_set():
            self.sleep(self.fence_every)
            try:
                if look(self.bucket, self.me, self.now)[0] == "run":
                    log("this machine is now the one named")
                    return
            except BucketError:
                pass

    def run(self) -> int:
        while True:
            if not self.allowed():
                self.stand_down("another machine is named as the one that may run, or the fence could not be read")
                if self.stopping.is_set():
                    return 0
                continue
            if not self.prepare():
                self.stand_down("its disk is empty and the backup could not be restored")
                if self.stopping.is_set():
                    return 0
                continue
            self.start()
            watcher = threading.Thread(target=self.beside, daemon=True)
            watcher.start()
            code = self.child.wait()
            if not self.fenced:
                self.stopping.set()
                return code         # stopped by the host, or the program ended by itself: the host decides what is next
            watcher.join(60)        # the program was stopped by the guard: stand down, and stay up
            self.fenced = False
            self.stand_down("another machine is named as the one that may run")
            if self.stopping.is_set():
                return 0


def main(argv: list[str]) -> int:
    env = dict(os.environ)
    if argv[1:2] == ["claim"]:      # "claim" names this machine; "claim <name>" names another, to hand over to it
        mine = claim(Bucket(env), argv[2] if len(argv) > 2 else named(env))
        print("claimed" if mine else "refused: someone else wrote first", json.dumps(mine or {}))
        return 0 if mine else 1
    if any(not env.get(k) for k in NEEDED):
        log("no bucket in the settings: starting the program with no fence and no backup")
        cmd = PROGRAM if env.get("GUARD_CMD") is None else shlex.split(env["GUARD_CMD"])
        if env.get("GUARD_CMD") is None:
            subprocess.run(["chown", "-R", "app:app", env.get("ODYSSEUS_DATA_DIR", "/data")], check=False)
            how = as_app()
            os.setgroups(how["extra_groups"])
            os.setgid(how["group"])
            os.setuid(how["user"])
            os.environ.clear()
            os.environ.update(how["env"])
        os.execvp(cmd[0], cmd)
    return Guard(env).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
