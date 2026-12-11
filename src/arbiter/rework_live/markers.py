"""Agent-tool markers on a PR: a port of the SDK's ``attribution/agent-markers.ts``.

Only what the ``feature.agent.*`` columns need is ported: whether a marker is
present, the tool family and the share of marked commits. The audit evidence
the SDK keeps (raw commit and body text) is not, so nothing here holds text
after it returns. Keep this file in step with the SDK: ``rr-merge-features``
rows from both must be identical, which ``tests/unit/arbiter/rework_live``
checks against fixtures and ``scripts/arbiter/rework_live_parity.py`` checks
against real corpora.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import regex

from src.arbiter.rework_live.jsre import BOL, DOT, EOL, WS, WS_CHARS, trim, trim_start

A = regex.ASCII
AI = regex.ASCII | regex.IGNORECASE

_BOT_SUFFIX = r"(?:\[bot\])?"

# (family, name pattern, email pattern), in the SDK's order: the first rule that matches wins.
_IDENTITIES: tuple[tuple[str, regex.Pattern | None, regex.Pattern | None], ...] = (
    (
        "claude",
        # A bare "Claude" needs the tool's email or the bot suffix: it is also a first name.
        regex.compile(
            rf"^(?:claude\[bot\]|claude{WS}+(?:code|opus|sonnet|haiku|fable|\d)"
            rf"[\w.{WS_CHARS}-]*(?:\([^)]*\))?)\Z",
            AI,
        ),
        regex.compile(r"^(?:noreply|claude)@anthropic\.com\Z", AI),
    ),
    (
        "copilot",
        regex.compile(rf"^(?:github )?copilot(?:-swe-agent|-autofix)?{_BOT_SUFFIX}\Z", AI),
        regex.compile(r"^(?:\d+\+)?copilot@users\.noreply\.github\.com\Z", AI),
    ),
    (
        "cursor",
        regex.compile(rf"^cursor(?:[ -]agent)?{_BOT_SUFFIX}\Z", AI),
        regex.compile(r"^cursoragent@cursor\.com\Z", AI),
    ),
    (
        "codex",
        regex.compile(
            rf"^(?:openai[ -])?codex{_BOT_SUFFIX}\Z|^chatgpt-codex-connector{_BOT_SUFFIX}\Z", AI
        ),
        regex.compile(r"^(?:codex|noreply)@openai\.com\Z", AI),
    ),
    (
        "devin",
        regex.compile(rf"^devin-ai-integration{_BOT_SUFFIX}\Z|^devin ai\Z", AI),
        regex.compile(r"devin-ai-integration", AI),
    ),
    (
        "gemini",
        regex.compile(rf"^(?:google[ -])?gemini(?:[ -](?:cli|code[ -]assist))?{_BOT_SUFFIX}\Z", AI),
        None,
    ),
    (
        "aider",
        regex.compile(rf"^aider(?:{WS}*\([^)]*\))?\Z|\(aider\)\Z", AI),
        regex.compile(r"^noreply@aider\.chat\Z", AI),
    ),
    (
        "openhands",
        regex.compile(rf"^openhands(?:-agent)?{_BOT_SUFFIX}\Z", AI),
        regex.compile(r"^openhands@all-hands\.dev\Z", AI),
    ),
    ("other", regex.compile(rf"^(?:ai|coding)[ _-]agent{_BOT_SUFFIX}\Z", AI), None),
)

_CO_AUTHOR_TRAILER = regex.compile(rf"{BOL}[ \t]*co-authored-by:[ \t]*({DOT}*?)[ \t]*<([^>]*)>", AI)

_TOOL_WORDS = (
    "Claude Code|Claude|GitHub Copilot|Copilot|Cursor|OpenAI Codex|Codex|Gemini CLI|Gemini"
    "|Devin|Aider|aider|OpenHands"
)
_FOOTER_TOOLS: dict[str, str] = {
    "claude code": "claude",
    "claude": "claude",
    "github copilot": "copilot",
    "copilot": "copilot",
    "cursor": "cursor",
    "openai codex": "codex",
    "codex": "codex",
    "gemini cli": "gemini",
    "gemini": "gemini",
    "devin": "devin",
    "aider": "aider",
    "openhands": "openhands",
}

_ASSISTED_TRAILER = regex.compile(
    rf"{BOL}[ \t]*(?:assisted|generated|co-developed)-by:[ \t]*{DOT}*?\b({_TOOL_WORDS})\b", AI
)
_AUTHORSHIP = regex.compile(
    r"(?<!\b(?:not|never|n't)[ \t]+)(?<!\bnot[ \t]+(?:been[ \t]+)?)\b"
    r"(?:[Cc]o-?[Aa]uthored|[Aa]uthored|[Bb]uilt|[Ww]ritten|[Ii]mplemented|[Dd]eveloped)"
    r"[ \t]+(?:by|with|using|via)\b[ \t]+(?:the[ \t]+)?(?:[\w-]+[ \t]+){0,3}?\(?"
    rf"({_TOOL_WORDS})\b",
    A,
)
_FOOTER = regex.compile(
    rf"{BOL}\W*(?:generated|created|written|authored|made){WS}+(?:with|by|using)\W+"
    rf"({'|'.join(_FOOTER_TOOLS)})\]?(?:\([^){WS_CHARS}]*\))?\W*{EOL}",
    AI,
)
_SESSION_LINKS: tuple[tuple[str, regex.Pattern], ...] = (
    ("claude", regex.compile(r"https://claude\.ai/code/session", AI)),
    ("devin", regex.compile(r"https://app\.devin\.ai/sessions/", AI)),
    ("codex", regex.compile(r"https://chatgpt\.com/codex/tasks/", AI)),
    ("cursor", regex.compile(r"https://cursor\.com/(?:agents|background-agent)", AI)),
)
_MODEL_TAG = regex.compile(
    rf"{BOL}[ \t]*model[ \t]*[=:][ \t]*((?:claude|gpt|gemini)-[\w.-]+|o[13](?:-[\w.-]+)?)"
    rf"[ \t]*{EOL}",
    AI,
)

_BRANCH_FAMILIES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "copilot": "copilot",
    "cursor": "cursor",
    "codex": "codex",
    "devin": "devin",
    "gemini": "gemini",
    "aider": "aider",
    "openhands": "openhands",
    "agent": "other",
}
_TOOL_TOKENS: dict[str, str] = {
    name: name
    for name in ("claude", "copilot", "cursor", "codex", "devin", "gemini", "aider", "openhands")
}
_AGENT_TOKENS = frozenset({"bot", "agent", "ai"})

_BOT_LOGIN = regex.compile(r"\[bot\]\Z", AI)
_TOKEN_SPLIT = regex.compile(r"[^a-z0-9]+", A)
_BOT_TAIL = regex.compile(r"\[bot\]\Z", A)
_FENCED = regex.compile(r"```[\s\S]*?(?:```|\Z)", A)
_HTML_COMMENT = regex.compile(r"<!--[\s\S]*?-->", A)


@dataclass(frozen=True)
class MarkerCommit:
    """A commit's message and author, as markers read them."""

    message: str
    author_name: str | None = None
    author_email: str | None = None


@dataclass(frozen=True)
class AgentMarkers:
    """The three ``feature.agent.*`` columns."""

    present: bool | None
    family: str | None
    marked_commit_share: float | None


def _bot_account_family(name: str, email: str) -> str | None:
    for text in (name, email.split("@")[0]):
        lowered = _BOT_TAIL.sub("-bot", text.lower())
        tokens = [token for token in _TOKEN_SPLIT.split(lowered) if token]
        if not any(token in _AGENT_TOKENS for token in tokens):
            continue
        tool = next((token for token in tokens if token in _TOOL_TOKENS), None)
        if tool:
            return _TOOL_TOKENS[tool]
    return None


def _identity_family(name: str, email: str) -> str | None:
    name, email = trim(name), trim(email)
    for family, name_rule, email_rule in _IDENTITIES:
        if (name_rule is not None and name_rule.search(name)) or (
            email_rule is not None and email_rule.search(email)
        ):
            return family
    return _bot_account_family(name, email)


def branch_agent_family(head_ref: str | None) -> str | None:
    """Return the tool a branch's first path segment names, if any."""
    if not head_ref or "/" not in head_ref:
        return None
    prefix = head_ref.split("/")[0].lower()
    return _BRANCH_FAMILIES.get(prefix) if prefix else None


def _without_quoted_text(text: str) -> str:
    text = _FENCED.sub("", text)
    text = _HTML_COMMENT.sub("", text)
    return "\n".join(line for line in text.split("\n") if not trim_start(line).startswith(">"))


def _signature_families(text: str) -> list[str]:
    cleaned = _without_quoted_text(text)
    found: list[str] = []
    footer = _FOOTER.search(cleaned)
    if footer:
        found.append(_FOOTER_TOOLS[footer[1].lower()])
    for family, link in _SESSION_LINKS:
        if link.search(cleaned):
            found.append(family)
    found += [_FOOTER_TOOLS[m[1].lower()] for m in _ASSISTED_TRAILER.finditer(cleaned)]
    found += [_FOOTER_TOOLS[m[1].lower()] for m in _AUTHORSHIP.finditer(cleaned)]
    return found


def _model_family(model: str) -> str:
    if model.startswith("claude-"):
        return "claude"
    return "gemini" if model.startswith("gemini-") else "other"


def detect_agent_markers(  # noqa: C901 - a line-for-line port of detectAgentMarkers
    *,
    author_login: str | None,
    author_type: str | None,
    head_ref: str | None,
    commits: Sequence[MarkerCommit] | None,
    body: str | None,
    body_unavailable: bool = False,
    landing_message: str | None = None,
) -> AgentMarkers:
    """``detectAgentMarkers``, reduced to the three model columns."""
    families: set[str] = set()

    login = author_login or ""
    is_bot_account = bool(_BOT_LOGIN.search(login)) or (author_type or "").lower() == "bot"
    if is_bot_account:
        account = _identity_family(f"{_BOT_LOGIN.sub('', login)}[bot]", "")
        if account:
            families.add(account)

    branch = branch_agent_family(head_ref)
    if branch:
        families.add(branch)

    marked_commits = 0
    for commit in commits or ():
        marked = False
        author = _identity_family(commit.author_name or "", commit.author_email or "")
        if author:
            families.add(author)
            marked = True
        for match in _CO_AUTHOR_TRAILER.finditer(commit.message):
            family = _identity_family(match[1], match[2])
            if family:
                families.add(family)
                marked = True
        for family in _signature_families(commit.message):
            families.add(family)
            marked = True
        for match in _MODEL_TAG.finditer(commit.message):
            families.add(_model_family(match[1].lower()))
            marked = True
        if marked:
            marked_commits += 1

    if landing_message:
        for match in _CO_AUTHOR_TRAILER.finditer(landing_message):
            family = _identity_family(match[1], match[2])
            if family:
                families.add(family)
        families.update(_signature_families(landing_message))

    if not body_unavailable:
        families.update(_signature_families(body or ""))

    commits_known = commits is not None
    specific = [family for family in families if family != "other"]
    if len(specific) > 1:
        named = "multiple"
    elif specific:
        named = specific[0]
    else:
        named = "other" if "other" in families else "none"
    if families:
        present: bool | None = True
    elif commits_known and not body_unavailable:
        present = False
    else:
        present = None
    if not commits_known:
        share: float | None = None
    elif not commits:
        share = 0
    else:
        share = marked_commits / len(commits)
    return AgentMarkers(
        present=present, family=None if present is None else named, marked_commit_share=share
    )


__all__ = [
    "AgentMarkers",
    "MarkerCommit",
    "branch_agent_family",
    "detect_agent_markers",
]
