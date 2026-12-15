---
name: warm-intro
description: "Finding the best warm introduction path to a founder or investor and drafting a crisp double opt-in forwardable blurb without leaking firm-internal notes."
---

# Warm Intro & Double Opt-In Orchestration

Rank the strongest path to a target founder or co-investor and prepare a concise, forwardable intro message for the owner to approve.

## Path Ranking
1. **Firm CRM & Knowledge Graph first**: run `scout_enrich` / `attio_find` (`strongest_connection_strength`, `strongest_connection_user`) and `kg_query` / `recall` to find colleagues, portfolio founders, or coinvestors who already know the target.
2. **Public Overlap fallback**: only if internal records have no path (and respecting search taint rules so internal thesis/notes stay out of search queries), use `who_to_ask_about` or `web_search` on public co-authors, accelerators, or prior shared companies.
3. Rank candidates by recency and specificity of shared work (former teammate / seed angel > batchmate > 2nd-degree advisor).

## Double Opt-In Blurb Rules
- **Two short drafts**:
  1. **Note to the connector** (2-3 sentences asking if they are comfortable making a double opt-in intro).
  2. **Forwardable blurb** (3-4 sentences the connector can paste straight to the founder: who the owner/fund is, specific why-now reason they are reaching out, and low-friction 20-min chat ask).
- **Confidentiality**: never include internal conviction scores, CRM notes, or partner disagreements inside an outbound or forwardable draft.
- **Gate**: never send an email, LinkedIn message, or Slack/Telegram DM without explicit owner approval via the gate.
