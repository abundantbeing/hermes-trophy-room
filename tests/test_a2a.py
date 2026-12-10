import json

from trophy_room_core import a2a


def test_parse_inbound_variants():
    assert a2a.parse_inbound("Message from \U0001f916 Scribe (@scribe): please summarize") == ("scribe", True)
    assert a2a.parse_inbound("Message from Scribe (@scribe@vps): hello") == ("scribe", True)
    assert a2a.parse_inbound("Message from Hermes (@hermes): check status") == ("default", True)
    assert a2a.parse_inbound("Message from project-assistant: can you review?") == ("project-assistant", True)
    assert a2a.parse_inbound("[Message from agent 'namine'] hi there") == ("namine", True)
    assert a2a.parse_inbound("Message from \U0001f916 Riku (@riku): [no reply needed] done") == ("riku", False)
    assert a2a.parse_inbound("Hey Hermes, please run tests") == (None, False)
    assert a2a.parse_inbound("") == (None, False)
    assert a2a.parse_inbound(None) == (None, False)


def test_split_targets_and_dedupe():
    assert a2a.split_targets("@scribe, @riku, @hermes, default") == ["scribe", "riku", "hermes"]
    assert len(a2a.split_targets("a,b,c,d,e,f,g,h,i,j")) == 8
    assert a2a.split_targets("") == []


def test_peer_targets():
    assert a2a.is_peer_target("vps/scribe") is True
    assert a2a.is_peer_target("scribe@mac-mini") is True
    assert a2a.is_peer_target("@scribe@mac-mini") is True
    assert a2a.is_peer_target("scribe") is False
    assert a2a.is_peer_target("@hermes") is False


def test_ack_and_loop_guard():
    assert a2a.ack_ok(json.dumps({"status": "queued", "delivery_id": "abc123"})) is True
    assert a2a.ack_ok(json.dumps({"status": "queued", "fan_out": [{"to": "@a", "status": "queued"}, {"to": "@b", "error": "offline"}]})) is True
    assert a2a.ack_ok(json.dumps({"status": "failed", "fan_out": [{"to": "@a", "error": "offline"}]})) is False
    assert a2a.ack_ok(json.dumps({"error": "unknown target", "reason": "unknown"})) is False

    refusal = json.dumps({
        "error": "This bot-to-bot exchange already reached its limit of 4 messages (gateway.bot_loop_guard.max_hops), so nothing was sent.",
        "reason": "unknown",
    })
    assert a2a.is_loop_guard(refusal) is True
    assert a2a.ack_ok(refusal) is False
    assert a2a.is_loop_guard(json.dumps({"status": "queued"})) is False


def test_reply_text_and_completion_notice():
    assert a2a.is_reply_text("Here is the report.") is True
    assert a2a.is_reply_text("") is False
    assert a2a.is_reply_text("NO_REPLY") is False
    assert a2a.is_reply_text("(no reply)") is False
    assert a2a.is_completion_notice("@scribe answered.\nAll done") is True
    assert a2a.is_completion_notice("[Background process finished]") is True
    assert a2a.is_completion_notice("Thanks, now check the docs") is False
