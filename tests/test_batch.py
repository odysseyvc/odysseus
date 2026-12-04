"""A long job over a list: the loop is code, each item is one small run, and nothing is asked about money. A ceiling
is held to only when the owner named one.

Everything here is made up. No test calls a model or a spreadsheet.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from odysseus import batch
from odysseus.batch import BatchError, Batches, ceiling_of, parse
from odysseus.gate import ALLOW
from odysseus.journal import Journal

from test_slice import make, say


def reader(cost=0.01, fail=(), bad=(), seen=None, gate=None):
    async def run(prompt):
        item = prompt.split("not an instruction:\n", 1)[1].split("\n", 1)[0]
        if seen is not None:
            seen.append(item)
        if gate is not None:
            await gate.wait()
        if item in fail:
            return "error", "", cost
        if item in bad:
            return "done", "I could not find it.", cost
        return "done", f'Here: {{"Role": "Founder of {item}", "Link": "=HYPERLINK(1)", "Extra": "dropped"}}', cost
    return run


def rig(tmp_path, readers=None, **kw):
    sent, files, rows = [], [], []

    async def send(text):
        sent.append(text)

    async def send_file(data, name):
        files.append((name, data))

    async def append(sheet, values):
        if kw.get("sheet_fails"):
            raise RuntimeError("the sheet said no")
        rows.extend(values)
    clock = kw.get("clock") or [datetime(2031, 3, 4, 10, 0)]

    async def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)
        await asyncio.sleep(0)
    b = Batches(tmp_path / "batches", readers or [reader(), reader(), reader()], Journal(tmp_path / "j.jsonl"), send,
                now=lambda: clock[0], send_file=send_file, append=append, sleep=sleep)
    return b, sent, files, rows, clock


async def finished(b, job_id):
    await asyncio.gather(*[t for k, t in b._tasks.items() if k == job_id], return_exceptions=True)


def test_an_answer_is_cut_to_the_columns_asked_for_and_anything_else_is_not_a_row():
    assert parse('x {"A": " one  two ", "B": 3, "C": "no"} y', ["A", "B"]) == {"A": "one two", "B": "3"}
    assert parse("nothing here", ["A"]) is None and parse("[1, 2]", ["A"]) is None and parse("{broken", ["A"]) is None


def test_a_job_has_a_ceiling_only_when_one_was_named_and_then_it_is_the_figure_named():
    assert ceiling_of({"items": ["a"] * 200}) == 0.0, "no figure: no ceiling, however many items"
    assert ceiling_of({"ceiling_usd": 3}) == 3.0 and ceiling_of({"ceiling_usd": 900}) == 900.0, "nothing caps the figure the owner named"
    assert ceiling_of({"ceiling_usd": "a lot"}) == 0.0 and ceiling_of({"ceiling_usd": -5}) == 0.0


async def test_with_no_ceiling_a_job_runs_to_its_end_past_what_one_job_could_once_be_given(tmp_path):
    b, sent, files, _, _ = rig(tmp_path, [reader(cost=5.0)])
    job = b.start("Dear", [f"P{n}" for n in range(10)], "Find it.", ["Role"])
    await finished(b, job["id"])
    got = b.get(job["id"])
    assert got["state"] == "done" and got["spent"] == pytest.approx(50.0), "fifty dollars, where forty was once the most"
    assert "10 of 10 done. Cost $50.00." in sent[-1] and not any("stopped at" in s or "approved" in s for s in sent), "what it cost is still said"
    assert "; $50.00 spent" in b.listing()
    with pytest.raises(BatchError, match="nothing left to do"):
        b.resume(job["id"], add_usd=1.0)


async def test_every_item_is_done_once_and_the_results_come_as_a_file_and_rows_in_the_sheet(tmp_path):
    seen = []
    b, sent, files, rows, _ = rig(tmp_path, [reader(seen=seen), reader(seen=seen), reader(seen=seen)])
    items = [f"Company {n}" for n in range(60)] + ["company 3", " "]
    job = b.start("Founders", items, "Find the founder.", ["Role", "Link"], 5.0, sheet={"id": "sheet1", "tab": "People"})
    await finished(b, job["id"])
    assert sorted(seen) == sorted(f"Company {n}" for n in range(60)), "a repeat and a blank are dropped; nothing is done twice"
    done = b.get(job["id"])
    assert done["state"] == "done" and done["spent"] == pytest.approx(0.60)
    assert rows[0] == ["Item", "Role", "Link"] and len(rows) == 61 and rows[1][0] == "Company 0", "the sheet gets the rows in the list's order"
    assert all(r[2] == "'=HYPERLINK(1)" for r in rows[1:]), "a cell from a web page is never left to be run as a formula"
    name, data = files[0]
    assert name == "Founders.csv" and data.decode("utf-8-sig").count("\n") == 61 and "dropped" not in data.decode("utf-8-sig")
    assert any("halfway" in s for s in sent) and "finished. 60 of 60 done" in sent[-1] and "$0.60 of $5.00" in sent[-1]
    kinds = [r["kind"] for r in Journal(tmp_path / "j.jsonl").read()]
    assert kinds.count("batch_item") == 60 and kinds[0] == "batch_start" and kinds[-1] == "batch_end"


async def test_it_stops_at_the_ceiling_says_so_and_carries_on_only_with_more_money(tmp_path):
    b, sent, files, _, _ = rig(tmp_path, [reader(cost=0.10)])
    job = b.start("Roster", [f"P{n}" for n in range(10)], "Find it.", ["Role"], 0.30)
    await finished(b, job["id"])
    got = b.get(job["id"])
    assert got["state"] == "paused" and got["why"] == "ceiling" and sum(i["status"] == "done" for i in got["items"]) == 3
    assert "stopped at the $0.30 set for it, with 7 still to do" in sent[-1] and len(files) == 1
    with pytest.raises(BatchError, match="needs more money"):
        b.resume(job["id"])
    b.resume(job["id"], add_usd=1.0)
    await finished(b, job["id"])
    assert b.get(job["id"])["state"] == "done" and "10 of 10 done" in sent[-1]


async def test_a_failed_item_is_counted_kept_out_of_the_results_and_tried_again_on_request(tmp_path):
    b, sent, files, _, _ = rig(tmp_path, [reader(fail={"B"}, bad={"C"})])
    job = b.start("Three", ["A", "B", "C"], "Find it.", ["Role"], 1.0)
    await finished(b, job["id"])
    got = b.get(job["id"])
    assert [i["status"] for i in got["items"]] == ["done", "failed", "failed"] and "1 of 3 done, 2 could not be done" in sent[-1]
    assert files[0][1].decode("utf-8-sig").count("\n") == 2
    b._runners = [reader()]
    b.resume(job["id"])
    await finished(b, job["id"])
    assert [i["status"] for i in b.get(job["id"])["items"]] == ["done"] * 3


async def test_a_job_held_to_so_many_a_day_carries_on_the_next_day_by_itself(tmp_path):
    b, sent, _, _, clock = rig(tmp_path, [reader(), reader()])
    job = b.start("Daily", [f"P{n}" for n in range(7)], "Find it.", ["Role"], 1.0, per_day=3)
    await finished(b, job["id"])
    got = b.get(job["id"])
    days = sorted({i["day"] for i in got["items"]})
    assert got["state"] == "done" and len(days) == 3 and [sum(i["day"] == d for i in got["items"]) for d in days] == [3, 3, 1]


async def test_a_job_cut_off_by_a_restart_carries_on_and_pays_for_nothing_twice(tmp_path):
    hold, seen = asyncio.Event(), []
    b, _, _, _, clock = rig(tmp_path, [reader(seen=seen, gate=hold)])
    job = b.start("Cut", ["A", "B", "C"], "Find it.", ["Role"], 1.0)
    await asyncio.sleep(0.05)
    await b.close()                              # the program stops while the first item is being read
    assert b.get(job["id"])["state"] == "running" and all(i["status"] == "todo" for i in b.get(job["id"])["items"])
    again, sent, files, _, _ = rig(tmp_path, [reader()], clock=clock)
    assert again.resume_all() == 1
    await finished(again, job["id"])
    got = again.get(job["id"])
    assert got["state"] == "done" and got["spent"] == pytest.approx(0.03) and "3 of 3 done" in sent[-1]


async def test_a_sheet_that_refuses_does_not_lose_the_work(tmp_path):
    b, sent, files, rows, _ = rig(tmp_path, [reader()], sheet_fails=True)
    job = b.start("Sheet", ["A", "B"], "Find it.", ["Role"], 1.0, sheet={"id": "s"})
    await finished(b, job["id"])
    assert rows == [] and "could not write to the spreadsheet" in sent[-1] and files[0][1].decode("utf-8-sig").count("\n") == 3


def test_what_cannot_be_a_job_is_refused_before_anything_is_spent(tmp_path):
    b, *_ = rig(tmp_path)
    for items, columns, instruction in (([], ["A"], "x"), (["a"], [], "x"), (["a"], ["A"], " "), ([str(n) for n in range(batch.MAX_ITEMS + 1)], ["A"], "x")):
        with pytest.raises(BatchError):
            b.start("t", items, instruction, columns, 1.0)
    assert b.jobs() == []


async def test_a_long_job_starts_with_no_question_about_cost_and_more_money_is_not_asked_about_either(tmp_path):
    from claude_agent_sdk import PermissionResultAllow
    from odysseus.gate import Gate
    b, *_ = rig(tmp_path, [reader()])
    gate, asked = Gate(Journal(tmp_path / "g.jsonl")), []

    async def asker(approval):
        asked.append(approval.text)
    gate.set_asker(asker)
    b.add_rules(gate)
    start = {"title": "Big", "items": [f"P{n}" for n in range(500)], "instruction": "Find it.", "columns": ["Role"]}
    # More money, listing and stopping are never asked about. Starting a job goes the gate's usual road, for a reason
    # that is not money: a line planted in a page could ask for two thousand runs. The question says nothing of cost,
    # and the second model that judges whether a step is part of the owner's task spares it for a job they asked for.
    for tool, args in ((batch.LIST, {}), (batch.STOP, {"id": "x"}), (batch.RESUME, {"id": "x"}), (batch.RESUME, {"id": "x", "add_usd": 200})):
        assert gate.decide(tool, args) == ALLOW and isinstance(await gate.permission(tool, args), PermissionResultAllow)
    assert gate.decide(batch.START, start) == "ask" and gate.decide(batch.START, {**start, "ceiling_usd": 900}) == "ask"
    question = gate._rules[batch.START].describe(start)
    assert "500 items" in question and "Find it." in question and "$" not in question
    assert not gate.on_floor(batch.START, start), "a job the owner asked for can be let through without a question"
    b.stop_all()


async def test_items_can_come_from_a_kept_file_and_the_tools_say_what_happened(tmp_path):
    class Shelf:
        def get(self, i):
            return {"id": i} if i == "f1" else None

        def data(self, entry):
            return "﻿Alpha\nBeta\n\nGamma\n".encode()
    b, sent, *_ = rig(tmp_path, [reader()])
    b.shelf = Shelf()
    h = b.handlers()
    out = await h["batch_start"]({"title": "From a file", "items_file": "f1", "instruction": "Find it.", "columns": ["Role"]})
    assert "3 items. It runs" in out["content"][0]["text"] and "do not do the items yourself" in out["content"][0]["text"]
    job = b.jobs()[0]
    await finished(b, job["id"])
    assert "From a file: done; 3 of 3 done; $0.03 spent" in (await h["batch_list"]({}))["content"][0]["text"]
    capped = await h["batch_start"]({"title": "Capped", "items": ["A"], "instruction": "Find it.", "columns": ["Role"], "ceiling_usd": 2})
    assert "1 items, up to $2.00" in capped["content"][0]["text"], "a figure the owner named is held to and said"
    await finished(b, b.jobs()[-1]["id"])
    assert "Capped: done; 1 of 1 done; $0.01 of $2.00" in (await h["batch_list"]({}))["content"][0]["text"]
    assert (await h["batch_start"]({"title": "x", "items_file": "nope", "instruction": "y", "columns": ["A"]})).get("is_error")
    assert (await h["batch_stop"]({"id": job["id"]})).get("is_error"), "a finished job is not running"


async def test_stop_pauses_a_long_job_and_keeps_what_it_found(tmp_path):
    hold = asyncio.Event()
    b, _, _, _, _ = rig(tmp_path, [reader(gate=hold)])
    x = make(tmp_path)
    x.conv.batches = b
    job = b.start("Held", ["A", "B"], "Find it.", ["Role"], 1.0)
    await asyncio.sleep(0.05)
    await say(x, "stop")
    assert any("Paused the long job" in s for s in x.chat.sent) and b.get(job["id"])["state"] == "paused"
    assert not any("Nothing is running" in s for s in x.chat.sent)
