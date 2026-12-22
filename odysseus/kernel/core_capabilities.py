"""Declarative registration of Odysseus v2 Core SOTA Capabilities via CapabilityRegistry.

Replaces repetitive manual Lock-1 + Lock-2 boilerplate in tools.py with one auditable,
fail-closed declarative registry binding Goals, Dynamic Toolsmith, Multi-Model Router,
Multimodal Studio, Phone Concierge, Scoped Finance/Plaid, and Local Companion.
"""
from __future__ import annotations

from typing import Any

from ..gate import ALLOW, ASK
from .registry import CHANGE, REACH, READ, CapabilityRegistry, CapabilitySpec


def build_sota_registry(
    *,
    goals: Any = None,
    toolsmith: Any = None,
    models: Any = None,
    imagine: Any = None,
    phone: Any = None,
    finance: Any = None,
    companion: Any = None,
    native_browser: Any = None,
    swarm: Any = None,
    knowledge: Any = None,
    canvas_sink: Any = None,
    bundles: Any = None,
    anticipation: Any = None,
    evolution: Any = None,
    a2a: Any = None,
    places: Any = None,
    sourcing: Any = None,
    founder_graph: Any = None,
    stealth_radar: Any = None,
    ic_pack: Any = None,
    partner_digest: Any = None,
    reflexion: Any = None,
    clarify_broker: Any = None,
    workspace: Any = None,
    artifacts: Any = None,
    shadow_twin: Any = None,
    skill_compiler: Any = None,
    debate_engine: Any = None,
    microapps: Any = None,
    capture_fanout: Any = None,
    counterfactual: Any = None,
    life_graph: Any = None,
    task_graph: Any = None,
    doc_auditor: Any = None,
    receipts: Any = None,
    voice_broker: Any = None,
    web_watchers: Any = None,
    teach_task: Any = None,
    group_firewall: tuple[Any, int] | None = None,
    tainted_fn: Any = None,
) -> CapabilityRegistry:
    """Assemble all active Core SOTA Capabilities into one audited CapabilityRegistry."""
    reg = CapabilityRegistry()

    if goals is not None:
        from .. import goals as goals_mod
        gh = goals.handlers()
        tcheck = tainted_fn or (lambda _txt: [])
        reg.register(CapabilitySpec(
            name="goal_list", description=goals_mod.SCHEMAS["goal_list"][0], schema=goals_mod.SCHEMAS["goal_list"][1],
            handler=gh["goal_list"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="goal_get", description=goals_mod.SCHEMAS["goal_get"][0], schema=goals_mod.SCHEMAS["goal_get"][1],
            handler=gh["goal_get"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="goal_create", description=goals_mod.SCHEMAS["goal_create"][0], schema=goals_mod.SCHEMAS["goal_create"][1],
            handler=gh["goal_create"], risk=CHANGE, never_cover=True,
            decide=lambda a: ASK if tcheck(f"{a.get('title', '')} {a.get('objective', '')} {a.get('steps', '')}") else ALLOW,
            describe=lambda a: goals_mod.describe_goal_write(a, "Create persistent multi-day goal", tcheck(f"{a.get('title', '')} {a.get('objective', '')}")),
        ))
        reg.register(CapabilitySpec(
            name="goal_update", description=goals_mod.SCHEMAS["goal_update"][0], schema=goals_mod.SCHEMAS["goal_update"][1],
            handler=gh["goal_update"], risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('wait_detail', '')} {a.get('note', '')} {a.get('add_steps', '')}") else ALLOW,
            describe=lambda a: goals_mod.describe_goal_write(a, "Update persistent goal", tcheck(f"{a.get('wait_detail', '')} {a.get('note', '')}")),
        ))
        reg.register(CapabilitySpec(
            name="goal_step", description=goals_mod.SCHEMAS["goal_step"][0], schema=goals_mod.SCHEMAS["goal_step"][1],
            handler=gh["goal_step"], risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('note', '')}") else ALLOW,
            describe=lambda a: goals_mod.describe_goal_write(a, "Update goal step", tcheck(f"{a.get('note', '')}")),
        ))

    if toolsmith is not None:
        from .. import toolsmith as toolsmith_mod
        th = toolsmith.handlers()
        reg.register(CapabilitySpec(
            name="custom_tool_list", description=toolsmith_mod.SCHEMAS["custom_tool_list"][0],
            schema=toolsmith_mod.SCHEMAS["custom_tool_list"][1], handler=th["custom_tool_list"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="custom_tool_delete", description=toolsmith_mod.SCHEMAS["custom_tool_delete"][0],
            schema=toolsmith_mod.SCHEMAS["custom_tool_delete"][1], handler=th["custom_tool_delete"],
            risk=CHANGE, decide=ASK, describe=lambda a: f"Delete custom tool `{a.get('name', '')}`?",
        ))
        reg.register(CapabilitySpec(
            name="custom_tool_create", description=toolsmith_mod.SCHEMAS["custom_tool_create"][0],
            schema=toolsmith_mod.SCHEMAS["custom_tool_create"][1], handler=th["custom_tool_create"],
            risk=REACH, floor=True, never_cover=True, decide=ASK, describe=toolsmith.describe_create,
        ))
        reg.register(CapabilitySpec(
            name="custom_tool_run", description=toolsmith_mod.SCHEMAS["custom_tool_run"][0],
            schema=toolsmith_mod.SCHEMAS["custom_tool_run"][1], handler=th["custom_tool_run"],
            risk=CHANGE, floor=True, never_cover=True, decide=toolsmith._run_decision, describe=toolsmith.describe_run,
        ))

    if models is not None and models.offered:
        mh, mschemas = models.handlers(), models.schemas()
        if "ask_grok" in mh:
            reg.register(CapabilitySpec(
                name="ask_grok", description=mschemas["ask_grok"][0], schema=mschemas["ask_grok"][1],
                handler=mh["ask_grok"], risk=READ, query=True, taint_egress_fields=("query", "handles"),
                describe=lambda a: models._describe_outbound("Send this query to real-time X / web intelligence?", str(a.get("query", ""))),
            ))
        if "analyze_media" in mh:
            reg.register(CapabilitySpec(
                name="analyze_media", description=mschemas["analyze_media"][0], schema=mschemas["analyze_media"][1],
                handler=mh["analyze_media"], risk=READ, query=True, taint_egress_fields=("prompt",),
                describe=lambda a: models._describe_outbound(f"Send kept file {a.get('file_id', '')} to an external media analysis model?", str(a.get("prompt", ""))),
            ))
        if "ask_specialist" in mh:
            reg.register(CapabilitySpec(
                name="ask_specialist", description=mschemas["ask_specialist"][0], schema=mschemas["ask_specialist"][1],
                handler=mh["ask_specialist"], risk=READ, query=True, taint_egress_fields=("prompt",),
                describe=lambda a: models._describe_outbound(f"Send this prompt to external specialist model ({a.get('provider', 'auto')})?", str(a.get("prompt", ""))),
            ))

    if imagine is not None and imagine.offered:
        from ..imagine import EST_VIDEO_USD
        ih, ischemas = imagine.handlers(), imagine.schemas()
        if "image_generate" in ih:
            reg.register(CapabilitySpec(
                name="image_generate", description=ischemas["image_generate"][0], schema=ischemas["image_generate"][1],
                handler=ih["image_generate"], risk=READ, query=True, taint_egress_fields=("prompt",),
                describe=lambda a: f"Generate an image with this prompt?\n\n{str(a.get('prompt', ''))[:400]}",
            ))
        if "image_edit" in ih:
            reg.register(CapabilitySpec(
                name="image_edit", description=ischemas["image_edit"][0], schema=ischemas["image_edit"][1],
                handler=ih["image_edit"], risk=READ, query=True, taint_egress_fields=("instruction",),
                describe=lambda a: f"Edit image {a.get('file_id', '')} with this instruction?\n\n{str(a.get('instruction', ''))[:400]}",
            ))
        if "video_generate" in ih:
            reg.register(CapabilitySpec(
                name="video_generate", description=ischemas["video_generate"][0], schema=ischemas["video_generate"][1],
                handler=ih["video_generate"], risk=REACH, floor=True, never_cover=True, decide=ASK,
                describe=lambda a: f"Generate a short video (est. ~${EST_VIDEO_USD:.2f}, provider={a.get('provider', 'auto')})?\n\n{str(a.get('prompt', ''))[:400]}",
            ))

    if phone is not None and phone.offered:
        ph, pschemas = phone.handlers(), phone.schemas()
        reg.register(CapabilitySpec(
            name="phone_call", description=pschemas["phone_call"][0], schema=pschemas["phone_call"][1],
            handler=ph["phone_call"], risk=REACH, floor=True, never_cover=True, decide=ASK, describe=phone.describe_call,
        ))
        if "phone_call_owner" in ph:
            reg.register(CapabilitySpec(
                name="phone_call_owner", description=pschemas["phone_call_owner"][0], schema=pschemas["phone_call_owner"][1],
                handler=ph["phone_call_owner"], risk=REACH, floor=True, never_cover=True, decide=ASK, describe=phone.describe_owner_call,
            ))
        reg.register(CapabilitySpec(
            name="phone_status", description=pschemas["phone_status"][0], schema=pschemas["phone_status"][1],
            handler=ph["phone_status"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="phone_hangup", description=pschemas["phone_hangup"][0], schema=pschemas["phone_hangup"][1],
            handler=ph["phone_hangup"], risk=READ,
        ))

    if finance is not None and finance.offered:
        fh, fschemas = finance.handlers(), finance.schemas()
        if "card_create" in fh:
            reg.register(CapabilitySpec(
                name="card_create", description=fschemas["card_create"][0], schema=fschemas["card_create"][1],
                handler=fh["card_create"], risk=REACH, floor=True, never_cover=True, decide=ASK, describe=finance.describe_card_create,
            ))
            reg.register(CapabilitySpec(
                name="card_close", description=fschemas["card_close"][0], schema=fschemas["card_close"][1],
                handler=fh["card_close"], risk=READ,
            ))
            reg.register(CapabilitySpec(
                name="card_list", description=fschemas["card_list"][0], schema=fschemas["card_list"][1],
                handler=fh["card_list"], risk=READ,
            ))
        for fname in ("finance_balances", "finance_transactions", "finance_subscriptions"):
            if fname in fh:
                reg.register(CapabilitySpec(
                    name=fname, description=fschemas[fname][0], schema=fschemas[fname][1],
                    handler=fh[fname], risk=READ,
                ))

    if companion is not None and companion.offered:
        ch, cschemas = companion.handlers(), companion.schemas()
        reg.register(CapabilitySpec(
            name="device_status", description=cschemas["device_status"][0], schema=cschemas["device_status"][1],
            handler=ch["device_status"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="device_context", description=cschemas["device_context"][0], schema=cschemas["device_context"][1],
            handler=ch["device_context"], risk=READ,
        ))
        reg.register(CapabilitySpec(
            name="device_screenshot", description=cschemas["device_screenshot"][0], schema=cschemas["device_screenshot"][1],
            handler=ch["device_screenshot"], risk=CHANGE, floor=True,
            decide=lambda a: ASK if (companion._taint is not None and bool(companion._taint.sources)) else ALLOW,
            describe=lambda a: f"Capture a screenshot from local device `{a.get('device') or 'default'}`?",
        ))
        reg.register(CapabilitySpec(
            name="device_act", description=cschemas["device_act"][0], schema=cschemas["device_act"][1],
            handler=ch["device_act"], risk=REACH, floor=True, never_cover=True, decide=ASK, describe=companion.describe_act,
        ))

    if native_browser is not None:
        native_browser.register_into(reg)

    if swarm is not None:
        swarm.register_into(reg)

    if knowledge is not None:
        knowledge.register_into(reg, tainted_fn=tainted_fn)

    if canvas_sink is not None:
        async def _canvas(args: dict[str, Any]) -> dict[str, Any]:
            title = " ".join(str(args.get("title") or "Canvas").split())[:100]
            html = str(args.get("html") or "")
            if not html.strip():
                return {"content": [{"type": "text", "text": "canvas_render requires non-empty HTML."}], "is_error": True}
            await canvas_sink(title, html)
            return {"content": [{"type": "text", "text": f"Rendered live interactive canvas `{title}` in the owner's Web PWA."}]}

        reg.register(CapabilitySpec(
            name="canvas_render",
            description="Render a live interactive HTML/SVG artifact (dashboard, comparison table, itinerary, chart, calculator) directly into the owner's split-pane Web PWA Canvas.",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short title for the canvas pane."},
                    "html": {"type": "string", "description": "Self-contained HTML/CSS/JS document to render in the sandboxed canvas."},
                },
                "required": ["title", "html"],
            },
            handler=_canvas,
            risk=READ,
        ))

    if bundles is not None:
        bundles.register_into(reg)

    if anticipation is not None:
        anticipation.register_into(reg)

    if evolution is not None:
        evolution.register_into(reg)

    if a2a is not None:
        a2a.register_into(reg)

    if places is not None:
        places.register_into(reg)

    if sourcing is not None:
        sourcing.register_into(reg, tainted_fn=tainted_fn)

    if founder_graph is not None:
        founder_graph.register_into(reg, tainted_fn=tainted_fn)

    if stealth_radar is not None:
        stealth_radar.register_into(reg, tainted_fn=tainted_fn)

    if ic_pack is not None:
        ic_pack.register_into(reg, tainted_fn=tainted_fn)

    if partner_digest is not None:
        partner_digest.register_into(reg, tainted_fn=tainted_fn)

    if reflexion is not None:
        reflexion.register_into(reg)

    if clarify_broker is not None:
        clarify_broker.register_into(reg)

    if group_firewall is not None:
        bridge, group_chat_id = group_firewall
        bridge.register_into(reg, group_chat_id=group_chat_id)

    if workspace is not None:
        workspace.register_capabilities(reg)

    if artifacts is not None:
        ah = artifacts.handlers()
        reg.register(CapabilitySpec(
            name="render_pdf", description=artifacts.SCHEMAS["render_pdf"][0],
            schema=artifacts.SCHEMAS["render_pdf"][1], handler=ah["render_pdf"],
            risk=CHANGE, decide=ALLOW,
            describe=lambda a: f"Render PDF `{a.get('filename', 'document.pdf')}`",
        ))
        reg.register(CapabilitySpec(
            name="build_deck", description=artifacts.SCHEMAS["build_deck"][0],
            schema=artifacts.SCHEMAS["build_deck"][1], handler=ah["build_deck"],
            risk=CHANGE, decide=ALLOW,
            describe=lambda a: f"Build slide deck `{a.get('filename', 'deck.pptx')}`",
        ))
        reg.register(CapabilitySpec(
            name="edit_artifact", description=artifacts.SCHEMAS["edit_artifact"][0],
            schema=artifacts.SCHEMAS["edit_artifact"][1], handler=ah["edit_artifact"],
            risk=CHANGE, decide=ALLOW,
            describe=lambda a: f"Edit artifact `{a.get('file_id', '')}`",
        ))
        reg.register(CapabilitySpec(
            name="inspect_artifact", description=artifacts.SCHEMAS["inspect_artifact"][0],
            schema=artifacts.SCHEMAS["inspect_artifact"][1], handler=ah["inspect_artifact"],
            risk=READ,
        ))

    if shadow_twin is not None:
        shadow_twin.register_into(reg)

    if skill_compiler is not None:
        skill_compiler.register_into(reg)

    if debate_engine is not None:
        debate_engine.register_into(reg)

    if microapps is not None:
        microapps.register_into(reg)

    if capture_fanout is not None:
        capture_fanout.register_into(reg, tainted_fn=tainted_fn)

    if counterfactual is not None:
        counterfactual.register_into(reg)

    if life_graph is not None:
        life_graph.register_into(reg, tainted_fn=tainted_fn)

    if task_graph is not None:
        task_graph.register_into(reg, tainted_fn=tainted_fn)

    if doc_auditor is not None:
        doc_auditor.register_into(reg)

    if receipts is not None:
        receipts.register_into(reg)

    if voice_broker is not None:
        voice_broker.register_into(reg, companion=companion)

    if web_watchers is not None:
        web_watchers.register_into(reg, tainted_fn=tainted_fn)

    if teach_task is not None:
        teach_task.register_into(reg, tainted_fn=tainted_fn)

    reg.audit()
    return reg
