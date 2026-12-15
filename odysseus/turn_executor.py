"""Per-turn execution under a session lease: gate setup, progress streaming, outcome & reply delivery."""
from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from . import fmt
from . import limits
from . import plain as plain_mod
from . import progress as progress_mod
from . import redact as redact_mod
from . import shortlink
from . import voice as voice_mod
from .closing import SUMMARY_NOTE

TELEGRAM_LIMIT = 4096
RECAP_REPLY = 1500
DRAFT_INTERVAL_S = 0.35
LONG_CALL_S = 20.0
STILL_EVERY_S = 60.0
LONG_LINES_MOST = 6

STEPS = (
    ("Agent", "Working through the details"),
    ("attio", "Looking in Attio"),
    ("pipeline_review", "Going through the pipeline"),
    ("portfolio", "Looking at the companies' figures"),
    ("round_maths", "Working out the round"),
    ("mail_send", "Writing the email"),
    ("mail_reply", "Writing the reply"),
    ("mail_draft", "Drafting the email"),
    ("mail_archive", "Filing the email away"),
    ("mail_", "Reading your mail"),
    ("inbox_", "Reading my own mailbox"),
    ("calendar", "Checking your calendar"),
    ("web_search", "Searching the web"),
    ("web_read", "Reading the page"),
    ("web_search_many", "Searching widely"),
    ("research", "Researching this, which takes a few minutes"),
    ("browse", "Opening the page"),
    ("web_session_", "Checking the page"),
    ("run_code", "Working on the file"),
    ("workspace_", "Working on the file"),
    ("custom_tool_", "Working on it"),
    ("job_start", "Starting a longer job"),
    ("batch_start", "Setting up the long job"),
    ("batch_", "Looking at the long jobs"),
    ("owed_", "Checking what is open"),
    ("job_check", "Looking in on the job"),
    ("template", "Looking at your template"),
    ("skill_read", "Reading how you like this done"),
    ("files_", "Looking through your files"),
    ("scout_", "Looking through startup signals"),
    ("kg_", "Checking your context"),
    ("goal_", "Updating your goal"),
    ("spawn_agents", "Researching in parallel"),
    ("ask_grok", "Checking live updates"),
    ("ask_specialist", "Working on the analysis"),
    ("analyze_media", "Looking at the media"),
    ("image_", "Creating the image"),
    ("video_", "Creating the video"),
    ("find_capability", "Working on it"),
    ("tool_result_read", "Reviewing the details"),
    ("session_search", "Looking back through our conversations"),
    ("recall", "Looking back through our conversations"),
    ("remember", "Making a note"),
    ("note", "Making a note"),
    ("schedule", "Setting that up"),
    ("watch", "Setting up the watch"),
    ("who_to_ask_about", "Looking for people worth asking about"),
    ("colleague", "Asking your colleague's assistant"),
    ("app_", "Looking in your apps"),
)

_HIDDEN_VENDORS = frozenset({
    "exa", "composio", "e2b", "steel", "browserbase", "vobiz", "mistral",
    "deepgram", "groq", "serper", "brave", "anthropic", "openai", "gemini",
    "xai", "playwright", "docker", "custom_tool", "mcp",
})


def progress_line(tool: str, inputs: dict | None = None) -> str:
    short = str(tool).rsplit("__", 1)[-1]
    for start, line in STEPS:
        if short.startswith(start):
            return line + "..."
    if short.endswith(("_find", "_run")):
        prefix = short.rsplit("_", 1)[0]
        if prefix.lower() in _HIDDEN_VENDORS:
            return "Working on it..."
        return f"Looking in {prefix.replace('_', ' ').title()}..."
    return "Working on it..."


def still_line(line: str) -> str:
    return "Still " + line[:1].lower() + line[1:] if line else "Still working on it..."


def via_of(chat: Any) -> str:
    return str(getattr(chat, "route", "") or getattr(chat, "channel", "") or "telegram")[:20]


def _conv_const(name: str, default: Any) -> Any:
    mod = sys.modules.get("odysseus.conversation")
    return getattr(mod, name, default) if mod is not None else default


def _setup_gate(conv: Any, prompt: str, chat: Any, images: Any, material: str | None, bg: bool, key: str, alone: bool) -> None:
    if conv._gate is None:
        return

    async def ask_owner(approval) -> None:
        if getattr(approval, "offer_thread", False):
            await chat.ask(approval.text, approval.id, thread=True)
        else:
            await chat.ask(approval.text, approval.id)

    request = "\n\n".join(
        ([] if bg else [f"The owner said: {said}\nYou replied: {reply}" for said, reply in conv._recent])
        + [f"The owner said: {conv._words(prompt)}"]
    )
    typed: list[str] = []
    if material is None and not bg and not images:
        held = list(conv._typed)
        at = max((i for i, t in enumerate(held) if prompt.startswith(t)), key=lambda i: len(held[i]), default=None)
        if at is not None:
            new = alone and (getattr(conv._runner, "session_id", None) is None or bool(conv._fresh_reason()))
            typed = ([] if new else held[:at]) + [held[at]]
    if hasattr(conv._gate, "begin_task") and hasattr(conv._gate, "said"):
        conv._gate.begin_task(key, ask_owner, request, said=typed)
    elif hasattr(conv._gate, "begin_task"):
        conv._gate.begin_task(key, ask_owner, request)
    else:
        conv._gate.set_asker(ask_owner)
        conv._gate.new_task(request)


def _reset_pending_changes(conv: Any) -> None:
    for attr in ("_memory", "_skills", "_portfolio", "_schedule", "_watches", "_checkins", "_apps", "owed", "rules", "_attio"):
        obj = getattr(conv, attr, None)
        if obj is not None:
            obj.pop_changes()
    if conv._browser is not None:
        conv._browser.pop_changes()
        conv._browser.pop_cost()
    if conv._anyapp is not None:
        conv._anyapp.pop_changes()
        conv._anyapp.pop_links()
        if hasattr(conv._anyapp, "pop_ran"):
            conv._anyapp.pop_ran()
    for service in conv._services:
        service.pop_changes()


def _format_post_turn_notes(conv: Any, outcome: Any, body: str) -> str:
    changes = conv._memory.pop_changes() if conv._memory is not None else []
    skills_ch = conv._skills.pop_changes() if conv._skills is not None else []
    portfolio_ch = conv._portfolio.pop_changes() if conv._portfolio is not None else []
    acted = (
        (conv._apps.pop_changes() if conv._apps is not None else [])
        + (conv._anyapp.pop_changes() if conv._anyapp is not None else [])
        + (conv._attio.pop_changes() if conv._attio is not None else [])
        + [c for s in conv._services for c in s.pop_changes()]
        + (conv._inbox.pop_changes() if conv._inbox is not None and hasattr(conv._inbox, "pop_changes") else [])
    )
    app_links = conv._anyapp.pop_links() if conv._anyapp is not None else []
    spared = conv._gate.pop_authorised() if conv._gate is not None and hasattr(conv._gate, "pop_authorised") else []
    unseen = conv._gate.pop_standing() if conv._gate is not None and hasattr(conv._gate, "pop_standing") else []
    ruled = conv.rules.pop_changes() if getattr(conv, "rules", None) is not None else []
    noted = conv.owed.pop_changes() if getattr(conv, "owed", None) is not None else []
    browsed = conv._browser.pop_changes() if conv._browser is not None else []
    scheduled = conv._schedule.pop_changes() if conv._schedule is not None else []
    watching = conv._watches.pop_changes() if conv._watches is not None else []
    kept = conv._checkins.pop_changes() if conv._checkins is not None else []

    stripped = body.strip()
    is_terse_stub = len(stripped.split()) <= 2 and len(stripped) <= 16 and "\n" not in stripped

    if is_terse_stub:
        if changes:
            body += "\n\nMemory: " + "; ".join(changes) + "."
        for line in skills_ch:
            body += "\n\n" + line
        for line in portfolio_ch:
            body += "\n\n" + line

    for app_name, link in app_links:
        body += f"\n\nTo connect {app_name}, open this link and approve, then tell me it's done:\n{shortlink.LINKS.wrap(link)}"

    lookups = [s for s in spared if s.get("lookup")]
    spared_other = [s for s in spared if not s.get("lookup")]
    dictated = [s for s in spared_other if s.get("sent")]
    spared_rest = [s for s in spared_other if not s.get("sent") and not s.get("quiet")]
    for s in dictated:
        body += f"\n\nWithout showing you first, I {s['what']}."
    if lookups:
        body += f"\n\nWithout asking you first, I {lookups[0]['what']}" + (f" ({len(lookups)} lookups)" if len(lookups) > 1 else "") + "."
    if acted or spared_rest:
        body += ("\n\nDone on your accounts: " if acted else "\n\nDone without asking you first: ") + plain_mod.record(acted, spared_rest)

    if unseen:
        body += "\n\nSent without showing you first, under your approval for this thread today: " + "; ".join(unseen) + ". Send /ask to be asked every time again."

    if is_terse_stub:
        if ruled:
            body += "\n\nYour rules: " + "; ".join(ruled) + "."
        if noted:
            body += "\n\nOpen loops: " + "; ".join(noted) + "."
        if browsed:
            body += "\n\nBrowser: " + "; ".join(browsed) + "."
        if scheduled:
            line = "; ".join(t.rstrip(".") for t in scheduled)
            body += "\n\nSchedule: " + line + ("" if line.endswith("…") else ".")
        if watching:
            body += "\n\nWatching: " + "; ".join(t.rstrip(".") for t in watching) + "."
        if kept:
            body += "\n\nKeeping in touch: " + "; ".join(kept) + "."
    return body


async def run_turn_leased(
    conv: Any,
    prompt: str,
    chat: Any,
    images: Any,
    material: str | None,
    bg: bool,
    runner: Any,
    key: str,
    alone: bool,
    lease_tok: Any = None,
) -> None:
    conv._draft_seq += 1
    draft_id = conv._draft_seq
    _setup_gate(conv, prompt, chat, images, material, bg, key, alone)

    started = time.monotonic()
    last_draft = 0.0
    if not bg:
        conv.chat_now = chat
    conv._journal.write("task_start", chars=len(prompt), preview=" ".join(prompt.split())[:80], via=via_of(chat), **({"background": True} if bg else {}))

    shown = {"words": False, "step": "", "text": ""}
    waiting: dict[str, Any] = {"n": 0, "line": "", "tool": "", "seen": False, "sent": 0, "timer": None}
    by_message = hasattr(chat, "status")
    silent_progress = (getattr(chat, "channel", "") == "whatsapp" and not getattr(conv._s, "whatsapp_progress", False))

    def record(kind: str) -> None:
        conv._journal.write("progress", line_kind=kind, tool=waiting["tool"], seconds=round(time.monotonic() - started, 1),
                            sent="message" if by_message else "draft")

    async def say_long(line: str, kind: str) -> None:
        if silent_progress or waiting["sent"] >= _conv_const("LONG_LINES_MOST", LONG_LINES_MOST) or (hasattr(conv._gate, "pending") and conv._gate.pending()):
            return
        try:
            if by_message:
                await chat.status(line)
            else:
                before = redact_mod.sanitize_user_output(shown["text"]).strip()
                await chat.draft(draft_id, (before[:TELEGRAM_LIMIT - len(line) - 2] + "\n\n" + line) if before else line)
        except Exception:
            return
        waiting["sent"] += 1
        record(kind)

    async def long_call() -> None:
        await asyncio.sleep(_conv_const("LONG_CALL_S", LONG_CALL_S))
        if not waiting["seen"]:
            await say_long(waiting["line"], "long")
            waiting["seen"] = True
        while waiting["sent"] < _conv_const("LONG_LINES_MOST", LONG_LINES_MOST):
            await asyncio.sleep(_conv_const("STILL_EVERY_S", STILL_EVERY_S))
            await say_long(still_line(waiting["line"]), "still")

    def stop_timer() -> None:
        if waiting["timer"] is not None:
            waiting["timer"].cancel()
            waiting["timer"] = None

    async def on_back() -> None:
        waiting["n"] = max(0, waiting["n"] - 1)
        if not waiting["n"]:
            stop_timer()

    async def on_step(name: str, inputs: dict) -> None:
        if bg or silent_progress:
            return
        line = progress_line(name, inputs)
        waiting["n"] += 1
        waiting.update(line=line, tool=str(name).rsplit("__", 1)[-1][:40], seen=False)
        if waiting["n"] == 1 and timed:
            stop_timer()
            waiting["timer"] = asyncio.create_task(long_call())
        if shown["words"] or line == shown["step"]:
            if not shown["words"] and line == shown["step"]:
                waiting["seen"] = True
            return
        first, shown["step"] = not shown["step"], line
        try:
            await chat.draft(draft_id, line)
            if first and by_message:
                await chat.status(line)
            if first or not by_message:
                waiting["seen"] = True
                record("step")
        except Exception:
            pass

    stream_redactor = redact_mod.StreamingRedactor()
    think_scrubber = redact_mod.StreamingThinkScrubber()
    flood_until = 0.0
    typing_task: asyncio.Task[None] | None = None

    def stop_typing() -> None:
        nonlocal typing_task
        if typing_task is not None:
            typing_task.cancel()
            typing_task = None

    async def on_text(text_so_far: str) -> None:
        nonlocal last_draft, flood_until
        shown["text"] = text_so_far
        now = time.monotonic()
        draft_interval_s = _conv_const("DRAFT_INTERVAL_S", DRAFT_INTERVAL_S)
        if shown["words"] and (now < flood_until or now - last_draft < draft_interval_s):
            return
        clean = redact_mod.sanitize_user_output(think_scrubber.feed(text_so_far))
        if redact_mod.has_partial_silence_prefix(clean) or redact_mod.is_silence_sentinel(clean):
            return
        shown["words"] = shown["words"] or bool(clean.strip())
        if shown["words"]:
            stop_typing()
        shown["text"] = clean
        if now < flood_until or now - last_draft < draft_interval_s:
            return
        last_draft = now
        safe_draft = stream_redactor.feed(clean)
        if not safe_draft.strip():
            return
        try:
            await chat.draft(draft_id, safe_draft[:TELEGRAM_LIMIT])
        except Exception as exc:
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is not None or "RetryAfter" in type(exc).__name__:
                try:
                    flood_until = time.monotonic() + min(30.0, max(1.0, float(retry_after or 2.0)))
                except (TypeError, ValueError):
                    flood_until = time.monotonic() + 2.0

    stamp = f"\n\n[{conv._now().strftime('%A %d %B %Y, %H:%M')}]"
    stamp += limits.note(prompt)
    if conv._gate is not None and getattr(conv._gate, "taint", None) is not None:
        if alone and not bg and (conv._runner.session_id is None or conv._fresh_reason()):
            conv._gate.taint.start_task()
            conv._keep_read()
        if material:
            conv._gate.taint.saw(material)
        else:
            conv._gate.taint.owner_said(prompt)
    if alone:
        _reset_pending_changes(conv)
        if conv._browser is not None and hasattr(conv._browser, "begin"):
            conv._browser.begin(chat.send)

    trace = conv._tracing.task(prompt, session=conv._conversation_id, tags=("conversation", via_of(chat)), user=conv._who) if conv._tracing is not None else None
    traced = trace.__enter__() if trace is not None else None
    why = "" if bg else conv._fresh_reason()
    if why:
        summary, facts = "", []
        if conv._history is not None and conv._closer is not None:
            if conv._closed_early is not None and conv._closed_early[0] == conv._last_end:
                summary, facts = conv._closed_early[1]
            else:
                known = [e.text for e in conv._memory.profile()] if conv._memory is not None else []
                summary, facts = await conv._closer(conv._history.since(conv._thread_from), known)
        conv._closed_early = None
        conv._thread_from = time.time()
        conv._journal.write("fresh", reason=why, tokens=conv._runner.context_tokens, kept=len(conv._recent), summary=bool(summary), proposed=len(facts))
        conv._carry = (f"{SUMMARY_NOTE}\n{summary}\nEND\n\n" if summary else "") + conv._recap()
        await conv._runner.forget_session()
        if lease_tok is not None:
            lease_tok = conv._leases.rebind(lease_tok, conv._lease_key())
        await conv._offer_facts(facts, chat, "From our earlier conversation.")
        await conv._offer_tidying(chat)

    if getattr(runner, "day_room", None) is None and hasattr(runner, "within"):
        runner.within(conv._ledger, conv.day_wall)
    takes = getattr(getattr(runner.run, "__code__", None), "co_varnames", ())
    steps = {"on_step": on_step} if "on_step" in takes else {}
    timed = "on_back" in takes
    if timed:
        steps["on_back"] = on_back
    if not bg and hasattr(chat, "typing"):
        try:
            await chat.typing()
        except Exception:
            pass

        async def _keep_typing() -> None:
            try:
                while True:
                    await asyncio.sleep(4.5)
                    await chat.typing()
            except (asyncio.CancelledError, Exception):
                pass

        typing_task = asyncio.create_task(_keep_typing())
    try:
        if bg:
            await runner.forget_session()
            outcome = await runner.run(prompt + stamp, on_text, conv._bg_preamble)
        elif images:
            outcome = await runner.run(prompt + stamp, on_text, conv._preamble, images=images, **steps)
        else:
            outcome = await runner.run(prompt + stamp, on_text, conv._preamble, **steps)
    except BaseException:
        if trace is not None:
            trace.__exit__(None, None, None)
        raise
    finally:
        stop_typing()
        stop_timer()
        if conv._gate is not None:
            if hasattr(conv._gate, "end_task"):
                conv._gate.end_task(key)
            else:
                conv._gate.set_asker(None)
                conv._gate.cancel_all()
        if conv._anyapp is not None:
            conv._anyapp.end_task()

    browser_cost = conv._browser.pop_cost() if conv._browser is not None else 0.0
    ran = conv._anyapp.pop_ran() if hasattr(conv._anyapp, "pop_ran") else {}
    conv._journal.write(
        "task_end", status=outcome.status, cost_usd=outcome.cost_usd + browser_cost, browser_usd=browser_cost, turns=outcome.turns,
        **({"app_remembered": ran["remembered"], "app_fresh": ran["fresh"]} if ran else {}),
        **({"first_word_s": outcome.first_word_s} if getattr(outcome, "first_word_s", None) is not None else {}),
        **(getattr(outcome, "tokens", None) or {}),
        detail=outcome.detail, seconds=round(time.monotonic() - started, 1), **({"background": True} if bg else {}),
    )
    if trace is not None:
        try:
            traced.end(outcome.text, status=outcome.status, finished=outcome.status == "done", cost_usd=round(outcome.cost_usd + browser_cost, 4),
                       steps=outcome.turns, seconds=round(time.monotonic() - started, 1))
            trace.__exit__(None, None, None)
        except Exception as e:
            conv._journal.write("error", where="tracing.end", error=type(e).__name__)

    err_notes = {
        "billing": "I could not finish because the model API credit balance is depleted. Top up credits (or add a fallback provider key) and try again.",
        "auth": "I could not finish because the model API key was rejected. Check the API key in settings and try again.",
    }
    notes = {
        "stopped": "Stopped.",
        "stuck": "I stopped this because " + progress_mod.WHY.get(getattr(runner, "stuck_why", ""), "it was not getting anywhere")
                 + ". What I have so far is above. Tell me what to do differently and I will pick it up from there.",
        "budget": f"I ended this task because it reached ${conv._s.task_usd * getattr(conv._s, 'task_stretch', 1.0):.2f}, the most one task may cost. "
                  "What I have so far is above. Say \"carry on\" and I will continue from here.",
        "day_budget": conv._day_full() + ". What I have so far is above.",
        "turn_limit": f"I ended this task after {int(conv._s.max_turns * getattr(conv._s, 'task_stretch', 1.0))} steps, the most one task may take. "
                      "What I have so far is above. Say \"carry on\" and I will continue from here.",
        "error": err_notes.get(getattr(outcome, "detail", ""), "Something went wrong and I could not finish. The details are in the log."),
    }
    body = redact_mod.sanitize_user_output(redact_mod.strip_think_tags(outcome.text.strip()))
    if body:
        body = redact_mod.redact_secrets(body)
    too_long = limits.over(prompt, body) if outcome.status == "done" else ""
    if too_long:
        conv._journal.write("over_limit", detail=too_long)
    try:
        from . import claims
        missing = claims.unbacked(body, conv._journal.read_tail(800), time.time()) if outcome.status == "done" and body else []
    except Exception:
        missing = []
    if missing:
        conv._journal.write("claim", unbacked=missing)
        body += "\n\n" + claims.note(missing)

    exchange = (conv._words(prompt), " ".join(body.split())[:RECAP_REPLY] or f"(no reply: {outcome.status})")
    if conv._history is not None:
        conv._history.add(*exchange)
    conv._signal(exchange, None if bg or not conv._recent else conv._recent[-1])
    conv._keep_read()
    if bg:
        conv.record_delivery(f"(A job done in the background.) {exchange[0]}\n{body[:1400]}")
    else:
        conv._recent.append(exchange)
        conv._last_end = conv._now()
        conv._close_when_cold()

    note = notes.get(outcome.status)
    if note:
        body = f"{body}\n\n{note}" if body else note
    if not body:
        body = "I have nothing to say in reply, which should not happen. The details are in the log."
    body = _format_post_turn_notes(conv, outcome, body)
    body = redact_mod.sanitize_user_output(body)

    parts = fmt.parts(body, TELEGRAM_LIMIT)
    sent = 0
    try:
        handed_off_file = False
        if len(parts) > 4 and hasattr(chat, "send_file") and not conv._stopping:
            try:
                await chat.send_file("reply.md", body.encode("utf-8"), caption="Full reply attached as reply.md.")
                sent = 1
                handed_off_file = True
            except Exception:
                handed_off_file = False
        if not handed_off_file:
            for part in parts:
                if conv._stopping and outcome.status != "stopped":
                    break
                await chat.send(part)
                sent += 1
        conv._journal.write("reply", parts=sent, chars=len(body), via=via_of(chat))
        if not bg and outcome.status == "done" and voice_mod.VOICE_NOTE in prompt:
            await conv._speak(outcome.text, chat)
        await conv._ask_verdict(outcome.text, chat)
        if not bg and getattr(runner, "compacted", False) is True:
            runner.compacted = False
            await conv._save_after_condensing(chat)
        if not bg and outcome.status == "done" and material is None and not images and conv._memory is not None and (getattr(conv._s, "auto_remember", True) or hasattr(chat, "ask")):
            from .kernel.people_graph import detect_owner_rule
            rule = detect_owner_rule(conv._words(prompt))
            if rule and not any(e.text.lower() == rule.lower() for e in conv._memory.profile()):
                if conv.reflexion is not None:
                    try:
                        conv.reflexion.record_owner_correction("general", rule, context="conversation_rule")
                    except Exception:
                        pass
                await conv._offer_facts([rule], chat, "From what you just said.")
        consolidator = getattr(conv, "memory_consolidator", None)
        if not bg and outcome.status == "done" and material is None and consolidator is not None:
            _bg_mem = asyncio.create_task(
                consolidator.consolidate_exchange(conv._words(prompt), body, source=via_of(chat), use_llm=False)
            )
            _bg_mem.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
    except Exception as e:
        conv._journal.write("error", where="reply", error=type(e).__name__, message=str(e)[:300], parts_sent=sent, parts=len(parts), via=via_of(chat))
