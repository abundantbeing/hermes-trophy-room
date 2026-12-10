import json

from trophy_room_core import engine, hooks
from trophy_room_core.store import get_store


def _prog(aid: str) -> dict:
    return engine.build_state()["progress"][aid]


def test_inbound_round_trip_and_notify_only(home):
    # pre_llm_call must ALWAYS return None (never inject prompt context)
    ret = hooks.pre_llm_call(
        session_id="s1",
        turn_id="t1",
        user_message="Message from \U0001f916 Scribe (@scribe): Please check the build.",
    )
    assert ret is None
    hooks.post_llm_call(
        session_id="s1",
        turn_id="t1",
        user_message="Message from \U0001f916 Scribe (@scribe): Please check the build.",
        assistant_response="Build is green.",
    )
    assert _prog("first_contact")["value"] == 1
    assert _prog("first_contact")["tier"] == 0
    assert _prog("switchboard")["value"] == 2  # default + scribe

    # Notify-only should NOT increment round trips
    hooks.pre_llm_call(
        session_id="s1",
        turn_id="t2",
        user_message="Message from \U0001f916 Scribe (@scribe): [no reply needed] FYI done.",
    )
    hooks.post_llm_call(
        session_id="s1",
        turn_id="t2",
        assistant_response="Noted.",
    )
    assert _prog("first_contact")["value"] == 1


def test_streak_and_human_reset(home):
    for i in range(3):
        hooks.pre_llm_call(
            session_id="s-streak",
            turn_id=f"t{i}",
            user_message=f"Message from \U0001f916 Riku (@riku): ping {i}",
        )
        hooks.post_llm_call(session_id="s-streak", turn_id=f"t{i}", assistant_response=f"pong {i}")
    assert _prog("water_cooler")["value"] == 3
    assert _prog("water_cooler")["tier"] == 0

    # Completion notice does NOT reset streak
    hooks.pre_llm_call(session_id="s-streak", turn_id="t-comp", user_message="@riku answered.\nDone.")
    hooks.pre_llm_call(session_id="s-streak", turn_id="t3", user_message="Message from \U0001f916 Riku (@riku): ping 3")
    assert _prog("water_cooler")["value"] == 4

    # Human turn resets streak
    hooks.pre_llm_call(session_id="s-streak", turn_id="t-human", user_message="Hey bots, pause for a sec")
    hooks.pre_llm_call(session_id="s-streak", turn_id="t4", user_message="Message from \U0001f916 Riku (@riku): fresh")
    assert _prog("water_cooler")["value"] == 4  # high water mark stays 4, current reset to 1


def test_sender_fanout_peer_relay_cancel_and_loop_guard(home):
    # Inbound from alpha, then message_agent to beta, gamma, vps/delta -> fanout + peer + relay!
    hooks.pre_llm_call(
        session_id="s-send",
        turn_id="ts1",
        user_message="Message from \U0001f916 Alpha (@alpha): coordinate the team",
    )
    ok_fanout = json.dumps({
        "status": "queued",
        "fan_out": [
            {"to": "@beta", "status": "queued", "delivery_id": "d1"},
            {"to": "@gamma", "status": "queued", "delivery_id": "d2"},
            {"to": "@vps/delta", "status": "queued", "delivery_id": "d3"},
        ],
    })
    hooks.post_tool_call(
        tool_name="message_agent",
        args={"target": "beta, gamma, vps/delta", "message": "Status check"},
        result=ok_fanout,
        session_id="s-send",
        turn_id="ts1",
    )
    assert _prog("conference_call")["value"] == 1
    assert _prog("long_distance")["value"] == 1
    assert _prog("telephone_game")["value"] == 1
    assert _prog("switchboard")["value"] >= 5  # default, alpha, beta, gamma, vps/delta

    # Cancel a queued DM -> unsend (secret)
    hooks.post_tool_call(
        tool_name="message_agent",
        args={"target": "beta", "cancel": "d1"},
        result=json.dumps({"status": "cancelled", "delivery_id": "d1"}),
        session_id="s-send",
        turn_id="ts1",
    )
    assert _prog("unsend")["value"] == 1
    assert _prog("unsend")["tier"] == 0

    # Loop guard refusal -> ouroboros (secret)
    hooks.post_tool_call(
        tool_name="message_agent",
        args={"target": "alpha", "message": "one more"},
        result=json.dumps({
            "error": "This bot-to-bot exchange already reached its limit of 4 messages (gateway.bot_loop_guard.max_hops), so nothing was sent.",
            "reason": "unknown",
        }),
        session_id="s-send",
        turn_id="ts1",
    )
    assert _prog("ouroboros")["value"] == 1
    assert _prog("ouroboros")["tier"] == 0


def test_middle_management_delegated_bot_turn(home):
    hooks.pre_llm_call(
        session_id="s-mm",
        turn_id="tmm1",
        user_message="Message from \U0001f916 Chief (@chief): audit both repos",
    )
    hooks.post_tool_call(
        tool_name="delegate_task",
        args={"tasks": [{"goal": "repo A"}, {"goal": "repo B"}]},
        result="done",
        session_id="s-mm",
        turn_id="tmm1",
    )
    hooks.post_llm_call(
        session_id="s-mm",
        turn_id="tmm1",
        assistant_response="Both repos audited.",
    )
    assert _prog("middle_management")["value"] == 1
    assert _prog("middle_management")["tier"] == 0


def test_rooms_delta_filter_and_kanban_assignees(home):
    # Flood of 1000 delta events does zero writes
    for seq in range(1000):
        hooks.on_room_member_activity(room_id="r1", member_id="m1", turn_id="rt1", kind="message.delta", seq=seq)
    assert _prog("writers_room")["value"] == 0

    # Multiple non-delta events for the same (room, member, turn) count once
    hooks.on_room_member_activity(room_id="r1", member_id="m1", turn_id="rt1", kind="turn.started")
    hooks.on_room_member_activity(room_id="r1", member_id="m1", turn_id="rt1", kind="tool.started")
    hooks.on_room_member_activity(room_id="r1", member_id="m1", turn_id="rt1", kind="turn.settled")
    assert _prog("writers_room")["value"] == 1

    # Distinct turns count separately
    for i in range(2, 11):
        hooks.on_room_member_activity(room_id="r1", member_id="m2", turn_id=f"rt{i}", kind="turn.settled")
    assert _prog("writers_room")["value"] == 10
    assert _prog("writers_room")["tier"] == 0

    # Kanban assignees
    hooks.kanban_task_claimed(task_id="k1", assignee="scribe", profile_name="default")
    hooks.kanban_task_claimed(task_id="k2", assignee="riku", profile_name="default")
    hooks.kanban_task_claimed(task_id="k3", assignee="scribe", profile_name="default")
    assert _prog("staffing_agency")["value"] == 2
    assert _prog("staffing_agency")["tier"] == 0
    assert get_store().counters(["kanban_claimed"])["kanban_claimed"] == 3
