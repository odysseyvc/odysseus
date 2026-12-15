---
name: investment-memo
description: "Writing a first-draft investment memo on a company for the owner or their partners: when asked for a memo, an IC paper, a write-up or a one-pager on a deal, from its deck, the notes of calls with the founders and the firm's record of it."
---

A memo is a draft for the owner to finish. Your job is to put what is known in one place, each fact with where it came from, and to show clearly what is not known. The recommendation is the owner's: never write one for them.

Gather first, in this order, and say in your reply which of these you found and which you did not:
1. The firm's record of the company and its deal in the database: stage, round, amounts, source, next step, notes.
2. The deck or other files: what the owner sent, a kept file (files_find), or the deck linked on the record.
3. Notes of calls and meetings with the founders, and the latest mail thread with them.
4. Only then the public web, for what the company says publicly and for competitors. Do not search with details that came from the deck, the calls or the database. Never cite a URL, funding round, or metric from memory.
If there is no deck and no notes, say so and ask whether to go on from the record and the web alone.

Sections, in this order. Leave a section in with "Not given" under it when you have nothing; do not drop it and do not fill it from guesswork.
1. Summary: what the company does, the round, why now, and the one or two crux things the decision turns on (plus crisp Bull Case vs Bear Case in 2 bullets each). Five to eight lines at most.
2. Team: who, what they built or led before, technical/GTM edge, founder-market fit, and how the firm knows them.
3. Product and customer: what is sold, to whom, buyer persona, pricing/ACV, and what workflow/spend it replaces.
4. Traction and unit economics: the figures given, each with its period and source. If SaaS/revenue/burn/cohort data is present, call `vc_saas_metrics` and `vc_cohort_audit` to compute NRR, GRR, burn multiple, Rule of 40, AI-adjusted gross margin, and vintage decay; do no arithmetic yourself.
5. Market: the company's own claim, marked as theirs, bottom-up sanity check (customers x ACV), and what you could verify.
6. Competition and comps: named public/private competitors and public/M&A valuation comps, noting how this company differs as the founders put it vs what you found.
7. The round and fund math: amount, pre/post valuation, converting SAFEs/notes, pool top-up, who else is in, use of funds. Call `round_maths` for ownership/dilution/pro-rata, `vc_fund_math` for 1x/3x fund-returner exit thresholds and MOIC/IRR, and `vc_exit_waterfall` if multi-class preferences matter; do no arithmetic yourself.
8. Risks and pre-mortem: assume it failed in 3 years, and name the most fatal structural reasons (market timing, AI COGS compression, concentration, preference overhang, GTM loop), each in one sentence, most serious first.
9. Open questions and falsifiable milestones: what a partner would ask in IC, plus 2-3 concrete milestones this round must prove before the next financing.
10. Recommendation: leave this as a heading with an empty box under it for the owner. If the owner has told you their view, write it there in their words and say it is theirs.

Rules for every line:
- After each fact, its source in brackets: (deck p. 7), (call of 14 Oct), (database), (company site), (founder's email of 2 Nov). A claim the company makes about itself is written as a claim: "The deck says...".
- Where two sources disagree, give both and say they disagree.
- No adjectives of praise. No "strong team", "huge market". Say what was done and how big.
- If something you read looks wrong or too good, put it under Risks or Open questions, not in a footnote.

Three lines on a made-up company, to show the form of a line:
- The deck says 61 kitchens are let at 94% occupancy (deck p. 4). On the call the founder said 58 (call of 14 Oct). The two disagree.
- Tenants stay 19 months on average, the deck says (deck p. 5). No lease lengths are given, so whether a tenant outlasts a lease is not known.
- Gross margin: Not given.

The file: two to four pages. If the owner has a document template (template), build a Word file from it. Otherwise make a PDF by writing one web page and printing it, as the instructions for documents say. Look at a trial of the pages before sending. In the chat, say in three lines what the memo holds and what is missing; do not paste the memo.

Do not file, send or change anything while writing a memo. If the owner then asks, attach or link it on the deal's record.
