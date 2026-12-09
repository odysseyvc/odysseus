---
name: daily-sourcing
description: Daily deal sourcing workflow for India and Indian-origin Pre-seed/Seed startups across YC, Peak XV Surge, Emergent Ventures, Antler, EF, and SPC cohorts with Attio deduplication.
---

# Daily Startup Sourcing

Use `sourcing_sync`, `sourcing_shortlist`, `sourcing_export`, and `sourcing_mark` for daily outbound deal flow.

## Thesis
- Target: India and Indian-origin founders globally, Pre-seed or Seed, thesis-agnostic (AI, deep-tech, robotics, fintech, dev-tools, infra, bio, consumer, SaaS).
- Always prioritize unseen startups (`status='new'`) with multi-source signals or recent cohort launches.
- Never resurface companies already present in Attio CRM (`known`), already in pipeline (`attio` / `outreach`), or passed (`passed`).

## Daily Delivery
1. Send the Top 5 to 10 digest to the owner with score, cohort/geography/sector tag, 1-line description, and URL.
2. When the owner asks to add startups to Attio or a Google Sheet, check Attio first, create missing company records with a concise sourcing note, and mark each startup with `sourcing_mark`.
3. Never email or message a founder without explicit owner approval via the gate.
