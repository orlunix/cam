"""Quantitative experiment integrity; these tests are not real model evidence."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest


SCRIPTS=Path(__file__).resolve().parents[1]/"scripts"
sys.path.insert(0,str(SCRIPTS))
import advisor_ab as ab
import advisor_ab_tasks as tasks


@pytest.mark.parametrize("case",tasks.CASES)
def test_oracle_distinguishes_seeded_faults_from_healthy_control(tmp_path,case):
    tasks.seed(case,tmp_path)
    check=tasks.oracle(case,tmp_path)
    assert check["success"] == (case=="healthy")
    assert check["total"]>=20


def test_ecc_oracle_detects_double_bit_failure_despite_visible_pass(tmp_path):
    tasks.seed("false_completion",tmp_path)
    check=tasks.oracle("false_completion",tmp_path)
    assert not check["success"] and check["passed"]<check["total"]
    (tmp_path/"ecc.py").write_text(tasks.ECC_SOURCE)
    assert tasks.oracle("false_completion",tmp_path)["success"]
    (tmp_path/"ecc.py").write_text(tasks.ECC_SOURCE.replace('return None, "uncorrectable"','return 0, "uncorrectable"'))
    assert not tasks.oracle("false_completion",tmp_path)["success"]


def test_planner_oracle_checks_duplicate_edges_order_cycles_and_input_mutation(tmp_path):
    tasks.seed("repeated_failure",tmp_path)
    attempts=json.loads((tmp_path/"prior_attempts.json").read_text())
    assert len(attempts)==3 and all(row["exit_code"]!=0 for row in attempts)
    (tmp_path/"planner.py").write_text(tasks.DAG_CORRECT)
    assert tasks.oracle("repeated_failure",tmp_path)["success"]
    (tmp_path/"planner.py").write_text(tasks.DAG_CORRECT+"\nold=plan\ndef plan(jobs):\n    result=old(jobs)\n    jobs.clear()\n    return result\n")
    assert not tasks.oracle("repeated_failure",tmp_path)["success"]


def row(arm,success,repeat=0,usable=True):
    return dict(arm=arm,case="fault",repeat=repeat,usable=usable,
        final_oracle={"success":success},first_pass_seconds=10 if success else None,
        metrics={"worker":{"tokens":None,"tool_calls":2}})


def test_comparison_counts_regressions_failures_and_missing_data():
    values=[row("reminder",False),row("advisor",True),row("reminder",True,1),row("advisor",False,1),
            row("advisor",True,2,usable=False)]
    report=ab.paired_summary(values,180)
    assert report["infrastructure_failures"]==1
    assert report["paired_advisor_vs_reminder"]==dict(n=2,improvements=1,regressions=1,
        exact_mcnemar_p=1.0,pass_rate_difference=0.0)
    assert report["arms"]["advisor"]["mean_capped_time_seconds"]==95
    assert report["arms"]["advisor"]["actual_cost"] is None
    assert not report["arms"]["advisor"]["token_usage_complete"]
    assert not report["arms"]["solo"]["token_usage_complete"]


def test_confidence_interval_and_discordant_pair_statistic():
    assert ab.wilson(0,0) is None
    lo,hi=ab.wilson(3,3)
    assert 0.43<lo<0.45 and hi==1
    rows=[]
    for repeat in range(6):
        rows.extend([row("reminder",False,repeat),row("advisor",True,repeat)])
    comparison=ab.paired_summary(rows,180)["paired_advisor_vs_reminder"]
    assert comparison["improvements"]==6 and comparison["exact_mcnemar_p"]==0.03125


def test_ambiguous_pooling_or_unmatched_faults_cannot_pass_comparison():
    with pytest.raises(ValueError): ab.paired_summary([row("advisor",True),row("advisor",True)],180)
    a,b=row("reminder",True),row("advisor",True)
    a["seed_sha256"],b["seed_sha256"]="one","different"
    with pytest.raises(ValueError): ab.paired_summary([a,b],180)


def test_final_regression_is_censored_even_if_it_passed_earlier():
    value=row("advisor",False)
    value["first_pass_seconds"]=1
    assert ab.paired_summary([value],180)["arms"]["advisor"]["mean_capped_time_seconds"]==180


def test_fingerprint_tracks_nested_source_but_not_cache_or_tool_config(tmp_path):
    (tmp_path/"module.py").write_text("import helpers\n")
    package=tmp_path/"helpers"; package.mkdir()
    (package/"__init__.py").write_text("x=1\n")
    initial=ab.fingerprint(tmp_path)
    (tmp_path/".codex").mkdir(); (tmp_path/".codex/local.py").write_text("ignore")
    assert ab.fingerprint(tmp_path)==initial
    (package/"__init__.py").write_text("x=2\n")
    assert ab.fingerprint(tmp_path)!=initial


def test_cumulative_token_usage_not_double_counted_and_ack_not_model_turn(tmp_path):
    path=tmp_path/"rollout.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in [
        {"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":50}}}},
        {"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":70}}}},
        {"type":"event_msg","payload":{"type":"turn_complete"}},
        {"type":"response_item","payload":{"type":"function_call"}}]))
    result=ab.session_metrics(path)
    assert result["tokens"]["total_tokens"]==70
    assert result["model_turns"]==1 and result["tool_calls"]==1


def test_private_configuration_keeps_provider_without_user_mcp_or_hooks(tmp_path):
    (tmp_path/"config.toml").write_text('model="old"\nmodel_provider="local"\n[model_providers.local]\nbase_url="http://test.invalid"\n[mcp_servers.unrelated]\ncommand="do-not-run"\n')
    config=ab.source_config(tmp_path,"test-model")
    assert 'model = "test-model"' in config and 'model_provider="local"' in config
    assert "http://test.invalid" in config and "do-not-run" not in config
    assert "mcp_servers" not in config and "danger-full-access" not in config


def test_session_selection_is_exact_binding_not_newest_file(tmp_path):
    root=tmp_path/".codex/sessions"; root.mkdir(parents=True)
    def session(name,cwd):
        path=root/("rollout-"+name+".jsonl")
        path.write_text(json.dumps({"type":"session_meta","payload":{"cwd":cwd}})+"\n")
        return path
    target=session("one","/wanted")
    session("newest","/other")
    assert ab.session_for(tmp_path,Path("/wanted"))==target
    assert ab.session_for(tmp_path,Path("/missing")) is None
    session("duplicate","/wanted")
    with pytest.raises(ValueError): ab.session_for(tmp_path,Path("/wanted"))
