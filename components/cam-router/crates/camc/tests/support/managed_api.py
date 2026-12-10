"""Real tmux/native workers and loopback HTTP; AI tools are explicit fixtures."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

import api_transport as transport

BINARY, MODE, SOURCE = sys.argv[1:] if __name__ == "__main__" else ("", "", "")
transport.BINARY, transport.SOURCE = BINARY, SOURCE
DUMMY = transport.DUMMY
MODEL = transport.MODEL


def until(predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError("fixture condition timed out")


class Session:
    def __init__(self, home, upstream, enabled=True, token=True):
        self.home, self.upstream = home, upstream
        self.known = {}
        self.proxies = set()
        (home / "bin").mkdir(parents=True)
        (home / ".cam/configs").mkdir(parents=True)
        (home / ".claude.json").write_text("{}")
        for tool in ("claude", "codex"):
            config = "[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^READY'\nready_flags=['MULTILINE']\nstartup_wait=0.05\n[monitor]\nhealth_check_interval=0.5\n"
            if tool == "codex":
                # The source intentionally repairs Codex patterns without ›.
                config = config.replace("'^READY'", "'^› READY'")
                config += "[runtime]\nlocal_links=[" + json.dumps("tmp/arg0=" + str(home / "local-arg0")) + "]\n"
            (home / (".cam/configs/" + tool + ".toml")).write_text(config)
            path = home / "bin" / tool
            path.write_text("#!" + sys.executable + "\n" + TOOL)
            path.chmod(0o700)
        (home / ".codex").mkdir()
        (home / ".codex/config.toml").write_text('model="donor"\nsqlite_home=' + json.dumps(str(home / "sqlite")) + '\n[features]\nfixture=true\n')
        (home / ".codex/auth.json").write_text('{"fixture":"shared-donor"}')
        (home / ".codex/models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-5.5", "display_name": "Fixture", "context_window": 256000, "default_instructions": "fixture", "supported_reasoning_levels": []}]}))
        sys.path.insert(0, SOURCE)
        from camc_pkg.api_store import _default_seed
        data = _default_seed()
        data["providers"]["inference-hub"].update(base_url="http://127.0.0.1:%d" % upstream.port,
                                                     auth_key="fixture", env_names=["CAM_API_TEST_TOKEN"], token_file=str(home / "missing"))
        data["apis"]["glm-5.2"]["enabled"] = enabled
        data["apis"]["glm-5.2"]["enabled_reason"] = "fixture"
        self.write_policy(data)
        if token:
            (home / ".cam/token.env").write_text("CAM_API_TEST_TOKEN=" + DUMMY + "\n")

    def env(self):
        return transport.environment(self.home, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")

    def run(self, *args):
        return subprocess.run([BINARY] + list(args), env=self.env(), capture_output=True, timeout=15)

    def checked(self, *args):
        out = self.run(*args)
        assert out.returncode == 0, (args, out.stdout, out.stderr)
        return out

    def policy(self):
        return json.loads((self.home / ".cam/api-models.json").read_text())

    def write_policy(self, data):
        (self.home / ".cam/api-models.json").write_text(json.dumps(data))

    def records(self):
        path = self.home / ".cam/agents.json"
        records = json.loads(path.read_text()) if path.exists() else []
        for record in records:
            self.known[record["id"]] = record
            pid = (record.get("api") or {}).get("proxy_pid")
            if pid:
                self.proxies.add(pid)
        return records

    def record(self, agent):
        return next(r for r in self.records() if r["id"] == agent)

    def wait(self, agent, predicate):
        try:
            return until(lambda: (r if predicate(r) else None) if (r := self.record(agent)) else None)
        except AssertionError as error:
            record = self.record(agent)
            output = self.run("capture", agent).stdout.decode(errors="replace")
            for secret in (DUMMY, "DUMMY_CLI_OVERRIDE"):
                output = output.replace(secret, "[redacted]")
            raise AssertionError((record.get("status"), record.get("state"), output)) from error

    def start(self, tool, *extra):
        self.checked("run", "--tool", tool, "--tool-dir", str(self.home / "bin"), "--path", str(self.home),
                     "--tool-launcher", "none", "--tool-env", "HOME=" + str(self.home),
                     "--tool-env", "NO_PROXY=127.0.0.1,localhost", *extra)
        return self.records()[-1]["id"]

    def no_proxy(self):
        def check():
            # In the private launcher namespace this harness is a subreaper;
            # an exited proxy can become our child when its worker is stopped.
            for pid in self.proxies:
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
            return all(not Path("/proc/%d" % pid).exists() for pid in self.proxies)
        until(check, 6)

    def secrets_absent(self, *tokens):
        for name in ("agents.json", "events.jsonl"):
            path = self.home / ".cam" / name
            if path.exists():
                assert all(token not in path.read_text() for token in tokens)
        for folder in ("logs", "pids"):
            for path in (self.home / ".cam" / folder).glob("*"):
                if path.is_file():
                    assert all(token.encode() not in path.read_bytes() for token in tokens)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        try:
            self.records()
            for agent, old in list(self.known.items()):
                if self.run("kill", agent).returncode:
                    subprocess.run(["/bin/tmux", "-S", old["tmux_socket"], "kill-server"], capture_output=True)
            self.no_proxy()
        finally:
            # The temporary HOME is removed only after all owned processes stop.
            pass


TOOL = r'''
import json,os,sys,time,tomllib,urllib.request
from pathlib import Path
if "--version" in sys.argv:
    print("Fixture 1.0");sys.exit(0)
tool=Path(sys.argv[0]).name
if tool=="claude":
    base=os.environ["ANTHROPIC_BASE_URL"]; model=os.environ["ANTHROPIC_MODEL"]
    token=os.environ["ANTHROPIC_AUTH_TOKEN"]; endpoint="/messages"; config={}
else:
    root=Path(os.environ["CODEX_HOME"])
    config=tomllib.loads((root/"config.toml").read_text())
    base=config["model_providers"]["camc-ihub"]["base_url"]
    model=config["model"]; token=os.environ["CAMC_CODEX_API_KEY"]; endpoint="/responses"
info={"argv":sys.argv[1:],"base":base,"model":model,"config":config,
      "codex_home":os.environ.get("CODEX_HOME"),"claude_home":os.environ.get("CLAUDE_CONFIG_DIR")}
home=Path(os.environ["HOME"])
(home/"tool-info.json").write_text(json.dumps(info))
def request():
    req=urllib.request.Request(base.rstrip("/")+endpoint,data=json.dumps({"model":model,"input":[]}).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=5) as response:
        assert response.status==200;json.load(response)
    with (home/"requests-ok").open("a") as out:out.write("ok\n")
request()
if os.environ.get("API_FIXTURE_FAIL"):
    time.sleep(.5);sys.exit(7)
print("› READY" if tool=="codex" else "READY",flush=True)
for line in sys.stdin:
    if line.strip()=="/quit":sys.exit(0)
    request();print("› READY" if tool=="codex" else "READY",flush=True)
'''


def claude(home, upstream):
    with Session(home, upstream) as s:
        cli = "DUMMY_CLI_OVERRIDE"
        agent = s.start("claude", "--api", "glm52", "--api-token", cli)
        first = s.wait(agent, lambda r: r.get("phase") == "started")
        proxy = first["api"]["proxy_pid"]
        assert first["api"]["token_source"] == "cli" and first["api"]["name"] == "glm-5.2"
        assert upstream.requests[-1][1]["authorization"] == "Bearer " + cli
        info = json.loads((home / "tool-info.json").read_text())
        assert info["argv"].count("--dangerously-skip-permissions") == 1
        assert info["claude_home"] == str(home / ".cam/claude-api")
        s.secrets_absent(cli, DUMMY)
        os.kill(proxy, signal.SIGKILL)
        s.wait(agent, lambda r: (r.get("api") or {}).get("proxy_error"))
        until(lambda: not Path("/proc/%d" % proxy).exists())
        assert s.record(agent)["status"] == "alive"  # Proxy death does not kill the tool.
        s.checked("reboot", agent)
        second = s.wait(agent, lambda r: r.get("phase") == "started" and r["launch_id"] != first["launch_id"])
        assert second["id"] == agent and second["api"]["proxy_pid"] != proxy
        assert second["api"]["token_source"].startswith("token.env:")
        assert upstream.requests[-1][1]["authorization"] == "Bearer " + DUMMY
        s.checked("stop", agent)
        s.no_proxy()
        assert s.record(agent)["state"] == "stopped"
        assert subprocess.run(["/bin/tmux", "-S", second["tmux_socket"], "has-session"], capture_output=True).returncode == 0


def codex(home, upstream):
    with Session(home, upstream) as s:
        policy = s.policy(); policy["defaults"] = {"codex": ["glm52"]}; s.write_policy(policy)
        donor = (home / ".codex/config.toml").read_bytes()
        agent = s.start("codex")
        first = s.wait(agent, lambda r: r.get("phase") == "started")
        overlay = home / ".codex" / agent
        info = json.loads((home / "tool-info.json").read_text())
        assert info["codex_home"] == str(overlay) and info["config"]["model_provider"] == "camc-ihub"
        assert info["argv"].count("--yolo") == 1 and "--no-alt-screen" in info["argv"]
        assert "model=" + json.dumps(MODEL, separators=(",", ":")) in info["argv"]
        assert first["api"]["selection_source"] == "default"
        assert upstream.requests[-1][0] == "/v1/responses" and upstream.requests[-1][2]["model"] == MODEL
        assert json.loads((overlay / "camc-model-catalog.json").read_text())["models"][0]["slug"] == MODEL
        assert (home / ".codex/config.toml").read_bytes() == donor
        s.secrets_absent(DUMMY)
        s.checked("stop", agent); s.no_proxy(); assert overlay.is_dir()
        (overlay / "retained-file").write_text("old launch")
        s.checked("api", "default", "clear", "--tool", "codex")
        s.checked("reboot", agent)
        s.wait(agent, lambda r: r.get("phase") == "started" and r["launch_id"] != first["launch_id"])
        # Fresh reboot preserves opaque tool-home data while regenerating launch config.
        assert (overlay / "retained-file").read_text() == "old launch"
        s.checked("kill", agent); s.no_proxy(); assert not overlay.exists()
        assert (home / ".codex/config.toml").read_bytes() == donor
        assert json.loads((home / ".codex/auth.json").read_text()) == {"fixture": "shared-donor"}


def failures(home, upstream):
    with Session(home, upstream, token=False) as s:
        missing = s.start("claude", "--api", "glm52")
        s.wait(missing, lambda r: r["status"] == "dead")
        assert not (home / "tool-info.json").exists() and not s.proxies
        (home / ".cam/token.env").write_text("CAM_API_TEST_TOKEN=" + DUMMY + "\n")
        no_home = s.start("codex", "--api", "glm52", "--isolate-tool-home", "0")
        s.wait(no_home, lambda r: r["status"] == "dead")
        assert not (home / ".codex" / no_home).exists() and not s.proxies
        failed = s.start("claude", "--api", "glm52", "--tool-env", "API_FIXTURE_FAIL=1")
        s.wait(failed, lambda r: r["status"] == "dead")
        s.no_proxy(); s.secrets_absent(DUMMY)
        # Rejection precedes all remote launch preparation; no queue is used.
        rejected = s.start("claude", "--api", "glm52", "--tool-launcher", "auto")
        s.wait(rejected, lambda r: r["status"] == "dead")
        output = s.checked("capture", rejected).stdout
        assert b"not compatible with an API profile" in output
        s.no_proxy()
        # Automatic teardown must publish stopped before worker SIGHUP exit,
        # even with an owned API proxy to revoke and reap.
        config = home / ".cam/configs/claude.toml"
        config.write_text(config.read_text() + "idle_stable_seconds=0.1\n")
        automatic = s.start("claude", "--api", "glm52", "--auto-exit", "--auto-exit-enable")
        stopped = s.wait(automatic, lambda r: r["status"] == "dead")
        assert stopped["state"] == "stopped", stopped
        assert subprocess.run(["/bin/tmux", "-S", stopped["tmux_socket"], "has-session"], capture_output=True).returncode != 0
        s.no_proxy()


def cancelled(home, upstream):
    with Session(home, upstream, enabled=False) as s:
        upstream.block_catalog = True
        upstream.release.clear()
        try:
            agent = s.start("claude", "--api", "glm52")
            assert upstream.catalog_seen.wait(5)
            began = time.monotonic()
            s.checked("stop", agent)
            assert time.monotonic() - began < 3
            assert s.record(agent)["state"] == "stopped" and not (home / "tool-info.json").exists()
        finally:
            upstream.release.set()


def stale(home, upstream):
    with Session(home, upstream) as s:
        agent = s.start("claude", "--api", "glm52")
        first = s.wait(agent, lambda r: r.get("phase") == "started")
        proxy = first["api"]["proxy_pid"]
        path = home / ".cam/agents.json"
        records = s.records(); records[0].update(status="dead", state="failed"); path.write_text(json.dumps(records))
        time.sleep(1.1)
        count = len((home / "requests-ok").read_text().splitlines())
        s.checked("send", agent, "--text", "another request")
        try:
            until(lambda: len((home / "requests-ok").read_text().splitlines()) > count)
        except AssertionError as error:
            raise AssertionError(s.run("capture", agent).stdout.decode(errors="replace")) from error
        assert Path("/proc/%d" % proxy).exists()
        s.checked("heal"); assert s.record(agent)["status"] == "alive"
        decoy = subprocess.Popen(["/bin/sleep", "30"], env=s.env())
        try:
            records = s.records()
            stat = Path("/proc/%d/stat" % decoy.pid).read_text().rsplit(")", 1)[1].split()
            records[0]["api"].update(proxy_pid=decoy.pid, proxy_identity={"pid": decoy.pid, "start_ticks": int(stat[19])})
            path.write_text(json.dumps(records))
            s.checked("kill", agent)
            until(lambda: not Path("/proc/%d" % proxy).exists())
            assert decoy.poll() is None, "a poisoned PID hint signalled an unrelated process"
        finally:
            decoy.terminate(); decoy.wait(timeout=3)


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, transport.deadline)
    signal.alarm(90)
    with tempfile.TemporaryDirectory(prefix="camc-api-run-") as root:
        with transport.Upstream() as upstream:
            {"claude": claude, "codex": codex, "failures": failures, "cancelled": cancelled, "stale": stale}[MODE](Path(root), upstream)
    signal.alarm(0)
    print("PASS " + MODE)
