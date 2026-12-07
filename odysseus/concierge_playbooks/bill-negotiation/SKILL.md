---
name: bill-negotiation
description: "Negotiating down a recurring bill (internet, mobile, insurance, SaaS, utilities) or cancelling an unwanted service by phone or email. Use when the owner asks to lower a bill, negotiate a rate, or cancel a service."
---

Prepare hard leverage first, then execute cleanly behind explicit approval caps.

Step 1: Gather facts and leverage
- If connected accounts are available, check finance_transactions and finance_subscriptions to confirm the exact current charge, billing cadence, and whether the rate recently increased.
- Search mail (mail_search) for the latest invoice, account summary, or contract end date. Never copy passwords, PINs, or full account numbers into any external call or web search.
- Look up 1 to 2 current competitor promotional rates in the same area so the negotiation cites real market pricing.

Step 2: Plan and approve
- Create a persistent goal (goal_create) if the negotiation may require follow-ups or callbacks.
- Draft the exact target outcome (for example, match competitor rate or cancel effective end of billing cycle) and verify the official retention or billing phone number.

Step 3: Execute safely
- Call via phone_call with a crisp objective: ask for the retention department, state the current rate versus competitor offer, request a loyalty discount or cancellation, and always ask for a confirmation reference number and effective date.
- Set max_commit_usd to 0 unless the owner explicitly authorized a fee or buyout.
- Never share SSNs, passwords, OTPs, or payment card numbers on a call. If verification requires a one-time code or PIN, pause and report back to the owner.

Step 4: Verify
- Summarize the outcome (old rate, new rate, annual savings, confirmation number, and next renewal date).
- Set a reminder or goal wake 15 days before the promotional rate expires so it can be renegotiated before jumping back up.
