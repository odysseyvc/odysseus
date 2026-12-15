"""The gate: the one place that decides whether a requested action happens.

For every tool call the gate gives one of three answers:

  allow    it happens
  ask      it is held; the owner is shown exactly what will happen and taps a
           button; it happens only on "Approve"
  refuse   it does not happen

The model can request anything. It cannot grant anything.

Since 30 November 2026 a question can be spared. For a call the rules would ask about, a separate model with no
tools is asked about it, and code decides from its answers (authorised, below). That model is never shown anything the
task read. Every answer but the ones named below, and every failure, asks.

On 3 December 2026 the owner, asked three times in one task about steps of what they had themselves asked for, put the
principle at the level of the task: "when say yes to a task, none of the intermediate steps should need an approval".
So the judge's first question is now whether this step is PART OF the task the owner asked for in their own words. A
step runs unasked if it is, or if a standing rule of theirs covers it, or if it can be put back and the task has read
nothing other people wrote. That it must reach nobody and be undoable is no longer asked of a step of the owner's own
task. A lookup (a web search, a page fetched by its address, a research task, a read in an app that would carry the
owner's details to it: marked `query` where the rule is registered) needs one more yes: that it carries only what the
owner asked about. Whether a question arises at all is decided as before, by each tool's rule.

What is asked about every time, in code, and never put to the judge (the floor, marked where each rule is registered),
with the reason:

  a message, reply, invitation, post, share or publication   it goes to another person or the public; the owner is shown,
                                                             once, the thing that will leave and who gets it
  paying or buying                                            the owner's money goes to someone. What the assistant's own
                                                             work costs is not asked about (4 December 2026): it is
                                                             recorded, and shown by /status
  entering or storing a credential, connecting an account    it opens the owner's accounts to something
  a signed-in browser run that may act                        it acts as the owner on other people's sites
  a routine's permission to write                             nobody is there when it runs
  keeping a standing rule                                     the judge itself reads the rules. (Saving a skill was here
                                                             until 7 December 2026; it is now judged against the
                                                             owner's own words, like any step they asked for)
  overwriting values in the firm's database                   colleagues see them, and they cannot be put back from here

One thing on that list can still go without its question (the owner's word, 3 December 2026): a message the owner
DICTATED. A rule for a tool that sends a message may carry `message`, a function in which code alone establishes who
the message goes to: every address is one the owner typed or has written to before, a reply goes only to people already
on its thread, nothing is attached. Only when that holds is the judge asked one thing: did the owner's own words say to
send this message to these people, with every sentence of it theirs? A yes sends it. A message the assistant composed,
or one with anything added, is shown once before it leaves, as always. No other answer of the judge's counts for a
message, the second reader still reads it and can still put it to the owner, and nothing else on the list is ever judged.

And when the owner does approve a question, that approval covers the rest of the task for more of the same: the same
tool and the same action (`covered`, below). It ends with the task and never covers anything in the list above.

Two locks guard an action that needs asking, and they are independent:

  1. Before the tool runs, the agent library asks the gate (permission()).
     The gate asks the owner and waits.
  2. Inside the tool itself, the handler asks the gate again (guard()). It
     runs only if there is an unused approval for this exact tool and these
     exact inputs. So if lock 1 were ever skipped or wrong, lock 2 still holds,
     and what runs is always what the owner was shown.

The text the owner sees is built here from the tool's real inputs by a
describe function. The model never writes it.
"""
from __future__ import annotations

import asyncio
import copy
from fnmatch import fnmatchcase
import json
from pathlib import Path
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from .journal import Journal
from .storage import atomic_write_json

DENIAL_BREAKER_LIMIT = 3

ALLOW, ASK, REFUSE = "allow", "ask", "refuse"
STANDING_NOTE = ("(The owner was NOT shown this before it went. It was sent under the approval they gave earlier today for replies in this "
                 "thread to these people. Tell them in one plain line that it has been sent, and to whom.)")
STANDING_MAX = 5         # replies one thread's approval covers; the next is shown to the owner again
STANDING_BODY = 4000     # characters; a longer reply is always shown first
APPROVED_NOTE = ("(The program showed the owner exactly this action before it ran, and the owner approved it. Do not say it ran "
                 "without their approval.)")
MAX_QUESTION = 12000     # characters of an approval question; it is sent whole, over several messages if need be
# What the model is told when an act ran on the authority judge's answers and the owner was not asked (see _authority).
AUTHORISED_NOTE = ("(The owner was NOT asked before this ran. The program let it run because: {why}. The program lists it for them under "
                   "your reply, with how to put it back. Do not say they approved it.)")
# The fixed words the owner is shown for why an act ran unasked. Chosen by code from the judge's answers, never written by a model.
WHY_ASKED, WHY_RULE, WHY_UNDO = "as you asked", "under your rule", "it can be put back"
WHY_COVERED = "under your approval earlier in this task"
# For a message that went without its question: the reason, for the owner and the journal, and the note to the model.
WHY_DICTATED = "as you dictated"
MESSAGE_NOTE = ("(The owner was NOT shown this before it went. The program sent it because the owner dictated it, to people the owner named or "
                "has written to before. The program says so under your reply. Do not say they approved it.)")
# For a lookup that ran unasked: why, in the journal and to the model, and the line for the owner's record under the reply.
WHY_LOOKUP = "it is a lookup that is part of what the owner asked for, and it carries only what they asked about"
LOOKUP_DONE = "looked up what you asked for on the web, using details from your files"
LOOKUP_NOTE = ("(The owner was NOT asked before this lookup went out. The program let it go because the owner's own words asked for it. "
               "The program says so under your reply. Do not say they approved it.)")
SAID_NOW, SAID_EARLIER = 4000, 600      # characters of the owner's newest message, and of each earlier one, that are kept for the judge
SAID_KEPT = 6                           # how many of the owner's messages are kept for it, the newest included
HOW_WORDS, HOW_CHARS = 15, 140          # the most of the judge's "how to put it back" that is ever shown


def authorised(verdict: Any, rules: int, read: bool, query: bool = False) -> str:
    """The one place that decides whether the authority judge's answers let a step run without the owner being asked.

    Returns the reason in fixed words, or "" for "ask the owner", which is the answer to everything else: a reply that
    is not the fixed shape, a field that is missing, "unsure", a rule number that names no rule. A step runs unasked if
    the judge says it is part of the task the owner asked for, or names a standing rule of theirs that exists, or (as
    before) if it reaches nobody, can be put back, and the task has read nothing other people wrote. The judge cannot
    widen this: it supplies answers and code does the rest. What reaches another person, spends money or signs in never
    comes here at all (the floor).

    `query`: the step is a lookup, which sends something out of the owner's accounts to a search service or an app.
    Then "only" must be yes whatever else is said: everything in it is what the owner asked about. And "it can be put
    back" never lets a lookup out: what has been sent cannot be fetched back."""
    if not isinstance(verdict, dict):
        return ""
    n = verdict.get("rule")
    ruled = isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= rules
    if query:
        if verdict.get("only") != "yes":
            return ""
        return WHY_LOOKUP if verdict.get("part") == "yes" else WHY_RULE if ruled else ""
    if verdict.get("part") == "yes":
        return WHY_ASKED
    if ruled:
        return WHY_RULE
    return WHY_UNDO if verdict.get("reaches") == "no" and verdict.get("undo") == "yes" and read is False else ""


def tidy_how(how: Any) -> str:
    """The judge's few words on putting an act back, made safe to show. They are a model's words, written after it saw
    names and values a misled assistant may have chosen, so nothing that could be an address or a link is passed on,
    and it is cut to a line."""
    text = " ".join(str(how or "").split())
    if not text or any(mark in text.lower() for mark in ("http", "www.", "@", "://")) or any("." in w.strip(".,;:!?") for w in text.split()):
        return ""
    return " ".join(text.split()[:HOW_WORDS])[:HOW_CHARS].rstrip(".")


@dataclass
class Rule:
    decide: Callable[[dict[str, Any]], str]              # inputs -> allow | ask | refuse
    describe: Callable[[dict[str, Any]], str] | None = None   # inputs -> the question shown to the owner
    constant: str | None = None                          # set when the answer never depends on the inputs
    after: Callable[[dict[str, Any]], None] | None = None     # called once the owner has approved these inputs
    # The floor. True, or a function of the inputs that says so: this call sends or shows something to another person,
    # spends money or signs in. Such a call is asked about every time and is never put to the authority judge.
    floor: Callable[[dict[str, Any]], bool] | bool = False
    # A lookup. True, or a function of the inputs that says so: what this call sends goes to a search service or an app
    # and to no person. When its rule says ask, the judge is put one more question (authorised).
    query: Callable[[dict[str, Any]], bool] | bool = False
    # For a tool on the floor that sends a message: message(inputs, the owner's typed words) -> who it goes to, as code
    # itself established them ({"people": [...], "subject": "..."}), or None when any of them could not be established
    # or something is attached. Only with this, and only when it does not return None, may a dictated message be judged.
    message: Callable[[dict[str, Any], list[str]], Awaitable[dict[str, Any] | None]] | None = None
    # The act in a few words for the record under the reply, when the question's own second line would not say it.
    brief: Callable[[dict[str, Any]], str] | None = None


@dataclass
class Approval:
    id: str
    tool: str
    args: dict[str, Any]        # a frozen copy: this, and nothing else, is what may run
    text: str
    answer: asyncio.Future = field(repr=False, default=None)
    offer_thread: bool = False      # the question may also be answered "and further replies in this thread today"


def _key(tool: str, args: dict[str, Any]) -> str:
    return tool + "\n" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


# Shows a pending approval to the owner (a message with buttons). Returns nothing; the answer comes through resolve().
Asker = Callable[[Approval], Awaitable[None]]


class Gate:
    def __init__(self, journal: Journal, timeout_s: float = 600.0, *, deferred_file: Path | None = None, deferred_ttl_s: float = 86400.0):
        self._journal = journal
        self._timeout_s = timeout_s
        self._deferred_file = Path(deferred_file) if deferred_file is not None else None
        self._deferred_ttl_s = max(60.0, float(deferred_ttl_s))
        self._rules: dict[str, Rule] = {}
        self._asker: Asker | None = None
        self._pending: dict[str, Approval] = {}
        self._pending_by_key: dict[str, Approval] = {}
        self._grants: list[str] = []       # approvals given and not yet used, one use each
        self._approved_now = False
        self._deny_file: Path | None = None
        self._deny_rules: set[str] = set()
        self._deny_disk_baseline: set[str] = set()
        self._deny_file_stat: tuple[int, int] | None = None
        self._consecutive_denials: int = 0
        # A second reading of what is about to leave (review.py). It can add lines under a question. It cannot answer one.
        self._second: Callable[[str, dict[str, Any], str, str], Awaitable[str]] | None = None
        self._second_tools: frozenset[str] = frozenset()
        self.request = ""                  # what the owner asked in this task, with the exchanges before it; set by the conversation
        # A change that the rules let run unasked can still be put to the owner: when the task has read what other people
        # wrote, it is counted and read once more (review.make_escalator). This can only add a question.
        self._escalate: Callable[..., Awaitable[str]] | None = None
        self._escalate_when: Callable[[str, dict[str, Any]], bool] | None = None
        self._unasked = 0                  # such changes so far in this task
        # One approval can cover the rest of a job on one thing. The owner asked for a long list to be written to their
        # own sheet; it went in several pieces, each was put to them, one question lapsed while they were away, and the
        # task ended unfinished. `scope_of(tool, args)` names the thing a small change is to (a file of the owner's own),
        # or "" when the call is of a kind that is asked about every time. Once the owner has approved one change to
        # that thing in this task, later small changes to the same thing in the same task are not asked about again.
        self._scope_of: Callable[[str, dict[str, Any]], str] | None = None
        self._covered: set[str] = set()
        # Several tasks may run at once: the owner's conversation, and jobs in the background (conversation.py). Whatever
        # is kept "for the current task" is then kept for all of them together, and always in the stricter direction: the
        # count of unasked changes goes on, what was asked is every request, nobody stops being asked until the last task
        # ends, and an approval widened to a thread does not apply while more than one is running.
        self._tasks: dict[str, str] = {}   # the tasks running now, each with what the owner asked in it
        # An approval the owner may widen, by their own tap, to later replies in the same thread to the same people until
        # midnight. Code holds the scope. Each such reply is still read by the second reader, which can send it back to
        # the owner but cannot let anything through that the scope does not cover.
        self._thread_tool = ""
        self._thread_of: Callable[[dict[str, Any]], str] | None = None
        self._people_of: Callable[[dict[str, Any]], frozenset[str]] | None = None
        self._clean: Callable[..., Awaitable[bool]] | None = None
        self._standing: dict[str, dict[str, Any]] = {}      # thread id -> who, until when, how many sent
        self._standing_keys: set[str] = set()               # calls let through under one, until their tool has run
        self._standing_used: list[str] = []                 # what went out that way in this task, for the owner's report
        self.now: Callable[[], Any] | None = None           # the owner's clock, for "until midnight"; set by make_gate
        # The authority judge (review.make_judge): for a call the rules would ask about and that is not on the floor, one
        # question to a model that has no tools and is shown only the owner's own words, their standing rules, the action
        # as code describes it, and whether anything other people wrote has been read. Its answers can remove a question
        # in one case (authorised, above) and can do nothing else. None: every such call is asked about, as before.
        self._judge: Callable[..., Awaitable[Any]] | None = None
        self._standing_rules: Callable[[], list[str]] | None = None     # the owner's rules in their own words (rules.py)
        self.taint: Any = None                              # what the task has read from outside (taint.py); set by make_gate
        self._said: dict[str, list[str]] = {}               # for each running task, what the owner typed: earlier messages, then the newest
        self._authority_keys: dict[str, dict[str, str]] = {}   # calls let through by the judge, until their tool has run
        self._authority_used: list[dict[str, Any]] = []     # what ran that way in this task, for the owner's report: what, why, how to undo
        self.avoided = 0                                    # questions the judge spared the owner since the program started
        self._described: dict[str, str] = {}                # a call's question, written once for the judge and used again if the owner is asked
        self._cover_of: Callable[[str, dict[str, Any]], str] | None = None     # what an approval covers for the rest of its task (covered)
        self._second_note: dict[str, str] = {}              # what the second reader said of a message that was about to go unasked
        self._askers: dict[str, Asker | None] = {}          # per-task askers so background jobs never hijack main's channel

    # --- set-up ----------------------------------------------------------------

    def rule(self, tool: str, decide: Callable[[dict[str, Any]], str] | str,
             describe: Callable[[dict[str, Any]], str] | None = None,
             after: Callable[[dict[str, Any]], None] | None = None,
             floor: Callable[[dict[str, Any]], bool] | bool = False, query: Callable[[dict[str, Any]], bool] | bool = False,
             message: Callable[[dict[str, Any], list[str]], Awaitable[dict[str, Any] | None]] | None = None,
             brief: Callable[[dict[str, Any]], str] | None = None) -> None:
        """`floor`: this tool (or, given a function, this call of it) reaches another person, spends money or signs in.
        It is then asked about every time, whatever the owner said or ruled, and the authority judge never sees it.
        `query`: this tool (or this call of it) only looks something up (see Rule).
        `message`: this tool sends a message, and this establishes who to (see Rule)."""
        if callable(decide):
            self._rules[tool] = Rule(decide, describe, after=after, floor=floor, query=query, message=message, brief=brief)
        else:
            self._rules[tool] = Rule(lambda args, d=decide: d, describe, constant=decide, floor=floor, query=query, message=message, brief=brief)

    def set_authority(self, judge: Callable[..., Awaitable[Any]] | None, rules: Callable[[], list[str]] | None = None) -> None:
        """Have `judge(said, rules, action, read)` answer its questions for a call that would otherwise be asked about
        (with query=True for a lookup, message=True for a message). `rules()` gives the owner's standing rules, in
        order. None for the judge: every such call is asked about, and no approval covers a later step."""
        self._judge, self._standing_rules = judge, rules

    @property
    def said(self) -> list[str]:
        """The owner's own typed messages for the task now running, the newest last. Empty while more than one task is
        running: whose words would cover whose act could not then be told, and the owner is asked as usual."""
        return list(next(iter(self._said.values()), [])) if len(self._tasks) <= 1 and len(self._said) == 1 else []

    def on_floor(self, tool: str, args: dict[str, Any]) -> bool:
        """Whether this call is one that is always asked about. A rule that fails to say counts as saying yes."""
        rule = self._rules.get(tool)
        if rule is None:
            return True
        try:
            return bool(rule.floor(args)) if callable(rule.floor) else bool(rule.floor)
        except Exception:
            return True

    def is_query(self, tool: str, args: dict[str, Any]) -> bool:
        """Whether this call is a lookup. A rule that fails to say counts as saying yes: the stricter of the two."""
        rule = self._rules.get(tool)
        if rule is None:
            return True
        try:
            return bool(rule.query(args)) if callable(rule.query) else bool(rule.query)
        except Exception:
            return True

    def set_cover(self, cover_of: Callable[[str, dict[str, Any]], str] | None) -> None:
        """`cover_of(tool, args)` names what an approval of this call covers for the rest of its task (the tool and the
        action), or "" when each such call is to be shown: see covered."""
        self._cover_of = cover_of

    def _cover(self, tool: str, args: dict[str, Any]) -> str:
        """The name under which an approval of this call covers later ones, or "". Never for a call on the floor, never
        while two tasks run together, and a function that fails covers nothing. Never with the judge switched off
        either: that setting puts every question back as it was before any was spared, this one included."""
        if self._cover_of is None or self._judge is None or self.overlapping or self.on_floor(tool, args):
            return ""
        try:
            name = str(self._cover_of(tool, args) or "")
            return "cover:" + name if name else ""
        except Exception:
            return ""

    async def _render(self, rule: Rule, args: dict[str, Any], fallback: str = "") -> str:
        """Render a rule's description, supporting both sync and async describe callables."""
        import inspect
        if rule.describe is None:
            return fallback
        got = rule.describe(args)
        if inspect.isawaitable(got):
            got = await got
        return str(got)

    async def covered(self, tool: str, args: dict[str, Any]) -> bool:
        """Whether the owner already approved, in this task, a step of the same tool and the same action. One approval
        covers the task: the owner was asked three times in one job for steps of what they had asked for. Such a step
        runs with no further question and is listed under the reply as having run on that approval. It is bound as an
        approval is, to this tool and these inputs, once."""
        name = self._cover(tool, args)
        if not name or name not in self._covered or self._asker is None:
            return False
        rule = self._rules[tool]
        try:
            text = await self._render(rule, copy.deepcopy(args), "")
        except Exception:
            return False        # a call that cannot be put into words is put to the owner, where it is refused in words
        key = _key(tool, args)
        self._grants.append(key)
        first, _, rest = text.partition("\n")
        what = " ".join((rest if first.rstrip().endswith("?") and rest.strip() else text).split())
        if rule.brief is not None:
            what = " ".join(rule.brief(copy.deepcopy(args)).split()) or what
        self._authority_keys[key] = {"why": WHY_COVERED, "how": "", "what": what[:120] + ("…" if len(what) > 120 else "")}
        self._journal.write("gate", tool=tool, verdict="covered", by="an approval earlier in this task")
        return True

    def pop_authorised(self) -> list[dict[str, Any]]:
        out, self._authority_used = self._authority_used, []
        return out

    async def _authority(self, tool: str, args: dict[str, Any]) -> bool:
        """Whether a call the rules would ask about may run without the question. Any doubt, failure or slowness is False,
        and the owner is then asked exactly as before. What the judge is given is assembled here and only here: the
        owner's typed words, their rules, the action in code's words, and one yes or no. Nothing that was read is passed."""
        if self._judge is None or self._asker is None or self.overlapping:
            return False
        rule = self._rules.get(tool)
        if rule is None or rule.describe is None:
            return False        # an act code cannot put into words is not one a judge can be asked about
        to = None
        if self.on_floor(tool, args):
            # The floor is never judged, with one exception: a message, when code has itself established everyone it
            # goes to and the owner typed something in this task. Then one question is put, whether they dictated it.
            if rule.message is None or not self.said:
                return False
            try:
                to = await rule.message(copy.deepcopy(args), self.said)
            except Exception:
                to = None
            if not isinstance(to, dict) or not to.get("people"):
                return False
        began = time.monotonic()
        try:
            text = await self._render(rule, copy.deepcopy(args), "")
            if not text or len(text) > MAX_QUESTION:
                return False
            self._described[_key(tool, args)] = text      # so that the question, if one follows, is not written a second time
            rules = [str(r) for r in (self._standing_rules() if self._standing_rules is not None else [])]
            # No record of what was read is treated as "something was": the stricter of the two.
            read = bool(self.taint.sources) if self.taint is not None else True
            said = self.said
            # A judge that does not take the extra word for a lookup fails here, and a failure asks.
            query = to is None and self.is_query(tool, args)
            more = {"message": True} if to is not None else {"query": True} if query else {}
            verdict = await self._judge(said, rules, text, read, **more)
            if isinstance(verdict, dict) and not said:
                verdict = {**verdict, "part": "no"}         # with no words of the owner's on record, no task was asked for, whatever the judge says
            if to is not None:
                # For a message one answer counts and no other: not that it is part of the task, not a rule, not an undo.
                why = WHY_DICTATED if isinstance(verdict, dict) and verdict.get("dictated") == "yes" else ""
                if why:
                    # What reaches other people without being shown must pass a fail-closed second reading when a
                    # second reader is configured: timeout, failure, or any concern puts the message to the owner.
                    if self._clean is not None and tool in self._second_tools:
                        try:
                            clean = await self._clean(tool, copy.deepcopy(args), text, self.request)
                        except Exception:
                            clean = False
                        if not clean:
                            note = await self._second_reading(tool, copy.deepcopy(args), text)
                            if note:
                                self._second_note[_key(tool, args)] = note
                            why = ""
                    else:
                        note = await self._second_reading(tool, copy.deepcopy(args), text)
                        if note:
                            self._second_note[_key(tool, args)] = note
                            why = ""
            else:
                why = authorised(verdict, len(rules), read, query)
        except Exception as e:      # a judge that fails must never stop the owner being asked
            self._journal.write("error", where="gate.authority", error=type(e).__name__)
            return False
        fields = {k: verdict.get(k) for k in ("part", "rule", "reaches", "undo")} if isinstance(verdict, dict) else {}
        if to is not None:
            fields = {"dictated": verdict.get("dictated") if isinstance(verdict, dict) else None, "message": True, "people": len(to["people"])}
        if query:
            fields = {**fields, "only": verdict.get("only") if isinstance(verdict, dict) else None, "query": True}
        cost = {"cost_usd": verdict["cost_usd"]} if isinstance(verdict, dict) and verdict.get("cost_usd") is not None else {}
        ms = int((time.monotonic() - began) * 1000)
        if not why:
            self._journal.write("gate", tool=tool, verdict="not authorised", **fields, **cost, ms=ms, read=read)
            return False
        if why == WHY_RULE:
            why = f'{WHY_RULE}: "{rules[verdict["rule"] - 1][:100]}"'
        key = _key(tool, args)
        self._grants.append(key)        # bound as an owner's approval is: this tool, these inputs, one use (guard)
        # The act in a few words, for the record under the reply: the question without its opening line, which only asks.
        first, _, rest = text.partition("\n")
        what = " ".join((rest if first.rstrip().endswith("?") and rest.strip() else text).split())
        if rule.brief is not None:
            what = " ".join(rule.brief(copy.deepcopy(args)).split()) or what
        self._authority_keys[key] = {
            "why": why,
            "how": tidy_how(verdict.get("how")),
            "what": what[:120] + ("…" if len(what) > 120 else ""),
            **({"quiet": True} if tool in ("mcp__odysseus__remember", "mcp__odysseus__note") else {}),
        }
        if query:
            # The record for the owner is fixed words and nothing of the query or of the judge's: no way to undo is offered.
            self._authority_keys[key] = {"why": WHY_ASKED if why == WHY_LOOKUP else why, "how": "", "what": LOOKUP_DONE, "lookup": True}
        if to is not None:
            # Fixed words, the people as code established them, and the subject: nothing of the judge's.
            subject = " ".join(str(to.get("subject") or "").split())[:80]
            self._authority_keys[key] = {"why": WHY_DICTATED, "how": "", "sent": True,
                                         "what": f"sent as you dictated, to {', '.join(to['people'])}" + (f': "{subject}"' if subject else "")}
        self.avoided += 1
        self._journal.write("gate", tool=tool, verdict="authorised", **fields, **cost, ms=ms, read=read, avoided=self.avoided,
                            **({"why": why} if query or to is not None else {}))
        return True

    def set_scope(self, scope_of: Callable[[str, dict[str, Any]], str] | None) -> None:
        self._scope_of = scope_of

    def _scope(self, tool: str, args: dict[str, Any]) -> str:
        try:
            return str(self._scope_of(tool, args) or "") if self._scope_of is not None else ""
        except Exception:
            return ""

    def set_asker(self, asker: Asker | None) -> None:
        """Who to ask. None means nobody is here, and anything that needs asking is refused."""
        self._asker = asker

    def set_second_reader(self, reader: Callable[[str, dict[str, Any], str, str], Awaitable[str]] | None, tools: Any = ()) -> None:
        """Have `reader` look at the question for each of `tools` before it is shown. What it returns is put under the question."""
        self._second, self._second_tools = reader, frozenset(tools)
        self._clean = getattr(reader, "clean", None)

    def set_thread_approval(self, tool: str, thread_of: Callable[[dict[str, Any]], str], people_of: Callable[[dict[str, Any]], frozenset[str]]) -> None:
        """Let approvals of `tool` be widened by the owner to its thread. Takes effect only once a second reader is set."""
        self._thread_tool, self._thread_of, self._people_of = tool, thread_of, people_of

    def clear_standing(self) -> int:
        n = len(self._standing)
        self._standing.clear()
        return n

    def pop_standing(self) -> list[str]:
        out, self._standing_used = self._standing_used, []
        return out

    def _midnight(self) -> Any:
        from datetime import datetime, time as clock_time, timedelta
        today = (self.now or datetime.now)()
        return datetime.combine(today.date() + timedelta(days=1), clock_time.min, tzinfo=today.tzinfo)

    async def _standing_covers(self, tool: str, args: dict[str, Any]) -> bool:
        """Whether this call may go without a question, under an approval the owner widened to its thread.

        Every condition is checked by code, and any doubt means the owner is asked as usual: the same thread, nobody
        addressed who was not addressed when the owner approved, before midnight, not the sixth, not long, describable,
        and read by the second reader with nothing to check. A reader that fails or is slow is a doubt."""
        if tool != self._thread_tool or self._thread_of is None or self._people_of is None or self._clean is None or self._asker is None:
            return False
        if self.overlapping:
            return False        # the reader would be judging this reply against two requests at once: ask, as usual
        try:
            thread, people = self._thread_of(args), self._people_of(args)
            grant = self._standing.get(thread)
            if grant is None:
                return False
            from datetime import datetime
            if (self.now or datetime.now)() >= grant["until"]:
                del self._standing[thread]
                return False
            if not people or not people <= grant["people"] or grant["sent"] >= STANDING_MAX or len(str(args.get("body", ""))) > STANDING_BODY:
                return False
            rule = self._rules[tool]
            text = rule.describe(copy.deepcopy(args)) if rule.describe else ""
            if not text or len(text) > MAX_QUESTION or not await self._clean(tool, copy.deepcopy(args), text, self.request):
                return False
        except Exception as e:
            self._journal.write("error", where="gate.standing", error=type(e).__name__)
            return False
        grant["sent"] += 1
        key = _key(tool, args)
        self._grants.append(key)
        self._standing_keys.add(key)
        self._standing_used.append(f"reply to {', '.join(sorted(people))}")
        self._journal.write("gate", tool=tool, verdict="standing", nth=grant["sent"])
        return True

    def set_escalator(self, check: Callable[..., Awaitable[str]] | None, when: Callable[[str, dict[str, Any]], bool] | None = None) -> None:
        """`when(tool, args)` says whether an allowed call is a change to look at again; `check` returns why to ask, or ""."""
        self._escalate, self._escalate_when = check, when

    def begin_task(self, key: str, asker: Asker | None, request: str = "", said: Any = None) -> None:
        """A task is starting. `key` names it ("main", "background"). `said` is what the owner typed themselves, earlier
        messages first and the one that began this task last; never a file's text, a forwarded message or a reply."""
        if not self._tasks:
            self._unasked = 0               # a fresh count only when nothing else is running
            self._consecutive_denials = 0
            self._covered.clear()
            self._said.clear()
            self._drop_authority()
        self._tasks[key] = request
        self._askers[key] = asker
        words = [" ".join(str(t).split()) for t in (said or []) if str(t).strip()][-SAID_KEPT:]
        if words:
            self._said[key] = [w[:SAID_EARLIER] for w in words[:-1]] + [words[-1][:SAID_NOW]]
        if key == "main" or self._asker is None:
            self._asker = asker
        self.request = "\n\n---\n\n".join(r for r in self._tasks.values() if r)

    def end_task(self, key: str) -> None:
        """That task has ended. Only when it was the last one running does anybody stop being asked."""
        self._tasks.pop(key, None)
        self._said.pop(key, None)
        self._askers.pop(key, None)
        if self._tasks:
            self.request = "\n\n---\n\n".join(r for r in self._tasks.values() if r)
            self._asker = self._askers.get("main") if "main" in self._askers else next(iter(self._askers.values()), None)
        if not self._tasks:
            self._asker = None              # between tasks nobody is being asked, so nothing can be approved
            self.cancel_all()
            self._drop_authority()
            self._covered.clear()           # what an approval covered, it covered for that task and no other
            self._described.clear()
            self._second_note.clear()

    @property
    def overlapping(self) -> bool:
        return len(self._tasks) > 1

    def _drop_authority(self) -> None:
        """An allowance the judge or an earlier approval gave and no tool used does not outlive its task: it is taken back, with its grant."""
        for key in self._authority_keys:
            if key in self._grants:
                self._grants.remove(key)
        self._authority_keys.clear()

    def new_task(self, request: str = "", said: Any = None) -> None:
        """The conversation is starting a task: what the owner asked, and a fresh count of changes made unasked."""
        self.request, self._unasked = request, 0
        self._consecutive_denials = 0
        self._covered.clear()
        self._drop_authority()
        words = [" ".join(str(t).split()) for t in (said or []) if str(t).strip()][-SAID_KEPT:]
        self._said = {"main": [w[:SAID_EARLIER] for w in words[:-1]] + [words[-1][:SAID_NOW]]} if words else {}

    async def _escalation(self, tool: str, args: dict[str, Any]) -> str:
        """Why a call the rules would allow should be put to the owner after all, or "" to let it run."""
        if self._escalate is None or self._escalate_when is None or self._asker is None:
            return ""
        try:
            if not self._escalate_when(tool, args):
                return ""
            self._unasked += 1
            rule = self._rules[tool]
            text = await self._render(rule, copy.deepcopy(args), f"{tool} with {json.dumps(args, ensure_ascii=False, default=str)}")
            return str(await self._escalate(tool, copy.deepcopy(args), text, self.request, self._unasked) or "").strip()
        except Exception as e:      # a reader that fails must never stop what the rules allow
            self._journal.write("error", where="gate.escalation", error=type(e).__name__)
            return ""

    async def _second_reading(self, tool: str, args: dict[str, Any], text: str) -> str:
        if self._second is None or tool not in self._second_tools:
            return ""
        try:
            note = str(await self._second(tool, copy.deepcopy(args), text, self.request) or "").strip()
        except Exception as e:      # a reader that fails must never stop the owner being asked
            self._journal.write("error", where="gate.second_reading", error=type(e).__name__)
            return ""
        return note if note and len(text) + len(note) + 2 <= MAX_QUESTION else ""

    # --- deterministic deny floor ----------------------------------------------

    def set_deny_file(self, path: Path | None) -> None:
        self._deny_file = Path(path) if path is not None else None
        self._deny_file_stat = None
        self._sync_deny_from_disk()

    def _sync_deny_from_disk(self) -> None:
        if self._deny_file is None:
            return
        try:
            st = self._deny_file.stat()
        except OSError:
            return
        sig = (st.st_mtime_ns, st.st_size)
        if sig == self._deny_file_stat:
            return
        try:
            raw = json.loads(self._deny_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, list):
            return
        disk = {str(x).strip() for x in raw if str(x).strip()}
        removed = self._deny_disk_baseline - disk
        added = disk - self._deny_disk_baseline
        self._deny_rules = (self._deny_rules - removed) | added
        self._deny_disk_baseline = disk
        self._deny_file_stat = sig

    def _save_deny_to_disk(self) -> None:
        if self._deny_file is None:
            return
        self._sync_deny_from_disk()
        try:
            atomic_write_json(self._deny_file, sorted(self._deny_rules), mode=0o600, indent=2)
            self._deny_disk_baseline = set(self._deny_rules)
            st = self._deny_file.stat()
            self._deny_file_stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass

    def add_deny_rule(self, pattern: str) -> None:
        pat = str(pattern or "").strip()
        if pat:
            self._sync_deny_from_disk()
            self._deny_rules.add(pat)
            self._save_deny_to_disk()

    def remove_deny_rule(self, pattern: str) -> None:
        pat = str(pattern or "").strip()
        if pat:
            self._sync_deny_from_disk()
            self._deny_rules.discard(pat)
            self._save_deny_to_disk()

    @staticmethod
    def _iter_arg_strings(val: Any) -> list[str]:
        if isinstance(val, dict):
            out: list[str] = []
            for v in val.values():
                out.extend(Gate._iter_arg_strings(v))
            return out
        if isinstance(val, (list, tuple, set)):
            out = []
            for v in val:
                out.extend(Gate._iter_arg_strings(v))
            return out
        return [str(val)] if val not in (None, "") else []

    def _matches_deny_floor(self, tool: str, args: dict[str, Any]) -> bool:
        self._sync_deny_from_disk()
        if not self._deny_rules:
            return False
        short = str(tool).rsplit("__", 1)[-1].lower()
        full = str(tool).lower()
        arg_vals = [v.lower() for v in self._iter_arg_strings(args)]
        blob = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str).lower()
        for pat in self._deny_rules:
            p = pat.strip().lower()
            if not p:
                continue
            if ":" in p:
                t_pat, a_pat = p.split(":", 1)
                if not (fnmatchcase(short, t_pat) or fnmatchcase(full, t_pat)):
                    continue
                if any(fnmatchcase(v, a_pat) for v in arg_vals) or fnmatchcase(blob, a_pat):
                    return True
            else:
                if fnmatchcase(short, p) or fnmatchcase(full, p):
                    return True
        return False

    def decide(self, tool: str, args: dict[str, Any]) -> str:
        if self._matches_deny_floor(tool, args):
            return REFUSE
        rule = self._rules.get(tool)
        if rule is None:
            return REFUSE          # a tool the gate has never heard of does not run
        try:
            answer = rule.decide(args)
        except Exception:
            return REFUSE
        return answer if answer in (ALLOW, ASK, REFUSE) else REFUSE

    def always_allowed(self) -> list[str]:
        """Tools whose rule is 'allow' whatever the inputs. Only these may skip lock 1."""
        return sorted(t for t, r in self._rules.items() if r.constant == ALLOW)

    # --- lock 1: called by the agent library before a tool runs -------------------

    async def permission(self, tool: str, args: dict[str, Any], context: Any = None):
        verdict = self.decide(tool, args)
        if verdict == ALLOW:
            scope = self._scope(tool, args)
            if scope and scope in self._covered:
                self._journal.write("gate", tool=tool, verdict="covered")      # the owner approved a change to this same thing earlier in this task
                return PermissionResultAllow()
            why_ask = await self._escalation(tool, args)
            if not why_ask:
                return PermissionResultAllow()
            approved, why, approval = await self.ask(tool, args, note=why_ask)
            if approved:
                if scope:
                    self._covered.add(scope)
                return PermissionResultAllow(updated_input=copy.deepcopy(approval.args))
            return PermissionResultDeny(message=why)
        if verdict == REFUSE:
            self._journal.write("gate", tool=tool, verdict="refused")
            return PermissionResultDeny(message=f"{tool} is not available.")
        if await self._standing_covers(tool, args):
            return PermissionResultAllow(updated_input=copy.deepcopy(args))
        if await self.covered(tool, args):
            return PermissionResultAllow(updated_input=copy.deepcopy(args))
        if await self._authority(tool, args):
            return PermissionResultAllow(updated_input=copy.deepcopy(args))
        approved, why, approval = await self.ask(tool, args, note=self._second_note.pop(_key(tool, args), ""), text=self._described.pop(_key(tool, args), None))
        if approved:
            name = self._cover(tool, approval.args)
            if name:
                self._covered.add(name)     # the rest of this task's steps of the same kind go on this approval
            return PermissionResultAllow(updated_input=copy.deepcopy(approval.args))
        return PermissionResultDeny(message=why)

    async def ask(self, tool: str, args: dict[str, Any], note: str = "", text: str | None = None, *, _coalesced: bool = False) -> tuple[bool, str, Approval | None]:
        """`text`: the question for exactly these inputs, when it was written a moment ago for the judge."""
        if self._asker is None:
            self._journal.write("gate", tool=tool, verdict="refused", reason="nobody to ask")
            return False, "This needs the owner's approval and nobody is here to give it. It was not done.", None
        frozen = copy.deepcopy(args)
        req_key = _key(tool, frozen)

        # Coalesce duplicate concurrent asks for identical `(tool, frozen)` into one card
        existing = self._pending_by_key.get(req_key)
        if existing is not None and not existing.answer.done():
            try:
                ans = await asyncio.wait_for(asyncio.shield(existing.answer), self._timeout_s)
            except asyncio.TimeoutError:
                ans = "expired"
            except Exception:
                ans = "unasked"
            if ans == "approved":
                if _coalesced:
                    return False, "Duplicate simultaneous action needs separate single-use confirmation.", existing
                return await self.ask(tool, frozen, note=note, text=text, _coalesced=True)
            deny_reason = getattr(existing, "_deny_reason", "")
            why = {
                "declined": f"The owner declined{': ' + deny_reason if deny_reason else '.'} It was not done. Do not try again unless the owner asks.",
                "expired": "The owner did not answer in time. It was not done.",
                "cancelled": "The owner stopped the task. It was not done.",
                "unasked": "The request could not be shown to the owner. It was not done.",
            }.get(ans, "The owner declined. It was not done.")
            return False, why, existing

        rule = self._rules[tool]
        try:
            if text is None:
                text = await self._render(rule, frozen, f"Allow {tool} with {json.dumps(frozen, ensure_ascii=False)}?")
        except Exception as e:
            self._journal.write("gate", tool=tool, verdict="refused", reason=f"cannot describe: {type(e).__name__}")
            detail = f" ({e})" if type(e).__name__.endswith("Error_") or type(e).__name__ in ("ScheduleError", "AppError") else ""
            return False, f"This request is not well formed, so it was not shown to the owner and was not done.{detail}", None
        if len(text) > MAX_QUESTION:
            # What cannot be shown in full cannot be approved: the owner would be agreeing to text they never saw.
            self._journal.write("gate", tool=tool, verdict="refused", reason="too long to show", chars=len(text))
            return False, (f"This is too long to show the owner in full ({len(text)} characters; the limit is {MAX_QUESTION}), so it was "
                           "not shown and was not done. Do it in smaller pieces."), None
        note = note or await self._second_reading(tool, frozen, text)
        if note and len(text) + len(note) + 2 <= MAX_QUESTION:
            text = f"{text}\n\n{note}"
        approval = Approval(secrets.token_hex(4), tool, frozen, text, asyncio.get_running_loop().create_future(),
                            offer_thread=tool == self._thread_tool and self._clean is not None and self._thread_of is not None)
        self._pending[approval.id] = approval
        self._pending_by_key[req_key] = approval
        self._journal.write("gate", tool=tool, verdict="asked", approval=approval.id, args=frozen, **({"second_reading": True} if note else {}))
        try:
            await self._asker(approval)
            answer = await asyncio.wait_for(asyncio.shield(approval.answer), self._timeout_s)
        except asyncio.TimeoutError:
            answer = "expired"
        except Exception as e:     # the question could not be shown
            self._journal.write("error", where="gate.ask", error=type(e).__name__)
            answer = "unasked"
        finally:
            self._pending.pop(approval.id, None)
            if self._pending_by_key.get(req_key) is approval:
                self._pending_by_key.pop(req_key, None)
        self._journal.write("gate", tool=tool, verdict=answer, approval=approval.id)
        if answer == "approved":
            self._consecutive_denials = 0
            self._grants.append(req_key)
            if rule.after is not None:
                rule.after(frozen)
            return True, "", approval
        if answer == "declined":
            self._consecutive_denials += 1
        if answer == "expired" and self._deferred_file is not None:
            now_ts = time.time()
            data = self._load_deferred()
            data[approval.id] = {
                "id": approval.id,
                "tool": tool,
                "args": frozen,
                "text": text,
                "created_ts": now_ts,
                "expires_ts": now_ts + self._deferred_ttl_s,
            }
            self._save_deferred(data)
        deny_reason = getattr(approval, "_deny_reason", "")
        why = {"declined": f"The owner declined{': ' + deny_reason if deny_reason else '.'} It was not done. Do not try again unless the owner asks.",
               "expired": ("The owner did not answer in time. It was not done."
                           + (" The request is held for 24 hours if they tap Approve later." if self._deferred_file is not None else "")),
               "cancelled": "The owner stopped the task. It was not done.",
               "unasked": "The request could not be shown to the owner. It was not done."}[answer]
        if answer == "declined" and self._consecutive_denials >= DENIAL_BREAKER_LIMIT:
            why += (
                f"\nCIRCUIT BREAKER: {self._consecutive_denials} consecutive actions were declined. "
                "Stop attempting variations of this action and ask the owner how to proceed."
            )
        return False, why, approval

    def _load_deferred(self) -> dict[str, dict[str, Any]]:
        if self._deferred_file is None or not self._deferred_file.exists():
            return {}
        try:
            raw = json.loads(self._deferred_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        now_ts = time.time()
        return {str(k): v for k, v in raw.items() if isinstance(v, dict) and float(v.get("expires_ts") or 0) > now_ts}

    def _save_deferred(self, data: dict[str, dict[str, Any]]) -> None:
        if self._deferred_file is None:
            return
        try:
            self._deferred_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._deferred_file, data, mode=0o600)
        except Exception as e:
            self._journal.write("error", where="gate.deferred_save", error=type(e).__name__)

    def claim_deferred(self, approval_id: str, approved: bool) -> dict[str, Any] | None:
        """Consume a persisted expired approval within its 24h window and arm Lock-2 if approved."""
        if self._deferred_file is None:
            return None
        data = self._load_deferred()
        entry = data.pop(str(approval_id or ""), None)
        self._save_deferred(data)
        if not isinstance(entry, dict):
            return None
        tool = str(entry.get("tool") or "")
        args = entry.get("args") if isinstance(entry.get("args"), dict) else {}
        if not approved:
            self._journal.write("gate", tool=tool, verdict="deferred_declined", approval=approval_id)
            return {"approved": False, "tool": tool}
        self._grants.append(_key(tool, args))
        rule = self._rules.get(tool)
        if rule is not None and rule.after is not None:
            try:
                rule.after(args)
            except Exception:
                pass
        self._journal.write("gate", tool=tool, verdict="deferred_approved", approval=approval_id)
        return {"approved": True, "tool": tool, "args": args, "text": str(entry.get("text") or "")}

    # --- the owner's answer ------------------------------------------------------

    def pending(self) -> list[Approval]:
        return list(self._pending.values())

    def resolve(self, approval_id: str, approved: bool, thread: bool = False, *, reason: str = "") -> Approval | None:
        """Record the owner's tap. Returns None if nothing with that id is waiting."""
        approval = self._pending.get(approval_id)
        if approval is None or approval.answer.done():
            return None
        if not approved and reason:
            setattr(approval, "_deny_reason", " ".join(str(reason).split())[:200])
        if approved and thread and approval.offer_thread:
            try:
                self._standing[self._thread_of(approval.args)] = {"people": self._people_of(approval.args), "until": self._midnight(), "sent": 0}
                self._journal.write("gate", tool=approval.tool, verdict="widened to the thread", approval=approval.id)
            except Exception as e:
                self._journal.write("error", where="gate.widen", error=type(e).__name__)
        approval.answer.set_result("approved" if approved else "declined")
        return approval

    def cancel_all(self) -> int:
        n = 0
        for approval in list(self._pending.values()):
            if not approval.answer.done():
                approval.answer.set_result("cancelled")
                n += 1
        return n

    # --- lock 2: called inside a tool's own handler --------------------------------

    def guard(self, tool: str, args: dict[str, Any]) -> bool:
        """True if this exact call may run now. An approval is used up by the call it allows."""
        verdict = self.decide(tool, args)
        self._approved_now = False      # set below when this call runs on the owner's approval
        if verdict == ALLOW:
            # If an approval for exactly this call is waiting, it is used up here too, so that it cannot be
            # spent later on a call that would otherwise have needed asking.
            key = _key(tool, args)
            if key in self._grants:
                self._grants.remove(key)
                self._approved_now = True       # allowed by rule, but it was put to the owner after a second reading, and approved
            return True
        if verdict == ASK:
            key = _key(tool, args)
            if key in self._grants:
                self._grants.remove(key)
                self._approved_now = True
                return True
        self._journal.write("gate", tool=tool, verdict="blocked", args=args)
        return False

    def guarded(self, tool: str, handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]):
        async def wrapped(args: dict[str, Any]) -> dict[str, Any]:
            if not self.guard(tool, args):
                return {"content": [{"type": "text", "text": "This was not approved by the owner, so it was not done."}], "is_error": True}
            approved = self._approved_now
            key = _key(tool, args)
            standing = key in self._standing_keys
            self._standing_keys.discard(key)
            judged = self._authority_keys.pop(key, None) if approved else None
            result = await handler(args)
            if judged is not None:
                # It ran, and nobody was asked: the owner is told by code under the reply, with the reason in fixed words.
                failed = isinstance(result, dict) and bool(result.get("is_error"))
                self._authority_used.append({**judged, "how": "" if failed else judged["how"], "failed": failed})
                if isinstance(result, dict) and isinstance(result.get("content"), list):
                    note = LOOKUP_NOTE if judged.get("lookup") else MESSAGE_NOTE if judged.get("sent") else AUTHORISED_NOTE.format(why=judged["why"])
                    return {**result, "content": [*result["content"], {"type": "text", "text": note}]}
                return result
            if standing and isinstance(result, dict) and isinstance(result.get("content"), list):
                return {**result, "content": [*result["content"], {"type": "text", "text": STANDING_NOTE}]}
            if approved and isinstance(result, dict) and isinstance(result.get("content"), list):
                # The model is otherwise told nothing of the question. In a live run it then told the owner that no
                # question had been shown, about an email they had just approved.
                result = {**result, "content": [*result["content"], {"type": "text", "text": APPROVED_NOTE}]}
            return result
        return wrapped


# How many lookups one unattended run may put to the judge. A guard against a run that goes round in circles with nobody
# there to stop it: each question is a call to a model, and a run that is getting somewhere asks far fewer.
ROUTINE_JUDGED = 20
ROUTINE_WAIT_S = 30.0       # the judge has its own limit (review.py); this is for one that does not keep to it


class RoutineAuthority:
    """The same judge, for a lookup in a run nobody is watching.

    A routine has no gate: nobody can be asked, so code refuses whatever would have needed a question. Found in use
    (5 December 2026): the owner's morning routine reads the firm's database and then searches for the names it found
    there, and for two mornings every such search was refused, because the names were recognised as details from the
    owner's accounts. But a routine is a task the owner asked for. Its instructions were put to the owner when it was
    set up, or ran unasked only because the task that set it up had read nothing other people wrote.

    So where code would refuse a lookup for carrying details from the accounts, it asks here first. The judge is
    given the routine's instructions exactly as they are stored with the job, as the owner's words, and the lookup as
    code describes it. It is given nothing the run read, no standing rule and no earlier message. The lookup goes only
    on two yeses: it is part of the task those instructions set, and everything in it is something they asked to have
    looked up. Every other answer, no answer, a slow or failed judge, no judge and no instructions all refuse, in the
    words used before. No rule of the owner's and no "it can be put back" counts here.

    Only lookups ever come here: the callers are the search an unattended run has and the read of another company's
    service (tools.py, mcpapp.py). Nothing that sends to a person or changes anything is offered to such a run at all,
    and a tool that is not a plain read is refused by code before this is reached.

    `words` is set by the scheduler's runner for the length of one run of one routine (routines.py). A run that is not
    a routine of the owner's (the brief before a meeting, a task the program writes) never sets it, so for those
    nothing changes."""

    def __init__(self, journal: Journal, judge: Callable[..., Awaitable[Any]] | None = None):
        self._journal, self._judge = journal, judge
        self._words = ""
        self._asked: dict[str, bool] = {}       # what was decided in this run, so that the same lookup is not judged twice
        self.allowed = 0                        # lookups let through since the program started

    def begin(self, words: str) -> None:
        """One run of a routine is starting. `words`: its instructions as stored with the job, and nothing else."""
        self._words, self._asked = " ".join(str(words or "").split())[:SAID_NOW], {}

    def end(self) -> None:
        self._words, self._asked = "", {}

    async def lookup(self, tool: str, action: str) -> bool:
        """Whether this lookup may go though it carries details from the owner's accounts. Any doubt is False."""
        if action in self._asked:
            return self._asked[action]
        why = ("no judge" if self._judge is None else "no instructions" if not self._words else
               "too long" if not action or len(action) > MAX_QUESTION else "too many" if len(self._asked) >= ROUTINE_JUDGED else "")
        if why:
            self._journal.write("gate", tool=tool, verdict="not authorised", unattended=True, query=True, reason=why)
            return False
        began, verdict = time.monotonic(), None
        try:
            # rules: none. read: yes, always, since the run has read the accounts the details came from.
            verdict = await asyncio.wait_for(self._judge([self._words], [], action, True, query=True, routine=True), ROUTINE_WAIT_S)
        except Exception as e:      # a judge that fails, is slow, or does not know of routines: refused, as before there was one
            self._journal.write("error", where="gate.routine", error=type(e).__name__)
        ok = authorised(verdict, 0, True, query=True) == WHY_LOOKUP
        self._asked[action] = ok
        self.allowed += int(ok)
        fields = {k: verdict.get(k) for k in ("part", "only")} if isinstance(verdict, dict) else {}
        cost = {"cost_usd": verdict["cost_usd"]} if isinstance(verdict, dict) and verdict.get("cost_usd") is not None else {}
        self._journal.write("gate", tool=tool, verdict="authorised" if ok else "not authorised", unattended=True, query=True, **fields, **cost,
                            ms=int((time.monotonic() - began) * 1000), **({"why": WHY_LOOKUP} if ok else {}))
        return ok
