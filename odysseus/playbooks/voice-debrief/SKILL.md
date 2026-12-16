---
name: voice-debrief
description: "Post-meeting voice-note debrief: when the owner sends a voice note (or quick memo) right after a founder or LP call to log takeaways, update Attio, draft follow-ups, and set reminders."
---

Turn a quick post-call voice debrief into clean firm memory, CRM hygiene, and ready-to-send follow-ups.

1. Extract structured signal from the transcript:
   - Company name and attendees (founder/partner/LP names)
   - Key numbers shared (ARR/MRR, growth, burn, runway, round size, valuation)
   - Owner's conviction / pass leaning and exact reasons
   - Explicit commitments made by either side, plus target dates
2. Look up matching context before acting: check `founder_recall`, the company/deal in Attio, and the latest email thread with the founder so follow-up drafts reply on the right thread instead of starting a new one.
3. Log structured notes cleanly: capture the founder/interaction in the Founder Intelligence Graph via `founder_capture` (`channel="voice_debrief"`, `status`/`revisit_at`), and add an additive dated debrief note to the matching Attio record when a deal exists there (never overwrite deal stage or archive/remove records without explicit approval). If a calendar hold or follow-up reminder was requested, set the reminder for the owner or ask before inviting external guests.
4. If the owner asked to send a pass or follow-up email, read 2-3 recent sent founder emails to match their concise voice, and present the draft on the existing thread for approval (following `founder-note`).
5. Reply cleanly on chat in 3 short bullets:
   - What was logged (and which company record)
   - Commitments / reminders tracked with exact dates
   - Any ready draft waiting on YES/NO approval (or 1-line summary if none).
