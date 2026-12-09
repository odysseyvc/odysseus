"""Pytest regression harness ensuring the World-Class Eval Suite stays 100% green."""
from __future__ import annotations

from pathlib import Path

from evals.world_class import render_markdown, run_offline


def test_world_class_offline_eval_suite_meets_release_gates(tmp_path: Path):
    sc = run_offline(include_live=False)
    assert sc.total_count == 26
    assert sc.passed_count == sc.total_count, [
        f"{r.id}: {r.detail}" for r in sc.scenarios if not r.passed
    ]
    assert sc.overall_score == 100.0
    assert sc.release_gate_passed is True

    data = sc.to_dict()
    assert data["overall_score"] == 100.0
    assert len(data["dimensions"]) == 6

    md = render_markdown(sc)
    assert "# Odysseus World-Class Evaluation Scorecard" in md
    assert "PASS (Production Ready)" in md
    out = tmp_path / "scorecard.md"
    out.write_text(md, encoding="utf-8")
    assert out.exists()
