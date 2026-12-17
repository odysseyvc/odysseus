"""Settings, read from the environment (and from a .env file if one exists).

Secrets live only here and in the process environment. They are never placed in
anything the model reads.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RuntimeConfig:
    runtime: str
    mode: str
    model: str
    fast_model: str
    background_model: str
    fallback_model: str
    max_turns: int
    condense_above_tokens: int
    max_output_tokens: int
    context_window_tokens: int
    fresh_after_min: int
    fresh_above_tokens: int
    cache_1h: bool
    tool_routing: bool


@dataclass(frozen=True)
class ChannelConfig:
    telegram_token: str
    owner_id: int
    notify_on: str
    whatsapp_port: int
    public_url: str
    web_token: str
    owner_whatsapp: str
    owner_imessage: str
    vobiz: bool
    imessage: bool
    whatsapp_group: bool


@dataclass(frozen=True)
class GoogleConfig:
    client_id: str
    client_secret: str
    maps_api_key: str
    composio_api_key: str


@dataclass(frozen=True)
class VCConfig:
    packs: tuple[str, ...]
    suggest_people: bool
    checkins_at: str
    capture_at: str
    pipeline_review_at: str
    updates_at: str
    sourcing_at: str
    sourcing_count: int
    attio_file: Path | None


# What a dollar setting holds when the owner has given no figure for it, which is how the program starts: nothing is
# stopped, refused or asked about on account of money (the owner's word, 4 December 2026). It is infinity, so that every
# check of spending against a figure is simply never met and needs no second branch. The cost of everything is still
# written in the journal and shown by /status. A figure in the settings puts that limit back, as it worked before.
NO_LIMIT = float("inf")


def limited(usd: float) -> bool:
    """Whether the owner has set a figure for this, for the few places that say the figure in words."""
    return usd != NO_LIMIT


def _usd(value: object) -> float:
    """A dollar limit from a setting: empty, 0 and "off" all mean there is none."""
    v = str(value).strip().lower()
    if v in ("", "off", "none", "no", "false"):
        return NO_LIMIT
    return float(v) if float(v) > 0 else NO_LIMIT


@dataclass(frozen=True)
class Settings:
    telegram_token: str
    owner_id: int
    anthropic_api_key: str
    exa_api_key: str
    composio_api_key: str = ""   # optional: without it, mail and calendar are simply not there
    browser_use_api_key: str = ""  # optional: without it, there is no browser
    browser_ask_signed_in: bool = True    # ask the owner before a browser run that is signed in as them; 0 turns it off
    browser_proxy_country: str = "in"     # the one country the browser is seen from, for the owner's sign-in and for every signed-in run; empty: the service's default
    browser_site_acts: tuple = ()         # sites (linkedin.com) where the owner has switched on more than reading; such a run is still asked about each time
    background_jobs: int = 6              # how many jobs may run in the background at once (a deck sent by itself, a filing you approved) while you go on talking; 0: one thing at a time
    suggest_people: bool = True           # with a check-in that is due, and on request: up to three people to ask that person about, from a web search. 0: off
    checkins_at: str = "09:30"            # when each working day to ask about check-ins that are due and remind colleagues; "off": never
    open_loops_at: str = "18:30"          # when each day to say what is due, late or unanswered (owed.py); "off": never
    urgent_per_day: int = 3               # how many times a day at most to say, unasked, that an arriving mail needs the owner soon (urgent.py); 0: never
    urgent_within_days: int = 2           # how soon "soon" is for that: a mail that needs the owner later than this waits for the evening message; 0: never
    capture_at: str = "08:30"             # when each day to ask about people met or heard from who are not in the database; "off": never
    pipeline_review_at: str = "mon 08:00"   # the weekday and time the pipeline review is sent (pipeline.py); "off": only when asked for
    updates_at: str = "08:45"             # when each day to look for updates from the firm's companies and record their figures (portfolio.py); "off": never
    meeting_briefs: bool = True           # a short brief before each meeting with someone outside the firm; 0 turns it off
    viewer_email: str = ""                # the address given to a document site that asks who is viewing. Empty: the connected mailbox's
    pages_model: str = ""                 # the model that looks at a PDF's pages (pages.py). Empty: the main model
    pages_check_model: str = ""           # the model that reads a document's pages against your request before it is sent (pagecheck.py). Empty: the background model
    review_model: str = ""                # the model that reads an email or invitation again before you are asked (review.py). Empty: the background model. "off": no second reading
    ask_every_change: bool = False        # 1: ask before every change, as before 19 Nov 2026. Default: small changes run and are reported
    authority: bool = True                # an act you named, or ruled on, that reaches nobody and can be put back runs unasked and is listed in the reply (gate.py). off: every such act is asked about, as before 30 Nov 2026
    judge_model: str = ""                 # the model that answers the four questions for that (review.make_judge). Empty: the main model, since a wrong yes from it spares a question that should have been asked (__main__.py)
    mistral_api_key: str = ""    # optional: without it, files the owner sends cannot be read
    agentmail_api_key: str = ""  # optional: with it, each person can give the assistant an email address of its own (mailbox.py)
    e2b_api_key: str = ""        # optional: with it, the assistant can run code on a throwaway machine (sandbox.py)
    sandbox_template: str = ""   # optional: the name of an image of our own for that machine, which can make decks and PDFs (scripts/build_sandbox.py)
    computer: bool = True        # each person has a computer of their own that stays (sandbox.Computer). Off: a machine thrown away after each stretch of runs
    computer_internet: bool = True   # that computer can reach the internet. Off: it cannot, as the throwaway machine never could
    owner_emails: tuple = ()     # the host's other addresses, besides the connected mailbox's: mail from these to the assistant is the host's own
    # Optional: WhatsApp as a second channel (whatsapp.py). All four of the first five are needed for it to switch on.
    whatsapp_token: str = ""          # a permanent access token for the Meta app
    whatsapp_phone_id: str = ""       # the id of the WhatsApp number the bot sends from
    whatsapp_app_secret: str = ""     # the Meta app's secret, which signs every delivery
    whatsapp_verify_token: str = ""   # any phrase you choose; Meta repeats it once when the address is registered
    owner_whatsapp: str = ""          # your own WhatsApp number with country code; only this number is listened to
    whatsapp_port: int = 8080         # the port the program listens on, for Meta's deliveries and for sign-ins coming back
    public_url: str = ""              # https address at which that port is reachable from the internet, if any (door.py)
    notify_on: str = "telegram"       # where reminders and routines are sent: telegram or whatsapp
    # Optional: iMessage as a third channel, bought from Linq (linq.py). All four are needed, and `imessage` must not be off.
    linq_token: str = ""              # the Linq account's API token
    linq_number: str = ""             # the Linq line the assistant writes from, with country code
    linq_secret: str = ""             # the signing secret of the webhook subscription, which signs every delivery
    owner_imessage: str = ""          # your own number as iMessage knows it; only this number is listened to
    imessage: bool = True             # ODYSSEUS_IMESSAGE=off switches the channel off and leaves its settings in place
    # Optional: WhatsApp by a second route, through Vobiz and a number rented from it (vobiz.py). All five are needed,
    # with owner_whatsapp above, and `vobiz` must not be off. The direct route above is separate and may be on as well.
    vobiz_auth_id: str = ""           # the Vobiz account's id
    vobiz_auth_token: str = ""        # and its token
    vobiz_channel_id: str = ""        # the WhatsApp channel made in Vobiz for the number
    vobiz_number: str = ""            # the WhatsApp number rented from Vobiz, with country code
    wa_template: str = ""             # the name of an approved WhatsApp template, for writing to someone silent for more than a day (vobiz.py)
    wa_template_lang: str = "en"
    wa_template_auto: bool = True     # auto-discover approved template on Vobiz unless ODYSSEUS_WA_TEMPLATE=off
    vobiz_meta_token: str = ""        # optional dedicated Meta Graph token for Vobiz WABA reactions/typing
    vobiz_secret: str = ""            # a secret of your own choosing, given to Vobiz when the address is registered; it signs every delivery
    vobiz: bool = True                # ODYSSEUS_VOBIZ=off switches this route off and leaves its settings in place
    # Optional: the group's assistant in a WhatsApp group (whatsapp_group.py). It needs the direct route above, because
    # Meta delivers to that address, and Meta's leave to use its Groups API on the number named here.
    whatsapp_group_phone_id: str = "" # Meta's id of the number that makes and serves the group; may be the direct route's own
    whatsapp_group_members: str = ""  # "number=id, number=id": whose WhatsApp number is which person's assistant here; the host needs no entry
    group_name: str = "odysseus"      # a group message that begins with this word, or has @word in it, is said to the assistant
    whatsapp_group: bool = True       # ODYSSEUS_WHATSAPP_GROUP=off switches it off and leaves its settings in place
    langfuse_public_key: str = ""   # optional: with both Langfuse keys, every task is also recorded as a trace (tracing.py)
    langfuse_secret_key: str = ""
    langfuse_base_url: str = ""     # the Langfuse region or your own server; empty means Langfuse's default
    langfuse_full_content: bool = False   # also record what mail, calendar and app tools returned (off: only its length)
    model: str = "claude-opus-5-5"
    fast_model: str = "claude-sonnet-5-5"          # optional fast model for quick chat/follow-ups; set ODYSSEUS_FAST_MODEL=off to use `model` for every turn
    background_model: str = "claude-opus-5-5"    # runs scheduled routines and the small readings. The same model as conversations since the owner asked for it on every task (7 December 2026); a smaller one here is the cheaper setting
    fallback_model: str = "claude-sonnet-5-5"      # answers when the main model is overloaded or fails on its maker's side; "" for none (agent.py)
    helper: bool = False         # the conversation may hand reading to a helper on the small model, in a conversation of its own (agent.py)
    voice_model: str = "voxtral-small-transcribe-3"   # turns voice notes into text; uses the Mistral key
    speak: str = "voice"         # voice: a reply to a voice note is also spoken. off: never
    tz: str = ""                 # IANA zone such as Asia/Kolkata; empty means the machine's own clock
    max_turns: int = 100         # a guard against a task that runs away, not a budget: the model round-trips in one task after which it must be getting somewhere, and task_stretch times this ends it
    task_usd: float = NO_LIMIT   # what one task is expected to cost at most; none unless set. A mark, not a wall: see task_stretch
    task_stretch: float = 4.0    # a task still getting somewhere may run to this many times max_turns, and task_usd if one is set (progress.py)
    daily_usd: float = NO_LIMIT  # what one calendar day is expected to cost at most; none unless set. A mark for the owner's own requests, a wall for unattended work
    reactions: bool = True       # a reaction on the owner's message the moment it arrives (react.py)
    day_stretch: float = 4.0     # with daily_usd set: the owner's own requests may take a day to this many times it; past it the owner is asked (conversation.py)
    fresh_after_min: int = 120   # after this long without a message, the next one starts a new conversation. 0: never
    fresh_above_tokens: int = 40000   # ...and after ten idle minutes, if the conversation has grown past this size
    effort: str = ""             # how hard the model thinks before each step: low, medium or high; empty leaves it to the model's default. Measured: medium moved nothing, so it is off (agent.py)
    tools_on_demand: bool = False    # send the model the tools' names only, and each tool's full description when it looks one up. Measured: the model then does by itself what a tool it cannot see would have done, so it is off (agent.py)
    cache_1h: bool = False       # keep the conversation's cache for an hour, not five minutes: a dearer write, fewer of them. Measured on messages sent after a real pause: that message 76% cheaper, the ones before it a third dearer; not yet tried on the owner's own week (agent.py)
    stop_grace_s: float = 5.0    # how long a task gets to end after "stop"
    data_dir: Path = Path("var")
    # Optional: reading notes filed into the owner's own website (booknotes.py). Both are needed.
    reading_repo: str = ""            # the site's GitHub repository, as owner/name
    reading_token: str = ""           # a fine-grained GitHub token with Contents read and write on that repository only
    reading_branch: str = "main"      # the branch whose pushes deploy the site
    review_at: str = "08:00"          # India time each day to send three of the owner's past notes back (resurface.py); "off": never
    reading_studio: str = ""          # the site's editor, e.g. https://example.com/studio/, for links in that message; empty: no links
    people_max: int = 10         # how many people this copy serves at most, the host included (people.py)
    park_after_min: int = 15     # an invited person silent this long has their agents' processes let go until they speak. 0: never
    member_daily_usd: float = 0.0   # the daily spending limit of each invited person. 0: the same as daily_usd, which is none unless set
    attio_file: Path | None = None  # set by the program for the group's assistant when the host shares the firm's database with it
    # Optional SOTA Capability Suite: multi-model frontier router (models.py), multimodal studio (imagine.py),
    # live phone concierge (phone.py), scoped virtual cards & Plaid (finance.py), and local companion bridge (companion.py).
    xai_api_key: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""
    grok_model: str = "grok-3-latest"
    gemini_model: str = "gemini-2.5-pro"
    openai_model: str = "gpt-5"
    vapi_api_key: str = ""
    vapi_phone_id: str = ""
    vapi_webhook_secret: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    owner_phone: str = ""
    voice_provider: str = "openai"
    stripe_issuing_key: str = ""
    stripe_cardholder_id: str = ""
    privacy_api_key: str = ""
    max_card_usd: float = 500.0
    plaid_client_id: str = ""
    plaid_secret: str = ""
    plaid_access_token: str = ""
    plaid_env: str = "production"
    companion_token: str = ""
    # Opt-in vertical packs (e.g. "vc", "reading"). Empty by default: pure horizontal personal AI OS.
    packs: tuple[str, ...] = ()
    # Agent runtime engine: "stateless" (default, zero-subprocess async multi-model + UnifiedDB) or "sdk" (ClaudeSDKClient subprocess).
    runtime: str = "stateless"
    slim_prompt: bool = True
    stateless_cache_1h: bool = True
    # Native Web Chat / PWA channel (/app, /app/ws). Disabled when unset.
    web_token: str = ""
    # Intent-scoped dynamic tool routing for StatelessAgentRunner (reduces prompt bloat & improves tool accuracy).
    tool_routing: bool = True
    # Deployment mode: "selfhost" (sovereign BYOK, default) or "managed" (multi-tenant cloud with credit metering & Stripe).
    mode: str = "selfhost"
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    # De-vendor / Direct ownership options (Google Direct OAuth, Google Places, Local-first OCR, Docker sandbox).
    google_client_id: str = ""
    google_client_secret: str = ""
    google_maps_api_key: str = ""
    local_ocr: bool = True
    sandbox_mode: str = "auto"
    docker_sandbox_image: str = "python:3.12-slim"
    async_heavy_handoff: bool = False
    morning_brief_at: str = "off"
    sourcing_at: str = "off"
    sourcing_count: int = 8
    github_token: str = ""
    sourcing_sources: tuple[str, ...] = ()
    proactive_interval_s: int = 0
    proactive_daily_cap: int = 5
    condense_above_tokens: int = 150_000
    max_output_tokens: int = 32_000
    context_window_tokens: int = 200_000
    serper_api_key: str = ""
    brave_api_key: str = ""
    deepgram_api_key: str = ""
    groq_api_key: str = ""
    steel_api_key: str = ""
    steel_api_url: str = "https://api.steel.dev/v1"
    browserbase_api_key: str = ""
    google_push_topic: str = ""
    attio_api_key: str = ""
    reducto_api_key: str = ""
    whatsapp_progress: bool = False
    auto_remember: bool = True

    @property
    def runtime_config(self) -> RuntimeConfig:
        return RuntimeConfig(
            runtime=self.runtime,
            mode=self.mode,
            model=self.model,
            fast_model=self.fast_model,
            background_model=self.background_model,
            fallback_model=self.fallback_model,
            max_turns=self.max_turns,
            condense_above_tokens=self.condense_above_tokens,
            max_output_tokens=self.max_output_tokens,
            context_window_tokens=self.context_window_tokens,
            fresh_after_min=self.fresh_after_min,
            fresh_above_tokens=self.fresh_above_tokens,
            cache_1h=self.cache_1h,
            tool_routing=self.tool_routing,
        )

    @property
    def channel_config(self) -> ChannelConfig:
        return ChannelConfig(
            telegram_token=self.telegram_token,
            owner_id=self.owner_id,
            notify_on=self.notify_on,
            whatsapp_port=self.whatsapp_port,
            public_url=self.public_url,
            web_token=self.web_token,
            owner_whatsapp=self.owner_whatsapp,
            owner_imessage=self.owner_imessage,
            vobiz=self.vobiz,
            imessage=self.imessage,
            whatsapp_group=self.whatsapp_group,
        )

    @property
    def google_config(self) -> GoogleConfig:
        return GoogleConfig(
            client_id=self.google_client_id,
            client_secret=self.google_client_secret,
            maps_api_key=self.google_maps_api_key,
            composio_api_key=self.composio_api_key,
        )

    @property
    def vc_config(self) -> VCConfig:
        return VCConfig(
            packs=self.packs,
            suggest_people=self.suggest_people,
            checkins_at=self.checkins_at,
            capture_at=self.capture_at,
            pipeline_review_at=self.pipeline_review_at,
            updates_at=self.updates_at,
            sourcing_at=self.sourcing_at,
            sourcing_count=self.sourcing_count,
            attio_file=self.attio_file,
        )


def imessage_on(s: Settings) -> bool:
    """Whether the iMessage channel is switched on: every one of its settings is present and it has not been turned off."""
    return bool(s.imessage and s.linq_token and s.linq_number and s.linq_secret and s.owner_imessage)


def vobiz_on(s: Settings) -> bool:
    """Whether WhatsApp through Vobiz is switched on: every one of its settings is present and it has not been turned off."""
    return bool(s.vobiz and s.vobiz_auth_id and s.vobiz_auth_token and s.vobiz_channel_id and s.vobiz_number and s.vobiz_secret
                and s.owner_whatsapp)


def whatsapp_group_on(s: Settings) -> bool:
    """Whether a WhatsApp group is served: its number is named, the direct route it arrives by is set up, and it is not off."""
    return bool(s.whatsapp_group and s.whatsapp_group_phone_id and s.whatsapp_token and s.whatsapp_phone_id and s.whatsapp_app_secret
                and s.owner_whatsapp)


def make_clock(tz: str = ""):
    """The one clock used for message stamps, memory dates and the schedule: local wall-clock time, no zone."""
    if not tz:
        return datetime.now
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz)
    return lambda: datetime.now(zone).replace(tzinfo=None)


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=value lines. No interpolation, no export, no multi-line values."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _how_many(value: str, default: int = 6, most: int = 16) -> int:
    """A count from a setting: empty is the default, "off" and the like are none, and it is never more than `most`."""
    v = value.strip().lower()
    if not v:
        return default
    if v in ("off", "false", "no"):
        return 0
    try:
        return max(0, min(most, int(v)))
    except ValueError:
        return default

def load(env: Mapping[str, str] | None = None, env_file: Path = Path(".env")) -> Settings:
    merged = {**read_env_file(env_file), **(os.environ if env is None else env)}
    required = ["TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "ANTHROPIC_API_KEY", "EXA_API_KEY"]
    missing = [k for k in required if not merged.get(k)]
    if missing:
        raise ConfigError("Missing settings: " + ", ".join(missing) + ". See .env.example.")
    try:
        owner = int(merged["OWNER_TELEGRAM_ID"])
    except ValueError as e:
        raise ConfigError("OWNER_TELEGRAM_ID must be a number (your Telegram user ID).") from e
    return Settings(
        telegram_token=merged["TELEGRAM_BOT_TOKEN"],
        owner_id=owner,
        anthropic_api_key=merged["ANTHROPIC_API_KEY"],
        exa_api_key=merged["EXA_API_KEY"],
        composio_api_key=merged.get("COMPOSIO_API_KEY", ""),
        browser_use_api_key=merged.get("BROWSER_USE_API_KEY", ""),
        mistral_api_key=merged.get("MISTRAL_API_KEY", ""),
        agentmail_api_key=merged.get("AGENTMAIL_API_KEY", "").strip(),
        e2b_api_key=merged.get("E2B_API_KEY", "").strip(),
        sandbox_template=merged.get("ODYSSEUS_SANDBOX_TEMPLATE", "").strip(),
        computer=merged.get("ODYSSEUS_COMPUTER", "on").strip().lower() not in ("off", "0", "no", "false"),
        computer_internet=merged.get("ODYSSEUS_COMPUTER_INTERNET", "on").strip().lower() not in ("off", "0", "no", "false"),
        owner_emails=tuple(a.strip().lower() for a in merged.get("ODYSSEUS_OWNER_EMAILS", "").split(",") if "@" in a),
        whatsapp_token=merged.get("WHATSAPP_TOKEN", ""),
        whatsapp_phone_id=merged.get("WHATSAPP_PHONE_ID", ""),
        whatsapp_app_secret=merged.get("WHATSAPP_APP_SECRET", ""),
        whatsapp_verify_token=merged.get("WHATSAPP_VERIFY_TOKEN", ""),
        owner_whatsapp=merged.get("OWNER_WHATSAPP", ""),
        whatsapp_port=int(merged.get("ODYSSEUS_PORT", "") or merged.get("WHATSAPP_PORT", 8080)),
        public_url=(lambda u: u if u.startswith("https://") else "")(merged.get("ODYSSEUS_PUBLIC_URL", "").strip().rstrip("/")),
        notify_on=merged.get("ODYSSEUS_NOTIFY_ON", "telegram").strip().lower(),
        linq_token=merged.get("LINQ_API_TOKEN", "").strip(),
        linq_number=merged.get("LINQ_NUMBER", "").strip(),
        linq_secret=merged.get("LINQ_WEBHOOK_SECRET", "").strip(),
        owner_imessage=merged.get("OWNER_IMESSAGE", "").strip(),
        imessage=merged.get("ODYSSEUS_IMESSAGE", "").strip().lower() not in ("0", "false", "no", "off"),
        vobiz_auth_id=merged.get("VOBIZ_AUTH_ID", "").strip(),
        vobiz_auth_token=merged.get("VOBIZ_AUTH_TOKEN", "").strip(),
        vobiz_channel_id=merged.get("VOBIZ_CHANNEL_ID", "").strip(),
        vobiz_number=merged.get("VOBIZ_NUMBER", "").strip(),
        vobiz_secret=merged.get("VOBIZ_WEBHOOK_SECRET", "").strip(),
        wa_template=(lambda t: "" if t.lower() in ("0", "false", "no", "off", "none") else t)(merged.get("ODYSSEUS_WA_TEMPLATE", "").strip()),
        wa_template_lang=merged.get("ODYSSEUS_WA_TEMPLATE_LANG", "en").strip() or "en",
        wa_template_auto=merged.get("ODYSSEUS_WA_TEMPLATE", "").strip() == "",
        vobiz_meta_token=merged.get("VOBIZ_META_TOKEN", "").strip(),
        vobiz=merged.get("ODYSSEUS_VOBIZ", "").strip().lower() not in ("0", "false", "no", "off"),
        whatsapp_group_phone_id=merged.get("WHATSAPP_GROUP_PHONE_ID", "").strip(),
        whatsapp_group_members=merged.get("WHATSAPP_GROUP_MEMBERS", "").strip(),
        group_name=(merged.get("ODYSSEUS_GROUP_NAME", "").strip().lstrip("@") or "odysseus"),
        whatsapp_group=merged.get("ODYSSEUS_WHATSAPP_GROUP", "").strip().lower() not in ("0", "false", "no", "off"),
        langfuse_public_key=merged.get("LANGFUSE_PUBLIC_KEY", ""),
        langfuse_secret_key=merged.get("LANGFUSE_SECRET_KEY", ""),
        langfuse_base_url=merged.get("LANGFUSE_BASE_URL", "") or merged.get("LANGFUSE_HOST", ""),
        langfuse_full_content=merged.get("LANGFUSE_FULL_CONTENT", "").strip().lower() in ("1", "true", "yes", "on"),
        browser_ask_signed_in=merged.get("ODYSSEUS_BROWSER_ASK_SIGNED_IN", "").strip().lower() not in ("0", "false", "no", "off"),
        browser_proxy_country=merged.get("ODYSSEUS_BROWSER_PROXY_COUNTRY", "in").strip().lower(),
        browser_site_acts=tuple(h.strip().lower() for h in merged.get("ODYSSEUS_BROWSER_SITE_ACTS", "").split(",") if h.strip()),
        background_jobs=_how_many(merged.get("ODYSSEUS_BACKGROUND_JOBS", "")),
        capture_at=(merged.get("ODYSSEUS_CAPTURE_AT", "") or "08:30").strip().lower(),
        open_loops_at=(merged.get("ODYSSEUS_OPEN_LOOPS_AT", "") or "18:30").strip().lower(),
        urgent_per_day=_how_many(merged.get("ODYSSEUS_URGENT_PER_DAY", ""), default=3, most=20),
        urgent_within_days=_how_many(merged.get("ODYSSEUS_URGENT_WITHIN_DAYS", ""), default=2, most=14),
        pipeline_review_at=" ".join((merged.get("ODYSSEUS_PIPELINE_REVIEW_AT", "") or "mon 08:00").lower().split()),
        updates_at=(merged.get("ODYSSEUS_UPDATES_AT", "") or "08:45").strip().lower(),
        checkins_at=(merged.get("ODYSSEUS_CHECKINS_AT", "") or "09:30").strip().lower(),
        suggest_people=merged.get("ODYSSEUS_SUGGEST_PEOPLE", "").strip().lower() not in ("0", "false", "no", "off"),
        meeting_briefs=merged.get("ODYSSEUS_MEETING_BRIEFS", "").strip().lower() not in ("0", "false", "no", "off"),
        viewer_email=merged.get("ODYSSEUS_VIEWER_EMAIL", "").strip(),
        pages_model=merged.get("ODYSSEUS_PAGES_MODEL", "").strip(),
        review_model=merged.get("ODYSSEUS_REVIEW_MODEL", "").strip(),
        pages_check_model=merged.get("ODYSSEUS_PAGES_CHECK_MODEL", "").strip(),
        ask_every_change=merged.get("ODYSSEUS_ASK_EVERY_CHANGE", "").strip().lower() in ("1", "true", "yes", "on"),
        authority=merged.get("ODYSSEUS_AUTHORITY", "").strip().lower() not in ("0", "false", "no", "off"),
        judge_model=merged.get("ODYSSEUS_JUDGE_MODEL", "").strip(),
        model=merged.get("ODYSSEUS_MODEL", "claude-opus-5-5"),
        fast_model=(lambda m: "" if m.lower() in ("0", "false", "no", "off", "none") else (m or "claude-sonnet-5-5"))(merged.get("ODYSSEUS_FAST_MODEL", "").strip()),
        background_model=merged.get("ODYSSEUS_BACKGROUND_MODEL", "claude-opus-5-5"),
        fallback_model=merged.get("ODYSSEUS_FALLBACK_MODEL", "claude-sonnet-5-5").strip(),
        helper=merged.get("ODYSSEUS_HELPER", "").strip().lower() in ("on", "1", "yes", "true"),
        voice_model=merged.get("ODYSSEUS_VOICE_MODEL", "voxtral-small-transcribe-3"),
        speak="off" if merged.get("ODYSSEUS_SPEAK", "voice").strip().lower() in ("off", "0", "no", "false") else "voice",
        tz=merged.get("ODYSSEUS_TZ", ""),
        max_turns=int(merged.get("ODYSSEUS_MAX_TURNS", 100)),
        fresh_after_min=int(merged.get("ODYSSEUS_FRESH_AFTER_MIN", 120)),
        fresh_above_tokens=int(merged.get("ODYSSEUS_FRESH_ABOVE_TOKENS", 40000)),
        tools_on_demand=merged.get("ODYSSEUS_TOOLS_ON_DEMAND", "").strip().lower() in ("1", "true", "yes", "on"),
        cache_1h=merged.get("ODYSSEUS_CACHE_1H", "").strip().lower() in ("1", "true", "yes", "on"),
        effort=(lambda e: e if e in ("low", "medium", "high", "") else "")(merged.get("ODYSSEUS_EFFORT", "").strip().lower()),
        # No limit on what a task or a day costs, and none can be set (the owner's decision, 7 December 2026). Cost is
        # still recorded on every call and every task, for the evaluations; it is not shown in the chat.
        task_usd=NO_LIMIT,
        task_stretch=max(1.0, float(merged.get("ODYSSEUS_TASK_STRETCH", 4.0))),
        day_stretch=max(1.0, float(merged.get("ODYSSEUS_DAY_STRETCH", 4.0))),
        reactions=str(merged.get("ODYSSEUS_REACTIONS", "1")).strip().lower() not in ("0", "false", "off", "no"),
        daily_usd=NO_LIMIT,
        data_dir=Path(merged.get("ODYSSEUS_DATA_DIR", "var")),
        reading_repo=merged.get("ODYSSEUS_READING_REPO", "").strip(),
        reading_token=merged.get("ODYSSEUS_READING_TOKEN", "").strip(),
        reading_branch=merged.get("ODYSSEUS_READING_BRANCH", "").strip() or "main",
        review_at=(merged.get("ODYSSEUS_REVIEW_AT", "") or "08:00").strip().lower(),
        reading_studio=merged.get("ODYSSEUS_READING_STUDIO", "").strip(),
        people_max=max(1, min(1000 if merged.get("ODYSSEUS_RUNTIME", "stateless").strip().lower() == "stateless" else 50,
                              int(merged.get("ODYSSEUS_PEOPLE_MAX", "") or 10))),
        park_after_min=max(0, int(merged.get("ODYSSEUS_PARK_AFTER_MIN", "") or 15)),
        member_daily_usd=0.0,
        xai_api_key=merged.get("XAI_API_KEY", "").strip(),
        gemini_api_key=merged.get("GEMINI_API_KEY", "").strip(),
        openai_api_key=merged.get("OPENAI_API_KEY", "").strip(),
        grok_model=merged.get("ODYSSEUS_GROK_MODEL", "grok-3-latest").strip() or "grok-3-latest",
        gemini_model=merged.get("ODYSSEUS_GEMINI_MODEL", "gemini-2.5-pro").strip() or "gemini-2.5-pro",
        openai_model=merged.get("ODYSSEUS_OPENAI_MODEL", "gpt-5").strip() or "gpt-5",
        vapi_api_key=merged.get("VAPI_API_KEY", "").strip(),
        vapi_phone_id=merged.get("VAPI_PHONE_NUMBER_ID", "").strip(),
        vapi_webhook_secret=merged.get("VAPI_WEBHOOK_SECRET", "").strip(),
        twilio_account_sid=merged.get("TWILIO_ACCOUNT_SID", "").strip(),
        twilio_auth_token=merged.get("TWILIO_AUTH_TOKEN", "").strip(),
        twilio_from_number=merged.get("TWILIO_FROM_NUMBER", "").strip(),
        owner_phone=merged.get("OWNER_PHONE", "").strip(),
        voice_provider=merged.get("ODYSSEUS_VOICE_PROVIDER", "openai").strip().lower() or "openai",
        stripe_issuing_key=merged.get("STRIPE_ISSUING_KEY", "").strip(),
        stripe_cardholder_id=merged.get("STRIPE_CARDHOLDER_ID", "").strip(),
        privacy_api_key=merged.get("PRIVACY_API_KEY", "").strip(),
        max_card_usd=max(1.0, float(merged.get("ODYSSEUS_MAX_CARD_USD", "") or 500.0)),
        plaid_client_id=merged.get("PLAID_CLIENT_ID", "").strip(),
        plaid_secret=merged.get("PLAID_SECRET", "").strip(),
        plaid_access_token=merged.get("PLAID_ACCESS_TOKEN", "").strip(),
        plaid_env=merged.get("PLAID_ENV", "production").strip().lower() or "production",
        companion_token=merged.get("ODYSSEUS_COMPANION_TOKEN", "").strip(),
        packs=tuple(p.strip().lower() for p in merged.get("ODYSSEUS_PACKS", "").split(",") if p.strip()),
        runtime=(lambda r: r if r in ("sdk", "stateless") else "stateless")(merged.get("ODYSSEUS_RUNTIME", "stateless").strip().lower()),
        slim_prompt=merged.get("ODYSSEUS_SLIM_PROMPT", "on").strip().lower() not in ("0", "false", "no", "off"),
        stateless_cache_1h=merged.get("ODYSSEUS_CACHE_1H", "on").strip().lower() not in ("0", "false", "no", "off"),
        web_token=merged.get("ODYSSEUS_WEB_TOKEN", "").strip(),
        # Off unless asked for. Choosing a few tools per message changes the list of tools from one message to the next, and
        # with the model in use that undoes two things: the model's maker ties the model's reasoning to the exact list of
        # tools it was produced with, and the saved (cheaper) reading of the instructions is lost whenever the list changes.
        # It also hid tools the instructions tell the model to use: live, a skill the owner had taught was never read.
        tool_routing=merged.get("ODYSSEUS_TOOL_ROUTING", "on").strip().lower() not in ("0", "false", "no", "off"),
        mode=(lambda m: m if m in ("selfhost", "managed") else "selfhost")(merged.get("ODYSSEUS_MODE", "selfhost").strip().lower()),
        stripe_secret_key=merged.get("STRIPE_SECRET_KEY", "").strip(),
        stripe_webhook_secret=merged.get("STRIPE_WEBHOOK_SECRET", "").strip(),
        google_client_id=merged.get("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=merged.get("GOOGLE_CLIENT_SECRET", "").strip(),
        google_maps_api_key=merged.get("GOOGLE_MAPS_API_KEY", "").strip(),
        local_ocr=merged.get("ODYSSEUS_LOCAL_OCR", "on").strip().lower() not in ("0", "false", "no", "off"),
        sandbox_mode=(lambda s: s if s in ("auto", "e2b", "docker") else "auto")(merged.get("ODYSSEUS_SANDBOX", "auto").strip().lower()),
        docker_sandbox_image=merged.get("ODYSSEUS_DOCKER_IMAGE", "python:3.12-slim").strip() or "python:3.12-slim",
        async_heavy_handoff=merged.get("ODYSSEUS_ASYNC_HANDOFF", "on").strip().lower() not in ("0", "false", "no", "off"),
        morning_brief_at=(merged.get("ODYSSEUS_MORNING_BRIEF_AT", "08:00") or "08:00").strip().lower(),
        sourcing_at=(lambda v: "off" if v in ("0", "false", "no", "off", "") else v)((merged.get("ODYSSEUS_SOURCING_AT", "09:00") or "09:00").strip().lower()),
        sourcing_count=max(3, min(15, int(merged.get("ODYSSEUS_SOURCING_COUNT", "") or 8))),
        github_token=merged.get("GITHUB_TOKEN", "").strip(),
        sourcing_sources=tuple(s.strip().lower() for s in merged.get("ODYSSEUS_SOURCING_SOURCES", "").split(",") if s.strip()),
        proactive_interval_s=(lambda v: 0 if v in ("0", "off", "false", "no") else max(60, int(v)))(
            merged.get("ODYSSEUS_PROACTIVE_INTERVAL_S", "900").strip().lower() or "900"
        ),
        proactive_daily_cap=max(1, min(20, int(merged.get("ODYSSEUS_PROACTIVE_DAILY_CAP", "") or 5))),
        condense_above_tokens=max(10_000, int(merged.get("ODYSSEUS_CONDENSE_ABOVE_TOKENS", "") or 150_000)),
        max_output_tokens=max(1024, int(merged.get("ODYSSEUS_MAX_OUTPUT_TOKENS", "") or 32_000)),
        context_window_tokens=max(16_000, int(merged.get("ODYSSEUS_CONTEXT_WINDOW_TOKENS", "") or 200_000)),
        serper_api_key=merged.get("SERPER_API_KEY", "").strip(),
        brave_api_key=merged.get("BRAVE_API_KEY", "").strip(),
        deepgram_api_key=merged.get("DEEPGRAM_API_KEY", "").strip(),
        groq_api_key=merged.get("GROQ_API_KEY", "").strip(),
        steel_api_key=merged.get("STEEL_API_KEY", "").strip(),
        steel_api_url=(merged.get("STEEL_API_URL", "https://api.steel.dev/v1").strip() or "https://api.steel.dev/v1"),
        browserbase_api_key=merged.get("BROWSERBASE_API_KEY", "").strip(),
        google_push_topic=merged.get("GOOGLE_PUSH_TOPIC", "").strip(),
        attio_api_key=merged.get("ATTIO_API_KEY", "").strip(),
        reducto_api_key=merged.get("REDUCTO_API_KEY", "").strip(),
        whatsapp_progress=merged.get("ODYSSEUS_WHATSAPP_PROGRESS", "off").strip().lower() in ("1", "true", "yes", "on"),
        auto_remember=merged.get("ODYSSEUS_AUTO_REMEMBER", "on").strip().lower() not in ("0", "false", "no", "off"),
    )
