"""Opt-in read-only scanner for Bot Mode activity across local Hermes profiles.

Disabled by default. When enabled by the user in Settings -> Data, scans:
- ``<root>/profiles/*/state.db`` incrementally (per-profile ``messages.id`` cursor) for non-default
  profiles whose sessions run outside the root plugin process.
- ``<root>/state.db`` strictly before ``team_live_since`` (backfill only, so live hooks and the
  scanner never double-count), including ``hosted_room_events`` (``turn.settled``).

Privacy: opens every SQLite database strictly read-only (``mode=ro``, 0.5s timeout) and never
persists message content — only metric increments, normalized profile keys, and numeric cursors.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from . import a2a, engine
from .engine import Changes
from .store import Store, get_store, hermes_home

logger = logging.getLogger(__name__)

SCAN_INTERVAL_SECONDS = 60.0
_SCAN_LOCK = threading.Lock()
_LAST_SCAN_MONO: dict[str, float] = {}


def hermes_root(home: Optional[Path] = None) -> Path:
    """Resolve the root Hermes home (one level up when running inside ``profiles/<name>``)."""
    h = home or hermes_home()
    if h.parent.name == "profiles":
        return h.parent.parent
    return h


def is_enabled(store: Optional[Store] = None) -> bool:
    st = store or get_store()
    return st.meta_get("team_scan_enabled") == "1"


def set_enabled(enabled: bool, store: Optional[Store] = None) -> bool:
    st = store or get_store()
    with st.tx() as conn:
        Store.meta_set(conn, "team_scan_enabled", "1" if enabled else "0")
    return bool(enabled)


def meta_info(store: Optional[Store] = None) -> dict[str, Any]:
    st = store or get_store()
    last_raw = st.meta_get("team_scan_last_at")
    prof_raw = st.meta_get("team_scan_profiles")
    return {
        "enabled": is_enabled(st),
        "last_scan": int(last_raw) if last_raw and last_raw.isdigit() else None,
        "profiles_scanned": int(prof_raw) if prof_raw and prof_raw.isdigit() else 0,
    }


def _ro_connect(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        uri = f"file:{quote(path.resolve().as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except Exception as exc:
        logger.debug("trophy-room profile_scan: skipped %s (%s)", path, exc)
        return None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _parse_ts(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        from datetime import datetime
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _extract_tool_args(raw_calls: Any, tool_call_id: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw_calls:
        return None
    try:
        calls = json.loads(raw_calls) if isinstance(raw_calls, str) else raw_calls
    except Exception:
        return None
    if not isinstance(calls, list):
        return None
    matched = None
    for c in calls:
        if not isinstance(c, dict):
            continue
        fn = c.get("function") if isinstance(c.get("function"), dict) else {}
        name = str(fn.get("name") or c.get("name") or "").lower()
        if name != "message_agent":
            continue
        if tool_call_id and str(c.get("id") or "") == str(tool_call_id):
            matched = fn.get("arguments") if "arguments" in fn else c.get("arguments")
            break
        if matched is None:
            matched = fn.get("arguments") if "arguments" in fn else c.get("arguments")
    if isinstance(matched, dict):
        return matched
    if isinstance(matched, str):
        try:
            parsed = json.loads(matched)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _scan_messages_db(db_path: Path, profile_key: str, last_id: int, max_ts: Optional[float]) -> tuple[int, int, Changes]:
    """Scan one profile's state.db incrementally from ``last_id``. Returns (new_cursor, events, Changes)."""
    ch = Changes()
    conn = _ro_connect(db_path)
    if conn is None:
        return last_id, 0, ch
    events = 0
    new_cursor = last_id
    try:
        cols = _table_columns(conn, "messages")
        if not {"id", "session_id", "role", "content"}.issubset(cols):
            return last_id, 0, ch
        has_tool_name = "tool_name" in cols
        has_tool_calls = "tool_calls" in cols
        has_tool_call_id = "tool_call_id" in cols
        has_ts = "timestamp" in cols
        select_cols = [
            "id", "session_id", "role", "content",
            "tool_name" if has_tool_name else "NULL",
            "tool_calls" if has_tool_calls else "NULL",
            "tool_call_id" if has_tool_call_id else "NULL",
            "timestamp" if has_ts else "NULL",
        ]
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM messages WHERE id > ? ORDER BY id ASC LIMIT 5000",
            (int(last_id),),
        ).fetchall()
        owner = a2a.normalize_profile(profile_key) or "default"
        # Per-session running state for this incremental batch
        inbound_by_sess: dict[str, tuple[str, bool]] = {}
        replied_by_sess: dict[str, bool] = {}
        streak_by_sess: dict[str, int] = {}
        deleg_by_sess: dict[str, int] = {}
        last_tool_calls_by_sess: dict[str, Any] = {}

        for row in rows:
            mid = int(row[0])
            new_cursor = max(new_cursor, mid)
            sid = str(row[1] or "_")
            role = str(row[2] or "").lower()
            content = row[3] if isinstance(row[3], str) else ""
            tool_name = str(row[4] or "").lower()
            tool_calls = row[5]
            tool_call_id = row[6]
            ts = _parse_ts(row[7])
            if max_ts is not None and ts is not None and ts >= max_ts:
                continue

            if role == "user":
                sender, wants_reply = a2a.parse_inbound(content)
                if sender:
                    inbound_by_sess[sid] = (sender, wants_reply)
                    replied_by_sess[sid] = False
                    deleg_by_sess[sid] = 0
                    streak_by_sess[sid] = streak_by_sess.get(sid, 0) + 1
                    ch.top("max_a2a_streak", streak_by_sess[sid])
                    ch.add("a2a_profiles", owner)
                    ch.add("a2a_profiles", sender)
                    events += 1
                elif content.strip() and not a2a.is_completion_notice(content):
                    inbound_by_sess.pop(sid, None)
                    replied_by_sess[sid] = False
                    deleg_by_sess[sid] = 0
                    streak_by_sess[sid] = 0
            elif role == "assistant":
                if tool_calls:
                    last_tool_calls_by_sess[sid] = tool_calls
                inbound = inbound_by_sess.get(sid)
                if inbound and inbound[1] and not replied_by_sess.get(sid) and a2a.is_reply_text(content):
                    replied_by_sess[sid] = True
                    ch.bump("a2a_round_trips")
                    ch.add("a2a_profiles", owner)
                    ch.add("a2a_profiles", inbound[0])
                    if deleg_by_sess.get(sid, 0) >= 2:
                        ch.bump("a2a_delegated_turns")
                    events += 1
            elif role == "tool":
                if tool_name == "delegate_task":
                    deleg_by_sess[sid] = deleg_by_sess.get(sid, 0) + 1
                elif tool_name == "message_agent":
                    args = _extract_tool_args(last_tool_calls_by_sess.get(sid), tool_call_id) or {}
                    cancel_id = str(args.get("cancel") or "").strip()
                    if cancel_id:
                        if a2a.ack_ok(content):
                            ch.bump("a2a_cancels")
                            events += 1
                    elif a2a.is_loop_guard(content):
                        ch.bump("a2a_loop_guard")
                        events += 1
                    elif a2a.ack_ok(content):
                        targets = a2a.split_targets(args.get("target"))
                        norm_targets = [n for n in (a2a.normalize_profile(tg) for tg in targets) if n]
                        if norm_targets:
                            ch.add("a2a_profiles", owner)
                            for nt in norm_targets:
                                ch.add("a2a_profiles", nt)
                        if len(targets) >= 3:
                            ch.bump("a2a_fanouts")
                        if any(a2a.is_peer_target(tg) for tg in targets):
                            ch.bump("a2a_peer_dms")
                        inbound = inbound_by_sess.get(sid)
                        if inbound is not None and norm_targets and all(nt != inbound[0] for nt in norm_targets):
                            ch.bump("a2a_relays")
                        events += 1
    except Exception as exc:
        logger.debug("trophy-room profile_scan: read error on %s (%s)", db_path, exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return new_cursor, events, ch


def _scan_hosted_rooms(db_path: Path, last_rowid: int, max_ts: Optional[float]) -> tuple[int, int, Changes]:
    """Scan root state.db hosted_room_events (kind='turn.settled') strictly before live_since."""
    ch = Changes()
    conn = _ro_connect(db_path)
    if conn is None:
        return last_rowid, 0, ch
    events = 0
    new_cursor = last_rowid
    try:
        cols = _table_columns(conn, "hosted_room_events")
        if not {"kind", "created_at"}.issubset(cols):
            return last_rowid, 0, ch
        rows = conn.execute(
            "SELECT rowid, kind, created_at FROM hosted_room_events WHERE rowid > ? ORDER BY rowid ASC LIMIT 5000",
            (int(last_rowid),),
        ).fetchall()
        for row in rows:
            rid = int(row[0])
            new_cursor = max(new_cursor, rid)
            kind = str(row[1] or "").lower()
            ts = _parse_ts(row[2])
            if kind != "turn.settled":
                continue
            if max_ts is not None and ts is not None and ts >= max_ts:
                continue
            ch.bump("room_member_turns")
            events += 1
    except Exception as exc:
        logger.debug("trophy-room profile_scan: room scan skipped (%s)", exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return new_cursor, events, ch


def _merge_changes(target: Changes, src: Changes) -> None:
    for m, n in src.sums.items():
        target.bump(m, n)
    for m, v in src.maxes.items():
        target.top(m, v)
    target.distinct.extend(src.distinct)


def scan_profiles(*, force: bool = False, store: Optional[Store] = None,
                  root: Optional[Path] = None, do_broadcast: bool = True) -> dict[str, Any]:
    """Scan non-default profile state.dbs (and root backfill) when opted in.

    Returns ``{"ok": True, "ran": bool, "profiles": int, "events": int, "unlocked": [ids]}``.
    """
    st = store or get_store()
    if not is_enabled(st):
        return {"ok": True, "ran": False, "profiles": 0, "events": 0, "unlocked": []}

    home_key = st.home
    now_mono = time.monotonic()
    with _SCAN_LOCK:
        last_mono = _LAST_SCAN_MONO.get(home_key, 0.0)
        if not force and last_mono and (now_mono - last_mono) < SCAN_INTERVAL_SECONDS:
            return {"ok": True, "ran": False, "profiles": 0, "events": 0, "unlocked": []}
        _LAST_SCAN_MONO[home_key] = now_mono

        r = root or hermes_root()
        live_raw = st.meta_get("team_live_since")
        live_since = float(live_raw) if live_raw and live_raw.replace(".", "", 1).isdigit() else None

        targets: list[tuple[str, Path, Optional[float]]] = []
        root_db = r / "state.db"
        if root_db.is_file():
            targets.append(("default", root_db, live_since))
        profiles_dir = r / "profiles"
        if profiles_dir.is_dir():
            try:
                for sub in sorted(profiles_dir.iterdir()):
                    if not sub.is_dir():
                        continue
                    db = sub / "state.db"
                    if db.is_file():
                        targets.append((sub.name, db, None))
            except Exception as exc:
                logger.debug("trophy-room profile_scan: list profiles failed: %s", exc)

        combined = Changes()
        cursor_updates: dict[str, str] = {}
        total_events = 0
        profiles_scanned = 0

        for pname, db_path, max_ts in targets:
            ckey = f"team_scan_cursor:{pname}"
            cur_raw = st.meta_get(ckey)
            last_id = int(cur_raw) if cur_raw and cur_raw.isdigit() else 0
            new_cur, ev_count, ch = _scan_messages_db(db_path, pname, last_id, max_ts)
            profiles_scanned += 1
            if new_cur > last_id:
                cursor_updates[ckey] = str(new_cur)
            if ev_count:
                total_events += ev_count
                _merge_changes(combined, ch)

        if root_db.is_file():
            rcur_raw = st.meta_get("team_scan_room_rowid")
            last_rid = int(rcur_raw) if rcur_raw and rcur_raw.isdigit() else 0
            new_rid, rev_count, rch = _scan_hosted_rooms(root_db, last_rid, live_since)
            if new_rid > last_rid:
                cursor_updates["team_scan_room_rowid"] = str(new_rid)
            if rev_count:
                total_events += rev_count
                _merge_changes(combined, rch)

        unlocked: list[dict[str, Any]] = []
        if not combined.empty():
            unlocked = engine.apply(combined, seen=0, do_broadcast=do_broadcast, store=st)

        now_unix = int(time.time())
        try:
            with st.tx() as conn:
                for ck, cv in cursor_updates.items():
                    Store.meta_set(conn, ck, cv)
                Store.meta_set(conn, "team_scan_last_at", str(now_unix))
                Store.meta_set(conn, "team_scan_profiles", str(profiles_scanned))
        except Exception as exc:
            logger.debug("trophy-room profile_scan: cursor save failed: %s", exc)

        return {
            "ok": True,
            "ran": True,
            "profiles": profiles_scanned,
            "events": total_events,
            "unlocked": [p["id"] for p in unlocked],
        }


def reset_throttle() -> None:
    with _SCAN_LOCK:
        _LAST_SCAN_MONO.clear()
