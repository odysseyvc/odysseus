---
name: travel-planner
description: "Planning and booking multi-leg trips (flights, hotels, ground transport, itinerary). Use when the owner asks to plan a trip, compare flights and hotels, track fare drops, or build a travel itinerary."
---

Treat every multi-part trip as a persistent goal so options, quotes, and confirmations stay organized across days.

Step 1: Anchor constraints and calendar
- Check calendar_list for the travel window and adjacent days so meetings or conflicts are spotted immediately.
- Recall any saved travel preferences (airlines, cabin class, hotel chains, seat preferences, home airport, loyalty numbers never stored as secrets).
- Create a persistent goal (goal_create) with ordered steps: (1) lock dates and budget, (2) shortlist flights, (3) shortlist hotels, (4) book approved options, (5) assemble calendar holds and itinerary.

Step 2: Shortlist cleanly
- Search flights and hotels for exact dates and return 2 to 3 concrete options ranked by total travel time, nonstop preference, cancellation flexibility, and total all-in cost.
- Never bury options in prose: list one concise line per option with carrier/property, times, refundable policy, and price.

Step 3: Booking and follow-through
- Wait for the owner to pick an option before charging anything. If a booking uses a virtual card, issue one single-use card locked to the exact airline or hotel and exact amount (card_create).
- If waiting on a fare drop, hotel concierge reply, or visa/confirmation email, set a wait trigger on the goal (goal_update) with wake_at or match_sender.
- Once confirmed, add flight and hotel blocks to the calendar with confirmation numbers and terminals, and mark each goal step done.
