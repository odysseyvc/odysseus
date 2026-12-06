"""A routine may read a listed site in the signed-in browser, and only that, when its own instructions asked for it.

No model and no browser: the judge, the browser vendor and the social network are stand-ins."""
from __future__ import annotations

from types import SimpleNamespace

from odysseus import browser as browser_mod
from odysseus.apps import AppError
from odysseus.browser import BROWSE_TOOL, READ_ONLY, UNATTENDED_RUNS, Browser
from odysseus.gate import RoutineAuthority
from odysseus.journal import Journal
from odysseus.mcpapp import McpApp
from odysseus.tools import routine_tools

from test_browser import FakeBackend
from test_mcpapp import FakeX

ROUTINE = "Every morning, search X for founders in India announcing a new company and tell me who is worth a call."
SITES = {"posts.example": {"name": "Posts", "reads": "public posts", "acts": "posting and following", "act": True}}
READ = {"task": "Search for posts from this week by founders in India announcing a new company; list author, text and link.",
        "signed_in": True, "site": "posts.example", "mode": "read"}
YES = {"part": "yes", "rule": 0, "reaches": "no", "undo": "no", "how": "", "only": "yes"}


def text(out):
    return out["content"][0]["text"]


def world(tmp_path, answer=YES, **kw):
    journal = Journal(tmp_path / "j.jsonl")
    backend = FakeBackend(**kw)
    browser = Browser(backend, journal, task_usd=0.5, sites_file=tmp_path / "sites.json", wait_s=0.2, probe_every_s=0.05, rules=SITES)
    x = SimpleNamespace(journal=journal, backend=backend, browser=browser, judged=[], answer=answer, told=[])

    async def judge(said, rules, action, read, **more):
        x.judged.append(SimpleNamespace(said=said, action=action, read=read))
        return dict(x.answer) if isinstance(x.answer, dict) else x.answer

    async def tell(t):
        x.told.append(t)
    browser.begin(tell)         # a conversation left a way to reach the owner: an unattended run must not use it
    x.vouch = RoutineAuthority(journal, judge)
    x.vouch.begin(ROUTINE)
    x.browse = browser_mod.unattended(browser, journal, x.vouch)
    return x


async def test_a_routine_reads_a_listed_site_signed_in_when_its_instructions_asked_and_the_judge_sees_only_those(tmp_path):
    x = world(tmp_path)
    out = await x.browse(dict(READ))
    assert not out.get("is_error") and "Example Domain" in text(out)
    assert len(x.backend.signed) == 1 and READ_ONLY in x.backend.signed[0][0] and "posting and following" in x.backend.signed[0][0]
    assert [j.said for j in x.judged] == [[ROUTINE]] or ROUTINE in str(x.judged[0].said)
    assert "Read from Posts in the browser" in x.judged[0].action
    assert BROWSE_TOOL in routine_tools(False, browser=True) and BROWSE_TOOL not in routine_tools(False)


async def test_anything_but_a_signed_in_read_on_a_listed_site_never_starts_whatever_the_judge_says(tmp_path):
    x = world(tmp_path)
    for bad in ({**READ, "mode": "act"}, {**READ, "signed_in": False}, {**READ, "site": "elsewhere.example"}, {k: v for k, v in READ.items() if k != "site"}):
        out = await x.browse(bad)
        assert out["is_error"] and "Not started" in text(out)
    assert not x.backend.signed and not x.backend.runs and not x.judged


async def test_without_the_judges_two_yeses_or_without_a_judge_nothing_runs(tmp_path):
    for answer in ({**YES, "part": "no"}, {**YES, "only": "no"}, None, "nonsense"):
        x = world(tmp_path, answer)
        out = await x.browse(dict(READ))
        assert out["is_error"] and "nobody is here to approve" in text(out) and not x.backend.signed
    x = world(tmp_path)
    out = await browser_mod.unattended(x.browser, x.journal, None)(dict(READ))
    assert out["is_error"] and not x.backend.signed


async def test_a_run_gets_few_browser_reads_and_a_new_run_gets_them_again(tmp_path):
    x = world(tmp_path)
    for n in range(UNATTENDED_RUNS):
        assert not (await x.browse({**READ, "task": READ["task"] + f" Page {n}."})).get("is_error")
    out = await x.browse({**READ, "task": READ["task"] + " Once more."})
    assert out["is_error"] and "No more browser runs" in text(out) and len(x.backend.signed) == UNATTENDED_RUNS
    x.browser.unattended_left = UNATTENDED_RUNS          # what the runner does when a routine starts (routines.py)
    assert not (await x.browse({**READ, "task": READ["task"] + " Once more."})).get("is_error")


async def test_a_site_that_wants_a_sign_in_ends_the_run_at_once_and_the_owner_is_sent_no_link(tmp_path):
    x = world(tmp_path, states=["needs_sign_in"])
    out = await x.browse(dict(READ))
    assert out["is_error"] and "nobody is here to do it" in text(out) and "asks to be signed in to Posts" in text(out)
    assert x.told == [] and x.backend.probes == 0, "no link sent, nobody waited for"
    assert x.backend.stopped, "the browser is closed"


async def test_a_service_out_of_credit_says_where_else_the_same_can_be_read(tmp_path):
    class Broke(FakeX):
        async def call(self, name, arguments):
            raise AppError('X refused search_posts_recent: 402 Payment Required, "credits depleted"')
    journal = Journal(tmp_path / "j.jsonl")
    app = McpApp("x", Broke(), journal)
    h = app.handlers()
    await h["x_find"]({})
    out = await h["x_run"]({"tool": "search_posts_recent", "arguments": {"query": "new company"}})
    assert out["is_error"] and "credits depleted" in text(out) and "x.com" in text(out) and "signed_in=true" in text(out)
    assert app._elsewhere("X has no tool called that.") == "", "only for want of credit"
    assert McpApp("granola", FakeX(), journal)._elsewhere("402 Payment Required") == "", "only where a site is named"
    rule = browser_mod.load_rules()["x.com"]
    assert rule["name"] == "X" and rule["act"] is True


def test_a_site_is_found_in_a_task_only_as_a_whole_word_and_a_one_letter_name_never_by_its_name():
    rules = {"x.com": {"name": "X"}, "posts.example": {"name": "Posts"}}
    find = browser_mod.rule_for
    assert find(rules, "shop.example", "Open the next box and export the text.")[0] == ""
    assert find(rules, "", "Search x.com for the announcement.")[0] == "x.com" and find(rules, "mobile.x.com")[0] == "x.com"
    assert find(rules, "", "Read notx.com today.")[0] == "" and find(rules, "", "Look at X for it.")[0] == ""
    assert find(rules, "", "Read my Posts feed.")[0] == "posts.example" and find(rules, "", "Read the signposts.")[0] == ""


def test_a_long_task_for_a_listed_read_is_for_the_judge_and_a_long_number_is_not(tmp_path):
    from odysseus import browser as b
    from odysseus.gate import Gate
    from odysseus.taint import Taint
    t = Taint()
    t.add("something read from the accounts earlier today, long enough to count")
    from odysseus.journal import Journal
    g = Gate(Journal(tmp_path / "journal.jsonl"), 2.0)
    b.add_rules(g, taint=t, rules={"example.com": {"name": "Example", "reads": "posts", "runs_per_day": 5}})
    words = " ".join(f"word{chr(97 + i % 26)}{chr(97 + i // 26)}" for i in range(60))
    read = {"signed_in": True, "site": "example.com", "mode": "read"}
    assert not g.on_floor(b.BROWSE_TOOL, {**read, "task": words})
    assert g.on_floor(b.BROWSE_TOOL, {**read, "task": "look up 5550123456"})
