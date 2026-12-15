---
name: daily-sourcing
description: Multi-stage startup & breakout builder sourcing across YC, Surge, Emergent Ventures, Antler, EF, SPC, GitHub, Show HN, Hugging Face, arXiv, and SEC Form D with warm-path mapping and Attio CRM deduplication.
---

# Daily Startup & Thesis Sourcing

Use `scout_search`, `scout_enrich`, `scout_breakouts`, `scout_market_map`, `scout_thesis`, `scout_push_attio`, alongside `sourcing_sync`, `sourcing_shortlist`, `sourcing_export`, and `sourcing_mark` to surface verified, non-duplicate deal flow.

## Workflow
1. Match against active theses (`scout_thesis`) or owner's requested geography/sector/stage (pre-seed through growth; respect stage bounds explicitly requested by the owner).
2. Run live discovery via `scout_search(live=true)` / `scout_breakouts` / `sourcing_sync`, prioritizing multi-source convergence (GitHub velocity + Show HN + Hugging Face + arXiv + SEC Form D + recent YC/Surge/EV cohorts).
3. Exclude companies already in Attio (`known` / `attio` / `outreach`) or previously `passed`.
4. For the highest-conviction names, call `scout_enrich` to verify founders, traction, and warm intro paths from `KnowledgeGraph` + Attio (`strongest_connection_strength`).

## Grounding & Delivery
- Never cite a company name, founder, funding figure, or URL from memory: include only verified fields and clickable URLs returned by `scout_*` / `web_search` / `sourcing_*` in this run.
- Deliver a ranked shortlist (Score, Why Now, Signals, Warm Path, Source URL) cleanly scannable on mobile.
- Never file into Attio (`scout_push_attio`) or contact any founder without explicit owner approval via the gate.
