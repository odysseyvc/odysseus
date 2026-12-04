"""Live check of the sign-in hand-over, on one harmless site, with a test account of the owner's. Not part of any test run.

It uses the real browser service and spends its credit (cents), in a profile of its own under var/live, so the
owner's real sign-ins are not touched. It prints states, seconds, costs and counts. It never prints the link's
address, a page's text or anything typed: the link is written to a file for the owner to open, and the file is
removed at the end.

    .venv/Scripts/python scripts/live_signin.py example.com

What it proves, in order:
  1. A signed-in, read-only run on a site where nobody is signed in stops and reports needs_sign_in (or a check for
     a person) in the fixed shape, and a link to that browser arrives.
  2. After the owner has signed in by hand through the link and pressed Enter here, the SAME task carries on in the
     same browser and ends done.
  3. The browser is stopped by the program, and a fresh run afterwards ends done with no hand-over at all: the
     sign-in was saved in the profile.
"""
from __future__ import annotations

import asyncio
import sys
import time
import warnings
from dataclasses import replace
from pathlib import Path

warnings.simplefilter("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from odysseus import browser as browser_mod  # noqa: E402
from odysseus.browser import Browser, BrowserUseBackend  # noqa: E402
from odysseus.config import load  # noqa: E402
from odysseus.journal import Journal  # noqa: E402


async def main(site: str) -> None:
    host = browser_mod.host_of(site, browser_mod.load_rules())
    if not host:
        print("Give one site, as a bare address: example.com")
        return
    settings = replace(load(), data_dir=Path(f"var/live/signin-{int(time.time())}"))
    journal = Journal(settings.data_dir / "journal.jsonl")
    backend = BrowserUseBackend(settings.browser_use_api_key, settings.data_dir / "browser.json", profile_name=f"odysseus-trial-{int(time.time())}",
                                proxy_country=settings.browser_proxy_country)
    browser = Browser(backend, journal, settings.task_usd, sites_file=settings.data_dir / "browser_sites.json")
    link_file = settings.data_dir / "open-this-link.txt"
    messages: list[str] = []

    async def tell(text: str) -> None:
        # What the owner would be sent in the chat. Only its first words are printed; a link goes to the file.
        messages.append(text)
        links = [w for w in text.split() if w.startswith("http")]
        if links:
            link_file.write_text(links[0], encoding="utf-8")
            print(f"  message {len(messages)}: a link was sent (written to {link_file}); first words: {text.split(chr(10))[0][:70]!r}")

            async def pressed() -> None:
                await asyncio.to_thread(input, "  Open the link, sign in with the TEST account, then press Enter here... ")
                browser.owner_spoke("done")
            asyncio.get_running_loop().create_task(pressed())
        else:
            print(f"  message {len(messages)}: no link; first words: {text[:70]!r}")

    browser.begin(tell)
    task = {"task": f"Open https://{host} and report, in one line, the name shown for the account that is signed in.",
            "signed_in": True, "site": host, "mode": "read"}

    async def one(label: str) -> dict:
        before, began = len(journal.read()), time.monotonic()
        out = await browser.browse(dict(task))
        line = [r for r in journal.read()[before:] if r.get("kind") == "tool" and r.get("name") == "browse"][-1]
        row = {"ok": not out.get("is_error"), "outcome": line.get("outcome"), "handed_over": line.get("handed"), "status": line.get("status"),
               "seconds": round(time.monotonic() - began, 1), "cost_usd": line.get("cost_usd"), "report_chars": len(out["content"][0]["text"]),
               "hand_overs": sum(1 for r in journal.read()[before:] if r.get("kind") == "browser_handover")}
        print(f"{label}: {row}")
        return row

    print(f"Site: {host}. Proxy country: {settings.browser_proxy_country or 'the service default'}.")
    first = await one("1 and 2. not signed in, then handed over")
    browser.begin(tell)
    second = await one("3. a fresh run afterwards")
    link_file.unlink(missing_ok=True)
    passed = first["ok"] and first["handed_over"] is True and second["ok"] and second["handed_over"] is False and second["hand_overs"] == 0
    print({"messages_to_owner": len(messages), "errors": sum(1 for r in journal.read() if r.get("kind") == "error"),
           "sites": len(browser._sites), "total_cost_usd": round(float(first["cost_usd"] or 0) + float(second["cost_usd"] or 0), 4)})
    print("PASSED: the hand-over worked and the sign-in was kept." if passed else
          "NOT PASSED: read the three lines above. The journal is in " + str(settings.data_dir))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else ""))
