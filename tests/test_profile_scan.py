import json
import sqlite3
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard.plugin_api import router
from trophy_room_core import engine, profile_scan
from trophy_room_core.store import Store, get_store


def _make_state_db(path: Path, messages: list[tuple], room_events: list[tuple] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL
        );
        CREATE TABLE hosted_room_events (
            room_id TEXT,
            seq INTEGER,
            event_id TEXT,
            kind TEXT,
            created_at REAL
        );
        """
    )
    conn.executemany(
        "INSERT INTO messages(id,session_id,role,content,tool_call_id,tool_calls,tool_name,timestamp) VALUES(?,?,?,?,?,?,?,?)",
        messages,
    )
    if room_events:
        conn.executemany(
            "INSERT INTO hosted_room_events(room_id,seq,event_id,kind,created_at) VALUES(?,?,?,?,?)",
            room_events,
        )
    conn.commit()
    conn.close()


def test_profile_scan_opt_in_idempotent_and_no_content_stored(home, tmp_path):
    profile_scan.reset_throttle()
    secret_phrase = "SUPER_PRIVATE_BOT_CONTENT_12345"
    root = tmp_path / "hermes_root"
    root.mkdir()

    # Non-default profile 'namine' receives a DM from 'riku', answers it, and fans out to 3 peers
    fanout_calls = json.dumps([
        {"id": "tc1", "function": {"name": "message_agent", "arguments": json.dumps({"target": "riku, kairi, vps/axel", "message": secret_phrase})}}
    ])
    fanout_ack = json.dumps({
        "status": "queued",
        "fan_out": [
            {"to": "@riku", "status": "queued"},
            {"to": "@kairi", "status": "queued"},
            {"to": "@vps/axel", "status": "queued"},
        ],
    })
    _make_state_db(
        root / "profiles" / "namine" / "state.db",
        [
            (1, "s1", "user", f"Message from \U0001f916 Riku (@riku): {secret_phrase}", None, None, None, 1000.0),
            (2, "s1", "assistant", f"Replying with {secret_phrase}", None, fanout_calls, None, 1001.0),
            (3, "s1", "tool", fanout_ack, "tc1", None, "message_agent", 1002.0),
        ],
    )

    # Root state.db has one old row (< live_since=2000) and one new row (>= 2000) + hosted_room_events
    _make_state_db(
        root / "state.db",
        [
            (1, "sr1", "user", "Message from \U0001f916 Namine (@namine): old ping", None, None, None, 1500.0),
            (2, "sr1", "assistant", "old pong", None, None, None, 1501.0),
            (3, "sr1", "user", "Message from \U0001f916 Namine (@namine): live ping", None, None, None, 2500.0),
            (4, "sr1", "assistant", "live pong", None, None, None, 2501.0),
        ],
        room_events=[
            ("room-1", 1, "e1", "turn.started", 1500.0),
            ("room-1", 2, "e2", "turn.settled", 1502.0),
            ("room-1", 3, "e3", "turn.settled", 2502.0),  # after live_since -> skipped
        ],
    )

    # Corrupt/unreadable profile db should be skipped silently
    bad = root / "profiles" / "broken" / "state.db"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not a sqlite file", encoding="utf-8")

    store = get_store()
    with store.tx() as conn:
        Store.meta_set(conn, "team_live_since", "2000")

    # Disabled by default: does nothing
    res0 = profile_scan.scan_profiles(force=True, store=store, root=root, do_broadcast=False)
    assert res0["ran"] is False
    assert engine.build_state(store)["progress"]["first_contact"]["value"] == 0

    # Enable and scan
    profile_scan.set_enabled(True, store=store)
    res1 = profile_scan.scan_profiles(force=True, store=store, root=root, do_broadcast=False)
    assert res1["ran"] is True
    assert res1["profiles"] == 3  # default, broken (skipped inside), namine
    st = engine.build_state(store)
    # 1 round trip from namine + 1 pre-live_since round trip from default (live row skipped)
    assert st["progress"]["first_contact"]["value"] == 2
    assert st["progress"]["conference_call"]["value"] == 1
    assert st["progress"]["long_distance"]["value"] == 1
    assert st["progress"]["writers_room"]["value"] == 1  # only pre-live_since turn.settled
    assert st["progress"]["switchboard"]["value"] >= 4

    # Idempotent: second scan with no new rows changes nothing
    res2 = profile_scan.scan_profiles(force=True, store=store, root=root, do_broadcast=False)
    assert res2["events"] == 0
    assert engine.build_state(store)["progress"]["first_contact"]["value"] == 2

    # Privacy assertion: secret_phrase must NEVER exist anywhere in Trophy Room's SQLite database
    db_file = Path(store.home) / "plugin-data" / "trophy-room" / "data.db"
    assert secret_phrase.encode("utf-8") not in db_file.read_bytes()


def test_team_scan_rest_endpoints(home):
    profile_scan.reset_throttle()
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    assert client.get("/state").json()["meta"]["team_scan"]["enabled"] is False
    assert client.post("/scan", json={}).json()["ok"] is False

    r = client.post("/team-scan", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert client.get("/state").json()["meta"]["team_scan"]["enabled"] is True

    r2 = client.post("/scan", json={})
    assert r2.status_code == 200 and r2.json()["ok"] is True

    r3 = client.post("/team-scan", json={"enabled": False})
    assert r3.status_code == 200 and r3.json()["enabled"] is False
