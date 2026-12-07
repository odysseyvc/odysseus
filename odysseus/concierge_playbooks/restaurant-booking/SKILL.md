---
name: restaurant-booking
description: "Booking, moving, or cancelling a restaurant reservation by web or live phone call. Use when the owner asks to book dinner, get a table, find a reservation, or move a restaurant booking."
---

Book the table cleanly with zero calendar clashes and zero unauthorized deposits.

Before booking:
1. Check the owner's calendar around the requested date and time (calendar_list). If there is a clash or tight travel window, flag it and propose the nearest open slot before committing.
2. Check memory (recall) for dietary preferences, seating preferences, party size defaults, or preferred neighborhoods.
3. Confirm the restaurant's reservation channel (Resy, OpenTable, SevenRooms, or phone only), cancellation fee policy, and whether a deposit is required.

How to execute:
1. If online booking is available and signed-in access is set up, use the browser to locate available slots matching the owner's window.
2. If slots are unavailable online or the restaurant takes reservations by phone, verify the restaurant's official phone number and place a call with phone_call. Set max_commit_usd to 0 unless the owner explicitly approved a deposit cap.
3. If a deposit is required and the owner approves a cap, issue a single-use virtual card locked to that restaurant and exact amount (card_create) before completing checkout, then close the card once settled.

After confirming:
- Record the confirmation number, date, time, party size, address, and cancellation cutoff in a calendar event (calendar_create) and reply concisely with those details.
- If the restaurant put the owner on a waitlist or promised a callback, create a persistent goal (goal_create) with a wait trigger so it resumes automatically.
