"""Direct slash-command and control-word handlers for `Conversation`."""
from __future__ import annotations

import asyncio
import secrets
import time
from datetime import datetime
from typing import Any

STOP_WORDS = {"stop", "/stop", "cancel", "/cancel"}
NEW_WORDS = ("/new", "new conversation", "start a new conversation", "new chat", "start over", "start afresh")


async def _handle_browser(conv: Any, command: str, chat: Any) -> None:
    wanted = command.split()[1:]
    if conv._browser is None:
        await chat.send("There is no browser: no browser key is in my settings.")
    elif wanted == ["done"]:
        closed = await conv._browser.login_done()
        await chat.send("Closed, and your sign-ins are saved." if closed else "No sign-in browser was open.")
    elif wanted == ["sites"]:
        await chat.send(conv._browser.sites_line())
    elif wanted:
        from . import browser as browser_mod
        host = browser_mod.host_of(" ".join(wanted), conv._browser._rules)
        if not host:
            await chat.send("Tell me the site's address, for example example.com, and I will open its sign-in page for you.")
        elif conv._signing is not None and not conv._signing.done():
            await chat.send("I am already opening one site for you to sign in to. Finish that one first, or tell me to stop.")
        else:
            await chat.send(f"Opening {browser_mod.site_name(conv._browser._rules, host)}. If it needs you to sign in, "
                            "I will send you a link in a moment.")
            conv._signing = asyncio.create_task(conv._browser.sign_in(host, chat.send))
    else:
        try:
            link = await conv._browser.login_link()
        except Exception as e:
            conv._journal.write("error", where="browser.login", error=type(e).__name__)
            await chat.send("I could not open a browser for you. The details are in the log.")
            return
        await chat.send("Open this link to use my browser yourself, and sign in to any site you want me to be able to use "
                        "as you. Treat the link like a password: anyone who has it can control that browser. It closes by "
                        f"itself after 20 minutes.\n\n{link}\n\nWhen you have finished, tell me you are done so that your sign-ins are saved.")


async def _handle_connect(conv: Any, text: str, command: str, chat: Any) -> None:
    conv._journal.write("command", name=command.split()[0], with_argument=len(command.split()) > 1)
    if conv._connector is None:
        await chat.send("Connecting services from the chat is not set up here.")
    elif conv.busy:
        await chat.send("I'm in the middle of a task. Send stop first, or wait until it is done, because connecting starts me afresh.")
    elif command.startswith("/disconnect"):
        await conv._connector.disconnect(text[len("/disconnect"):], chat.send)
    else:
        await conv._connector.connect(text[len(command.split()[0]):] if not command.startswith("/services") else "", chat.send)


async def _handle_computer(conv: Any, command: str, chat: Any) -> None:
    conv._journal.write("command", name=command)
    machine = conv.computer
    if machine is None or not getattr(machine, "lasting", False):
        await chat.send("I work on a machine that is thrown away after each job, so there is nothing kept to show or wipe.")
    elif command == "/computer":
        await chat.send("I have a computer of my own for your work. Files I leave in its work folder, and anything I install, stay there "
                        "between jobs. It sleeps when unused, which costs nothing, and wakes in a second or two. "
                        + ("It can reach the internet. " if getattr(machine, "internet", False) else "It cannot reach the internet. ")
                        + "None of your passwords or sign-ins is ever put on it. Ask me to wipe it and I will destroy it and everything on it.")
    else:
        gone = await machine.wipe()
        await chat.send("Wiped. That computer and everything on it are gone; my next job starts on a new, empty one."
                        if gone else "There was no computer to wipe, or it could not be reached. My next job starts on a new, empty one.")


async def _handle_files(conv: Any, command: str, chat: Any) -> None:
    words = command.split()
    conv._journal.write("command", name="/files", action=words[1] if len(words) > 1 else "list")
    if conv._files is None:
        await chat.send("Files are not being kept here.")
    elif len(words) == 1:
        await chat.send(conv._files.listing())
    elif len(words) == 3 and words[1] in ("remove", "delete", "send"):
        entry = conv._files.get(words[2])
        if entry is None:
            await chat.send("No file has that id. /files lists them.")
        elif words[1] == "send":
            from .files import deliver
            problem = await deliver(conv._files, entry, chat)
            if problem:
                await chat.send(problem)
        else:
            conv._files.remove(words[2])
            await chat.send(f"Deleted {entry['name']} from my files. The copy in this chat is yours to delete.")
    else:
        await chat.send("Send /files to list them, /files send and an id to get one back, or /files remove and an id to delete one.")


async def _handle_skills(conv: Any, command: str, chat: Any) -> None:
    words = command.split()
    conv._journal.write("command", name="/skills", action=words[1] if len(words) > 1 else "list")
    if conv._skills is None:
        await chat.send("Skills are not kept here.")
    elif len(words) == 1:
        await chat.send(conv._skills.listing())
    elif len(words) == 3 and words[1] in ("show", "remove", "delete"):
        skill = conv._skills.get(words[2])
        if skill is None:
            await chat.send("I have no skill of that name. /skills lists them.")
        elif words[1] == "show":
            await chat.send(f"{skill['name']}\nWhen: {skill['description']}\n\n{skill['body']}")
        else:
            conv._skills.remove(words[2], by="owner")
            await chat.send(f"Turned off the skill \"{skill['name']}\", which came with me. I will no longer follow it." if skill.get("builtin")
                            else f"Deleted the skill \"{skill['name']}\". I will no longer follow it.")
    else:
        await chat.send("Send /skills to list them, /skills show and a name to read one, or /skills remove and a name to delete one.")


async def _handle_sourcing(conv: Any, text: str, chat: Any) -> None:
    if conv.sourcing is None:
        await chat.send("Startup sourcing is not enabled here yet.")
        return
    arg = text[len("/sourcing"):].strip()
    low_arg = arg.lower()
    if low_arg == "sync":
        res = await conv.sourcing.sync()
        await chat.send(
            f"Synced {res.get('fetched', 0)} startup entries ({res.get('added', 0)} new, {res.get('updated', 0)} updated). "
            f"Run `/sourcing` for today's top shortlist."
        )
        return
    if low_arg == "export":
        data = conv.sourcing.export_csv()
        fname = f"sourcing_tracker_{conv._now().date().isoformat()}.csv"
        if hasattr(chat, "send_file"):
            await chat.send_file(fname, data=data, caption="Living Startup Sourcing Tracker CSV (Attio-deduped)")
        else:
            await chat.send(data.decode("utf-8-sig", errors="replace")[:3500])
        return
    if low_arg.startswith("pass "):
        target = arg[5:].strip()
        row = conv.sourcing.mark_status(target, "passed", note="Passed by owner")
        await chat.send(
            f"Marked `{row['name']}` as passed (won't resurface)." if row
            else f"Could not find `{target}` in your sourcing pool."
        )
        return
    await conv.sourcing.send_digest(chat, limit=int(getattr(conv._s, "sourcing_count", 8) or 8))


async def _handle_scout(conv: Any, text: str, chat: Any) -> None:
    if conv.sourcing is None:
        await chat.send("Odysseus Scout is not enabled here yet (enable `ODYSSEUS_PACKS=vc`).")
        return
    arg = text[len("/scout"):].strip()
    low_arg = arg.lower()
    if low_arg == "sync":
        res = await conv.sourcing.sync()
        srcs = ", ".join(f"{k}:{v}" for k, v in (res.get("sources") or {}).items() if v)
        await chat.send(
            f"Scout synced {res.get('fetched', 0)} signals ({res.get('added', 0)} new, {res.get('updated', 0)} updated"
            + (f"; {srcs}" if srcs else "") + ")."
        )
        return
    if not arg or low_arg == "breakouts":
        rows = conv.sourcing.list_breakouts(days=7, limit=10)
        if not rows:
            await conv.sourcing.send_digest(chat, limit=int(getattr(conv._s, "sourcing_count", 8) or 8))
            return
        lines = ["**Odysseus Scout — Breakout Radar**"]
        for idx, p in enumerate(rows, 1):
            site = p.get("website") or p.get("source_url") or ""
            lines.append(f"{idx}. **{p['name']}** [{p['score']}] ({p.get('why_now') or ', '.join(p.get('sources') or [])}) - {(p.get('one_liner') or '')[:100]}" + (f" ({site})" if site else ""))
        await chat.send("\n".join(lines))
        return
    if low_arg == "theses":
        theses = conv.sourcing.list_theses()
        lines = ["**Saved Scout Theses**"]
        for th in theses:
            lines.append(f"- **{th['name']}** (`{th['id']}`, {'active' if th['active'] else 'paused'}): {', '.join(th.get('include_keywords') or [])[:90]}")
        await chat.send("\n".join(lines))
        return
    if low_arg.startswith("enrich "):
        target = arg[7:].strip()
        det = await conv.sourcing.enrich(target, deep_web=True)
        if det is None:
            await chat.send(f"Could not find `{target}` in Odysseus Scout.")
            return
        lines = [
            f"**{det['name']}** — Conviction **{det['score']}/100** (Builder {det['builder_score']}/30, Velocity {det['velocity_score']}/30, Convergence {det['convergence_score']}/20)",
            det.get("conviction_summary") or det.get("one_liner") or "",
        ]
        if det.get("warm_paths"):
            wp = ", ".join(f"{w['contact']} ({w['relation']} {w['target']})" for w in det["warm_paths"][:4])
            lines.append(f"**Warm paths:** {wp}")
        await chat.send("\n".join(x for x in lines if x))
        return
    if low_arg == "map" or low_arg.startswith("map "):
        q = arg[3:].strip()
        mm = await conv.sourcing.market_map(q, limit=25)
        lines = [f"**Odysseus Scout Market Map** ({mm['total']} startups)"]
        for seg in mm.get("segments") or []:
            tops = ", ".join(f"{s['name']} ({s['score']})" for s in seg["startups"][:5])
            lines.append(f"- **{seg['name']}** ({seg['count']}, avg {seg['avg_score']}): {tops}")
        await chat.send("\n".join(lines))
        return
    res = await conv.sourcing.scout_search(arg, live=True, limit=8)
    picks = res.get("results") or []
    if not picks:
        await chat.send(f"No startups matched `{arg}`.")
        return
    lines = [f"**Scout Results for** `{arg}` ({len(picks)} of {res.get('total_matched', len(picks))})"]
    for idx, p in enumerate(picks, 1):
        site = p.get("website") or p.get("source_url") or ""
        lines.append(f"{idx}. **{p['name']}** [{p['score']}] ({p.get('why_now') or ', '.join(p.get('sources') or [])}) - {(p.get('one_liner') or '')[:100]}" + (f" ({site})" if site else ""))
    await chat.send("\n".join(lines))


async def dispatch_command(conv: Any, text: str, command: str, chat: Any) -> bool:
    """Handle direct slash commands, STOP_WORDS, and NEW_WORDS. Returns True if handled."""
    head = command.split()[0]

    if command.startswith("/browser"):
        await _handle_browser(conv, command, chat)
        return True
    if head in ("/connect", "/disconnect", "/services"):
        await _handle_connect(conv, text, command, chat)
        return True
    if command in ("/computer", "/computer wipe"):
        await _handle_computer(conv, command, chat)
        return True
    if command in ("/used", "/used forget"):
        conv._journal.write("command", name=command)
        kept = getattr(conv._anyapp, "used", None)
        if kept is None:
            await chat.send("I do not keep a list of app actions or files here.")
        elif command == "/used":
            await chat.send(kept.listing())
        else:
            kept.forget_all()
            await chat.send("Forgotten. I will look up actions and files afresh, and the list will fill in again as I work.")
        return True
    if command == "/accounts" or head == "/account":
        conv._journal.write("command", name=head)
        if conv._apps is None:
            await chat.send("Mail and calendar are not set up: neither Google OAuth (GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET) nor a connector key is configured.")
        elif command == "/accounts":
            await chat.send(await conv._apps.accounts_text())
        else:
            words = text.split()[1:]
            await chat.send(await conv._apps.add_account(" ".join(words[:-1]), words[-1] if len(words) > 1 else ""))
        return True
    if command == "/apps":
        if conv._apps is None:
            await chat.send("Mail and calendar are not set up: neither Google OAuth (GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET) nor a connector key is configured.")
        else:
            await chat.send(await asyncio.to_thread(conv._apps.status))
        return True
    if conv._watches is not None and command == "/watches":
        await chat.send("Watching for:\n" + conv._watches.listing() + "\n\nTo stop one, send /unwatch and its id, for example /unwatch a1b2.")
        return True
    if conv._watches is not None and command.startswith("/unwatch"):
        arg = command[len("/unwatch"):].strip()
        watch = conv._watches.cancel(arg, by="owner") if arg else None
        await chat.send(("Stopped watching: " + watch.describe()) if watch else "Send /unwatch followed by an id from /watches.")
        return True
    if conv._schedule is not None and command == "/schedule":
        await chat.send("Scheduled:\n" + conv._schedule.listing() + "\n\nTo cancel one, send /cancel and its id, for example /cancel a1b2.")
        return True
    if conv._schedule is not None and command.startswith("/cancel ") and command.split()[1:]:
        job = conv._schedule.cancel(command.split()[1], by="owner")
        await chat.send(("Cancelled: " + job.describe()) if job else "There is no scheduled job with that id. Send /schedule to see them.")
        return True

    if command in STOP_WORDS:
        if conv.clarify is not None:
            conv.clarify.cancel("stopped")
        await conv._stop(chat)
        return True
    if command in ("/start", "/help"):
        await chat.send(
            "I'm here. There are no commands to learn: say what you want in your own words.\n\n"
            "Besides the work itself, you can ask me to show what I remember about you, what is scheduled, what I am watching for, "
            "who I remind you to keep in touch with, the files I am keeping, what you have taught me, my own email address, "
            "or whether your mail and calendar are connected. Ask me to connect a service, or to let "
            "you sign in to a website in my browser.\n\n"
            "Say \"stop\" to end what I am doing, and \"new conversation\" to begin again with nothing carried over."
            + (" For reading notes on your website: \"reading <book> p.120: <thought>\", \"keep that private\", "
               "\"why <book>: <reason>\", \"finished <book>: <takeaway>\" and \"publish <book>\"; \"save <link or title>\" for your To read list, "
               "\"must read <book>: <why>\", and \"problem <title>: <why>\" or \"problem <title> idea: <text>\" for open problems."
               if conv.reading is not None else "")
        )
        return True
    if conv._memory is not None and command == "/memory":
        await chat.send("What I remember about you:\n" + conv._memory.profile_text()
                        + "\n\nTo remove an entry, send /forget and its id, for example /forget a1b2.")
        return True
    if conv._memory is not None and command.startswith("/forget"):
        entry_id = command[len("/forget"):].strip()
        old = conv._memory.forget(entry_id, by="owner") if entry_id else None
        if old:
            conv._carry += (f'THE OWNER HAS JUST REMOVED THIS FROM MEMORY: "{old.text}". Treat it as no longer true or no longer wanted, '
                            "even though it appears earlier in this conversation. Do not rely on it or mention it.\n\n")
        await chat.send(f'Forgotten: "{old.text}"' if old else "Send /forget followed by an id from /memory.")
        return True
    if head == "/address":
        conv._journal.write("command", name="/address", with_argument=len(command.split()) > 1)
        if conv._inbox is None:
            await chat.send("An address of my own is not set up here: there is no mailbox key in my settings.")
            return True
        try:
            await conv._inbox.make(command.split()[1] if len(command.split()) > 1 else "")
        except Exception as e:
            conv._journal.write("error", where="mailbox.make", error=type(e).__name__)
            await chat.send(f"I could not get an address: {e}.")
            return True
        await chat.send(conv._inbox.describe())
        return True
    if head == "/files":
        await _handle_files(conv, command, chat)
        return True
    if head == "/portfolio":
        conv._journal.write("command", name="/portfolio")
        await chat.send((conv._portfolio.show(text.split(None, 1)[1] if len(text.split()) > 1 else "")[:3900]) if conv._portfolio is not None
                        else "No company figures are kept here.")
        return True
    if head == "/skills":
        await _handle_skills(conv, command, chat)
        return True
    if command == "/checkins":
        await chat.send(("People to keep in touch with:\n" + conv._checkins.listing()) if conv._checkins is not None else "No list is kept here.")
        return True
    if command == "/decisions":
        await chat.send(conv._decisions.table() if conv._decisions is not None else "Decisions are not being kept here.")
        return True
    if command == "/ask":
        n = conv._gate.clear_standing() if conv._gate is not None and hasattr(conv._gate, "clear_standing") else 0
        conv._journal.write("standing_cleared", threads=n)
        await chat.send("From now on I'll show you every reply before it goes." if n else "I already show you every reply before it goes.")
        return True
    if command == "/status":
        state = "working on a task" if conv.busy else "idle"
        jobs = len(conv._jobs())
        if jobs:
            state += (", with a job in the background" if jobs == 1 else f", with {jobs} jobs in the background") \
                + (f" and {len(conv._bg_waiting)} waiting behind {'it' if jobs == 1 else 'them'}" if conv._bg_waiting else "")
        today = conv._now().date()
        spared = sum(1 for r in conv._journal.read() if r.get("kind") == "gate" and r.get("verdict") == "authorised"
                     and datetime.fromtimestamp(r.get("ts") or 0).date() == today)
        health_note = conv.api_health.format_status() if getattr(conv, "api_health", None) is not None else ""
        await chat.send(
            f"{state.capitalize()}."
            + (f" Today I did {spared} thing{'s' if spared != 1 else ''} without asking first, because you had named "
               f"{'them' if spared != 1 else 'it'} or have a rule for {'them' if spared != 1 else 'it'}." if spared else "")
            + (f"\n\nAPI health:\n{health_note}" if health_note else "")
        )
        return True
    if command == "/health":
        conv._journal.write("command", name="/health")
        if getattr(conv, "api_health", None) is None:
            await chat.send("API health monitoring is not active here.")
        else:
            await chat.send(conv.api_health.format_status(include_healthy=True))
        return True
    if command == "/scorecard" or command.startswith("/scorecard "):
        from .kernel.scorecard import compute_journal_scorecard, format_scorecard_markdown
        conv._journal.write("command", name="/scorecard")
        arg = text[len("/scorecard"):].strip()
        try:
            days = max(1, min(30, int(arg))) if arg else 7
        except ValueError:
            days = 7
        records = conv._journal.read_tail(4000) if hasattr(conv._journal, "read_tail") else conv._journal.read()
        sc = compute_journal_scorecard(records, days=days)
        extras: dict[str, Any] = {}
        db_obj = getattr(conv._runner, "_db", None)
        if db_obj is not None and hasattr(db_obj, "_read_conn"):
            try:
                with db_obj._read_conn() as conn:
                    tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    tid = str(getattr(conv._runner, "_tenant_id", getattr(conv._s, "owner_id", "")))
                    if "skill_trajectories" in tbls:
                        extras["trajectories"] = conn.execute("SELECT COUNT(*) FROM skill_trajectories WHERE tenant_id = ?", (tid,)).fetchone()[0]
                    if "upgrade_candidates" in tbls:
                        extras["verified_candidates"] = conn.execute("SELECT COUNT(*) FROM upgrade_candidates WHERE tenant_id = ? AND status = 'verified'", (tid,)).fetchone()[0]
                    if "founder_entities" in tbls:
                        extras["founders"] = conn.execute("SELECT COUNT(*) FROM founder_entities WHERE tenant_id = ? AND merged_into = ''", (tid,)).fetchone()[0]
            except Exception:
                pass
        await chat.send(format_scorecard_markdown(sc, days=days, extras=extras))
        return True
    if command == "/sweep":
        if conv.onboarding is None:
            await chat.send("Life Sweep is not set up here yet.")
            return True
        report = await conv.onboarding.run_life_sweep_async()
        await chat.send(report.format_chat())
        return True
    if command == "/trust" or command.startswith("/trust ") or command == "/tier" or command.startswith("/tier "):
        if conv.onboarding is None:
            await chat.send("Trust Ladder is not set up here yet.")
            return True
        _tparts = text.split(None, 1)
        arg = _tparts[1].strip() if len(_tparts) > 1 else ""
        if arg:
            try:
                state = conv.onboarding.update_profile(trust_tier=int(arg))
            except ValueError as e:
                await chat.send(str(e))
                return True
            t = state["trust"]
            await chat.send(f"Trust Ladder updated to **Tier {t['tier']} — {t['name']}**.\n{t['tagline']}\nHard floors remain enforced on money, phone calls, new recipients, and untrusted data egress.")
            return True
        t = conv.onboarding.get_state()["trust"]
        await chat.send(f"**Trust Ladder:** Tier {t['tier']} — {t['name']}\n{t['tagline']}\nReply `/tier 1`, `/tier 2`, or `/tier 3` to change tier. Hard floors always apply.")
        return True
    if command == "/meet" or command.startswith("/meet "):
        if conv.onboarding is None:
            await chat.send("Personal scheduling links are not set up here yet.")
            return True
        arg = text[len("/meet"):].strip().lstrip("@")
        if arg:
            try:
                state = conv.onboarding.update_profile(handle=arg)
            except ValueError as e:
                await chat.send(str(e))
                return True
            await chat.send(f"Your personal scheduling link is live: {state.get('meet_url') or ('/meet/' + arg)}")
            return True
        state = conv.onboarding.get_state()
        reqs = [r for r in conv.onboarding.list_meet_requests(limit=5) if r.get("status") == "pending"]
        msg = (f"**Your scheduling link:** {state['meet_url']}" if state.get("meet_url")
               else "Set your handle first with `/meet yourname`.")
        if reqs:
            msg += f"\n\n**Pending requests ({len(reqs)}):**\n" + "\n".join(
                f"- {r['requester_name']} ({r['proposed_slot']}): {r.get('topic') or 'Meeting'}" for r in reqs
            )
        await chat.send(msg)
        return True
    if command == "/morning":
        if conv.morning is None:
            await chat.send("Morning Brief is not set up here yet.")
            return True
        await conv.morning.send_brief(chat)
        return True
    if command == "/proactive" or command.startswith("/proactive "):
        if conv.proactive is None:
            await chat.send("Proactive Chief-of-Staff monitoring is not enabled here yet.")
            return True
        arg = text[len("/proactive"):].strip().lower()
        if arg == "status":
            await chat.send(conv.proactive.format_status())
            return True
        res = await conv.proactive.scan_once(chat)
        if res.get("surfaced", 0) == 0:
            await chat.send(
                f"All clear right now (scanned {res.get('scanned', 0)} signal(s), "
                f"suppressed {res.get('suppressed', 0)}, deduped {res.get('duplicates', 0)})."
            )
        return True
    if command == "/sourcing" or command.startswith("/sourcing "):
        await _handle_sourcing(conv, text, chat)
        return True
    if command == "/scout" or command.startswith("/scout "):
        await _handle_scout(conv, text, chat)
        return True
    if command == "/traces" or command.startswith("/traces "):
        pub = str(getattr(conv._s, "langfuse_public_key", "") or "").strip()
        sec = str(getattr(conv._s, "langfuse_secret_key", "") or "").strip()
        if not (pub and sec):
            await chat.send("Trace scorecard is unavailable: trace logging is not configured yet.")
            return True
        host = str(getattr(conv._s, "langfuse_base_url", "") or "https://us.cloud.langfuse.com").strip()
        from .kernel.scorecard import fetch_live_scorecard, format_scorecard
        days = 7
        arg = text[len("/traces"):].strip()
        if arg.isdigit():
            days = max(1, min(30, int(arg)))
        report = await asyncio.to_thread(fetch_live_scorecard, host, pub, sec, days=days)
        await chat.send(format_scorecard(report, days=days))
        return True
    if command in NEW_WORDS:
        if conv.busy:
            await chat.send("I'm in the middle of a task. Send stop first, then /new.")
            return True
        await conv._runner.forget_session()
        if conv._closing is not None and not conv._closing.done():
            conv._closing.cancel()
        conv._closing = None
        conv._recent.clear()
        conv._typed.clear()
        conv._carry = ""
        conv._closed_early = False
        conv._shown_version = -1
        conv._thread_from = time.time()
        conv._conversation_id = secrets.token_hex(6)
        if conv._gate is not None and getattr(conv._gate, "taint", None) is not None and not conv._running:
            conv._gate.taint.start_task()
            conv._keep_read()
        conv._journal.write("new_conversation")
        await chat.send("Started a new conversation. I still have what I remember about you, your reminders and your connections; "
                        "I no longer have what we said before.")
        return True
    return False
