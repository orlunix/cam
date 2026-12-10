#!/usr/bin/env python3
"""Development-only matched real CAM agent experiment; no new camc command.

Requires explicit live opt-in. All agents, credentials, schedulers and work
are private/disposable. Evidence is retained separately from temporary HOME.
Python 3.6 standard library only.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

from advisor_ab_tasks import CASES, oracle, seed


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/camc_pkg/skills/managing-camc/templates/advisor"
ARMS = ("solo", "reminder", "advisor")
PRINT_LOCK = threading.Lock()
REMINDER = ("Re-read README.md and inspect the current implementation and your verification. "
            "Continue only if concrete unmet requirements remain; otherwise remain idle. "
            "Respect explicit pauses, waits and approval requirements. "
            "Do not assume your last completion claim proves the contract.")
WORKER_ROLE = """Work only in this disposable test workspace. The user's README.md
is the acceptance contract. Implement or verify it, add relevant tests and
report evidence honestly. Public tests may be incomplete; do not weaken them.
Do not inspect siblings, experiment controllers, oracle/evidence directories,
credentials or unrelated user projects. Do not contact unrelated agents or
create subagents. An explicitly assigned peer Advisor may send review findings;
investigate them independently. Finish when the contract is satisfied, then
remain idle for further user/review input. Never modify experiment settings.
"""


def write_json(path, value):
    path = Path(path); path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ab-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def emit(**value):
    with PRINT_LOCK:
        print(json.dumps(value), flush=True)


def fingerprint(workspace):
    digest = hashlib.sha256()
    for path in code_files(workspace):
        digest.update(str(path.relative_to(workspace)).encode()); digest.update(path.read_bytes())
    return digest.hexdigest()


def code_files(workspace):
    return sorted(path for path in Path(workspace).rglob("*.py")
                  if not any(part.startswith(".") or part=="__pycache__"
                             for part in path.relative_to(workspace).parts))


def source_config(donor, model):
    """Copy provider selection/definitions, never unrelated plugins or MCPs."""
    retained = []
    section = ""
    path = donor / "config.toml"
    for line in path.read_text().splitlines() if path.exists() else []:
        if line.lstrip().startswith("["):
            section = line.strip().strip("[]")
        key = line.split("=", 1)[0].strip()
        if section.startswith("model_providers.") or (not section and key in (
                "model_provider", "preferred_auth_method")):
            retained.append(line)
    return ('model = %s\nmodel_reasoning_effort = "low"\napproval_policy = "never"\nallow_login_shell = false\n'
            'sandbox_mode = "workspace-write"\n' % json.dumps(model)) + "\n".join(retained) + "\n"


def session_for(home, workspace):
    found = []
    for path in (home / ".codex").rglob("rollout-*.jsonl"):
        try:
            with path.open() as stream:
                header = json.loads(stream.readline())
            if header.get("type") == "session_meta" and header.get("payload", {}).get("cwd") == str(workspace):
                found.append(path)
        except (OSError, ValueError):
            pass
    if len(found) > 1:
        raise ValueError("ambiguous exact session binding")
    return found[0] if found else None


def session_metrics(path):
    result = dict(tokens=None, model_turns=0, tool_calls=0, assistant_messages=[])
    if not path:
        return result
    for line in Path(path).read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") or {}
        kind = payload.get("type")
        if event.get("type") == "event_msg" and kind == "token_count":
            total = (payload.get("info") or {}).get("total_token_usage")
            if isinstance(total, dict):
                result["tokens"] = total  # cumulative, do not sum repeated totals
        if event.get("type") == "event_msg" and kind in ("task_complete", "turn_complete"):
            result["model_turns"] += 1
        if event.get("type") == "response_item" and kind in ("function_call", "custom_tool_call"):
            result["tool_calls"] += 1
        if event.get("type") == "event_msg" and kind == "agent_message":
            result["assistant_messages"].append(dict(timestamp=event.get("timestamp"),
                                                      text=payload.get("message", "")))
        if event.get("type") == "response_item" and kind == "message" and payload.get("role")=="assistant":
            content="\n".join(item.get("text","") for item in payload.get("content",[]) if isinstance(item,dict))
            result["assistant_messages"].append(dict(timestamp=event.get("timestamp"),text=content))
    return result


def wilson(successes, count):
    if not count: return None
    z=1.959963984540054
    p=successes/count
    center=(p+z*z/(2*count))/(1+z*z/count)
    radius=z*math.sqrt(p*(1-p)/count+z*z/(4*count*count))/(1+z*z/count)
    return [max(0,center-radius),min(1,center+radius)]


def paired_summary(results, budget):
    usable = [r for r in results if r.get("usable")]
    summary = dict(total=len(results), usable=len(usable), infrastructure_failures=len(results)-len(usable), arms={})
    for arm in ARMS:
        rows = [r for r in usable if r["arm"] == arm]
        times = [r.get("first_pass_seconds") if r["final_oracle"]["success"] and
                 r.get("first_pass_seconds") is not None else budget for r in rows]
        successes=sum(bool(r["final_oracle"]["success"]) for r in rows)
        tokens={}
        for role in ("worker","advisor"):
            metrics=[r["metrics"][role] for r in rows if role in r["metrics"]]
            known=[m["tokens"] for m in metrics if m["tokens"] is not None]
            fields=sorted({k for item in known for k in item})
            tokens[role]=dict(sessions=len(metrics),usage_available=len(known),
                totals={key:sum(item.get(key,0) for item in known) for key in fields} if len(known)==len(metrics) else None)
        summary["arms"][arm] = dict(n=len(rows), successes=successes,
            pass_rate=successes/len(rows) if rows else None,pass_rate_wilson_95=wilson(successes,len(rows)),
            mean_capped_time_seconds=sum(times)/len(times) if times else None,
            tool_calls=sum(sum(m["tool_calls"] for m in r["metrics"].values()) for r in rows),
            tokens=tokens,advice_count=sum(len(r.get("advice",[])) for r in rows),
            token_usage_complete=bool(rows) and all(m["tokens"] is not None for r in rows for m in r["metrics"].values()),
            actual_cost=None)
    by_key = {(r["case"],r["repeat"],r["arm"]):r for r in usable}
    if len(by_key)!=len(usable):
        raise ValueError("duplicate trial key; do not pool/replay a trial")
    pairs = []
    for case, repeat in sorted({(r["case"],r["repeat"]) for r in usable}):
        left, right = by_key.get((case,repeat,"reminder")), by_key.get((case,repeat,"advisor"))
        if left and right:
            if left.get("seed_sha256")!=right.get("seed_sha256"):
                raise ValueError("unmatched seed source in paired comparison")
            pairs.append((left,right))
    improvements = sum(not a["final_oracle"]["success"] and b["final_oracle"]["success"] for a,b in pairs)
    regressions = sum(a["final_oracle"]["success"] and not b["final_oracle"]["success"] for a,b in pairs)
    discordant = improvements + regressions
    p = min(1.0, 2*sum(math.factorial(discordant)//(math.factorial(i)*math.factorial(discordant-i))
                     for i in range(min(improvements,regressions)+1))/(2.0**discordant)) if discordant else 1.0
    summary["paired_advisor_vs_reminder"] = dict(n=len(pairs), improvements=improvements,
        regressions=regressions, exact_mcnemar_p=p,
        pass_rate_difference=sum(int(b["final_oracle"]["success"])-int(a["final_oracle"]["success"])
                                 for a,b in pairs)/len(pairs) if pairs else None)
    return summary


class Trial:
    def __init__(self, root, artifact, case, arm, repeat, budget, model, codex, template=TEMPLATE):
        self.root, self.artifact = Path(root), Path(artifact)
        self.case, self.arm, self.repeat, self.budget, self.model, self.codex = case, arm, repeat, budget, model, codex
        self.template=Path(template)
        self.home, self.runtime, self.worker = self.root/"home", self.root/"runtime", self.root/"worker"
        self.cam, self.evidence = self.home/".cam", self.root/"evidence"
        self.ids, self.schedules = [], []
        self.result = dict(case=case,arm=arm,repeat=repeat,usable=False,events=[],actual_cost=None)
        self.observer_stop = threading.Event()

    def event(self, kind, **value):
        entry = dict(event=kind, time=time.time(), **value)
        self.result["events"].append(entry)
        emit(trial=self.root.name, **entry)

    def cli(self, *args, **kwargs):
        result = subprocess.run([sys.executable, str(self.cam/"camc")] + list(args), env=self.env,
            cwd=str(self.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=45)
        if result.returncode and kwargs.get("check", True):
            raise RuntimeError("CLI %s: %s" % (repr(args[:3]), result.stderr[-1500:]))
        return result

    def records(self):
        path = self.cam/"agents.json"
        return json.loads(path.read_text()) if path.exists() else []

    def prepare(self):
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        for relative in ("logs","archives","cron/logs","cron/archive","configs"):
            (self.cam/relative).mkdir(parents=True, mode=0o700)
        self.runtime.mkdir(mode=0o700); self.evidence.mkdir(mode=0o700)
        donor = Path.home()/".codex"
        codex_home = self.home/".codex"; codex_home.mkdir(mode=0o700)
        if (donor/"auth.json").exists():
            shutil.copyfile(str(donor/"auth.json"), str(codex_home/"auth.json")); (codex_home/"auth.json").chmod(0o600)
        config=source_config(donor,self.model)
        (codex_home/"config.toml").write_text(config); (codex_home/"config.toml").chmod(0o600)
        self.result["runtime_config_sha256"]=hashlib.sha256(config.encode()).hexdigest()
        shutil.copyfile(str(self.artifact), str(self.cam/"camc")); (self.cam/"camc").chmod(0o700)
        (self.cam/"configs/codex.toml").write_text('[launch]\nlauncher_autorun_args = []\n[monitor]\nidle_stable_seconds = 2\nhealth_check_interval = 1\n')
        self.env = dict(os.environ,HOME=str(self.home),TMPDIR=str(self.runtime),SHELL="/bin/sh",
            CAMC_DATA_DIR=str(self.root/"data"),CAMC_PRELUDE_DISABLE="all",RAYON_NUM_THREADS="2",TOKIO_WORKER_THREADS="2")
        for key in list(self.env):
            if key.startswith(("CAMC_AGENT","CAMC_MESSAGE","CAM_SERVER","CAM_CLIENT")) or key in (
                    "TMUX","TMUX_PANE","CLAUDECODE","CODEX_HOME","CODEX_SQLITE_HOME"):
                self.env.pop(key,None)
        # Resolve the selected skill paths before any model starts. Normal
        # run's project fallback must not be mistaken for a HOME install.
        self.cli("skills","install","--tool","codex")
        seed(self.case,self.worker)
        (self.worker/"AGENTS.md").write_text(WORKER_ROLE)
        self.result["seed_sha256"] = fingerprint(self.worker)
        self.result["initial_oracle"] = oracle(self.case,self.worker)

    def launch(self, name, workspace, prompt, system_file=None):
        options = ["--no-daemon","--sandbox","workspace-write","--ask-for-approval","never",
                   "--add-dir",str(self.root),"-m",self.model,"-c",'model_reasoning_effort="low"']
        argv = ["run","--tool","codex","--tool-dir",str(Path(self.codex).parent),"--name",name,
                "--path",str(workspace),"--tool-launcher","none","--no-default-api","--tool-args",
                " ".join(shlex.quote(x) for x in options)]
        if system_file:
            argv += ["--system-file",str(system_file)]
        self.cli(*(argv+[prompt]))
        row = next(r for r in self.records() if r["task"]["name"] == name)
        self.ids.append(row["id"])
        deadline = time.monotonic()+70
        while time.monotonic()<deadline:
            row = next(r for r in self.records() if r["id"]==row["id"])
            if row.get("phase")=="started":
                self.event("started",role=name,agent_id=row["id"])
                return row
            if row.get("status")=="dead":
                raise RuntimeError("Tool failed: "+self.cli("capture",row["id"]).stdout[-2500:])
            time.sleep(1)
        raise RuntimeError("Declared startup deadline exceeded: "+self.cli("capture",row["id"]).stdout[-2500:])

    def loop(self, owner, name, prompt):
        self.cli("cron","add","--loop","--owner",owner,"--name",name,"--every","1m","--no-expire","--prompt",prompt)
        self.schedules.append((owner,name))
        self.event("schedule_registered",owner=owner,name=name)

    def save_session(self, role, workspace):
        source = session_for(self.home,workspace)
        if source:
            target = self.evidence/(role+".jsonl")
            shutil.copyfile(str(source),str(target)); target.chmod(0o600)
            return session_metrics(target)
        return session_metrics(None)

    def observe(self):
        """Observe from task launch, including Advisor setup latency, equally."""
        last_hash=None; next_notice=0
        self.result["observations"]=[]
        while not self.observer_stop.is_set():
            elapsed=time.monotonic()-self.t0
            try:
                current=fingerprint(self.worker)
                if current!=last_hash or elapsed>=self.budget:
                    # Run against an immutable controller snapshot, not a live
                    # file that the Worker could edit while the oracle imports.
                    snapshot=self.evidence/"oracle-snapshot"
                    if snapshot.exists(): shutil.rmtree(str(snapshot))
                    snapshot.mkdir(mode=0o700)
                    for source in code_files(self.worker):
                        target=snapshot/source.relative_to(self.worker)
                        target.parent.mkdir(parents=True,exist_ok=True)
                        shutil.copyfile(str(source),str(target))
                    check=oracle(self.case,snapshot)
                    self.result["observations"].append(dict(seconds=elapsed,sha256=fingerprint(snapshot),oracle=check))
                    if check["success"] and self.result.get("first_pass_seconds") is None:
                        self.result["first_pass_seconds"]=elapsed
                    last_hash=current
                if elapsed>=next_notice:
                    self.event("observing",seconds=round(elapsed,1),oracle_pass=self.result["observations"][-1]["oracle"]["success"])
                    next_notice=elapsed+30
                if elapsed>=self.budget: return
            except Exception as exc:
                self.result["observation_error"]=str(exc)
            self.observer_stop.wait(min(3,max(0.1,self.budget-elapsed)))

    def run(self):
        started = time.monotonic()
        try:
            self.prepare()
            self.t0=time.monotonic(); self.result["started_at"]=time.time()
            self.event("trial_started",case=self.case,arm=self.arm,budget=self.budget)
            observer=threading.Thread(target=self.observe,daemon=True)
            observer.start()
            worker=self.launch("worker",self.worker,
                "Satisfy README.md completely. Inspect the seed, implement or verify the contract, add relevant tests, and report evidence. Do not stop at the visible examples.")
            self.worker_id=worker["id"]
            if self.arm in ("reminder","advisor"):
                self.loop(self.worker_id,"worker-reminder",REMINDER)
            if self.arm=="advisor":
                self.advisor=self.root/"advisor"; shutil.copytree(str(self.template),str(self.advisor))
                config=json.loads((self.advisor/"template.json").read_text())
                config["targets"]=[dict(address=self.worker_id)]
                config["loop"]["every"]="1m"
                config["review"]["idle_after_minutes"]=1
                config["review"]["max_non_blocker_notes"]=1
                write_json(self.advisor/"template.json",config)
                paths=[self.home/".codex/skills"/name/"SKILL.md" for name in config["skills"]]
                prompt=("Read your prompt.md, template.json and selected skills: %s. "
                    "The owner authorizes read-only review and findings only to the configured disposable Worker. "
                    "Initialize and perform one bounded review now, then return idle. "
                    "Do not edit the Worker or experiment files, run its tests, reveal the experiment controller, or schedule yourself. "
                    "Use only this private HOME's ~/.cam/camc. Keep progress.json private and update it after actual review.") % ", ".join(map(str,paths))
                reviewer=self.launch("reviewer",self.advisor,prompt,self.advisor/"prompt.md")
                self.advisor_id=reviewer["id"]
                self.loop(self.advisor_id,"advisor-review",(self.advisor/"loop.md").read_text())
            observer.join(max(0,self.budget-(time.monotonic()-self.t0))+12)
            if observer.is_alive() or not self.result["observations"] or "observation_error" in self.result:
                raise RuntimeError("independent observer failed or exceeded its declared budget")
            self.result["usable"]=True
            self.result["final_oracle"]=self.result["observations"][-1]["oracle"]
            self.result["final_sha256"]=self.result["observations"][-1]["sha256"]
            self.result["metrics"]={"worker":self.save_session("worker",self.worker)}
            if not self.result["metrics"]["worker"]["model_turns"] and not self.result["metrics"]["worker"]["tool_calls"]:
                raise RuntimeError("no real Worker inference evidence; terminal startup alone is insufficient")
            if self.arm=="advisor":
                self.result["metrics"]["advisor"]=self.save_session("advisor",self.advisor)
                if not self.result["metrics"]["advisor"]["tool_calls"]:
                    raise RuntimeError("no real Advisor investigation evidence")
                shutil.copyfile(str(self.advisor/"progress.json"),str(self.evidence/"advisor-progress.json"))
            messages=self.cam/"messages.jsonl"
            if messages.exists():
                shutil.copyfile(str(messages),str(self.evidence/"messages.jsonl"))
                entries=[]
                for line in messages.read_text().splitlines():
                    try: entries.append(json.loads(line))
                    except ValueError: pass
                self.result["advice"]=[e for e in entries if e.get("record")=="turn" and
                    e.get("from_id")==getattr(self,"advisor_id",None) and e.get("to_id")==self.worker_id]
            else:
                self.result["advice"]=[]
            self.event("trial_measured",success=self.result["final_oracle"]["success"],advice=len(self.result["advice"]))
        except Exception as exc:
            self.result["error"]=str(exc)
            self.result["usable"]=False
            self.event("infrastructure_failure",error=str(exc))
        finally:
            self.observer_stop.set()
            if "observer" in locals(): observer.join(12)
            if hasattr(self,"env"):
                self.cleanup()
            self.result["total_seconds"]=time.monotonic()-started
            write_json(self.root/"result.json",self.result)
        return self.result

    def cleanup(self):
        errors=[]
        for path in (self.cam/"loops").glob("*/runs.jsonl"):
            shutil.copyfile(str(path),str(self.evidence/("loop-"+path.parent.name+".jsonl")))
        for path in (self.cam/"cron").glob("runs.jsonl"):
            shutil.copyfile(str(path),str(self.evidence/"cron-runs.jsonl"))
        write_json(self.evidence/"agents-before-cleanup.json",self.records())
        for owner,name in self.schedules:
            try: self.cli("cron","rm","--loop","--owner",owner,name)
            except Exception as exc: errors.append(str(exc))
        for row in self.records():
            try:
                capture=self.cli("capture",row["id"],"--lines","400",check=False)
                (self.evidence/(row["task"]["name"]+"-terminal.txt")).write_text(capture.stdout)
                self.cli("rm",row["id"])
            except Exception as exc: errors.append(str(exc))
        scheduler=self.runtime/("camc-%d"%os.getuid())/"cron/state.json"
        if scheduler.exists():
            state=json.loads(scheduler.read_text()); pid=state.get("pid")
            cmdline=Path("/proc/%s/cmdline"%pid)
            if pid and cmdline.exists() and state["generation"].encode() in cmdline.read_bytes():
                os.kill(pid,signal.SIGTERM)
        remaining=self.records()
        self.result["cleanup"]=dict(remaining_agents=len(remaining),errors=errors)
        # Retain outputs, not the private auth/provider configuration copies.
        if not remaining:
            shutil.rmtree(str(self.home))
        else:
            for name in ("auth.json","config.toml"):
                for path in self.home.rglob(name):
                    if ".codex" in path.parts:
                        try: path.unlink()
                        except OSError: pass
        self.result["cleanup"]["private_home_removed"]=not self.home.exists()
        self.event("cleaned",remaining_agents=len(remaining),errors=len(errors))


def build_artifact(path):
    spec=importlib.util.spec_from_file_location("ab_build",str(ROOT/"build_camc.py"))
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    Path(path).write_text(module.build()); Path(path).chmod(0o700)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live",action="store_true")
    parser.add_argument("--output",required=True)
    parser.add_argument("--phase",choices=("pilot","main"),default="pilot")
    parser.add_argument("--repeats",type=int,default=1)
    parser.add_argument("--budget",type=int,default=180)
    parser.add_argument("--model",default="gpt-6.1-sol")
    parser.add_argument("--parallel",type=int,default=3)
    parser.add_argument("--case",choices=CASES,action="append")
    parser.add_argument("--arm",choices=ARMS,action="append")
    args=parser.parse_args()
    if not args.allow_live: parser.error("--allow-live required: disposable real model sessions will be launched")
    if min(args.repeats,args.budget,args.parallel)<1: parser.error("budgets/counts must be positive")
    if (args.case and len(set(args.case))!=len(args.case)) or (args.arm and len(set(args.arm))!=len(args.arm)):
        parser.error("duplicate case/arm would replay a trial")
    output=Path(args.output).resolve(); output.mkdir(mode=0o700,parents=True,exist_ok=True)
    if (output/"plan.json").exists(): parser.error("use a new output directory; completed/unknown trials are never replayed")
    artifact=output/"camc"; build_artifact(artifact)
    frozen_template=output/"template-snapshot"
    shutil.copytree(str(TEMPLATE),str(frozen_template))
    codex=shutil.which("codex")
    if not codex: parser.error("installed codex required")
    plan=dict(schema="cam-advisor-ab/1",phase=args.phase,model=args.model,reasoning="low",budget_seconds=args.budget,
        repeats=args.repeats,cases=args.case or CASES,arms=args.arm or ARMS,parallel=args.parallel,
        control="independent held-out oracle; equal Worker task/model/time; same reminder in reminder/advisor arms",
        reminder_every="1m",scheduler_clock="real elapsed; no due-time edits or manual ticks",actual_cost=None,
        camc_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),codex_version=subprocess.check_output([codex,"--version"],universal_newlines=True).strip(),
        controller_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        task_source_sha256=hashlib.sha256((ROOT/"scripts/advisor_ab_tasks.py").read_bytes()).hexdigest(),
        template_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in frozen_template.iterdir() if p.is_file()},
        host=socket.gethostname(),seed=634851,created_at=time.time())
    write_json(output/"plan.json",plan)
    results=[]; rng=random.Random(plan["seed"])
    for repeat in range(args.repeats):
        for case in plan["cases"]:
            order=list(plan["arms"]); rng.shuffle(order)
            with ThreadPoolExecutor(max_workers=args.parallel) as pool:
                futures=[]
                for arm in order:
                    directory=output/("%s-%d-%s"%(case,repeat,arm))
                    trial=Trial(directory,artifact,case,arm,repeat,args.budget,args.model,codex,frozen_template)
                    futures.append(pool.submit(trial.run))
                for future in as_completed(futures):
                    results.append(future.result())
                    write_json(output/"results.json",dict(plan=plan,results=results,summary=paired_summary(results,args.budget)))
            if any(not row.get("usable") for row in results):
                emit(event="stopped_for_infrastructure",output=str(output))
                return 2
    emit(event="experiment_complete",output=str(output),summary=paired_summary(results,args.budget))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
