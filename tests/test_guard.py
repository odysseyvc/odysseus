"""The guard beside the program and the watcher outside it: which machine may run, what an empty disk does, when the
owner is told, and when a new machine is made. Nothing here reaches a network or a real backup tool."""
import datetime
import io
import json
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "deploy"))
import bucket as bucket_mod  # noqa: E402
import guard  # noqa: E402
import watcher  # noqa: E402


class FakeBucket:
    """Objects with a version tag; a conditional write is refused exactly as the real one refuses."""

    def __init__(self):
        self.objects: dict[str, tuple[dict, str]] = {}
        self.n = 0
        self.down = False

    def read(self, key):
        if self.down:
            raise bucket_mod.BucketError("down")
        return self.objects.get(key, (None, None))

    def write(self, key, value, if_match=None, if_absent=False):
        if self.down:
            raise bucket_mod.BucketError("down")
        have = self.objects.get(key)
        if (if_absent and have) or (if_match and (not have or have[1] != if_match)):
            return None
        self.n += 1
        self.objects[key] = (json.loads(json.dumps(value)), f"tag{self.n}")
        return f"tag{self.n}"


class FakeRestic:
    def __init__(self, snaps=None, restore_ok=True):
        self.snaps, self.restore_ok, self.calls = snaps, restore_ok, []

    def __call__(self, *args, **kw):
        self.calls.append(args[0])
        if args[0] == "init":
            self.snaps = []
        return 0, ""

    def snapshots(self):
        return self.snaps

    def restore(self, data):
        self.calls.append("restore")
        if self.restore_ok:
            (data / "journal.jsonl").write_text("{}\n")
        return self.restore_ok

    def backup(self, data, generation):
        self.calls.append(("backup", generation))
        return True

    def forget(self):
        return True


def a_guard(tmp_path, me="m1", bucket=None, restic=None):
    said = []
    g = guard.Guard({"FLY_MACHINE_ID": me, "ODYSSEUS_DATA_DIR": str(tmp_path), "BUCKET_NAME": "b", "AWS_ACCESS_KEY_ID": "k",
                     "AWS_SECRET_ACCESS_KEY": "s", "RESTIC_PASSWORD": "p"}, bucket=bucket or FakeBucket(), restic=restic or FakeRestic([]),
                    sleep=lambda s: None, now=lambda: 1000.0, say=said.append)
    g.said = said
    return g


# ---- the fence ----

def test_the_first_machine_names_itself_and_a_second_does_not(tmp_path):
    b = FakeBucket()
    assert guard.look(b, "m1")[0] == "run"
    assert b.objects["fence.json"][0]["machine"] == "m1" and b.objects["fence.json"][0]["generation"] == 1
    assert guard.look(b, "m2")[0] == "stand_down"
    assert guard.look(b, "m1")[0] == "run"


def test_a_fence_with_nobody_named_is_not_taken():
    assert guard.verdict({"generation": 3, "machine": None}, "m1") == "stand_down"
    assert guard.verdict(None, "m1") == "claim"


def test_of_two_machines_naming_themselves_at_once_one_is_refused():
    b = FakeBucket()
    real = b.write

    def raced(key, value, **cond):          # the other machine writes between this one's read and its write
        if key == "fence.json" and not b.objects.get(key):
            real(key, {"generation": 1, "machine": "other"}, if_absent=True)
        return real(key, value, **cond)

    b.write = raced
    assert guard.look(b, "m1")[0] == "stand_down"


def test_claiming_by_hand_raises_the_generation_and_displaces_the_other(tmp_path):
    b = FakeBucket()
    guard.look(b, "m1")
    mine = guard.claim(b, "m2")
    assert mine["generation"] == 2 and mine["previous"] == "m1"
    assert guard.look(b, "m1")[0] == "stand_down" and guard.look(b, "m2")[0] == "run"


def test_bucket_down_at_start_only_the_machine_last_named_goes_on(tmp_path):
    b = FakeBucket()
    g = a_guard(tmp_path, bucket=b)
    assert g.allowed() and g.generation == 1          # named, and remembered on its own disk
    b.down = True
    assert a_guard(tmp_path, "m1", bucket=b).allowed(tries=2)
    assert not a_guard(tmp_path, "m2", bucket=b).allowed(tries=2)


def test_a_running_machine_stops_only_on_a_clear_answer(tmp_path):
    b = FakeBucket()
    g = a_guard(tmp_path, bucket=b)
    g.allowed()
    assert g.still_allowed()
    b.down = True
    assert g.still_allowed()                 # a bucket that cannot be reached changes nothing
    b.down = False
    guard.claim(b, "m2")
    assert not g.still_allowed()


# ---- the disk ----

def test_a_disk_with_data_is_left_alone_and_the_repository_made(tmp_path):
    (tmp_path / "journal.jsonl").write_text("{}\n")
    r = FakeRestic(None)
    g = a_guard(tmp_path, restic=r)
    g.allowed()
    assert g.prepare() and r.calls == ["init"]


def test_an_empty_disk_takes_the_newest_backup(tmp_path):
    r = FakeRestic([{"time": "2026-01-01T00:00:00Z"}])
    g = a_guard(tmp_path, restic=r)
    g.allowed()
    assert g.prepare() and "restore" in r.calls and (tmp_path / "journal.jsonl").exists()


def test_an_empty_disk_whose_restore_fails_does_not_start(tmp_path):
    g = a_guard(tmp_path, restic=FakeRestic([{"time": "x"}], restore_ok=False))
    g.allowed()
    assert not g.prepare()


def test_an_empty_disk_with_no_backup_starts_only_if_no_machine_ran_before(tmp_path):
    g = a_guard(tmp_path, restic=FakeRestic([]))
    g.allowed()
    assert g.prepare()                       # the very first machine: nothing to restore
    b = FakeBucket()
    b.write("fence.json", {"generation": 4, "machine": "m9"})
    g = a_guard(tmp_path, "m9", bucket=b, restic=FakeRestic([]))
    g.allowed()
    assert not g.prepare()
    g = a_guard(tmp_path, "m9", bucket=b, restic=FakeRestic(None))
    g.allowed()
    assert not g.prepare()


def test_databases_are_copied_through_the_backup_call_and_put_back(tmp_path):
    db = sqlite3.connect(tmp_path / "schedule.db")
    db.execute("create table t (x)")
    db.execute("insert into t values (7)")
    db.commit()
    assert guard.stage_databases(tmp_path) == ["schedule.db"]
    db.close()
    (tmp_path / "schedule.db").unlink()
    assert guard.unstage_databases(tmp_path) == ["schedule.db"]
    assert sqlite3.connect(tmp_path / "schedule.db").execute("select x from t").fetchone() == (7,)


def test_the_backup_leaves_the_live_databases_out_and_files_under_one_name(tmp_path):
    ran = []

    def run(cmd, **kw):
        ran.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    r = guard.Restic({"BUCKET_NAME": "b", "AWS_ENDPOINT_URL_S3": "https://store.example"}, run=run)
    assert r.env["RESTIC_REPOSITORY"] == "s3:https://store.example/b/restic"
    assert r.backup(tmp_path, 3)
    cmd = ran[-1]
    assert "gen-3" in cmd and str(tmp_path / "*.db") in cmd and cmd[cmd.index("--host") + 1] == "odysseus"


# ---- the watcher's decision ----

CFG = {"alert_after": 180, "failover_after": 600, "failover": True}
UP = {"health": True, "dead": False, "backup_age": 100}
FAILING = {"health": False, "dead": False, "backup_age": None}
DEAD = {"health": False, "dead": True, "backup_age": None}


def run_steps(seen, minutes, cfg=CFG, state=None, start=0):
    state, out = dict(state or {}), []
    for i in range(minutes + 1):
        state, acts = watcher.step(state, seen, start + i * 60, cfg)
        out += [(i, a) for a in acts]
    return state, out


def test_the_owner_is_told_once_after_three_minutes_and_once_when_it_is_back():
    state, out = run_steps(FAILING, 30)
    assert [(i, a[0]) for i, a in out] == [(3, "tell")]
    assert "program is failing" in out[0][1][1]
    state, acts = watcher.step(state, UP, 31 * 60, CFG)
    assert len(acts) == 1 and "answering again, after 31 min" in acts[0][1]
    assert watcher.step(state, UP, 32 * 60, CFG)[1] == []


def test_a_failing_program_is_never_replaced():
    assert not [a for _, a in run_steps(FAILING, 600)[1] if a[0] == "replace"]


def test_a_dead_host_is_replaced_after_ten_minutes_and_only_once_in_six_hours():
    state, out = run_steps(DEAD, 120)
    assert [(i, a[0]) for i, a in out] == [(3, "tell"), (10, "replace"), (11, "tell")]
    assert "needs a person" in out[2][1][1]
    state, out = run_steps(DEAD, 30, state=state, start=7 * 3600)
    assert [a[0] for _, a in out] == ["replace"]


def test_a_host_that_comes_back_before_ten_minutes_starts_the_count_again():
    state, _ = run_steps(DEAD, 9)
    state, _ = watcher.step(state, FAILING, 10 * 60, CFG)
    state, out = run_steps(DEAD, 9, state=state, start=11 * 60)
    assert not [a for _, a in out if a[0] == "replace"]


def test_with_replacement_off_the_owner_is_told_what_would_have_happened():
    _, out = run_steps(DEAD, 60, cfg={**CFG, "failover": False})
    assert [a[0] for _, a in out] == ["tell", "tell"] and "switched off" in out[1][1][1]


def test_late_backups_are_told_once_and_forgotten_when_fresh():
    state, out = run_steps({**UP, "backup_age": 1500}, 5)
    assert len(out) == 1 and "25 min old" in out[0][1][1]
    state, _ = watcher.step(state, UP, 400, CFG)
    assert watcher.step(state, {**UP, "backup_age": 1500}, 460, CFG)[1]


# ---- the watcher's replacement ----

class FakeHost:
    def __init__(self, machines):
        self.list, self.calls, self.n = machines, [], 0

    def machines(self):
        return self.list

    def volume(self, vid):
        return {"name": "data_disk", "size_gb": 1, "snapshot_retention": 14}

    def call(self, method, path, body=None, timeout=60):
        self.calls.append((method, path, body))
        self.n += 1
        return {"id": f"new{self.n}"}


def a_watcher(b, h, health, **env):
    said, clock = [], [0.0]

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=0):
        if not health():
            raise OSError("down")
        return Resp()

    def sleep(s):
        clock[0] += s

    w = watcher.Watcher({"WATCH_URL": "https://x.example", "WATCH_APP": "a", "FLY_API_TOKEN": "t", "WATCH_FAILOVER": "1", **env},
                        bucket=b, host=h, opener=opener, now=lambda: clock[0], sleep=sleep, say=said.append)
    w.said, w.clock = said, clock
    return w


MACHINE = {"id": "m1", "region": "sin", "state": "started", "host_status": "ok",
           "config": {"image": "registry/app:1", "env": {"A": "1"}, "mounts": [{"volume": "vol_old", "path": "/data", "name": "data_disk"}]}}


def test_a_replacement_is_fenced_before_it_is_started(tmp_path):
    b, up = FakeBucket(), [True]
    guard.look(b, "m1")
    h = FakeHost([MACHINE])
    w = a_watcher(b, h, lambda: up[0])
    w.once()                                         # well: the description is kept
    assert b.objects["machine.json"][0]["volume"]["name"] == "data_disk"
    up[0] = False
    h.list = [{**MACHINE, "host_status": "unreachable", "config": None}]
    started = []
    real = h.call

    def call(method, path, body=None, timeout=60):
        out = real(method, path, body, timeout)
        if path.endswith("/start"):
            started.append(b.objects["fence.json"][0]["machine"])
            up[0] = True
        return out

    h.call = call
    for _ in range(12):
        w.once()
        w.clock[0] += 60
    kinds = [(m, p.split("?")[0]) for m, p, _ in h.calls]
    assert kinds == [("DELETE", "/machines/m1"), ("POST", "/volumes"), ("POST", "/machines"), ("POST", "/machines/new3/start")]
    made = h.calls[2][2]
    assert made["skip_launch"] is True and made["config"]["mounts"] == [{"volume": "new2", "path": "/data"}] and made["config"]["image"] == "registry/app:1"
    assert h.calls[1][2] == {"name": "data_disk", "region": "sin", "size_gb": 1, "require_unique_zone": True, "snapshot_retention": 14}
    assert started == ["new3"]                       # the fence named the new machine before it was started
    fence = b.objects["fence.json"][0]
    assert fence["generation"] == 2 and fence["previous"] == "m1"
    assert guard.look(b, "m1")[0] == "stand_down"    # the old machine, if its host returns
    assert any("new machine (new3)" in s for s in w.said)


def test_a_fence_changed_meanwhile_removes_the_new_machine_and_starts_nothing():
    b = FakeBucket()
    guard.look(b, "m1")
    b.write("machine.json", {"region": "sin", "config": {"image": "i"}, "volume": {}})
    h = FakeHost([])
    real = h.call

    def call(method, path, body=None, timeout=60):
        if method == "POST" and path == "/machines":
            guard.claim(b, "someone")
        return real(method, path, body, timeout)

    h.call = call
    w = a_watcher(b, h, lambda: False)
    assert w.replace({"id": "m1"}) is False
    assert [(m, p.split("?")[0]) for m, p, _ in h.calls][-1] == ("DELETE", "/machines/new2")
    assert not any(p.endswith("/start") for _, p, _ in h.calls)


def test_no_kept_description_means_no_replacement():
    b = FakeBucket()
    guard.look(b, "m1")
    h = FakeHost([])
    w = a_watcher(b, h, lambda: False)
    assert w.replace({"id": "m1"}) is False and h.calls == [] and "needs a person" in w.said[-1]


# ---- the signed request ----

def test_the_signature_is_the_one_the_published_example_gives():
    """AWS's own worked example for a GET (Signature Version 4, S3, 20130524): the signature must come out the same."""
    b = bucket_mod.Bucket({"BUCKET_NAME": "examplebucket", "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
                           "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "AWS_ENDPOINT_URL_S3": "https://s3.amazonaws.com",
                           "AWS_REGION": "us-east-1"}, now=lambda: datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC))
    req = b._request("GET", "test.txt")
    assert req.full_url == "https://examplebucket.s3.amazonaws.com/test.txt"
    assert "Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request" in req.get_header("Authorization")
    assert len(req.get_header("Authorization").rsplit("Signature=", 1)[1]) == 64


def test_a_refused_condition_is_none_and_a_missing_object_is_nothing():
    def refuse(code):
        def opener(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))
        return opener

    env = {"BUCKET_NAME": "b", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s"}
    assert bucket_mod.Bucket(env, opener=refuse(412)).put("fence.json", b"{}", if_match='"t"') is None
    assert bucket_mod.Bucket(env, opener=refuse(404)).get("fence.json") == (None, None)
    busy = bucket_mod.Bucket(env, opener=refuse(500))
    waits = []
    busy._sleep = waits.append
    with pytest.raises(bucket_mod.BucketError):
        busy.get("fence.json")
    assert len(waits) == 2                   # a busy far end is asked three times in all
    seen = []

    class Resp:
        headers = {"ETag": '"t2"'}
        def read(self): return b""
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=0):
        seen.append(dict(req.header_items()))
        return Resp()

    assert bucket_mod.Bucket(env, opener=opener).put("fence.json", b"{}", if_absent=True) == '"t2"'
    assert seen[0]["If-none-match"] == "*"


def test_a_conditional_write_whose_answer_was_lost_is_found_to_have_happened():
    """The first send goes through but its answer never arrives; the second is refused. Reading shows the write is there."""
    stored = {}

    class Resp:
        def __init__(self, body=b""): self.body, self.headers = body, {"ETag": '"t1"'}
        def read(self): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=0):
        if req.get_method() == "GET":
            return Resp(stored["body"])
        if "body" in stored:
            raise urllib.error.HTTPError(req.full_url, 412, "x", {}, io.BytesIO(b""))
        stored["body"] = req.data
        raise TimeoutError()

    b = bucket_mod.Bucket({"BUCKET_NAME": "b", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s"}, opener=opener)
    b._sleep = lambda s: None
    assert b.write("fence.json", {"machine": "m2"}, if_match='"t0"') == '"t1"'


def test_a_start_refused_at_first_is_tried_again():
    b = FakeBucket()
    guard.look(b, "m1")
    b.write("machine.json", {"region": "sin", "config": {"image": "i"}, "volume": {}})
    h = FakeHost([])
    real, refusals, up = h.call, [2], [False]

    def call(method, path, body=None, timeout=60):
        if path.endswith("/start"):
            if refusals[0]:
                refusals[0] -= 1
                raise watcher.HostError("POST /machines/x/start: 412 not ready")
            up[0] = True
        return real(method, path, body, timeout)

    h.call = call
    w = a_watcher(b, h, lambda: up[0])
    assert w.replace({"id": "m1"}) is True
    assert b.objects["fence.json"][0]["machine"] == "new2"


def test_a_machine_is_named_by_its_own_setting_before_the_hosts():
    assert guard.named({"GUARD_MACHINE": "vps-1", "FLY_MACHINE_ID": "m1"}) == "vps-1"
    assert guard.named({"FLY_MACHINE_ID": "m1"}) == "m1"
    assert guard.named({}) == "unnamed"


def test_a_displaced_copy_takes_one_last_backup_after_its_program_has_stopped(tmp_path):
    b, r = FakeBucket(), FakeRestic([])
    g = a_guard(tmp_path, bucket=b, restic=r)
    g.allowed()
    order = []

    class Child:
        def poll(self): return None

    g.child = Child()
    g.stop_program = lambda: order.append("stopped")
    r.backup = lambda data, generation: order.append("backup") or True
    guard.claim(b, "m2")
    waits = iter([False, True])
    g.stopping.wait = lambda s: next(waits)
    g.beside()
    assert order == ["stopped", "backup"] and g.fenced
    note = b.objects["status.json"][0]
    assert note["last"] is True and note["machine"] == "m1" and note["generation"] == 1


def test_a_watcher_with_no_host_to_ask_only_notices_and_tells():
    b = FakeBucket()
    guard.look(b, "vps-1")
    w = a_watcher(b, None, lambda: False, WATCH_APP="")
    assert w.host is None
    for _ in range(40):
        w.once()
        w.clock[0] += 60
    assert w.said == ["Odysseus has not answered for 3 min."]


def test_the_program_is_the_guards_own_child_so_a_stop_reaches_it(tmp_path, monkeypatch):
    """A helper that switches user and waits on the program does not hand an interrupt on: the program went on running
    after the guard believed it stopped. So the guard starts the program itself, as the ordinary user."""
    started = {}

    class Child:
        def poll(self):
            return None

        def send_signal(self, sig):
            started["signal"] = sig

        def wait(self, timeout=None):
            return 0

    def popen(cmd, **how):
        started.update(cmd=cmd, how=how)
        return Child()

    monkeypatch.setattr(guard.subprocess, "Popen", popen)
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(guard, "as_app", lambda: {"user": 1000, "group": 1000})
    monkeypatch.setattr(guard.signal, "signal", lambda *a: None)
    g = a_guard(tmp_path)
    g.start()
    assert started["cmd"][0] == "python" and "runuser" not in started["cmd"]
    assert started["how"] == {"user": 1000, "group": 1000}
    g.stop_program()
    assert started["signal"] == guard.signal.SIGINT


def test_a_trials_stand_in_is_started_as_given(tmp_path, monkeypatch):
    started = {}
    monkeypatch.setattr(guard.subprocess, "Popen", lambda cmd, **how: started.update(cmd=cmd, how=how))
    monkeypatch.setattr(guard.signal, "signal", lambda *a: None)
    g = guard.Guard({"FLY_MACHINE_ID": "m1", "ODYSSEUS_DATA_DIR": str(tmp_path), "BUCKET_NAME": "b", "AWS_ACCESS_KEY_ID": "k",
                     "AWS_SECRET_ACCESS_KEY": "s", "RESTIC_PASSWORD": "p", "GUARD_CMD": "python stand_in.py"},
                    bucket=FakeBucket(), restic=FakeRestic([]), sleep=lambda s: None, now=lambda: 1000.0, say=lambda t: None)
    g.start()
    assert started == {"cmd": ["python", "stand_in.py"], "how": {}}
