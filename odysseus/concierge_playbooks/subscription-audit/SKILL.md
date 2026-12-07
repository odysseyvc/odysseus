---
name: subscription-audit
description: "Auditing recurring charges, unused subscriptions, duplicate services, and stealth price increases. Use when the owner asks to audit subscriptions, check recurring spend, or find bills to cut."
---

Produce an action-ready recurring spend audit with concrete monthly and annual savings.

Step 1: Pull recurring data
- Call finance_subscriptions to retrieve all recurring outflow streams, frequencies, and price-hike flags.
- Supplement with finance_transactions over the last 90 days if annual renewals or newly added charges may not yet appear as recurring streams.
- Cross-check recent inbox receipts (mail_search) only when a merchant descriptor is ambiguous.

Step 2: Group and highlight
- Group subscriptions into three buckets: (1) Price hikes or unexpected jumps, (2) Potential duplicates or unused tools, (3) Core recurring bills.
- For each flagged item, show one line: merchant, current monthly cost, annualized cost, and why it was flagged.
- End with total estimated monthly burn, annualized burn, and total recoverable annual savings if flagged items are cut.

Step 3: Offer one-tap follow-through
- Never cancel a service unasked. Ask the owner which items to cancel or renegotiate, and once they confirm, create a goal (goal_create) to work through cancellations via browser, email, or phone_call.
