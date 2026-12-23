"""Public landing, Privacy Policy, and Terms of Service pages for Odysseus.

Served directly on the Odysseus Door at:
  * GET /          Public homepage explaining Odysseus & Google Workspace integration
  * GET /privacy   Privacy Policy (with Google API Services User Data Policy Limited Use disclosure)
  * GET /terms     Terms of Service

All responses carry strict Content-Security-Policy and security headers with zero
external scripts, trackers, or embedded secrets.
"""
from __future__ import annotations

import html
import os
from typing import Any, Callable

PUBLIC_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=300",
}

DEFAULT_CONTACT_EMAIL = "privacy@odysseus.local"
LIMITED_USE_URL = "https://developers.google.com/terms/api-services-user-data-policy"


def _resolve_contact_email(contact_email: str = "") -> str:
    raw = str(contact_email or os.environ.get("ODYSSEUS_CONTACT_EMAIL") or "").strip()
    return raw or DEFAULT_CONTACT_EMAIL

_STYLE = """
:root { color-scheme: light dark; }
body {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  line-height: 1.62;
  margin: 0;
  padding: 2.5rem 1.25rem 4rem;
  background: #0b0f17;
  color: #e6ebf2;
}
main { max-width: 760px; margin: 0 auto; }
header { margin-bottom: 2rem; border-bottom: 1px solid #243044; padding-bottom: 1.25rem; }
nav { display: flex; gap: 1rem; flex-wrap: wrap; margin-top: 0.75rem; font-size: 0.95rem; }
a { color: #7db4ff; text-decoration: none; }
a:hover { text-decoration: underline; }
h1 { font-size: 2rem; margin: 0 0 0.4rem; letter-spacing: -0.02em; }
h2 { font-size: 1.25rem; margin: 2rem 0 0.6rem; color: #f2f6fb; }
p, li { color: #c7d1e0; }
.badge {
  display: inline-block;
  font-size: 0.78rem;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  padding: 0.2rem 0.6rem;
  border-radius: 999px;
  border: 1px solid #2c4364;
  color: #8cc2ff;
  margin-bottom: 0.75rem;
}
.card {
  background: #121826;
  border: 1px solid #243044;
  border-radius: 12px;
  padding: 1.15rem 1.3rem;
  margin: 1rem 0;
}
footer {
  margin-top: 3rem;
  padding-top: 1.25rem;
  border-top: 1px solid #243044;
  font-size: 0.9rem;
  color: #93a1b7;
}
@media (prefers-color-scheme: light) {
  body { background: #f7f9fc; color: #162030; }
  header, footer { border-color: #d7e0eb; }
  h2 { color: #162030; }
  p, li { color: #334155; }
  a { color: #1d4ed8; }
  .badge { border-color: #bfdbfe; color: #1e40af; }
  .card { background: #ffffff; border-color: #d7e0eb; }
  footer { color: #475569; }
}
"""


def _shell(title: str, description: str, body: str, *, base_url: str = "", contact_email: str = "") -> str:
    safe_title = html.escape(title)
    safe_desc = html.escape(description, quote=True)
    safe_email = html.escape(_resolve_contact_email(contact_email), quote=True)
    host_note = f" ({html.escape(base_url)})" if base_url else ""
    return (
        "<!doctype html>"
        "<html lang=\"en\">"
        "<head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{safe_title}</title>"
        f"<meta name=\"description\" content=\"{safe_desc}\">"
        f"<style>{_STYLE}</style>"
        "</head>"
        "<body><main>"
        "<header>"
        "<div class=\"badge\">Odysseus Personal AI Assistant</div>"
        f"<h1>{safe_title}</h1>"
        "<nav>"
        "<a href=\"/\">Home</a>"
        "<a href=\"/privacy\">Privacy Policy</a>"
        "<a href=\"/terms\">Terms of Service</a>"
        f"<a href=\"mailto:{safe_email}\">Contact</a>"
        "</nav>"
        "</header>"
        f"{body}"
        "<footer>"
        f"<p>Odysseus{host_note} &middot; Questions or data deletion requests: "
        f"<a href=\"mailto:{safe_email}\">{safe_email}</a></p>"
        "<p><a href=\"/privacy\">Privacy Policy</a> &middot; <a href=\"/terms\">Terms of Service</a></p>"
        "</footer>"
        "</main></body></html>"
    )


def render_home_html(public_url: str = "", *, contact_email: str = "") -> str:
    base = str(public_url or "").rstrip("/")
    body = """
<p><strong>Odysseus</strong> is an always-on personal AI assistant designed to help users manage email, calendars, documents, research, and recurring workflows across chat and web interfaces.</p>

<div class="card">
  <h2>Google Workspace Integration</h2>
  <p>When you explicitly authorize your Google account via OAuth 2.0, Odysseus connects directly to Google Workspace services on your behalf:</p>
  <ul>
    <li><strong>Gmail:</strong> Read and search threads you ask about, summarize long conversations, and stage reply drafts.</li>
    <li><strong>Google Calendar:</strong> List upcoming meetings, detect scheduling conflicts, and create events you request.</li>
    <li><strong>Google Drive, Sheets &amp; Docs:</strong> Locate, read, and update files you designate.</li>
  </ul>
</div>

<div class="card">
  <h2>Deterministic Owner Approval Boundaries</h2>
  <p>Odysseus enforces a code-level Two-Lock safety gate between reading and external action. Reads and reversible draft preparation happen seamlessly; sending external emails, sharing files, deleting data, or taking financial actions require your explicit approval before execution.</p>
</div>

<div class="card">
  <h2>Privacy &amp; Control</h2>
  <p>OAuth credentials are stored encrypted and scoped strictly to your account. You can revoke Odysseus's access to your Google account at any time from your Google Account Security settings. Review our <a href="/privacy">Privacy Policy</a> and <a href="/terms">Terms of Service</a> for full details.</p>
</div>
"""
    return _shell(
        "Odysseus",
        "Odysseus personal AI assistant for Google Workspace, research, documents, and owner-approved workflows.",
        body,
        base_url=base,
        contact_email=contact_email,
    )


def render_privacy_html(public_url: str = "", *, contact_email: str = "") -> str:
    base = str(public_url or "").rstrip("/")
    safe_email = html.escape(_resolve_contact_email(contact_email), quote=True)
    body = f"""
<p><strong>Effective date:</strong> December 23, 2026</p>
<p>This Privacy Policy explains how <strong>Odysseus</strong> collects, uses, stores, protects, and deletes information, including data accessed through Google APIs when you connect a Google account.</p>

<h2>1. Google Account Data We Access</h2>
<p>With your explicit OAuth 2.0 consent, Odysseus may request access to Gmail, Google Calendar, Google Drive, Google Sheets, and Google Docs scopes solely to perform actions you request (such as reading full email threads, checking calendar availability, drafting replies, and reading or updating documents you specify).</p>

<h2>2. How We Use Google User Data</h2>
<ul>
  <li>To fulfill your explicit assistant requests (summarizing emails, finding scheduling conflicts, staging drafts, and organizing files you select).</li>
  <li>To maintain per-account session state and contact/workflow memory strictly isolated to your account/tenant.</li>
  <li>To enforce owner approval gates prior to external sends, shares, deletions, or high-impact writes.</li>
</ul>
<p>We <strong>do not</strong> sell Google user data, <strong>do not</strong> use Google user data for advertising or marketing targeting, <strong>do not</strong> allow third-party human review except as necessary for security or legal compliance with your consent, and <strong>do not</strong> use Google Workspace API data to train generalized foundation AI models.</p>

<h2>3. Google API Limited Use Compliance</h2>
<div class="card">
  <p>Odysseus's use and transfer to any other app of information received from Google APIs will adhere to the <a href="{LIMITED_USE_URL}" rel="noopener noreferrer">Google API Services User Data Policy</a>, including the Limited Use requirements.</p>
</div>

<h2>4. Data Storage &amp; Security</h2>
<ul>
  <li>OAuth tokens and credentials are stored on encrypted, access-controlled server storage with strict tenant isolation.</li>
  <li>All web traffic uses HTTPS/TLS. Responses enforce strict security headers and do not embed third-party analytics or advertising trackers.</li>
  <li>Only the specific content required to answer your active request is transmitted to configured language-model providers under API terms.</li>
</ul>

<h2>5. Data Retention, Revocation &amp; Deletion</h2>
<p>You may revoke Odysseus's Google access at any time from your Google Account Security permissions page (<a href="https://myaccount.google.com/permissions" rel="noopener noreferrer">myaccount.google.com/permissions</a>). To request deletion of all stored tokens, conversation history, and account data associated with your email address, contact <a href="mailto:{safe_email}">{safe_email}</a>. Deletion requests are processed promptly and permanently.</p>

<h2>6. Contact</h2>
<p>For privacy inquiries, reach us at <a href="mailto:{safe_email}">{safe_email}</a>.</p>
"""
    return _shell(
        "Odysseus Privacy Policy",
        "Privacy Policy and Google API Services User Data Policy Limited Use disclosure for Odysseus.",
        body,
        base_url=base,
        contact_email=contact_email,
    )


def render_terms_html(public_url: str = "", *, contact_email: str = "") -> str:
    base = str(public_url or "").rstrip("/")
    safe_email = html.escape(_resolve_contact_email(contact_email), quote=True)
    body = f"""
<p><strong>Effective date:</strong> December 23, 2026</p>
<p>These Terms of Service govern your use of <strong>Odysseus</strong>, including its web application, messaging integrations, and optional Google Workspace connectors.</p>

<h2>1. Acceptable Use</h2>
<p>You agree to use Odysseus only with accounts and data you own or are authorized to access, and in compliance with applicable laws and third-party service terms (including Google's Terms of Service and Acceptable Use policies).</p>

<h2>2. Permissions &amp; External Actions</h2>
<p>You control which external accounts you connect via OAuth 2.0 and remain responsible for approving any external email, calendar invite, file share, deletion, or other irreversible action presented for confirmation by Odysseus.</p>

<h2>3. Service Availability &amp; Disclaimers</h2>
<p>Odysseus is provided on an &ldquo;as is&rdquo; and &ldquo;as available&rdquo; basis without warranties of uninterrupted operation. Automated summaries and drafts generated by AI models should be reviewed before relying on them for high-stakes legal, financial, or medical decisions.</p>

<h2>4. Termination &amp; Revocation</h2>
<p>You may stop using Odysseus and revoke connected OAuth permissions at any time. We may suspend accounts that abuse service quotas or violate these terms.</p>

<h2>5. Contact</h2>
<p>Questions about these terms may be sent to <a href="mailto:{safe_email}">{safe_email}</a>.</p>
"""
    return _shell(
        "Odysseus Terms of Service",
        "Terms of Service for Odysseus personal AI assistant.",
        body,
        base_url=base,
        contact_email=contact_email,
    )


def attach_public_pages(door: Any, *, public_url: str = "", contact_email: str = "") -> Callable[[], None]:
    """Mount public `/`, `/privacy`, and `/terms` HTML endpoints onto `door`."""
    if door is None:
        return lambda: None

    home_html = render_home_html(public_url, contact_email=contact_email)
    privacy_html = render_privacy_html(public_url, contact_email=contact_email)
    terms_html = render_terms_html(public_url, contact_email=contact_email)

    async def _home(_request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=home_html, content_type="text/html", headers=dict(PUBLIC_SECURITY_HEADERS))

    async def _privacy(_request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=privacy_html, content_type="text/html", headers=dict(PUBLIC_SECURITY_HEADERS))

    async def _terms(_request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=terms_html, content_type="text/html", headers=dict(PUBLIC_SECURITY_HEADERS))

    unsub = [
        door.route("GET", "/", _home),
        door.route("GET", "/privacy", _privacy),
        door.route("GET", "/terms", _terms),
    ]
    return lambda: [u() for u in unsub]
