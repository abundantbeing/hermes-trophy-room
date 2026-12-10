"""Pure parsers for Hermes Bot Mode agent-to-agent (A2A) messages and tool results.

Every function here is pure, fast, and tolerant of unknown or legacy shapes: malformed input
counts nothing and never raises.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

NO_REPLY_MARKER = "[no reply needed]"

# Matches Hermes Bot Mode inbound attribution headers:
#   "Message from 🤖 Scribe (@scribe): ..."
#   "Message from Scribe (@scribe@vps): ..."
#   "Message from project-assistant: ..."
#   "[Message from agent 'scribe'] ..."
A2A_RE = re.compile(
    r"^(?:"
    r"Message from (?:\U0001f916\s*)?([^:\n(]{1,64}?)"
    r"(?:\s*\(@([a-z0-9][a-z0-9_-]{0,63})(?:@[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?\))?:\s*"
    r"|\[Message from agent '([^']{1,64})'\]\s*"
    r")",
    re.I,
)

# Completion wakes injected into the sender's Bot Chat are system notifications, not human turns.
_COMPLETION_RE = re.compile(
    r"^(?:@[a-z0-9][a-z0-9_.-]{0,63}\s+(?:answered|never answered)\b"
    r"|\[Background process\b"
    r"|Reply from\s+@?[a-z0-9])",
    re.I,
)

_PEER_SLASH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}/[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_SLUG_BAD_RE = re.compile(r"[^a-z0-9_-]+")
_LOOP_GUARD_RE = re.compile(
    r"bot_loop_guard\.max_hops|reached its limit of \d+ messages",
    re.I,
)
_SILENCE_TOKENS = frozenset({
    "", "no_reply", "noreply", "(no reply)", "[no reply]", "[silence]", "(empty reply)", "null", "none",
})


def normalize_profile(raw: Any) -> Optional[str]:
    """Normalize a bot handle or display name into a stable profile key ('hermes' -> 'default')."""
    text = str(raw or "").strip().lstrip("@")
    if not text:
        return None
    low = text.lower()
    if "/" in low:
        peer, _, agent = low.partition("/")
        peer_s = _SLUG_BAD_RE.sub("-", peer).strip("-")
        agent_s = _SLUG_BAD_RE.sub("-", agent).strip("-")
        if not peer_s:
            return None
        return f"{peer_s}/{agent_s}" if agent_s else peer_s
    if "@" in low:
        handle, _, conn = low.partition("@")
        h_s = _SLUG_BAD_RE.sub("-", handle).strip("-")
        c_s = _SLUG_BAD_RE.sub("-", conn).strip("-")
        if not h_s:
            return None
        return f"{h_s}@{c_s}" if c_s else h_s
    slug = _SLUG_BAD_RE.sub("-", low).strip("-")
    if not slug:
        return None
    return "default" if slug == "hermes" else slug


def parse_inbound(text: Any) -> tuple[Optional[str], bool]:
    """Parse an inbound user message.

    Returns ``(sender_handle, wants_reply)``. ``sender_handle`` is None when ``text`` is not a
    bot-to-bot message. ``wants_reply`` is False when ``[no reply needed]`` leads the body.
    """
    if not isinstance(text, str) or not text:
        return None, False
    head = text.lstrip()
    m = A2A_RE.match(head)
    if not m:
        return None, False
    raw_handle = m.group(2) or m.group(3) or m.group(1)
    handle = normalize_profile(raw_handle)
    if not handle:
        return None, False
    body = head[m.end():].lstrip()
    wants_reply = not body.lower().startswith(NO_REPLY_MARKER)
    return handle, wants_reply


def is_completion_notice(text: Any) -> bool:
    """True for runtime completion notices that should not break an active A2A streak."""
    if not isinstance(text, str):
        return False
    return bool(_COMPLETION_RE.match(text.lstrip()))


def split_targets(raw_target: Any) -> list[str]:
    """Split a comma-separated ``message_agent`` target string (up to 8 deduplicated targets)."""
    raw = str(raw_target or "").strip()
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip().lstrip("@")
        if not cleaned:
            continue
        key = normalize_profile(cleaned)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= 8:
            break
    return out


def is_peer_target(target: Any) -> bool:
    """True when ``target`` addresses a bot on another machine (``peer/agent`` or ``handle@conn``)."""
    t = str(target or "").strip().lstrip("@")
    if not t:
        return False
    if _PEER_SLASH_RE.match(t):
        return True
    if "@" in t:
        handle, _, conn = t.partition("@")
        return bool(handle.strip() and conn.strip())
    return False


def parse_result(result: Any) -> dict[str, Any]:
    """Best-effort parse of a ``message_agent`` tool result into a dict."""
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        s = result.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
    return {}


def ack_ok(result: Any) -> bool:
    """True when a ``message_agent`` result indicates at least one accepted delivery or cancel."""
    data = parse_result(result)
    if not data:
        return False
    if data.get("error"):
        return False
    fan_out = data.get("fan_out")
    if isinstance(fan_out, list):
        return any(isinstance(entry, dict) and not entry.get("error") for entry in fan_out)
    status = str(data.get("status") or "").lower()
    if status in ("failed", "error", "refused", "rejected"):
        return False
    return bool(status in ("queued", "cancelled", "canceled", "settled", "sent", "ok") or data.get("delivery_id") or data.get("ok"))


def is_loop_guard(result: Any) -> bool:
    """True when a ``message_agent`` result reports a hop-cap refusal from the bot loop guard."""
    data = parse_result(result)
    reason = str(data.get("reason") or "").lower()
    if reason in ("loop_guard", "max_hops", "hop_cap"):
        return True
    err = str(data.get("error") or "")
    if err and _LOOP_GUARD_RE.search(err):
        return True
    if isinstance(result, str) and _LOOP_GUARD_RE.search(result):
        return True
    return False


def is_reply_text(text: Any) -> bool:
    """True when an assistant response is non-empty meaningful reply text."""
    if not isinstance(text, str):
        return False
    cleaned = text.strip()
    if not cleaned:
        return False
    return cleaned.lower() not in _SILENCE_TOKENS
