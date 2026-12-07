"""Reading a page by its address, and research in many steps: what comes back, what is said when it fails, and when
the owner is asked before anything leaves.

Everything here is made up. No test reaches the web.
"""
from __future__ import annotations

from types import SimpleNamespace as N

from odysseus import web
from odysseus.journal import Journal
from odysseus.web import Web


class Pages:
    """Stands in for the search company. It answers for the pages it is given and can fail on some."""

    def __init__(self, pages=None, statuses=None, fail=None, run=None):
        self.pages, self.statuses, self.fail, self.calls = pages or {}, statuses or {}, fail, []
        self.agent = N(runs=N(create=self._create, poll_until_finished=self._poll))
        self.run, self.asked = run, []

    def get_contents(self, urls, **more):
        self.calls.append((list(urls), more))
        if self.fail:
            raise self.fail
        return N(results=[N(url=u, title=f"Title of {u[-1]}", text=self.pages[u]) for u in urls if u in self.pages],
                 statuses=[N(id=u, status=self.statuses.get(u, "success")) for u in urls], cost_dollars=N(total=0.002))

    def _create(self, **asked):
        self.asked.append(asked)
        if isinstance(self.run, Exception):
            raise self.run
        return N(id="run-1")

    def _poll(self, run_id, **more):
        self.waited = more
        return self.run.pop(0) if isinstance(self.run, list) else self.run


class Seen:
    def __init__(self):
        self.sources, self.texts = [], []

    def saw(self, what):
        self.sources.append(what)

    def add(self, text, what=""):
        self.texts.append(text)


def text_of(got):
    return got["content"][0]["text"]


def made(tmp_path, exa):
    journal, seen = Journal(tmp_path / "j.jsonl"), Seen()
    return Web(exa, journal, seen), journal, seen


A, B, C = "https://a.example/pricing", "https://b.example/team", "https://c.example/private"


async def test_pages_are_read_and_a_page_that_failed_is_named(tmp_path):
    exa = Pages({A: "Seats cost 12 a month.", B: "Founded by two people."}, {C: "error"})
    w, journal, seen = made(tmp_path, exa)
    got = await w.read({"urls": [A, B, C]})
    t = text_of(got)
    assert not got.get("is_error") and t.startswith(web.NOTE) and "2 of 3 pages read" in t
    assert "Seats cost 12 a month." in t and "Founded by two people." in t
    assert f"--- {C}\nThis page could not be read (error)" in t, "a page that failed is said to have failed"
    assert exa.calls == [([A, B, C], {"text": {"max_characters": web.READ_CHARS}})], "nothing is asked for beyond the text"
    assert seen.sources == ["a web page"] and seen.texts == [], "what was read is recorded as other people's text, and a public page is not a detail of the owner's"
    rec = [r for r in journal.read() if r.get("name") == "web_read"][0]
    assert rec["ok"] and rec["pages"] == 3 and rec["read"] == 2 and rec["cost_usd"] == 0.002
    assert "Seats" not in str(rec) and "a.example" not in str(rec), "the journal holds counts, never contents or addresses"


async def test_only_web_addresses_are_fetched_and_at_most_five(tmp_path):
    assert web.addresses({"urls": ["file:///etc/passwd", "javascript:x", A, A, " " + B]}) == [A, B]
    assert len(web.addresses({"urls": [f"https://a.example/{i}" for i in range(9)]})) == web.READ_MOST
    assert web.addresses({"url": A}) == [A] and web.addresses({}) == []
    w, _, _ = made(tmp_path, Pages())
    got = await w.read({"urls": ["ftp://x.example/a"]})
    assert got["is_error"] and "needs `urls`" in text_of(got)


async def test_a_long_page_is_cut_and_said_to_be(tmp_path):
    w, _, _ = made(tmp_path, Pages({A: "x" * web.READ_CHARS}))
    assert "the page is longer" in text_of(await w.read({"urls": [A]}))


async def test_a_past_date_is_passed_on_and_its_refusal_is_said_plainly(tmp_path):
    exa = Pages({A: "Seats cost 9 a month."})
    w, _, _ = made(tmp_path, exa)
    t = text_of(await w.read({"urls": [A], "as_of": "2025-03-01"}))
    assert exa.calls[0][1]["snapshot_as_of"] == "2025-03-01T23:59:59Z" and "As it was on or before 2025-03-01." in t
    exa = Pages(fail=ValueError("Request failed with status code 403: not in this plan"))
    w, journal, seen = made(tmp_path, exa)
    got = await w.read({"urls": [A], "as_of": "2025-03-01"})
    assert got["is_error"] and "not switched on" in text_of(got) and "403" not in text_of(got)
    assert not seen.sources, "nothing was read, so nothing is recorded as read"
    got = await w.read({"urls": [A]})
    assert got["is_error"] and "could not be fetched (ValueError)" in text_of(got)
    assert [r["ok"] for r in journal.read() if r.get("name") == "web_read"] == [True, False, False]


def finished(status="completed", stop="schema_satisfied", text="| Name | Address |", cites=("https://a.example/1", "https://b.example/2"), cost=0.11):
    return N(status=status, stop_reason=stop, cost_dollars=N(total=cost),
             output=N(text=text, grounding=[N(citations=[N(url=u) for u in cites])]))


async def test_research_returns_the_answer_the_pages_it_rests_on_and_its_cost(tmp_path):
    exa = Pages(run=finished())
    w, journal, seen = made(tmp_path, exa)
    got = await w.research({"question": "Find three made-up companies of a kind and give the address of each."})
    t = text_of(got)
    assert not got.get("is_error") and "| Name | Address |" in t and "Pages it rests on:\n- https://a.example/1\n- https://b.example/2" in t
    assert exa.asked[0]["budget"] == {"maxCostDollars": 1.0} and exa.asked[0]["effort"] == "auto", "every run has a ceiling in dollars"
    assert seen.sources == ["research on the web"]
    rec = [r for r in journal.read() if r.get("name") == "research"][0]
    assert rec["ok"] and rec["cost_usd"] == 0.11 and rec["status"] == "completed" and "made-up" not in str(rec)


async def test_research_that_stopped_short_or_failed_says_so(tmp_path):
    w, _, _ = made(tmp_path, Pages(run=finished(stop="budget_reached")))
    assert web.BUDGET_STOP in text_of(await w.research({"question": "Find every made-up company of a kind there is."}))
    w, _, _ = made(tmp_path, Pages(run=finished(cites=())))
    assert "It named no pages for this." in text_of(await w.research({"question": "Find every made-up company of a kind there is."}))
    w, journal, seen = made(tmp_path, Pages(run=finished(status="failed")))
    got = await w.research({"question": "Find every made-up company of a kind there is."})
    assert got["is_error"] and "ended as failed" in text_of(got) and not seen.sources
    w, _, _ = made(tmp_path, Pages(run=RuntimeError("no")))
    got = await w.research({"question": "Find every made-up company of a kind there is."})
    assert got["is_error"] and "did not finish (RuntimeError)" in text_of(got)
    got = await w.research({"question": "too short"})
    assert got["is_error"] and "needs `question`" in text_of(got)


def test_the_ceiling_of_a_research_run_is_never_below_what_the_service_accepts(tmp_path):
    assert Web(Pages(), Journal(tmp_path / "j.jsonl"), research_usd=0.1)._usd == 1.0


LIST = "Find ten made-up companies in each of two fields, ranked, with the founder and the stage of each."


async def test_the_depth_asked_for_in_a_word_is_the_ceiling_in_dollars(tmp_path):
    exa = Pages(run=finished())
    w, journal, _ = made(tmp_path, exa)
    for depth in ("quick", "normal", "thorough", None):
        got = await w.research({"question": LIST, **({"depth": depth} if depth else {})})
        assert not got.get("is_error"), depth
    quick, normal, thorough, unsaid = exa.asked
    assert quick == {"query": LIST, "effort": "medium"}, "a fixed effort has a flat price and takes no ceiling"
    assert normal["budget"] == unsaid["budget"] == {"maxCostDollars": 1.0} and normal["effort"] == "auto"
    assert thorough["budget"] == {"maxCostDollars": 3.0} and thorough["effort"] == "auto"
    assert exa.waited["timeout_ms"] == web.RESEARCH_TIMEOUT_S * 1000, "the last, a normal run, is waited for as long as before"
    recs = [r for r in journal.read() if r.get("name") == "research"]
    assert [(r["depth"], r["ceiling_usd"]) for r in recs] == [("quick", 0.1), ("normal", 1.0), ("thorough", 3.0), ("normal", 1.0)]
    assert all(r["cost_usd"] == 0.11 for r in recs), "what is written down is what the run cost, not what it might have"
    got = await w.research({"question": LIST, "depth": "bottomless"})
    assert got["is_error"] and "quick, normal, thorough" in text_of(got) and len(exa.asked) == 4
    about, shape = web.SCHEMAS["research"]
    assert shape["properties"]["depth"]["enum"] == ["quick", "normal", "thorough"] and "complete, ranked or exhaustive" in about
    assert "$" not in about and "costs" not in about, "the depth is a choice of effort; the model is not told what a run costs or to spare it"


async def test_with_a_day_limit_set_thorough_is_refused_when_the_day_cannot_cover_it_and_the_refusal_says_so(tmp_path):
    left = [2.50]           # what is left of a day the owner has set a figure for; with none set, see the next test
    exa = Pages(run=finished())
    journal = Journal(tmp_path / "j.jsonl")
    w = Web(exa, journal, Seen(), room=lambda: left[0])
    got = await w.research({"question": LIST, "depth": "thorough"})
    t = text_of(got)
    assert got["is_error"] and not exa.asked, "nothing is sent that the day cannot pay for"
    assert "a thorough run may cost $3.00 and today has $2.50 left" in t and 'Depth "normal" is covered' in t and "raise today's limit" in t
    assert not (await w.research({"question": LIST})).get("is_error") and exa.asked[0]["budget"] == {"maxCostDollars": 1.0}
    left[0] = 0.05
    got = await w.research({"question": LIST, "depth": "quick"})
    assert got["is_error"] and "Tell the owner what could not be done" in text_of(got) and len(exa.asked) == 1
    assert [r.get("error") for r in journal.read() if r.get("name") == "research"] == ["allowance", None, "allowance"]
    assert not any(r.get("cost_usd") for r in journal.read() if r.get("error")), "a run that was refused cost nothing and is counted as nothing"


async def test_with_no_limit_set_no_research_run_is_refused_however_much_the_task_has_spent_on_it(tmp_path):
    from odysseus.config import NO_LIMIT
    exa, journal = Pages(run=finished(cost=3.0)), Journal(tmp_path / "j.jsonl")
    for w in (Web(exa, journal, Seen()), Web(exa, journal, Seen(), room=lambda: NO_LIMIT - 250.0)):     # as assembled: what is left of a day with no figure
        for depth in ("normal", "thorough", "thorough", "thorough", "quick"):
            got = await w.research({"question": f"{LIST} For {depth} depth.", "depth": depth})
            assert not got.get("is_error") and "Not run" not in text_of(got), "a task once had four dollars for research; thorough is never refused now"
    assert len(exa.asked) == 10 and exa.asked[1]["budget"] == {"maxCostDollars": 3.0}, "the search company is still given the figure for the depth"
    recs = [r for r in journal.read() if r.get("name") == "research"]
    assert all(r["ok"] and r["cost_usd"] == 3.0 for r in recs) and len(recs) == 10, "and every run's cost is still written down"


async def test_a_run_that_ends_on_its_budget_says_so_in_fixed_words_and_may_be_run_again_deeper(tmp_path):
    exa = Pages(run=[finished(stop="budget_reached", cost=0.68), finished(stop="budget_reached", cost=2.1), finished()])
    journal = Journal(tmp_path / "j.jsonl")
    w = Web(exa, journal, Seen())
    first = text_of(await w.research({"question": LIST}))
    assert web.BUDGET_STOP + web.STOP_AGAIN.format(deeper="thorough") in first, "the stop and what may follow, in fixed words"
    assert "once" not in web.STOP_AGAIN and "Do not" not in web.STOP_AGAIN + web.STOP_REPORT, "nothing here counts how often it is run again"
    second = await w.research({"question": LIST, "depth": "thorough"})
    assert not second.get("is_error") and web.BUDGET_STOP + web.STOP_REPORT in text_of(second), "the deepest run ended the same way: report what is missing"
    third = await w.research({"question": LIST, "depth": "thorough"})
    assert not third.get("is_error") and len(exa.asked) == 3, "a further run is not refused here; the guard on repeated calls is what ends a loop"
    recs = [r for r in journal.read() if r.get("name") == "research"]
    assert [r.get("stop") for r in recs[:2]] == ["budget_reached"] * 2 and [r.get("cost_usd") for r in recs] == [0.68, 2.1, 0.11]


async def test_with_a_day_limit_set_a_budget_stop_offers_no_deeper_run_that_the_day_cannot_cover(tmp_path):
    w = Web(Pages(run=finished(stop="budget_reached", cost=0.7)), Journal(tmp_path / "j.jsonl"), Seen(), room=lambda: 1.5)
    t = text_of(await w.research({"question": LIST}))
    assert web.BUDGET_STOP + web.STOP_REPORT in t and "run it again" not in t


async def test_a_run_not_waited_out_is_stopped_and_what_it_cost_is_written_down(tmp_path):
    exa = Pages(run=RuntimeError("no"))
    exa._create = None
    exa.agent.runs.create = lambda **asked: N(id="run-9")
    exa.agent.runs.poll_until_finished = lambda run_id, **more: (_ for _ in ()).throw(TimeoutError("slow"))
    stopped = []
    exa.agent.runs.cancel = lambda run_id: stopped.append(run_id) or N(cost_dollars=N(total=0.4))
    journal = Journal(tmp_path / "j.jsonl")
    w = Web(exa, journal, Seen())
    got = await w.research({"question": LIST})
    assert got["is_error"] and stopped == ["run-9"]
    rec = [r for r in journal.read() if r.get("name") == "research"][0]
    assert not rec["ok"] and rec["cost_usd"] == 0.4, "the ledger counts a run that was paid for and gave nothing"


def test_an_address_the_owner_could_have_given_leaves_unasked_and_one_carrying_their_details_is_asked_about(tmp_path):
    from odysseus.tools import make_gate
    gate = make_gate(Journal(tmp_path / "j.jsonl"), taint_file=tmp_path / "t.bin")
    assert gate.decide(web.READ_TOOL, {"urls": [A, B]}) == "allow"
    assert gate.decide(web.RESEARCH_TOOL, {"question": "Which seed funds in northern Europe led first rounds in climate hardware this year?"}) == "allow"
    gate.taint.add("The registration of the company is 4188392077 and the meeting is on Thursday.")
    assert gate.decide(web.READ_TOOL, {"urls": [A]}) == "allow", "having read mail does not stop a page being opened"
    assert gate.decide(web.READ_TOOL, {"urls": ["https://a.example/find?reg=4188392077"]}) == "ask"
    assert gate.decide(web.RESEARCH_TOOL, {"question": "Find the company with registration 4188392077 and list its directors."}) == "ask"


async def test_pages_a_search_found_are_opened_unasked_and_a_page_behind_a_link_from_the_accounts_is_kept_as_theirs(tmp_path):
    from odysseus.tools import make_gate
    gate = make_gate(Journal(tmp_path / "j.jsonl"), taint_file=tmp_path / "t.bin")
    gate.taint.add("Minutes of the planning call, kept in the shared folder.")                 # something was read from the accounts
    found = "https://news.example/top-10-cars-of-2025-12538568.html"
    listing = f"Top 10 cars of the year, with monthly figures. Source: {found} and five other pages of sales figures."
    w = Web(Pages({found: "The saloon sold 438714 units and returned to the top."}, run=finished(text=listing)), Journal(tmp_path / "w.jsonl"), gate.taint)
    assert not (await w.research({"question": "Which ten cars sold most last year?"})).get("is_error")
    assert gate.decide(web.READ_TOOL, {"urls": [found]}) == "allow", "a page the research itself found is not a detail of the owner's"
    await w.read({"urls": [found]})
    assert gate.taint.leaked("438714 units") == [], "nor is what a public page said"
    assert {"research on the web", "a web page"} <= gate.taint.sources, "both are still on record as other people's text"

    gate.taint.add("The draft is at https://docs.example/d/q7x2m9k4w8 and nobody else has the link.", "your mail")
    private = "https://docs.example/d/q7x2m9k4w8"
    w2 = Web(Pages({private: "Offer: 4188392077 shares at the price agreed on Thursday."}), Journal(tmp_path / "w2.jsonl"), gate.taint)
    await w2.read({"urls": [private]})
    assert gate.taint.leaked("registration 4188392077"), "what stood behind a link from their mail is recognised later"

    assert gate.decide(web.READ_TOOL, {"urls": [found + "?also=4188392077"]}) == "ask", "the same address with a detail of theirs added is not the address that was found"
    assert gate.decide(web.READ_TOOL, {"urls": ["https://other.example/item-88213377.html"]}) == "ask", "an address nobody handed back, with a long number nobody typed, is asked about as before"
    assert gate.decide(web.READ_TOOL, {"urls": [found + "/"]}) == "allow", "a trailing slash is the same address"


def test_both_tools_are_offered_with_the_rest_and_known_to_the_parts_that_list_tools():
    from odysseus import agent, resume
    from odysseus.conversation import STEPS
    assert {"web_read", "research"} <= set(web.SCHEMAS) and {"web_read", "research"} <= set(resume.READS)
    assert web.READ_TOOL in agent.HELPER_TOOLS and web.RESEARCH_TOOL not in agent.HELPER_TOOLS, "a helper may read a page and may not start a paid run"
    assert any(name == "web_read" for name, _ in STEPS) and any(name == "research" for name, _ in STEPS)


# --- many searches at once -------------------------------------------------------------------------------------------

class Searches:
    """A search service that answers each query with two pages, refuses some as too many at once, and records what it was sent."""
    def __init__(self, refuse_first=0, broken=()):
        self.sent, self.refuse, self.broken = [], refuse_first, set(broken)

    def search(self, query, **kw):
        self.sent.append((query, kw))
        if query in self.broken:
            raise RuntimeError("the line dropped")
        if self.refuse > 0:
            self.refuse -= 1
            raise ValueError("Request failed with status code 429: too many")
        slug = query.split()[0].lower()
        return N(results=[N(url=f"https://{slug}.example/1", title=f"About {query}", published_date="2030-01-02T00:00:00Z", highlights=["x" * 3000]),
                          N(url="https://shared.example/all", title="Everything", published_date=None, highlights=["shared words"])],
                 cost_dollars=N(total=0.007))


async def test_many_searches_run_at_once_and_come_back_together_with_every_page_listed_once(tmp_path):
    exa = Searches()
    w, journal, seen = made(tmp_path, exa)
    w._per_s = 0
    got = text_of(await w.search_many({"searches": [{"query": "Alder batteries", "objective": "who runs it"}, {"query": "Birch reactors", "objective": "funding"},
                                                    "Cedar robots", {"query": "Alder batteries", "objective": "again"}], "results_each": 3}))
    assert got.startswith(web.NOTE) and "3 searches run at once" in got and "3 answered; 4 pages, each listed once." in got, "a query asked twice is one search"
    assert "## 1. Alder batteries" in got and "## 3. Cedar robots" in got and "- About Birch reactors (2030-01-02)\n  https://birch.example/1" in got
    assert got.count("shared words") == 1 and "https://shared.example/all (already listed under search 1)" in got
    assert sorted(q for q, _ in exa.sent) == ["Alder batteries", "Birch reactors", "Cedar robots"]
    kw = dict(exa.sent)["Alder batteries"]
    assert kw["num_results"] == 3 and kw["objective"] == "who runs it" and kw["contents"] == {"highlights": {"max_characters": web.MANY_EXCERPT[1]}}
    assert "objective" not in dict(exa.sent)["Cedar robots"]
    assert "x" * (web.MANY_EXCERPT[1] + 1) not in got, "an excerpt is cut to its share"
    line = [e for e in __import__("json").loads("[" + ",".join((tmp_path / "j.jsonl").read_text(encoding="utf-8").splitlines()) + "]") if e.get("name") == "web_search_many"][0]
    assert (line["searches"], line["answered"], line["failed"], line["pages"], line["cost_usd"]) == (3, 3, 0, 4, 0.021)
    assert seen.sources == ["web search results"], "what came back is recorded as other people's text"


async def test_a_search_refused_as_too_many_at_once_is_sent_again_and_one_that_fails_is_named(tmp_path):
    exa = Searches(refuse_first=2, broken={"Birch reactors"})
    w, _, _ = made(tmp_path, exa)
    w._per_s = 0
    got = text_of(await w.search_many({"searches": ["Alder batteries", "Birch reactors", "Cedar robots"]}))
    assert "2 answered, 1 did not" in got and "These searches did not answer and may be run again:\n2. Birch reactors (RuntimeError)" in got
    assert "## 1. Alder batteries" in got and "## 3. Cedar robots" in got

    none = await Web(Searches(broken={"Alder batteries"}), Journal(tmp_path / "k.jsonl")).search_many({"searches": ["Alder batteries"]})
    assert none.get("is_error") and "None of the searches answered" in text_of(none)
    assert (await w.search_many({"searches": []})).get("is_error")


async def test_sixty_searches_share_the_answer_evenly_and_the_last_is_not_cut_off(tmp_path):
    exa = Searches()
    w, _, _ = made(tmp_path, exa)
    w._per_s = 0
    got = text_of(await w.search_many({"searches": [f"Topic{n} overview" for n in range(80)], "results_each": 50}))
    assert len(exa.sent) == web.MANY_MOST == 60 and exa.sent[0][1]["num_results"] == web.MANY_EACH_MOST, "sixty searches and ten pages each at most"
    assert "## 60. Topic59 overview" in got and "https://topic59.example/1" in got and len(got) < web.MANY_TEXT * 5 // 4


def test_many_searches_are_one_decision_on_everything_they_send_and_the_tool_is_offered(tmp_path):
    from odysseus import resume
    from odysseus.conversation import STEPS
    from odysseus.tools import make_gate
    gate = make_gate(Journal(tmp_path / "j.jsonl"), taint_file=tmp_path / "t.bin")
    wide = {"searches": [{"query": "seed funds in northern Europe", "objective": "climate hardware"}, {"query": "first rounds this year", "objective": "who led"}]}
    assert gate.decide(web.MANY_TOOL, wide) == "allow"
    gate.taint.add("The registration of the company is 4188392077 and the meeting is on Thursday.")
    assert gate.decide(web.MANY_TOOL, wide) == "allow"
    assert gate.decide(web.MANY_TOOL, {"searches": wide["searches"] + [{"query": "directors of the company", "objective": "registration 4188392077"}]}) == "ask", \
        "one search among many that carries a detail from the accounts puts the call to the owner"
    assert "web_search_many" in web.SCHEMAS and "web_search_many" in resume.READS and any(name == "web_search_many" for name, _ in STEPS)
    assert "SLOW" in web.SCHEMAS["research"][0] and "web_search_many" in web.SCHEMAS["research"][0]
