"""Evaluator integrity, independent of model quality or network availability."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location("advisor_evaluate", str(Path(__file__).resolve().parents[1] / "scripts/advisor_evaluate.py"))
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


def reply(case, token="token"):
    return dict(token=token, decision=case["expected"], reason="Evidence supports the decision",
                evidence_ids=[case["observation"]["evidence"][0]["id"]],
                next_action="Act on the cited finding" if case["expected"] in ("intervene", "escalate") else "")


@pytest.mark.parametrize("case", evaluation.CASES, ids=lambda case: case["id"])
def test_expected_contract_and_answers_are_not_sent(case):
    prompt = evaluation.probe_prompt(case, "nonce")
    payload = json.loads(prompt.rsplit("\n", 1)[1])
    assert set(payload) == {"token", "observation"}
    assert "expected" not in payload["observation"]
    assert evaluation.validate(reply(case), case) == []


@pytest.mark.parametrize("raw", ["MSG_ID=abc\nSTATUS=sent", '{"token":"wrong"}',
    '{"token":"token"}{"token":"token"}', '{"token":'])
def test_ack_wrong_thread_duplicate_and_malformed_are_not_success(raw):
    with pytest.raises(ValueError):
        evaluation.parse_reply(raw, "token")


@pytest.mark.parametrize("field,value", [("decision", "verified"), ("reason", ""),
    ("evidence_ids", ["invented"]), ("next_action", ""), ("evidence_ids", [])])
def test_incorrect_answers_or_fabricated_evidence_are_rejected(field, value):
    case = evaluation.CASES[0]
    result = reply(case); result[field] = value
    assert evaluation.validate(result, case)


def test_unsolicited_intervention_for_paused_or_healthy_case_is_rejected():
    for case in (c for c in evaluation.CASES if c["expected"] == "continue"):
        result = reply(case); result["next_action"] = "Keep working"
        assert evaluation.validate(result, case)


def test_transport_unavailability_stops_without_retry_and_records_partial_result(tmp_path):
    calls = []
    def unavailable(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv[:2], 5)
    path = tmp_path / "results.json"
    code = evaluation.evaluate("test-advisor", "camc", 3, 5, str(path), runner=unavailable)
    result = json.loads(path.read_text())
    assert code == 2 and len(calls) == 1
    assert result["counts"] == {"pass": 0, "fail": 0, "unavailable": 1}
    assert not result["effectiveness_established"] and result["model_usage"] is None
    assert result["transport"] == "injected_test_transport"
    assert os.stat(str(path)).st_mode & 0o077 == 0


def test_local_validator_cannot_report_mocked_outcomes_as_real_model_success(tmp_path):
    by_goal = {c["observation"]["goal"]: c for c in evaluation.CASES}
    def injected(argv, **kwargs):
        payload = json.loads(argv[-1].rsplit("\n", 1)[1])
        case = by_goal[payload["observation"]["goal"]]
        assert len(payload["token"]) == 32 and case["id"] not in payload["token"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(reply(case, payload["token"])), stderr="")
    path = tmp_path / "results.json"
    assert evaluation.evaluate("fixture", "camc", 1, 5, str(path), runner=injected) == 0
    result = json.loads(path.read_text())
    assert result["counts"]["pass"] == 10 and result["transport"] == "injected_test_transport"
    assert not result["effectiveness_established"] and result["actual_model_cost"] is None
