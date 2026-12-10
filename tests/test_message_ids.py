"""Short CLI references must never truncate durable or routed message IDs."""

import argparse
import json
import re

import pytest

from camc_pkg import cli, server_client


FIRST = "a1b2c3d4111122223333444455556666"
SECOND = "a1b2c3d4222233334444555566667777"
THIRD = "a1b2c3d4111133334444555566667777"


@pytest.mark.parametrize("value,known,expected", [
    (FIRST, {FIRST}, FIRST[:8]),
    (FIRST, {FIRST, SECOND}, FIRST[:12]),
    (FIRST, {FIRST, THIRD}, FIRST[:16]),
    (FIRST, {FIRST, FIRST[:8]}, FIRST[:12]),
    (FIRST[:8], {FIRST, FIRST[:8]}, FIRST[:8]),
    ("request-1", {"request-1"}, "request-1"),
    ("f" * 64, {"f" * 64}, "f" * 8),
])
def test_short_ids_extend_without_changing_legacy_ids(value, known, expected):
    assert server_client.cam_short_message_id(value, known) == expected
    assert server_client.cam_resolve_message_id(expected, known) == value


def test_ambiguous_prefix_requires_more_characters():
    with pytest.raises(ValueError, match="ambiguous message ID") as error:
        server_client.cam_resolve_message_id(FIRST[:8], {FIRST, SECOND})
    assert FIRST in str(error.value) and SECOND in str(error.value)
    assert server_client.cam_resolve_message_id(FIRST[:12], {FIRST, SECOND}) == FIRST
    assert server_client.cam_resolve_message_id(FIRST, {FIRST, SECOND}) == FIRST
    assert server_client.cam_resolve_message_id("12345678", {FIRST}) == "12345678"


@pytest.fixture
def messages(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ledger = tmp_path / "messages.jsonl"
    monkeypatch.setattr(cli, "_MSG_LEDGER_PATH", str(ledger))
    monkeypatch.setattr(cli, "_msg_current_mailbox_candidates", lambda: ["agent:receiver"])
    return ledger


def seed(message_id=FIRST, target="receiver"):
    for record in [
        {"msg_id": message_id, "status": "sent", "to": target, "text": "question"},
        {"record": "turn", "msg_id": message_id, "seq": 1, "text": "question"},
        {"record": "delivery", "msg_id": message_id, "seq": 1,
         "mailbox_id": "agent:receiver"},
    ]:
        cli._msg_ledger_append(record)


def run(handler, **kwargs):
    try:
        handler(argparse.Namespace(**kwargs))
    except SystemExit as error:
        return error.code
    return 0


def test_text_list_and_inbox_use_same_collision_aware_ids(messages, capsys):
    seed()
    seed(SECOND, "other")
    assert run(cli.cmd_msg_list, to="receiver", limit=1) == 0
    assert FIRST[:12] in capsys.readouterr().out
    assert run(cli.cmd_msg_read, msg_id=None, json_out=False) == 0
    inbox = capsys.readouterr().out
    assert FIRST[:12] in inbox and SECOND[:12] in inbox
    assert FIRST not in inbox and SECOND not in inbox
    assert run(cli.cmd_msg_read, msg_id=FIRST[:12], json_out=True) == 0
    assert json.loads(capsys.readouterr().out)[0]["msg_id"] == FIRST
    assert run(cli.cmd_msg_show, msg_id=FIRST[:12]) == 0
    assert {json.loads(line)["msg_id"] for line in capsys.readouterr().out.splitlines()} == {FIRST}


@pytest.mark.parametrize("handler", [cli.cmd_msg_reply, cli.cmd_msg_wait,
                                     cli.cmd_msg_read, cli.cmd_msg_show])
def test_ambiguity_is_rejected_before_any_operation(messages, monkeypatch, capsys, handler):
    seed()
    seed(SECOND)
    before = messages.read_bytes()

    def unexpected(*args, **kwargs):
        pytest.fail("ambiguous reference reached a Server operation")

    monkeypatch.setattr(server_client, "cam_server_reply", unexpected)
    monkeypatch.setattr(server_client, "cam_server_wait", unexpected)
    assert run(handler, msg_id=FIRST[:8], text="reply", json_out=True) == 1
    assert "ambiguous message ID" in capsys.readouterr().err
    assert messages.read_bytes() == before


def test_context_only_ids_and_other_nodes_participate_in_resolution(messages, tmp_path):
    root = tmp_path / ".cam/server/messages"
    for node, mid in [("node-a", FIRST), ("node-b", SECOND)]:
        directory = root / node
        directory.mkdir(parents=True)
        (directory / (mid + ".json")).write_text("{}")
    ids = server_client.cam_message_ids()
    assert ids == {FIRST, SECOND}
    assert server_client.cam_resolve_message_id(FIRST[:12], ids) == FIRST
    with pytest.raises(ValueError, match="ambiguous"):
        server_client.cam_resolve_message_id(FIRST[:8], ids)


def test_legacy_eight_character_threads_keep_working(messages, monkeypatch, capsys):
    seed("deadbeef")
    monkeypatch.setattr(server_client, "cam_server_wait", lambda args: None)
    cli._msg_ledger_append({"msg_id": "deadbeef", "status": "replied", "reply": "old reply"})
    assert run(cli.cmd_msg_wait, msg_id="deadbeef", timeout=5) == 0
    assert capsys.readouterr().out == "old reply\n"
    assert run(cli.cmd_msg_read, msg_id="deadbeef", json_out=True) == 0
    assert json.loads(capsys.readouterr().out)[0]["msg_id"] == "deadbeef"


def test_local_send_and_prompt_use_short_id_but_persist_full_id(messages, monkeypatch, capsys):
    wires = []
    monkeypatch.setattr(cli, "_msg_resolve_session", lambda label: (None, "fake-session", None))
    monkeypatch.setattr(cli, "_msg_sender_identity", lambda: None)
    monkeypatch.setattr(cli, "_msg_target_identity", lambda label: None)
    monkeypatch.setattr(cli, "tmux_submit_input", lambda session, payload, **kwargs: wires.append(payload) or True)
    assert run(cli.cmd_msg_send, to="receiver", text="literal request", timeout=5,
               no_wait=True, expect_reply=True) == 0
    output = capsys.readouterr().out
    short = re.search(r"^MSG_ID=([0-9a-f]{8})$", output, re.M).group(1)
    rows = [json.loads(line) for line in messages.read_text().splitlines()]
    full = rows[0]["msg_id"]
    assert len(full) == 32 and full.startswith(short)
    assert "[camc msg#%s]" % short in wires[0]
    assert "camc msg reply %s " % short in wires[0]
    assert full not in wires[0]
    assert run(cli.cmd_msg_reply, msg_id=short, text="answer") == 0
    assert "REPLIED_TO=%s\n" % short in capsys.readouterr().out
    assert run(cli.cmd_msg_wait, msg_id=short, timeout=5) == 0
    assert capsys.readouterr().out == "answer\n"
    assert {r["msg_id"] for r in cli._msg_ledger_iter()} == {full}


def test_control_result_formats_all_ids_without_hiding_collisions():
    text = "REPLIED_TO=%s\nMESSAGE_ID=%s\nTHREAD_ID=%s\n" % (FIRST, SECOND, FIRST)
    output = server_client.cam_short_message_result(text, {FIRST})
    assert output == "REPLIED_TO=%s\nMESSAGE_ID=%s\nTHREAD_ID=%s\n" % (
        FIRST[:12], SECOND[:12], FIRST[:12])


@pytest.mark.parametrize("known,length", [([], 8), ([SECOND], 12), ([THIRD], 16)])
def test_injected_markers_and_reply_instructions_extend_together(messages, monkeypatch, known, length):
    for mid in known:
        seed(mid)
    wires = []
    monkeypatch.setattr(cli, "_msg_sender_identity", lambda: None)
    monkeypatch.setattr(cli, "_msg_target_identity", lambda label: None)
    monkeypatch.setattr(cli, "_msg_submit_notification", lambda session, payload, *a, **kw:
                        wires.append(payload) or True)
    mid, delivered = cli._msg_inject("test", "receiver", "question", 5,
                                     expect_reply=True, message_id=FIRST)
    assert (mid, delivered) == (FIRST, True)
    assert wires == ['[camc msg#%s]: question\n\n[Reply via: camc msg reply %s -t "<your final answer>"]'
                     % (FIRST[:length], FIRST[:length])]
    assert server_client.cam_resolve_message_id(FIRST[:length]) == FIRST
    assert {r["msg_id"] for r in cli._msg_ledger_iter()} == set(known) | {FIRST}


def test_injected_thread_transport_and_reply_ids_are_all_abbreviated(messages, monkeypatch):
    wires = []
    monkeypatch.setattr(cli, "_msg_sender_identity", lambda: None)
    monkeypatch.setattr(cli, "_msg_target_identity", lambda label: None)
    monkeypatch.setattr(cli, "_msg_submit_notification", lambda session, payload, *a, **kw:
                        wires.append(payload) or True)
    cli._msg_inject("test", "receiver", "body", 5, expect_reply=True,
                    message_id=SECOND, thread_id=FIRST, reply_to=THIRD)
    assert "[camc msg#%s]" % FIRST[:16] in wires[0]
    assert "[reply_to:%s]" % THIRD[:16] in wires[0]
    assert "camc msg reply %s " % SECOND[:12] in wires[0]
    assert all(mid not in wires[0] for mid in (FIRST, SECOND, THIRD))
    ids = server_client.cam_message_ids()
    assert {FIRST, SECOND, THIRD} <= ids
    assert server_client.cam_resolve_message_id(SECOND[:12], ids) == SECOND


@pytest.mark.parametrize("visible,known", [
    (FIRST, []), (FIRST[:8], []), (FIRST[:12], [SECOND]),
])
def test_wait_accepts_short_extended_and_historical_full_markers(messages, monkeypatch, visible, known):
    for mid in known:
        seed(mid)
    pane = "[camc msg#%s]: question\nanswer\n" % visible
    monkeypatch.setattr(cli, "capture_tmux", lambda session, lines=500: pane)
    reply, status = cli._msg_wait_loop("test", FIRST, 1, poll=.001, stable_for=1)
    assert (reply, status) == ("answer", "replied")


def test_wait_rejects_ambiguous_short_or_other_extended_marker(messages, monkeypatch):
    seed(SECOND)
    for visible in (FIRST[:8], SECOND[:12]):
        pane = "[camc msg#%s]: different question\nwrong answer\n" % visible
        monkeypatch.setattr(cli, "capture_tmux", lambda session, lines=500: pane)
        assert cli._msg_wait_loop("test", FIRST, .02, poll=.001, stable_for=1) == (None, "no_marker")


def test_reply_notification_uses_short_marker_and_full_thread(messages, monkeypatch, capsys):
    seed()
    monkeypatch.setattr(cli, "_msg_sender_identity", lambda: None)
    monkeypatch.setattr(cli, "_msg_other_side_recipient", lambda *a: {"id": "sender"})
    monkeypatch.setattr(cli, "_msg_resolve_session", lambda label: (None, "test", None))
    monkeypatch.setattr(cli, "_msg_target_identity", lambda label: None)
    wires = []
    monkeypatch.setattr(cli, "_msg_submit_notification", lambda session, payload, *a, **kw:
                        wires.append(payload) or True)
    assert run(cli.cmd_msg_reply, msg_id=FIRST[:8], text="answer") == 0
    assert wires == ["[camc msg#%s]: answer" % FIRST[:8]]
    assert all(r["msg_id"] == FIRST for r in cli._msg_ledger_iter())
