"""A kept HTML file published at a link, replaced in place, and taken down.

No port is opened: the door is handed requests directly, as its own handler would be. These tests cover when the owner
is asked and what they are shown, what the link is, how a page is served and what it is forbidden, that a name that is
not published answers exactly as any unknown path does, and that everything else behind the door answers as before.
"""
from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace

from claude_agent_sdk import PermissionResultAllow

from odysseus import pages_out as mod
from odysseus import tools as tools_mod
from odysseus.door import DONE, NOT_WAITING, Door
from odysseus.files import Shelf
from odysseus.gate import _key
from odysseus.journal import Journal
from odysseus.memory import MemoryStore
from odysseus.pages_out import HEADERS, LIST, PUBLISH, REMOVE, UPDATE, Published
from odysseus.shortlink import Links
from odysseus.tools import make_gate, make_tool_server

from test_slice import FakeSpec

BASE = "https://assistant.example"
HOSTS = ["corvid.example", "lumen.example", "tessera.example", "harrow.example", "quill.example", "sixth.example"]
PAGE = ("<!doctype html><meta charset=utf-8><title>Companies</title><style>td{padding:4px}</style><table>"
        + "".join(f"<tr><td><a href='https://{h}/about'>{h}</a></td></tr>" for h in HOSTS)
        + "<tr><td><a href='https://corvid.example/pricing'>pricing</a></td></tr><tr><td><a href='#top'>top</a></td></tr></table>"
        "<script>document.title='Companies'</script>").encode()
RANKED = b"<!doctype html><title>Companies</title><p>Ranked by fit now.</p><a href='https://corvid.example/'>Corvid</a>"


def rig(tmp_path, base=BASE):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf = Shelf(tmp_path / "files")
    clock = SimpleNamespace(t=datetime(2031, 3, 4, 9, 15))
    gate = make_gate(journal, auto_small=True)       # the owner chose to be asked less: publishing asks all the same
    pub = Published(tmp_path / "pages_out", journal, shelf, base, now=lambda: clock.t)
    pub.add_rules(gate)
    door = Door()
    pub.open(door)
    h = pub.handlers()
    run = {n: gate.guarded(full, h[n]) for n, full in mod.GUARDED.items()} | {"page_list": h["page_list"]}
    asked = []

    async def asker(approval):
        asked.append(approval.text)
        gate.resolve(approval.id, True)
    gate.set_asker(asker)
    entry = shelf.add(PAGE, "companies.html", "text/html", source="code")
    return SimpleNamespace(journal=journal, shelf=shelf, gate=gate, pub=pub, door=door, run=run, asked=asked, entry=entry, clock=clock, dir=tmp_path)


def text(out):
    return out["content"][0]["text"]


async def get(door, path, method="GET", **query):
    return await door._handle(SimpleNamespace(method=method, path=path, query=query))


def shape(response):
    return response.status, response.body, dict(response.headers)


async def publish(x, title="Storage companies", entry=None):
    args = {"file": (entry or x.entry)["id"], "title": title}
    assert isinstance(await x.gate.permission(PUBLISH, args), PermissionResultAllow)
    out = await x.run["page_publish"](args)
    assert not out.get("is_error"), text(out)
    return re.search(r"^link: (\S+)$", text(out), re.M).group(1)


def name_of(link):
    return link.rsplit("/", 1)[1]


async def test_publishing_asks_and_the_question_names_the_title_the_file_where_it_came_from_and_where_its_links_go(tmp_path):
    x = rig(tmp_path)
    args = {"file": x.entry["id"], "title": "Storage companies"}
    assert (await x.run["page_publish"](args))["is_error"], "not approved yet: the second lock holds"
    assert x.pub._read() == [] and not x.asked
    assert isinstance(await x.gate.permission(PUBLISH, args), PermissionResultAllow)
    q = x.asked[0]
    assert q.startswith("Publish this page at a link?") and "Title: Storage companies" in q
    assert "File: companies.html (1 KB)" in q and "Where it came from: I made it with code" in q
    assert "Links in the page: 7, to corvid.example, lumen.example, tessera.example, harrow.example, quill.example, and 1 more" in q
    assert "sixth.example" not in q, "the first five hosts, each once"
    assert q.endswith("Anyone who has the link can read it. It is not listed anywhere, and you can take it down by asking.")
    assert "—" not in q and "–" not in q and " - " not in q
    out = text(await x.run["page_publish"](args))
    link = re.search(r"^link: (\S+)$", out, re.M).group(1)
    name = name_of(link)
    assert link == f"{BASE}/p/{name}" and re.fullmatch(r"[A-Za-z0-9_-]{22,}", name)
    assert f"short name: {name[:6]}" in out and "exactly as it is" in out
    assert (await x.run["page_publish"](args))["is_error"], "one approval, one page"
    assert len(x.pub._read()) == 1


async def test_the_journal_has_the_short_name_and_never_the_whole_one(tmp_path):
    x = rig(tmp_path)
    name = name_of(await publish(x))
    rows = [r for r in x.journal.read() if r["kind"] == "page"]
    assert rows == [{"ts": rows[0]["ts"], "kind": "page", "action": "publish", "page": name[:6], "bytes": len(PAGE), "file": x.entry["id"], "source": "code"}]
    new = x.shelf.add(RANKED, "ranked.html", "text/html", source="code")
    args = {"page": name[:6], "file": new["id"]}
    await x.gate.permission(UPDATE, args)
    await x.run["page_update"](args)
    await x.run["page_remove"]({"page": name[:6]})
    assert [(r["action"], r["page"]) for r in x.journal.read() if r["kind"] == "page"] == [("publish", name[:6]), ("update", name[:6]), ("remove", name[:6])]
    assert name not in (tmp_path / "journal.jsonl").read_text(encoding="utf-8")


async def test_a_page_is_served_as_it_was_kept_with_every_header_that_makes_it_inert(tmp_path):
    x = rig(tmp_path)
    link = await publish(x)
    r = await get(x.door, "/p/" + name_of(link))
    assert r.status == 200 and r.body == PAGE
    assert r.headers["Content-Type"] == "text/html; charset=utf-8"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert r.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Content-Security-Policy"] == (
        "sandbox allow-scripts allow-popups; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
        "font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
    assert "allow-same-origin" not in r.headers["Content-Security-Policy"] and set(HEADERS) <= set(r.headers)
    x.shelf.remove(x.entry["id"])
    assert (await get(x.door, "/p/" + name_of(link))).body == PAGE, "the page is a copy: removing the kept file does not change it"


async def test_a_name_that_is_not_published_and_a_page_taken_down_answer_exactly_as_an_unknown_path_does(tmp_path):
    x = rig(tmp_path)
    name = name_of(await publish(x))
    unknown = shape(await get(x.door, "/nothing-here"))
    assert unknown[0] == 404 and not unknown[1]
    other = ("A" if name[0] != "A" else "B") + name[1:]
    for path in ("/p/" + other, "/p/", "/p", "/p/" + name[:6], "/p/" + name + "/", "/p/" + name + "x", "/p/../index.json", "/p/index"):
        assert shape(await get(x.door, path)) == unknown, path
    for method in ("POST", "PUT", "DELETE", "HEAD", "OPTIONS"):
        assert shape(await get(x.door, "/p/" + name, method=method)) == unknown, method
    assert (await get(x.door, "/p/" + name)).status == 200
    before = len(x.asked)
    out = await x.run["page_remove"]({"page": name[:6]})
    assert not out.get("is_error") and "taken down" in text(out) and len(x.asked) == before, "taking down only withdraws: nobody is asked"
    assert shape(await get(x.door, "/p/" + name)) == unknown
    assert x.pub._read() == [] and not list((tmp_path / "pages_out").glob("*.html"))
    assert (await x.run["page_remove"]({"page": name[:6]}))["is_error"]


async def test_a_page_whose_file_cannot_be_read_answers_as_an_unknown_path_too(tmp_path):
    x = rig(tmp_path)
    name = name_of(await publish(x))
    x.pub._file(name).unlink()
    assert shape(await get(x.door, "/p/" + name)) == shape(await get(x.door, "/nothing-here"))


async def test_an_update_asks_keeps_the_link_and_changes_what_it_shows(tmp_path):
    x = rig(tmp_path)
    link = await publish(x)
    name = name_of(link)
    new = x.shelf.add(RANKED, "ranked.html", "text/html", source="chat", origin="a file from Priya")
    args = {"page": name[:6], "file": new["id"]}
    assert (await x.run["page_update"](args))["is_error"] and (await get(x.door, "/p/" + name)).body == PAGE, "not approved: unchanged"
    x.clock.t = datetime(2031, 3, 5, 18, 40)
    assert isinstance(await x.gate.permission(UPDATE, args), PermissionResultAllow)
    q = x.asked[-1]
    assert q.startswith("Replace this published page with a new version? Its link stays the same.")
    assert "Page: Storage companies" in q and "Last changed: 2031-03-04 09:15" in q
    assert "New file: ranked.html (1 KB)" in q and "Where it came from: a file from Priya" in q and "Links in the page: 1, to corvid.example" in q
    assert "Anyone who has the link can read it." in q and name not in q
    out = text(await x.run["page_update"](args))
    assert f"link: {link}" in out and "same link" in out
    assert (await get(x.door, "/p/" + name)).body == RANKED
    listed = text(await x.run["page_list"]({}))
    assert f"[{name[:6]}] Storage companies" in listed and f"link: {link}" in listed and "last changed 2031-03-05 18:40, 1 KB" in listed
    assert len(x.pub._read()) == 1 and len(list((tmp_path / "pages_out").glob("*.html"))) == 1


async def test_what_is_not_one_html_file_of_a_fit_size_is_refused_before_the_owner_is_asked(tmp_path, monkeypatch):
    x = rig(tmp_path)
    pdf = x.shelf.add(b"%PDF-1.4 a deck", "deck.pdf", "application/pdf")
    big = x.shelf.add(b"<html>" + b"x" * mod.MOST, "big.html", "text/html")
    latin = x.shelf.add("<p>caf\xe9</p>".encode("latin-1"), "old.html", "text/html")
    record = x.shelf.add(None, "page.html", "text/html", size=10, handle="chat-handle-1")
    for entry, why in ((pdf, "not an HTML file"), (big, "largest page"), (latin, "UTF-8"), (record, "record only"), ({"id": "nope00"}, "files_find")):
        args = {"file": entry["id"], "title": "A page"}
        assert not isinstance(await x.gate.permission(PUBLISH, args), PermissionResultAllow), why
        x.gate._grants.append(_key(PUBLISH, args))      # even with an approval in hand, the tool itself refuses
        out = await x.run["page_publish"](args)
        assert out["is_error"] and why in text(out), text(out)
    assert not isinstance(await x.gate.permission(PUBLISH, {"file": x.entry["id"], "title": " "}), PermissionResultAllow)
    assert not x.asked and x.pub._read() == []
    named = x.shelf.add(b"<p>named by its ending</p>", "notes.HTML", "application/octet-stream")
    assert await publish(x, entry=named)


async def test_a_page_is_named_by_its_short_name_and_never_by_its_link(tmp_path):
    x = rig(tmp_path)
    link = await publish(x)
    for said in (link, name_of(link), "Storage companies", "zzzzzz", ""):
        out = await x.run["page_remove"]({"page": said})
        assert out["is_error"] and ("short name" in text(out))
        assert not isinstance(await x.gate.permission(UPDATE, {"page": said, "file": x.entry["id"]}), PermissionResultAllow)
    assert len(x.asked) == 1 and len(x.pub._read()) == 1
    assert name_of(link) not in (tmp_path / "journal.jsonl").read_text(encoding="utf-8")


async def test_the_fifty_first_page_is_refused_with_what_to_do_about_it(tmp_path):
    x = rig(tmp_path)
    links = {await publish(x, title=f"Page {n}") for n in range(mod.MOST_PAGES)}
    assert len(links) == 50 and len({name_of(l)[:6] for l in links}) == 50
    args = {"file": x.entry["id"], "title": "One too many"}
    asked = len(x.asked)
    denied = await x.gate.permission(PUBLISH, args)
    assert not isinstance(denied, PermissionResultAllow) and "Ask the owner which page to remove" in denied.message and len(x.asked) == asked
    await x.run["page_remove"]({"page": name_of(sorted(links)[0])[:6]})
    assert await publish(x, title="Now there is room")


async def test_what_is_published_is_still_there_after_a_restart(tmp_path):
    x = rig(tmp_path)
    link = await publish(x)
    again = Published(tmp_path / "pages_out", x.journal, x.shelf, BASE)
    door = Door()
    again.open(door)
    assert (await get(door, "/p/" + name_of(link))).body == PAGE
    assert link in text(await again.handlers()["page_list"]({}))
    assert not (tmp_path / "pages_out" / "index.tmp").exists() and not list((tmp_path / "pages_out").glob("*.tmp"))


async def test_two_peoples_pages_share_the_prefix_and_closing_one_stops_only_theirs(tmp_path):
    x, y = rig(tmp_path / "x"), rig(tmp_path / "y")
    off = y.pub.open(x.door)
    mine, theirs = name_of(await publish(x)), name_of(await publish(y, title="Theirs"))
    assert (await get(x.door, "/p/" + mine)).status == 200 and (await get(x.door, "/p/" + theirs)).status == 200
    off()
    off()
    assert (await get(x.door, "/p/" + mine)).status == 200 and (await get(x.door, "/p/" + theirs)).status == 404


async def test_with_no_public_address_and_in_an_unattended_run_there_are_no_such_tools(tmp_path, monkeypatch):
    x = rig(tmp_path)
    assert {PUBLISH, UPDATE}.isdisjoint(x.gate.always_allowed()) and {REMOVE, LIST} <= set(x.gate.always_allowed())
    monkeypatch.setattr(tools_mod, "create_sdk_mcp_server", lambda name, tools: [t.name for t in tools])
    memory = MemoryStore(tmp_path / "memory")
    names = {"page_publish", "page_update", "page_remove", "page_list"}
    assert names <= set(make_tool_server(FakeSpec(), x.journal, memory, gate=x.gate, pages_out=x.pub))
    assert names.isdisjoint(make_tool_server(FakeSpec(), x.journal, memory, read_only=True, pages_out=x.pub))
    assert names.isdisjoint(make_tool_server(FakeSpec(), x.journal, memory, gate=x.gate))
    assert names.isdisjoint(make_tool_server(FakeSpec(), x.journal, memory, pages_out=x.pub)), "without a gate nothing could ask the owner"
    nowhere = rig(tmp_path / "nowhere", base="")
    assert not nowhere.pub.offered and nowhere.door._under == []
    assert names.isdisjoint(make_tool_server(FakeSpec(), nowhere.journal, memory, gate=nowhere.gate, pages_out=nowhere.pub))


async def test_every_other_path_behind_the_door_answers_as_it_did(tmp_path):
    from aiohttp import web
    plain = Door()
    x = rig(tmp_path)
    await publish(x)
    links = Links()
    for door in (plain, x.door):
        links.open(door, BASE)

        async def hello(request):
            return web.Response(text="hello")
        door.route("POST", "/whatsapp", hello)
    short = links.wrap("https://connect.supplier.example/link/abc").split("k=")[1]
    asked = [("GET", "/callback", {}), ("GET", "/callback", {"code": "abc", "state": "nobody"}), ("POST", "/callback", {}),
             ("GET", "/health", {}), ("POST", "/health", {}), ("GET", "/", {}), ("GET", "/anything", {}), ("GET", "/pages", {}),
             ("GET", "/go", {"k": short}), ("GET", "/go", {"k": "nonsense"}), ("POST", "/whatsapp", {}), ("GET", "/whatsapp", {})]
    for method, path, query in asked:
        a, b = await get(plain, path, method, **query), await get(x.door, path, method, **query)
        assert shape(a) == shape(b), (method, path)
    r = await get(x.door, "/callback", code="abc", state="nobody")
    assert r.status == 400 and r.text == NOT_WAITING and r.headers["Content-Security-Policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    waiting = x.door.expect("m1")
    r = await get(x.door, "/callback", code="abc", state="m1")
    assert r.status == 200 and r.text == DONE and await waiting == ("abc", "m1", None)
    r = await get(x.door, "/health")
    assert r.status == 200 and r.text == "ok" and r.headers["Cache-Control"] == "no-store"
    r = await get(x.door, "/go", k=short)
    assert r.status == 302 and r.headers["Location"] == "https://connect.supplier.example/link/abc"
    assert (await get(x.door, "/go", k="nonsense")).status == 404 and (await get(x.door, "/anything")).status == 404
    assert (await get(x.door, "/whatsapp", "POST")).text == "hello"


async def test_a_path_named_exactly_is_never_offered_to_a_prefix_and_a_prefix_that_declines_changes_nothing(tmp_path):
    from aiohttp import web
    door, seen = Door(), []

    async def exact(request):
        return web.Response(text="exact")

    async def declines(request):
        seen.append(request.path)
        return None
    door.route("GET", "/p/fixed", exact)
    off = door.under("GET", "/p/", declines)
    assert (await get(door, "/p/fixed")).text == "exact" and seen == []
    assert shape(await get(door, "/p/other")) == shape(await get(door, "/q/other")) and seen == ["/p/other"]
    assert (await get(door, "/p/other", "POST")).status == 404 and seen == ["/p/other"]
    off()
    assert (await get(door, "/p/other")).status == 404 and seen == ["/p/other"]


async def test_the_model_is_told_when_the_file_asks_for_things_from_outside_itself(tmp_path):
    x = rig(tmp_path)
    leaky = x.shelf.add(b"<script src='https://cdn.example/x.js'></script><link rel=stylesheet href='a.css'><img src='data:image/png;base64,AA'><p>hi</p>",
                        "leaky.html", "text/html", source="code")
    args = {"file": leaky["id"], "title": "Leaky"}
    await x.gate.permission(PUBLISH, args)
    out = text(await x.run["page_publish"](args))
    assert "asks for 2 things from outside itself" in out and "Links in the page: none" in x.asked[-1]
    assert mod.read_html("<a href='https://xn--e1afmkfd.example/a'>x</a><a href='HTTPS://Corvid.Example:8443/b'>y</a><a href='mailto:a@b.example'>m</a><a href='https://[bad/'>z</a>") == (
        3, ["xn--e1afmkfd.example", "corvid.example", "an address that could not be read"], 0)


def test_the_instructions_say_when_and_how_and_name_no_vendor():
    said = mod.PROMPT + "".join(v[0] + str(v[1]) for v in mod.SCHEMAS.values())
    assert "one self-contained HTML file" in said and "the link stays the same" in said and "must be the one the tool returned" in said
    assert "Do not use it for an ordinary answer" in said
    for no in ("—", "–", " - ", "composio", "e2b", "telegram", "claude"):
        assert no not in said.lower(), no
    source = open(mod.__file__, encoding="utf-8").read()
    assert "—" not in source and "–" not in source
