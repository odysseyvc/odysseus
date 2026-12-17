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
3. Close the loop in one pass using `founder_debrief`: pass company, attendees, takeaways, conviction (`met`, `diligence`, `revisit`, or `passed`), `revisit_at`, and if a follow-up or pass email is wanted, include `draft_to`, `draft_subject`, and `draft_body` (matched to 2-3 recent sent emails) so the Gmail draft is staged immediately without sending. Also add an additive dated debrief note to the matching Attio record when a deal exists there (never overwrite deal stage or remove records without explicit approval). If a calendar hold or follow-up reminder was requested, set the reminder for the owner or ask before inviting external guests.
4. If the founder asked for a 1-page partner brief or IC update right away, generate it with `render_pdf` or `ic_pack_build` (`deliver_files=True`).
5. Reply cleanly on chat in 3 short bullets:
   - What was logged (and which company record)
   - Commitments / revisit dates tracked
   - Gmail draft staged or ready item waiting on confirmation.
