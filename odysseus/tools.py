"""Every tool the model can call, gathered into one server.

A tool is added to the model's reach in two steps, both here:
  1. it is built into the server (make_tool_server)
  2. its name is listed in ALLOWED_TOOLS, the gate's list of tools that run without asking

Everything on that list either reads public information or writes only to
Odysseus's own files (its memory and its schedule). Those writes are allowed
without a question, and every one of them is reported to the owner by code after
the task (conversation.py).

A routine runs with nobody watching, so it gets a smaller set, ROUTINE_TOOLS:
it can search the web and search memory, and it can write nothing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server

from . import anyapp as anyapp_mod
from . import apps as apps_mod
from . import attio as attio_mod
from . import browser as browser_mod
from . import checkins as checkins_mod
from . import drive as drive_mod
from .anyapp import AnyApp
from .apps import Apps
from .browser import Browser
from .core_tools import (  # noqa: F401
    _after_reading,
    _err,
    _list,
    _ok,
    _sent,
    build_checkin_tools,
    build_files_tools,
    build_memory_and_search,
    build_read_only_extras,
    build_schedule_tools,
    build_watch_tools,
    describe_memory,
    describe_routine,
    describe_search,
    make_memory_handlers,
    make_schedule_handlers,
    tool,
)
from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .kernel.tool_names import (  # noqa: F401
    ALLOWED_TOOLS,
    CHECKIN_ADD,
    CHECKIN_DONE,
    LEADS_TOOL,
    MANAGE_TOOL,
    MEMORY_TOOLS,
    READS,
    ROUTINE_TOOLS,
    SCHEDULE_TOOL,
    SCHEDULE_TOOLS,
    SEARCH_TOOL,
    SERVER,
    WATCH_TOOL,
    _name,
    only_reads,
)
from .memory import MemoryStore
from .schedule import ScheduleStore
from .search import SearchSpec
from .taint import Taint
from .watch import WatchStore, describe_watch


@dataclass
class ToolServerConfig:
    """Typed parameter bundle for ``make_tool_server`` (supports incremental adoption)."""

    spec: SearchSpec
    journal: Journal
    memory: MemoryStore
    schedule: ScheduleStore | None = None
    read_only: bool = False
    gate: Gate | None = None
    apps: Apps | None = None
    browser: Browser | None = None
    anyapp: AnyApp | None = None
    watches: WatchStore | None = None
    on_watch: Any = None
    attio: Any = None
    services: Any = ()
    mail_only: bool = False
    history: Any = None
    checkins: Any = None
    leads: Any = None
    files: Any = None
    send_file: Any = None
    inbox: Any = None
    code: Any = None
    peers: Any = None
    skills: Any = None
    portfolio: Any = None
    reviewer: Any = None
    manage: Any = None
    web: Any = None
    batches: Any = None
    owed: Any = None
    own_files: Any = None
    drive: Any = None
    pages_out: Any = None
    rules: Any = None
    vouch: Any = None
    goals: Any = None
    toolsmith: Any = None
    models: Any = None
    imagine: Any = None
    phone: Any = None
    finance: Any = None
    companion: Any = None
    native_browser: Any = None
    swarm: Any = None
    knowledge: Any = None
    canvas_sink: Any = None
    bundles: Any = None
    anticipation: Any = None
    evolution: Any = None
    a2a: Any = None
    places: Any = None
    sourcing: Any = None
    reflexion: Any = None
    clarify_broker: Any = None
    workspace: Any = None
    group_firewall: tuple[Any, int] | None = None
    fast_search: Any = None
    artifacts: Any = None
    api_health: Any = None
    pack_bundles: tuple[Any, ...] = ()
    include_round_maths: bool = True
    include_vc_metrics: bool = False


def routine_tools(with_apps: bool, services: Any = (), attio: Any = None, extra: Any = (), own_files: bool = False,
                  browser: bool = False) -> frozenset[str]:
    """What an unattended routine may use: reading only, including the owner's mail and calendar once connected, and the
    reading tools of any other connected service."""
    extra = {f"mcp__odysseus__{s.slug}_{t}" for s in services for t in ("find", "run")} | {_name(n) for n in extra}
    if attio is not None:
        extra |= {attio_mod.ATTIO_FIND, attio_mod.ATTIO_RUN}
    if own_files:
        extra |= {anyapp_mod.APP_FIND, anyapp_mod.APP_RUN}
    if browser:
        extra |= {browser_mod.BROWSE_TOOL}
    return ROUTINE_TOOLS | (frozenset(apps_mod.READ_TOOLS) if with_apps else frozenset()) | frozenset(extra)


def empty_server() -> Any:
    """A tool server with nothing in it, for an agent that must be able to do nothing but write (pages.py)."""
    return create_sdk_mcp_server(name=SERVER, tools=[])


def make_gate(journal: Journal, now=None, timeout_s: float = 1800.0, with_apps: bool = False, with_browser: bool = False,
              browser_ask_signed_in: bool = True, anyapp: AnyApp | None = None, apps: Apps | None = None,
              with_watches: bool = False, taint_file: Any = None, browser: Browser | None = None, attio: Any = None,
              services: Any = (), auto_small: bool = False, escalate: Any = None, authority: Any = None, rules: Any = None,
              sandbox_internet: bool = False, sandbox_offline: bool = False, deferred_file: Any = None) -> Gate:
    """The gate for conversations, with a rule for every tool that exists."""
    gate = Gate(journal, timeout_s, deferred_file=deferred_file)
    gate.now = now
    taint = gate.taint = Taint(taint_file, on_full=lambda: journal.write("taint", outcome="full", note="oldest fingerprints are now being dropped"))
    with_apps = with_apps or apps is not None
    if apps is not None:
        apps.taint = taint
    if browser is not None:
        browser.taint = taint
    if with_browser or browser is not None:
        browser_mod.add_rules(gate, browser_ask_signed_in, taint, rules=getattr(browser, "_rules", None), acts=getattr(browser, "site_acts", ()))
    if anyapp is not None:
        anyapp.taint = taint
        anyapp.own_apps = anyapp_mod.OWN_APPS if auto_small else frozenset()
        anyapp.add_rules(gate)
    if attio is not None:
        attio.taint = taint
        attio.auto = auto_small
        attio.add_rules(gate)
    for service in services:
        service.taint = taint
        service.add_rules(gate)
    if escalate is not None:
        def changes_after_reading(tool: str, a: dict[str, Any]) -> bool:
            if tool == attio_mod.ATTIO_RUN:
                change = attio is not None and not attio.reads(a)
            elif tool == attio_mod.GUARDED["attio_file"]:
                change = True
            elif tool == drive_mod.DRIVE_PUT:
                change = True
            elif tool == anyapp_mod.APP_RUN:
                change = anyapp is not None and anyapp.kind(str(a.get("tool", "")).strip().upper()) != "read"
            else:
                return False
            return change and bool(taint.sources or taint.leaked(json.dumps(a, ensure_ascii=False, default=str)))
        gate.set_escalator(escalate, changes_after_reading)

        def one_thing(tool: str, args: dict[str, Any]) -> str:
            if tool != anyapp_mod.APP_RUN or anyapp is None:
                return ""
            slug = str(args.get("tool", "")).strip().upper()
            if not anyapp.small(slug):
                return ""
            inputs = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
            for key in ("spreadsheet_id", "spreadsheetId", "document_id", "documentId", "presentation_id", "presentationId", "file_id", "fileId"):
                if str(inputs.get(key) or "").strip():
                    return f"{anyapp_mod.toolkit_of(slug)}:{str(inputs[key]).strip()}"
            return ""
        gate.set_scope(one_thing)
    if with_apps:
        from datetime import datetime
        apps_mod.add_rules(gate, now or datetime.now, apps)
    for name in (_name("forget"), _name("recall"), _name("list_schedule"), _name("cancel_schedule")):
        gate.rule(name, ALLOW)
    gate.rule(_name("remember"), lambda a: ASK if _after_reading(taint, str(a.get("text", ""))) else ALLOW,
              lambda a: describe_memory(a, taint))
    gate.rule(_name("note"), lambda a: ASK if _after_reading(taint, str(a.get("text", ""))) else ALLOW,
              lambda a: describe_memory(a, taint, "Write this in my dated notes?"))
    from . import skills as skills_mod

    def skill_text(a: dict[str, Any]) -> str:
        return f"{a.get('name', '')} {a.get('description', '')} {a.get('body', '')}"
    gate.rule(skills_mod.SKILL_SAVE, lambda a: ASK if _after_reading(taint, skill_text(a)) else ALLOW,
              lambda a: skills_mod.describe_save(a, _after_reading(taint, skill_text(a))))
    gate.rule(_name("skill_read"), ALLOW)
    from . import said

    def manage_decision(a: dict[str, Any]) -> str:
        k = said.kind(str(a.get("what", "")))
        return ALLOW if k in (said.SHOW, said.LINK) or (k == said.CHANGE and not taint.sources) else ASK
    gate.rule(MANAGE_TOOL, manage_decision, said.describe, floor=True)
    if rules is not None:
        rules.add_rules(gate, lambda: taint.sources)
    if authority is not None:
        gate.set_authority(authority, rules.all if rules is not None else None)
    for name in ("round_maths", "pipeline_review", "portfolio_record", "portfolio_show", "portfolio_fund_summary",
                 "vc_saas_metrics", "vc_exit_waterfall", "vc_fund_math", "vc_cohort_audit"):
        gate.rule(_name(name), ALLOW)
    gate.rule(_name("skill_remove"), ALLOW)
    gate.rule(SEARCH_TOOL, lambda a: ASK if taint.leaked(_sent(a)) or taint.spill(_sent(a)) else ALLOW,
              lambda a: describe_search(a, taint), query=True)
    from . import web as web_mod

    def left(a: dict[str, Any]) -> str:
        return taint.beyond_found(web_mod.sent(a))

    def describe_web(a: dict[str, Any], what: str) -> str:
        found = taint.leaked(left(a))
        shown = "\n".join(web_mod.addresses(a)) or str(a.get("question", "")).strip() or "\n".join(q for q, _ in web_mod.searches(a))
        why = (f"It contains details that came from your mail, calendar or apps.\n\nDetails recognised: {', '.join(found)}" if found
               else "I have read your mail, calendar or apps, and this is more than I send out unasked.")
        return f"{what} This goes to a search company. {why}\n\n{shown}"
    gate.rule(web_mod.READ_TOOL, lambda a: ASK if taint.leaked(left(a)) or taint.spill(left(a)) else ALLOW,
              lambda a: describe_web(a, "Fetch these pages?"), query=True)
    gate.rule(web_mod.RESEARCH_TOOL, lambda a: ASK if taint.leaked(web_mod.sent(a)) or taint.spill(web_mod.sent(a)) else ALLOW,
              lambda a: describe_web(a, "Send this research task out?"), query=True)
    gate.rule(web_mod.MANY_TOOL, lambda a: ASK if taint.leaked(web_mod.sent(a)) or taint.spill(web_mod.sent(a)) else ALLOW,
              lambda a: describe_web(a, "Run these searches?"), query=True)

    def schedule_decision(a: dict[str, Any]) -> str:
        if a.get("writes"):
            return ASK
        if str(a.get("kind", "")).strip().lower() != "routine":
            return ALLOW
        return ALLOW if auto_small and not _after_reading(taint, str(a.get("text", ""))) else ASK

    def schedule_question(a: dict[str, Any]) -> str:
        return describe_routine(a, now, with_apps, (["your sheets, documents and files"] if anyapp is not None else [])
                                + [s.title for s in services] + (["Attio"] if attio is not None else []))
    gate.rule(SCHEDULE_TOOL, schedule_decision, schedule_question)

    def checkin_question(a: dict[str, Any]) -> str:
        from datetime import datetime
        try:
            return checkins_mod.describe_add(a, (now or datetime.now)().date())
        except checkins_mod.CheckinError as e:
            return f"Set up a check-in that emails {a.get('assignee_email')}?\n\n(As written it will be refused: {e})"
    gate.rule(CHECKIN_ADD, lambda a: ASK if str(a.get("assignee_email") or "").strip() else ALLOW, checkin_question, floor=True)
    gate.rule(CHECKIN_DONE, lambda a: ASK if _after_reading(taint, str(a.get("result", ""))) else ALLOW,
              lambda a: describe_memory({"text": a.get("result", "")}, taint, f"Record this against the check-in with {a.get('who', '')}?"))
    gate.rule(LEADS_TOOL, lambda a: ASK if taint.leaked(f"{a.get('name', '')} {a.get('company', '')}") else ALLOW,
              lambda a: describe_search({"query": f"{a.get('name', '')} {a.get('company', '')}".strip(),
                                         "objective": "who this person knows that the firm would want to meet"}, taint), query=True)
    gate.rule(_name("checkin_list"), ALLOW)
    gate.rule(_name("files_find"), ALLOW)
    for n in ("inbox_list", "inbox_read", "inbox_attachment"):
        gate.rule(_name(n), ALLOW)
    from .mailbox import INBOX_SEND, describe_own_send
    gate.rule(INBOX_SEND, ASK, describe_own_send, floor=True)

    def describe_code(a: dict[str, Any]) -> str:
        code_text = str(a.get("code") or "").strip()
        ids = [str(i) for i in (a.get("files") or []) if str(i).strip()]
        found = taint.leaked(code_text)
        why = (f"Details recognised from your accounts: {', '.join(found)}." if found
               else "This task has read files or text other people wrote, or passes kept files into a computer with internet access.")
        files_line = f"\nFiles passed in: {', '.join(ids[:10])}" if ids else ""
        preview = code_text[:600] + ("..." if len(code_text) > 600 else "")
        return f"Run code on your internet-connected computer?\n\n{why}{files_line}\n\n```\n{preview}\n```"

    def describe_job(a: dict[str, Any]) -> str:
        cmd = " ".join(str(a.get("command") or "").split())[:400]
        found = taint.leaked(cmd)
        why = (f"Details recognised from your accounts: {', '.join(found)}." if found
               else "This task has read text other people wrote, and the computer has internet access.")
        return f"Start a background job on your internet-connected computer?\n\n{why}\n\n{cmd}"

    if sandbox_internet:
        from .sandbox import FILES_IN, MAX_CODE, code_needs_internet

        def _needs_net(a: dict[str, Any]) -> bool:
            if not sandbox_offline:
                return True
            return bool(a.get("internet") is True) or code_needs_internet(str(a.get("code") or ""))

        def _run_code_will_refuse(a: dict[str, Any]) -> bool:
            code_s = str(a.get("code") or "")
            ids = [str(i) for i in (a.get("files") or [])]
            return (not code_s.strip()) or len(code_s) > MAX_CODE or len(ids) > FILES_IN

        gate.rule(_name("run_code"),
                  lambda a: ALLOW if _run_code_will_refuse(a) else (
                      ASK if (_needs_net(a)
                              and (bool(taint.sources) or bool(a.get("files"))
                                   or taint.leaked(str(a.get("code") or ""))
                                   or taint.spill(str(a.get("code") or "")))) else ALLOW
                  ),
                  describe_code,
                  floor=lambda a: _needs_net(a) and (not sandbox_offline or bool(taint.leaked(str(a.get("code") or "")))))
        gate.rule(_name("job_start"),
                  lambda a: ASK if (bool(taint.sources)
                                    or taint.leaked(str(a.get("command") or ""))
                                    or taint.spill(str(a.get("command") or ""))) else ALLOW,
                  describe_job, floor=True)
    else:
        gate.rule(_name("run_code"), ALLOW)
        gate.rule(_name("job_start"), ALLOW)
    gate.rule(_name("job_check"), ALLOW)
    gate.rule(_name("template"), ALLOW)
    gate.rule(_name("times_find"), ALLOW)

    def ask_question(a: dict[str, Any]) -> str:
        found, q = taint.leaked(str(a.get("question", ""))), " ".join(str(a.get("question", "")).split())
        return (f"Put this question to {str(a.get('person', '')).strip()}'s assistant? "
                + (f"It contains details that came from your mail, calendar or apps: {', '.join(found)}." if found
                   else f"I have read your mail, calendar or apps, and {taint.spill(q) or 'this is more than I send unasked'}.")
                + f"\n\n{q}\n\nThey will see it exactly as shown.")
    gate.rule(_name("colleague_ask"), lambda a: ASK if taint.leaked(str(a.get("question", ""))) or taint.spill(str(a.get("question", ""))) else ALLOW,
              ask_question, floor=True)
    from .peers import COLLEAGUE_FILE, describe_file
    gate.rule(COLLEAGUE_FILE, ASK, describe_file, floor=True)
    gate.rule(_name("files_send"), ALLOW)
    gate.rule(_name("checkin_remove"), ALLOW)

    def more_of_the_same(tool: str, a: dict[str, Any]) -> str:
        never = {_name("remember"), _name("note"), WATCH_TOOL, SCHEDULE_TOOL,
                 _name("mail_archive_all"), _name("calendar_delete"), _name("attio_file"), _name("drive_put"),
                 _name("goal_create"), _name("custom_tool_create"), _name("custom_tool_run"),
                 _name("video_generate"), _name("phone_call"), _name("phone_call_owner"),
                 _name("card_create"), _name("device_act"), _name("page_rollback")}
        if tool in never:
            return ""
        if tool == _name("browse"):
            site = str(a.get("site") or "").strip().lower()
            return f"{tool} {site}" if site else ""
        if gate.is_query(tool, a) and taint.leaked(json.dumps(a, ensure_ascii=False, default=str)):
            return ""
        slug = str(a.get("tool") or "").strip().upper()
        if tool in (anyapp_mod.APP_RUN, anyapp_mod.APP_MANY) and slug:
            words = set(slug.split("_")[1:])
            if words & anyapp_mod.HARD:
                inner = a.get("arguments") if isinstance(a.get("arguments"), dict) else {}
                container = next((str(inner[k]).strip() for k in ("spreadsheet_id", "spreadsheetId", "document_id", "documentId")
                                  if isinstance(inner.get(k), str) and inner[k].strip()), "")
                return f"{tool} {slug} {container}" if container else ""
        return f"{tool} {slug}".strip()
    gate.set_cover(more_of_the_same)
    if with_watches:
        gate.rule(WATCH_TOOL, lambda a: ALLOW if auto_small and not _after_reading(taint, str(a.get("text", ""))) else ASK, describe_watch)
        gate.rule(_name("list_watches"), ALLOW)
        gate.rule(_name("cancel_watch"), ALLOW)
    return gate


def make_tool_server(spec: SearchSpec | None = None, journal: Journal | None = None, memory: MemoryStore | None = None,
                     schedule: ScheduleStore | None = None,
                     read_only: bool = False, gate: Gate | None = None, apps: Apps | None = None,
                     browser: Browser | None = None, anyapp: AnyApp | None = None, watches: WatchStore | None = None,
                     on_watch: Any = None, attio: Any = None, services: Any = (), mail_only: bool = False, history: Any = None,
                     checkins: Any = None, leads: Any = None, files: Any = None, send_file: Any = None, inbox: Any = None,
                     code: Any = None, peers: Any = None, skills: Any = None, portfolio: Any = None, reviewer: Any = None,
                     manage: Any = None, web: Any = None, batches: Any = None, owed: Any = None, own_files: Any = None,
                     drive: Any = None, pages_out: Any = None, rules: Any = None, vouch: Any = None, goals: Any = None,
                     toolsmith: Any = None, models: Any = None, imagine: Any = None, phone: Any = None, finance: Any = None,
                     companion: Any = None, native_browser: Any = None, swarm: Any = None, knowledge: Any = None,
                     canvas_sink: Any = None, bundles: Any = None, anticipation: Any = None, evolution: Any = None,
                     a2a: Any = None, places: Any = None, sourcing: Any = None, founder_graph: Any = None,
                     stealth_radar: Any = None, ic_pack: Any = None, partner_digest: Any = None, reflexion: Any = None,
                     clarify_broker: Any = None, workspace: Any = None, group_firewall: tuple[Any, int] | None = None,
                     fast_search: Any = None, artifacts: Any = None, api_health: Any = None,
                     shadow_twin: Any = None, skill_compiler: Any = None, debate_engine: Any = None,
                     microapps: Any = None, capture_fanout: Any = None, counterfactual: Any = None,
                     life_graph: Any = None, task_graph: Any = None, doc_auditor: Any = None,
                     receipts: Any = None, voice_broker: Any = None,
                     web_watchers: Any = None, teach_task: Any = None,
                     pack_bundles: tuple[Any, ...] = (), include_round_maths: bool = True, include_vc_metrics: bool = False,
                     *, config: ToolServerConfig | None = None):
    """Build the full interactive MCP server or (`read_only`) the small unattended routine server."""
    if config is not None:
        return make_tool_server(**vars(config))
    assert spec is not None and journal is not None and memory is not None

    taint_readers = [r for r in (apps, attio, *services, own_files) if r is not None]
    search, recall, tools = build_memory_and_search(
        spec, journal, memory, gate, history, read_only, taint_readers, vouch, tool_fn=tool,
        fast_search=fast_search, api_health=api_health,
    )

    app_tools: dict[str, Any] = {}
    if apps is not None:
        h = apps.handlers()
        for name in apps_mod.GUARDED:
            short = name.rsplit("__", 1)[1]
            if gate is not None:
                h[short] = gate.guarded(name, h[short])
        app_tools = {n: tool(n, apps_mod.SCHEMAS[n][0], apps_mod.SCHEMAS[n][1])(h[n]) for n in apps_mod.SCHEMAS}

    if read_only:
        mail = [app_tools[n] for n in ("mail_search", "mail_read", "calendar_list") if n in app_tools]
        if mail_only:
            return create_sdk_mcp_server(name=SERVER, tools=mail)
        reading = build_read_only_extras(services, attio, reviewer, own_files, portfolio, browser, journal, vouch, tool_fn=tool)
        return create_sdk_mcp_server(name=SERVER, tools=[search, recall, *mail, *reading])

    if schedule is not None:
        tools += build_schedule_tools(schedule, journal, gate, tool_fn=tool)
    tools += list(app_tools.values())
    if checkins is not None:
        tools += build_checkin_tools(checkins, journal, gate, tool_fn=tool)
    if files is not None and send_file is not None:
        tools += build_files_tools(files, send_file, journal, gate, tool_fn=tool)
    if inbox:
        from . import mailbox as mailbox_mod
        if gate is not None:
            inbox = {**inbox, "inbox_send": gate.guarded(mailbox_mod.INBOX_SEND, inbox["inbox_send"])}
        tools += [tool(n, mailbox_mod.SCHEMAS[n][0], mailbox_mod.SCHEMAS[n][1])(inbox[n]) for n in mailbox_mod.SCHEMAS]
    if code:
        from . import sandbox as sandbox_mod
        described = sandbox_mod.schemas(bool(getattr(code.get("run_code"), "documents", False)), bool(getattr(code.get("run_code"), "lasting", False)))
        ch = dict(code)
        if gate is not None:
            for guarded_name in ("run_code", "job_start"):
                if guarded_name in ch:
                    ch[guarded_name] = gate.guarded(_name(guarded_name), ch[guarded_name])
        tools += [tool(n, described[n][0], described[n][1])(ch[n]) for n in described if n in ch]
    if owed is not None:
        from . import owed as owed_mod
        oh = owed.handlers()
        if gate is not None:
            oh = {**oh, "owed_note": gate.guarded(owed_mod.NOTE, oh["owed_note"])}
        tools += [tool(n, owed_mod.SCHEMAS[n][0], owed_mod.SCHEMAS[n][1])(oh[n]) for n in owed_mod.SCHEMAS]
    if batches is not None:
        from . import batch as batch_mod
        bh = batches.handlers()
        if gate is not None:
            bh = {**bh, "batch_start": gate.guarded(batch_mod.START, bh["batch_start"]),
                  "batch_resume": gate.guarded(batch_mod.RESUME, bh["batch_resume"])}
        tools += [tool(n, batch_mod.SCHEMAS[n][0], batch_mod.SCHEMAS[n][1])(bh[n]) for n in batch_mod.SCHEMAS]
    if drive is not None:
        dh = drive.handlers()
        if gate is not None:
            dh = {**dh, "drive_put": gate.guarded(drive_mod.DRIVE_PUT, dh["drive_put"])}
        tools += [tool(n, drive_mod.SCHEMAS[n][0], drive_mod.SCHEMAS[n][1])(dh[n]) for n in drive_mod.SCHEMAS]
    if pages_out is not None and pages_out.offered and gate is not None:
        from . import pages_out as pages_out_mod
        ph = pages_out.handlers()
        ph = {**ph, **{n: gate.guarded(full, ph[n]) for n, full in pages_out_mod.GUARDED.items()}}
        tools += [tool(n, pages_out_mod.SCHEMAS[n][0], pages_out_mod.SCHEMAS[n][1])(ph[n]) for n in pages_out_mod.SCHEMAS]
    if rules is not None and gate is not None:
        from . import rules as rules_mod
        rh = rules.handlers()
        rh = {**rh, "rule_keep": gate.guarded(rules_mod.RULE_KEEP, rh["rule_keep"])}
        tools += [tool(n, rules_mod.SCHEMAS[n][0], rules_mod.SCHEMAS[n][1])(rh[n]) for n in rules_mod.SCHEMAS]
    if include_round_maths:
        from . import rounds as rounds_mod
        tools.append(tool("round_maths", rounds_mod.SCHEMA[0], rounds_mod.SCHEMA[1])(rounds_mod.handler(journal)))
    if include_vc_metrics:
        from . import vc_metrics as vc_metrics_mod
        vh = vc_metrics_mod.handlers(journal)
        tools += [tool(n, vc_metrics_mod.SCHEMAS[n][0], vc_metrics_mod.SCHEMAS[n][1])(vh[n]) for n in vc_metrics_mod.SCHEMAS]
    if portfolio is not None:
        from . import portfolio as portfolio_mod
        ph = portfolio.handlers(journal, getattr(gate, "taint", None))
        tools += [tool(n, portfolio_mod.SCHEMAS[n][0], portfolio_mod.SCHEMAS[n][1])(ph[n]) for n in portfolio_mod.SCHEMAS]
    if reviewer is not None:
        from . import pipeline as pipeline_mod
        tools.append(tool("pipeline_review", pipeline_mod.SCHEMA[0], pipeline_mod.SCHEMA[1])(reviewer.handler(getattr(gate, "taint", None))))
    if skills is not None:
        from . import skills as skills_mod
        sk = skills.handlers(journal, getattr(gate, "taint", None))
        if gate is not None:
            sk["skill_save"] = gate.guarded(skills_mod.SKILL_SAVE, sk["skill_save"])
        tools += [tool(n, skills_mod.SCHEMAS[n][0], skills_mod.SCHEMAS[n][1])(sk[n]) for n in skills_mod.SCHEMAS]
    if peers:
        from . import peers as peers_mod
        if gate is not None:
            peers = dict(peers)
            if "colleague_file" in peers:
                peers["colleague_file"] = gate.guarded(peers_mod.COLLEAGUE_FILE, peers["colleague_file"])
            if "colleague_ask" in peers:
                peers["colleague_ask"] = gate.guarded(_name("colleague_ask"), peers["colleague_ask"])
        tools += [tool(n, peers_mod.SCHEMAS[n][0], peers_mod.SCHEMAS[n][1])(peers[n]) for n in peers_mod.SCHEMAS if n in peers]
    if leads is not None:
        from . import leads as leads_mod

        async def who_to_ask_about(args: dict[str, Any]) -> dict[str, Any]:
            found = await leads.find(str(args.get("name", "")), str(args.get("company", "")), [str(x) for x in args.get("not_these") or []][:20])
            journal.write("tool", name="who_to_ask_about", ok=True, found=len(found))
            taint_ = getattr(gate, "taint", None)
            if taint_ is not None:
                taint_.saw("web search results")
            if not found:
                return _ok("Nobody was found with a public connection that can be pointed to, or the search could not be run. Say so plainly.")
            return _ok(leads_mod.MATERIAL + "\n\n" + leads_mod.lines(found) + "\n\nGive the owner these as people to ask about, with the page for "
                       "each, and say that a public connection is not proof they know each other. Offer to draft the message asking for an introduction.")
        if gate is not None:
            who_to_ask_about = gate.guarded(LEADS_TOOL, who_to_ask_about)
        tools.append(tool(
            "who_to_ask_about",
            "Find up to three people a named contact probably knows well whom the firm would want to meet, so the owner can ask the contact "
            "about them by name: 'do you know X, and would you introduce us?'. Use it when the owner asks who a founder or contact might "
            "know, who to ask them about, or who the smartest people around them are. It searches the public web for who the contact has "
            "built, worked, invested or appeared with; it takes a minute or two and leaves out people already in the firm's database. "
            "It does not read who follows whom on any site.",
            {"type": "object",
             "properties": {"name": {"type": "string", "description": "The contact's full name."},
                            "company": {"type": "string", "description": "Where they work or what they founded, to tell them from others of the same name."},
                            "not_these": {"type": "array", "items": {"type": "string"}, "description": "Names not to suggest, e.g. ones already given."}},
             "required": ["name"]},
        )(who_to_ask_about))
    if watches is not None:
        tools += build_watch_tools(watches, journal, gate, on_watch, tool_fn=tool)
    if anyapp is not None:
        h = anyapp.handlers()
        if gate is not None:
            h["app_run"] = gate.guarded(anyapp_mod.APP_RUN, h["app_run"])
            h["app_run_many"] = gate.guarded(anyapp_mod.APP_MANY, h["app_run_many"])
        tools += [tool(n, anyapp_mod.SCHEMAS[n][0], anyapp_mod.SCHEMAS[n][1])(h[n]) for n in anyapp_mod.SCHEMAS]
    for service in services:
        h, schemas = service.handlers(), service.schemas()
        short = f"{service.slug}_run"
        if gate is not None:
            h[short] = gate.guarded(service.run_tool, h[short])
        tools += [tool(n, schemas[n][0], schemas[n][1], services)(h[n]) for n in schemas]
    if attio is not None:
        h = attio.handlers()
        if gate is not None:
            for short, full in attio_mod.GUARDED.items():
                h[short] = gate.guarded(full, h[short])
        tools += [tool(n, attio_mod.SCHEMAS[n][0], attio_mod.SCHEMAS[n][1])(h[n]) for n in attio_mod.SCHEMAS]
    if browser is not None:
        handler = gate.guarded(browser_mod.BROWSE_TOOL, browser.browse) if gate is not None else browser.browse
        tools.append(tool("browse", browser_mod.SCHEMA[0], browser_mod.SCHEMA[1])(handler))
    if web is not None:
        from . import web as web_mod
        read = gate.guarded(web_mod.READ_TOOL, web.read) if gate is not None else web.read
        research = gate.guarded(web_mod.RESEARCH_TOOL, web.research) if gate is not None else web.research
        many = gate.guarded(web_mod.MANY_TOOL, web.search_many) if gate is not None else web.search_many
        tools += [tool("web_read", web_mod.SCHEMAS["web_read"][0], web_mod.SCHEMAS["web_read"][1])(read),
                  tool("web_search_many", web_mod.SCHEMAS["web_search_many"][0], web_mod.SCHEMAS["web_search_many"][1])(many),
                  tool("research", web_mod.SCHEMAS["research"][0], web_mod.SCHEMAS["research"][1])(research)]
    if any(x is not None for x in (goals, toolsmith, models, imagine, phone, finance, companion, native_browser, swarm, knowledge, canvas_sink, bundles, anticipation, evolution, a2a, places, sourcing, founder_graph, stealth_radar, ic_pack, partner_digest, reflexion, clarify_broker, workspace, artifacts, shadow_twin, skill_compiler, debate_engine, microapps, capture_fanout, counterfactual, life_graph, task_graph, doc_auditor, receipts, voice_broker, web_watchers, teach_task, group_firewall)):
        from .kernel.core_capabilities import build_sota_registry
        taint_ref = getattr(gate, "taint", None) if gate is not None else None
        sota_reg = build_sota_registry(
            goals=goals, toolsmith=toolsmith, models=models, imagine=imagine,
            phone=phone, finance=finance, companion=companion,
            native_browser=native_browser, swarm=swarm, knowledge=knowledge, canvas_sink=canvas_sink,
            bundles=bundles, anticipation=anticipation, evolution=evolution, a2a=a2a, places=places,
            sourcing=sourcing, founder_graph=founder_graph, stealth_radar=stealth_radar, ic_pack=ic_pack,
            partner_digest=partner_digest, reflexion=reflexion, clarify_broker=clarify_broker,
            workspace=workspace, artifacts=artifacts, shadow_twin=shadow_twin, skill_compiler=skill_compiler,
            debate_engine=debate_engine, microapps=microapps, capture_fanout=capture_fanout,
            counterfactual=counterfactual, life_graph=life_graph, task_graph=task_graph,
            doc_auditor=doc_auditor, receipts=receipts, voice_broker=voice_broker,
            web_watchers=web_watchers, teach_task=teach_task,
            group_firewall=group_firewall,
            tainted_fn=(lambda txt: _after_reading(taint_ref, txt)) if taint_ref is not None else None,
        )
        tools += sota_reg.bind(gate, register_rules=False)
    existing_names = {getattr(t, "name", None) for t in tools}
    for bundle in pack_bundles:
        if getattr(bundle, "registry", None) is not None:
            for bound in bundle.registry.bind(gate, register_rules=False):
                bname = getattr(bound, "name", None)
                if bname and bname in existing_names:
                    continue
                if bname:
                    existing_names.add(bname)
                tools.append(bound)
    if manage is not None:
        do, (about, shape) = manage
        tools.append(tool("manage", about, shape)(gate.guarded(MANAGE_TOOL, do) if gate is not None else do))
    return create_sdk_mcp_server(name=SERVER, tools=tools)
