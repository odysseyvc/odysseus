---
name: founder-dossier
description: "Preparing a fast pre-meeting partner dossier on founders and their startup before a pitch call: pulling Attio history, past interactions, technical/product footprint, competitors, warm intro/reference paths, and sharp diligence questions."
---

# Pre-Meeting Founder Dossier

Prepare a partner-ready brief in 60 seconds before a founder meeting. Ground every claim in observed records, emails, calendar invites, or public search results, and never guess or fabricate bio details.

## Gather First
1. **Calendar & Mail**: check today's meeting invite (`calendar_list`), recent threads (`mail_search` / `mail_read`), and any attached deck.
2. **CRM & Notes**: look up company and founders in Attio (`attio_find` / `attio_run`) and past partner notes (`recall`).
3. **Public & Technical Footprint**: call `scout_enrich` (if tracked) and `web_search_many` / `web_search` for founders' prior companies/roles, GitHub/HuggingFace/arXiv velocity, product changelog, pricing page, and key competitors.
4. **Warm Network**: surface shared colleagues, past co-workers, or existing investors (`find_warm_paths` via `scout_enrich` or `who_to_ask_about` when explicitly researching who knows the founders).

## Structure (Short, Partner-Scannable)
1. **Who & Where We Met**: founders, prior operating/founding track record, any prior firm touchpoints in Attio/mail.
2. **Product & Wedge**: what is live today, ICP, pricing/deployment model, and technical differentiation.
3. **Signals & Market**: verified traction/OSS signals and top 2-3 direct competitors.
4. **Backchannel Angles**: specific former colleagues, seed angels, or customers to reference (flagging overlap overlaps).
5. **5 Sharp Questions for the Call**: the 5 non-obvious questions (GTM bottleneck, unit economics, moat vs incumbents, round dynamics) to pressure-test in 30 minutes.
