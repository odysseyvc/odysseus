"""Regression tests for Approval UX, Executive Approval Cards, and Public-vs-Private Taint Provenance."""
from __future__ import annotations

from pathlib import Path

from odysseus.browser import BROWSE_TOOL, TASK_NEW_WORDS, describe_browse
from odysseus.gate import ASK
from odysseus.journal import Journal
from odysseus.taint import Taint
from odysseus.tools import make_gate


def test_public_web_words_do_not_trigger_spill_while_private_leaks_and_numbers_still_block():
    t = Taint()
    t.add("Private email from ceo@secretcorp.example: confidential board note with project alpha budget lines.")
    t.found(
        "Found public startups on yc-oss: Asha Rao at Vayu Labs, Mira Sen at NovaGrid, "
        "Rohan Mehta at Orbit Robotics, Devika Iyer at Helio Energy."
    )

    # Publicly researched founder & company names should not trip `new_words` / `spill`
    public_task = (
        "Open https://linkedin.com and look up Asha Rao Vayu Labs Mira Sen NovaGrid "
        "Rohan Mehta Orbit Robotics Devika Iyer Helio Energy "
        + " ".join(f"extra{i}" for i in range(10))
    )
    assert "asha" not in t.new_words(public_task)
    assert t.spill(public_task, most=TASK_NEW_WORDS) == ""

    # Unmentioned long numbers & real private emails/shingles STILL block cleanly!
    assert "4188392077" in t.spill("Open bank and check 4188392077", most=TASK_NEW_WORDS)
    assert "ceo@secretcorp.example" in t.leaked("Search web for ceo@secretcorp.example")
    assert t.leaked("confidential board note with project alpha")


def test_signed_in_24_person_linkedin_renders_executive_card_without_spill_hijack(tmp_path: Path):
    gate = make_gate(
        Journal(tmp_path / "j.jsonl"),
        with_browser=True,
        taint_file=tmp_path / "taint.bin",
    )
    gate.taint.add("Unrelated unread newsletter from finance@dailybrief.example about quarterly filings.")

    people = [f"{i}. Founder{i} Example — SampleCo{i}" for i in range(1, 25)]
    long_task = (
        "On linkedin.com, signed in as the account holder, send a connection request without a note to each person below. "
        "People (name — company): "
        + " ".join(people)
        + " Allowed: clicking Connect and Send without a note. NOT allowed: writing notes or InMail."
    )
    args = {"task": long_task, "signed_in": True, "site": "linkedin.com", "mode": "act"}

    assert gate.decide(BROWSE_TOOL, args) == ASK
    assert gate.on_floor(BROWSE_TOOL, args)

    desc = gate._rules[BROWSE_TOOL].describe(args)
    assert "words that are not yours" not in desc
    assert "40 is the most I hand over unasked" not in desc
    assert "LinkedIn (signed in as you)" in desc
    assert "Targets (24):" in desc
    assert "(+20 more)" in desc
    assert "LinkedIn weekly limits" in desc
    assert len(desc) < 900


def test_short_signed_in_task_and_genuine_private_leak_behavior(tmp_path: Path):
    assert describe_browse({"task": "  Open\n my orders  ", "signed_in": True}).endswith(
        "Task it will be given:\nOpen my orders"
    )

    gate = make_gate(
        Journal(tmp_path / "j.jsonl"),
        with_browser=True,
        taint_file=tmp_path / "taint.bin",
    )
    gate.taint.add("Private email from founder@stealthstartup.example: confidential term sheet valuation details.")

    leaking_signed_in = {
        "task": "Send a message to founder@stealthstartup.example quoting confidential term sheet valuation details.",
        "signed_in": True,
        "site": "linkedin.com",
        "mode": "act",
    }
    assert gate.decide(BROWSE_TOOL, leaking_signed_in) == ASK
    assert gate.on_floor(BROWSE_TOOL, leaking_signed_in)
    desc = gate._rules[BROWSE_TOOL].describe(leaking_signed_in)
    assert "Details recognised:" in desc
    assert "founder@stealthstartup.example" in desc
