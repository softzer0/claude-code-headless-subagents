"""Offline tests for subagent.py: no real `claude` runs, nothing is billed. A fake `claude` on PATH speaks the parts
of the CLI the tool relies on (stream-json out, --mcp-config, --permission-prompt-tool). Everything happens in a
temporary folder with its own CLAUDE_CONFIG_DIR; the user's ~/.claude is never read or written.

    python -I tests/test_subagent.py
"""
import importlib.util, json, os, shutil, subprocess, sys, tempfile, textwrap, time, unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "subagent.py"
PY = sys.executable.replace("\\", "/")

FAKE_CLAUDE = r'''
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
version = "9.9.9"
if args[:1] == ["--fake-version"]:  # a second shim stands for another installed binary
    version, args = args[1], args[2:]
if args == ["--version"]:
    print(f"{version} (Claude Code)")
    sys.exit(0)
prompt = sys.stdin.read()
Path(os.environ["FAKE_LOG"]).open("a", encoding="utf-8").write(json.dumps(args) + "\n")
def opt(name):
    return args[args.index(name) + 1] if name in args else None
if "DIE_AUTO" in prompt:  # the CLI refusing auto mode before the session starts
    print("Error: auto mode is not available for this account", file=sys.stderr)
    sys.exit(1)
mode = "default" if "REFUSE_AUTO" in prompt else opt("--permission-mode") or "default"
print(json.dumps({"type": "system", "subtype": "init", "permissionMode": mode, "claude_code_version": version}),
      flush=True)
text = "no channel"
server = None
if opt("--mcp-config"):  # recorded for the tests, since the file is removed after the run
    config_file = Path(opt("--mcp-config"))
    servers = json.loads(config_file.read_text(encoding="utf-8"))["mcpServers"]
    Path(os.environ["FAKE_LOG"] + ".mcp").open("a", encoding="utf-8").write(json.dumps(
        {"file": str(config_file), "servers": servers, "mode": config_file.stat().st_mode & 0o777}) + "\n")
    server = servers.get("subagent_parent")
if server:
    p = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    n = 0
    def rpc(method, params=None):
        global n
        n += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())
    rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    rpc("tools/call", {"name": "notify_parent", "arguments": {"message": "halfway"}})
    if opt("--permission-prompt-tool"):
        r = rpc("tools/call", {"name": "permission_prompt", "arguments": {"tool_name": "Bash",
                "input": {"command": "npm install"}, "tool_use_id": "t1"}})
    else:
        r = rpc("tools/call", {"name": "ask_parent", "arguments": {"question": "Which port?"}})
    text = r["result"]["content"][0]["text"]
    p.stdin.close()
    p.wait()
if "WRITE" in prompt:
    Path("new-file.txt").write_text("x")
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}))
result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5,
          "total_cost_usd": 0, "result": "ANSWER " + text}
if "USAGE" in prompt:  # the token counts of a real result event
    result["usage"] = {"input_tokens": 12, "output_tokens": 345, "cache_read_input_tokens": 6789,
                       "cache_creation_input_tokens": 1500, "service_tier": "standard",
                       "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1500}}
print(json.dumps(result))
'''

DUMP = r'''
import json, os, sys
data = {"stdin": sys.stdin.read() if not sys.stdin.isatty() else "",
        "env": {k: v for k, v in os.environ.items() if k.startswith("SUBAGENT_")}, "cwd": os.getcwd()}
with open(sys.argv[1], "a", encoding="utf-8") as f:
    f.write(json.dumps(data) + "\n")
sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)
'''


def lines(path: Path) -> list:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="satest-")).resolve()
        cls.home = cls.tmp / "home"  # the tool's folder: subagent.py, projects/, sessions/
        cls.cfg = cls.tmp / "config"  # CLAUDE_CONFIG_DIR
        cls.work = cls.tmp / "work"  # read_dirs
        for d in (cls.home / "projects", cls.cfg, cls.work, cls.tmp / "bin"):
            d.mkdir(parents=True)
        shutil.copy(SRC, cls.home / "subagent.py")
        cls.tool = cls.home / "subagent.py"
        (cls.tmp / "dump.py").write_text(DUMP, encoding="utf-8")
        (cls.tmp / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
        if os.name == "nt":
            (cls.tmp / "bin" / "claude.cmd").write_text(f'@"{sys.executable}" -I "{cls.tmp / "fake_claude.py"}" %*\r\n')
            cls.other_bin = cls.tmp / "other" / "claude.cmd"  # another binary, as an IDE extension would bundle
            cls.other_bin.parent.mkdir()
            cls.other_bin.write_text(f'@"{sys.executable}" -I "{cls.tmp / "fake_claude.py"}" --fake-version 8.8.8 %*\r\n')
        else:
            shim = cls.tmp / "bin" / "claude"
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{cls.tmp / "fake_claude.py"}" "$@"\n')
            shim.chmod(0o755)
            cls.other_bin = cls.tmp / "other" / "claude"
            cls.other_bin.parent.mkdir()
            cls.other_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{cls.tmp / "fake_claude.py"}" '
                                     '--fake-version 8.8.8 "$@"\n')
            cls.other_bin.chmod(0o755)
        (cls.home / "projects" / "t.json").write_text(json.dumps({
            "read_dirs": [str(cls.work / "repo")], "auth": {"type": "inherit"}, "links": ["node_modules"],
            "defaults": {"model": "sonnet"}}), encoding="utf-8")
        cls.dump_cmd = f'"{PY}" -I "{(cls.tmp / "dump.py").as_posix()}"'
        (cls.home / "projects" / "t.settings.json").write_text(json.dumps({
            "permissions": {"allow": ["Read"]},
            "hooks": {"SubagentStop": [{"hooks": [{"type": "command",
                                                   "command": f'{cls.dump_cmd} "{(cls.tmp / "proj-hook.jsonl").as_posix()}"'}]}]}}),
            encoding="utf-8")
        os.environ["CLAUDE_CONFIG_DIR"] = str(cls.cfg)
        spec = importlib.util.spec_from_file_location("subagent_under_test", cls.tool)
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        # a repo inside read_dirs, with an ignored dependency folder to link
        cls.repo = cls.work / "repo"
        cls.repo.mkdir()
        for c in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
            subprocess.run(["git", *c], cwd=cls.repo, check=True)
        (cls.repo / ".gitignore").write_text("node_modules/\n")
        (cls.repo / "a.txt").write_text("a\n")
        (cls.repo / "node_modules").mkdir()
        (cls.repo / "node_modules" / "dep.js").write_text("x")
        subprocess.run(["git", "add", "."], cwd=cls.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=cls.repo, check=True)

    @classmethod
    def tearDownClass(cls):
        for wt in cls.work.glob("repo-sa-*"):
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=cls.repo, capture_output=True)
        def writable(func, path, _):  # git makes its object files read-only
            os.chmod(path, 0o700)
            func(path)
        shutil.rmtree(cls.tmp, onerror=writable)

    def cli(self, *args, input=None, check=None):
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(self.cfg), "FAKE_LOG": str(self.tmp / "fake.log"),
               "PATH": str(self.tmp / "bin") + os.pathsep + os.environ["PATH"]}
        res = subprocess.run([sys.executable, "-I", str(self.tool), *args], capture_output=True, text=True,
                             input=input, env=env, cwd=str(self.tmp), timeout=120)
        if check is not None:
            self.assertEqual(res.returncode, check, res.stdout + res.stderr)
        return res


class McpServer(Base):
    def start(self, session, *extra):
        self.cli_env = {**os.environ, "CLAUDE_CONFIG_DIR": str(self.cfg)}
        p = subprocess.Popen([sys.executable, "-I", str(self.tool), "mcp", "--project", "t", "--session", session,
                              *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                             env=self.cli_env)
        def stop():  # closing stdin ends the server, as when the session ends
            p.stdin.close()
            p.wait(timeout=10)
            p.stdout.close()
        self.addCleanup(stop)
        return p

    @staticmethod
    def send(p, msg):
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    @staticmethod
    def recv(p):
        return json.loads(p.stdout.readline())

    def inbox_request(self, session, timeout=10):
        d = self.home / "sessions" / "t" / f"{session}.inbox"
        end = time.time() + timeout
        while time.time() < end:
            reqs = [f for f in d.glob("*.json") if not f.name.endswith(".answer.json")] if d.is_dir() else []
            if reqs:
                return json.loads(reqs[0].read_text(encoding="utf-8"))
            time.sleep(0.1)
        self.fail("no request appeared")

    def test_protocol(self):
        p = self.start("proto", "--permissions")
        self.send(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x"}}})
        r = self.recv(p)
        self.assertEqual(r["id"], 1)
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["result"]["capabilities"])
        self.send(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})  # no reply
        self.send(p, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(self.recv(p), {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.send(p, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = {t["name"] for t in self.recv(p)["result"]["tools"]}
        self.assertEqual(names, {"permission_prompt", "ask_parent", "notify_parent"})
        self.send(p, {"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
        self.assertEqual(self.recv(p)["error"]["code"], -32601)
        p2 = self.start("proto2")  # without --permissions there is no permission tool
        self.send(p2, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual({t["name"] for t in self.recv(p2)["result"]["tools"]}, {"ask_parent", "notify_parent"})

    def call(self, p, rid, name, arguments):
        self.send(p, {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments}})

    def test_permission_round_trip(self):
        p = self.start("perm", "--permissions", "--timeout", "30")
        self.call(p, 1, "permission_prompt", {"tool_name": "Bash", "input": {"command": "npm test"}, "tool_use_id": "u1"})
        req = self.inbox_request("perm")
        self.assertEqual((req["kind"], req["tool_name"], req["input"]), ("permission", "Bash", {"command": "npm test"}))
        self.cli("reply", "--project", "t", "--session", "perm", "--id", req["id"], "--text", "x", check=1)  # wrong kind
        self.cli("answer", "--project", "t", "--session", "perm", "--id", req["id"], "--allow", check=0)
        self.cli("answer", "--project", "t", "--session", "perm", "--id", req["id"], "--deny", check=1)  # answered
        r = self.recv(p)
        self.assertEqual(json.loads(r["result"]["content"][0]["text"]),
                         {"behavior": "allow", "updatedInput": {"command": "npm test"}})
        self.call(p, 2, "permission_prompt", {"tool_name": "Write", "input": {"file_path": "x"}, "tool_use_id": "u2"})
        req = self.inbox_request("perm")
        self.cli("answer", "--project", "t", "--session", "perm", "--id", req["id"], "--deny", "--message", "not that file",
                 check=0)
        self.assertEqual(json.loads(self.recv(p)["result"]["content"][0]["text"]),
                         {"behavior": "deny", "message": "not that file"})
        log = lines(self.home / "sessions" / "t" / "perm.requests.jsonl")
        self.assertEqual([x["outcome"] for x in log], ["answered", "answered"])
        self.assertEqual(list((self.home / "sessions" / "t" / "perm.inbox").glob("*")), [])
        self.cli("answer", "--project", "t", "--session", "perm", "--id", req["id"], "--allow", check=1)  # gone

    def test_timeouts(self):
        p = self.start("slow", "--permissions", "--timeout", "1")
        self.call(p, 1, "permission_prompt", {"tool_name": "Bash", "input": {"command": "x"}, "tool_use_id": "u"})
        d = json.loads(self.recv(p)["result"]["content"][0]["text"])
        self.assertEqual(d["behavior"], "deny")
        self.assertIn("No answer", d["message"])
        self.call(p, 2, "ask_parent", {"question": "port?"})
        self.assertIn("best judgment", self.recv(p)["result"]["content"][0]["text"])
        self.assertEqual([x["outcome"] for x in lines(self.home / "sessions" / "t" / "slow.requests.jsonl")],
                         ["timeout", "timeout"])

    def test_ask_reply_notify_and_wait(self):
        p = self.start("q", "--timeout", "30")
        sdir = self.home / "sessions" / "t"
        sdir.mkdir(parents=True, exist_ok=True)
        # a running session for wait/status: this test process stands in for the run
        (sdir / "q.json").write_text(json.dumps({"name": "q", "project": "t", "session_id": "0", "state": "running",
                                                 "pid": os.getpid(), "model": "m", "cwd": None, "runs": [],
                                                 "queued": "x", "started": "2026-01-01T00:00:00+00:00"}))
        self.call(p, 1, "notify_parent", {"message": "tests are slow"})
        self.assertIn("Sent", self.recv(p)["result"]["content"][0]["text"])
        self.call(p, 2, "ask_parent", {"question": "Which database?"})
        req = self.inbox_request("q")
        w = self.cli("wait", "--project", "t", "--session", "q", "--timeout", "20", check=3)
        self.assertIn("tests are slow", w.stdout)
        self.assertIn(f"question {req['id']}: Which database?", w.stdout)
        self.assertIn("reply --project t --session q --id", w.stdout)
        st = self.cli("status", "--project", "t", "--session", "q", check=0)
        self.assertIn("Which database?", st.stdout)
        self.assertIn("1 messages (0 unread", st.stdout)
        self.cli("answer", "--project", "t", "--session", "q", "--id", req["id"], "--allow", check=1)  # wrong kind
        self.cli("reply", "--project", "t", "--session", "q", "--id", req["id"], "--text", "-", input="postgres", check=0)
        self.assertEqual(self.recv(p)["result"]["content"][0]["text"], "postgres")
        self.assertEqual(self.cli("messages", "--project", "t", "--session", "q").stdout.strip(), "no new messages")
        self.assertIn("tests are slow", self.cli("messages", "--project", "t", "--session", "q", "--all").stdout)
        w = self.cli("wait", "--project", "t", "--session", "q", "--timeout", "1", check=2)  # nothing pending now
        self.assertNotIn("question", w.stdout)


class Frontmatter(Base):
    def test_nested(self):
        d = self.tmp / "agents"
        d.mkdir(exist_ok=True)
        (d / "r.md").write_text(textwrap.dedent("""\
            ---
            name: reviewer   # trailing comment
            description: |
              Reviews diffs.
              Use proactively: after edits.
            tools: Read, Grep, "Bash(git diff:*)"
            disallowedTools: [Write, 'Edit']
            model: opus
            maxTurns: 12
            permissionMode: acceptEdits
            mcpServers:
              - github
              - local-db:
                  type: stdio
                  command: npx
                  args: ["-y", "db-mcp", "--port", "5432"]
                  env:
                    DB_URL: "postgres://x:5432/db # not a comment"
            hooks:
              PreToolUse:
                - matcher: "Bash"
                  hooks:
                    - type: command
                      command: ./check.sh
                      timeout: 30
              Stop:
              - hooks:
                - type: command
                  command: >
                    echo one
                    two
            ---
            You review code.
            """), encoding="utf-8")
        a = self.m.parse_agent(d / "r.md")
        self.assertEqual(a["name"], "reviewer")
        self.assertEqual(a["description"], "Reviews diffs.\nUse proactively: after edits.")
        self.assertEqual(a["tools"], ["Read", "Grep", '"Bash(git diff:*)"'])  # comma strings split as before
        self.assertEqual(a["disallowedTools"], ["Write", "Edit"])
        self.assertEqual(a["maxTurns"], 12)
        self.assertEqual(a["permissionMode"], "acceptEdits")
        self.assertEqual(a["mcpServers"], ["github", {"local-db": {
            "type": "stdio", "command": "npx", "args": ["-y", "db-mcp", "--port", "5432"],
            "env": {"DB_URL": "postgres://x:5432/db # not a comment"}}}])
        self.assertEqual(a["hooks"]["PreToolUse"], [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "./check.sh", "timeout": 30}]}])
        self.assertEqual(a["hooks"]["Stop"], [{"hooks": [{"type": "command", "command": "echo one two\n"}]}])
        self.assertEqual(a["prompt"], "You review code.")

    def test_flat_and_invalid(self):
        y = self.m.parse_yaml
        self.assertEqual(y("a: 1\nb: [x, 'y z']\nc:\n- p\n- q\nd: {k: v, n: 2}\ne: ~\nf: 'it''s'\n"),
                         {"a": 1, "b": ["x", "y z"], "c": ["p", "q"], "d": {"k": "v", "n": 2}, "e": None, "f": "it's"})
        self.assertEqual(y("k: |-\n  one\n\n  two\nz: >\n  a\n  b\n\n  c\n"), {"k": "one\n\ntwo", "z": "a b\nc\n"})
        self.assertEqual(y("url: http://h:1/x\n"), {"url": "http://h:1/x"})
        for bad in ("a: 1\n  b: 2\n", "a:\n\t- x\n", "just text\n"):
            with self.assertRaises(self.m.YamlError):
                y(bad)


class Hooks(Base):
    def test_payload_matchers_and_failures(self):
        out = self.tmp / "hooks.jsonl"
        hook = lambda extra="": {"type": "command", "command": f'{self.dump_cmd} "{out.as_posix()}" {extra}'.strip()}
        (self.cfg / "settings.json").write_text(json.dumps({"hooks": {
            "SubagentStart": [{"matcher": "reviewer", "hooks": [hook()]},
                              {"matcher": "other|nope", "hooks": [hook("9")]},  # no match
                              {"matcher": "^rev.*", "hooks": [hook()]},  # same command: runs once
                              {"hooks": [hook("1")]}],  # fails, reported
            "SubagentStop": [{"matcher": "*", "hooks": [hook()]}]}}))
        cwd = self.tmp / "orch"
        (cwd / ".claude").mkdir(parents=True, exist_ok=True)
        (cwd / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"SubagentStop": [
            {"matcher": "reviewer", "hooks": [{"type": "command", "command": f'{self.dump_cmd} "{(self.tmp / "local.jsonl").as_posix()}"'}]}]}}))
        meta = {"project": "t", "name": "h1", "session_id": "sid-1", "cwd": str(self.repo), "agent": "reviewer",
                "permission_mode": "default", "parent_cwd": str(cwd), "hooks_cwd": str(cwd)}
        self.m.run_parent_hooks("SubagentStart", meta, {})
        got = lines(out)
        self.assertEqual(len(got), 2)  # the matching command once, the failing one once
        p = json.loads(got[0]["stdin"])
        self.assertEqual({k: p[k] for k in ("session_id", "cwd", "hook_event_name", "agent_id", "agent_type",
                                            "permission_mode")},
                         {"session_id": "sid-1", "cwd": str(cwd), "hook_event_name": "SubagentStart",
                          "agent_id": "t/h1", "agent_type": "reviewer", "permission_mode": "default"})
        self.assertTrue(p["transcript_path"].endswith("sid-1.jsonl"))
        self.assertEqual(Path(got[0]["cwd"]).resolve(), cwd.resolve())
        self.m.run_parent_hooks("SubagentStop", meta, {"stop_hook_active": False, "last_assistant_message": "done!"})
        stop = json.loads(lines(out)[-1]["stdin"])
        self.assertEqual((stop["hook_event_name"], stop["last_assistant_message"]), ("SubagentStop", "done!"))
        self.assertEqual(len(lines(self.tmp / "proj-hook.jsonl")), 1)  # the project settings file's hook
        self.assertEqual(len(lines(self.tmp / "local.jsonl")), 1)  # the --cwd folder's settings
        (self.cfg / "settings.json").write_text(json.dumps({"disableAllHooks": True, "hooks": {}}))
        self.m.run_parent_hooks("SubagentStop", meta, {})
        self.assertEqual(len(lines(out)), 3)
        (self.cfg / "settings.json").unlink()


class EndToEnd(Base):
    """run/wait/answer/cont through the fake claude: the MCP channel, on_done, parent hooks and worktree auto-clean"""

    def brief(self, text):
        f = self.tmp / "brief.md"
        f.write_text(text)
        return str(f)

    def wait_for(self, cond, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail("condition not met")

    def test_background_ask_parent_unchanged_worktree(self):
        done = self.tmp / "done.jsonl"
        # the child's transcripts folder (slug of its working folder): neither auto-clean nor clean may touch it
        transcripts = self.m.transcripts_dir(str(self.work / "repo-sa-e1"))
        transcripts.mkdir(parents=True)
        (transcripts / "earlier.jsonl").write_text("{}")
        r = self.cli("run", "--project", "t", "--session", "e1", "--isolation", "worktree", "--repo", str(self.repo),
                     "--ask-parent", "--background", "--on-done", f'{self.dump_cmd} "{done.as_posix()}"',
                     "--prompt-file", self.brief("do it"), check=0)
        w = self.cli("wait", "--project", "t", "--session", "e1", "--timeout", "60", check=3)
        self.assertIn("permission request", w.stdout)
        self.assertIn("Bash", w.stdout)
        self.assertIn("halfway", w.stdout)  # the notify_parent message
        req_id = w.stdout.split("permission request ")[1].split(":")[0]
        self.wait_for(lambda: any(x["env"].get("SUBAGENT_STATE") == "pending" for x in lines(done)))
        self.cli("answer", "--project", "t", "--session", "e1", "--id", req_id, "--allow", check=0)
        w = self.cli("wait", "--project", "t", "--session", "e1", "--timeout", "60", check=0)
        self.assertIn("worktree removed", w.stdout)
        sdir = self.home / "sessions" / "t"
        self.assertIn('"behavior": "allow"', (sdir / "e1.out.md").read_text())
        args = json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])
        self.assertIn("--permission-prompt-tool", args)
        self.assertNotIn("dontAsk", args)  # default mode, from the run settings
        settings = json.loads((sdir / "e1.settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "default")
        self.assertIn("mcp__subagent_parent__ask_parent", settings["permissions"]["allow"])
        self.assertIn("ask_parent", (sdir / "e1.system.md").read_text())
        self.wait_for(lambda: any(x["env"].get("SUBAGENT_STATE") == "done" for x in lines(done)))
        end = [x for x in lines(done) if x["env"].get("SUBAGENT_STATE") == "done"][0]["env"]
        self.assertEqual((end["SUBAGENT_PROJECT"], end["SUBAGENT_SESSION"]), ("t", "e1"))
        self.assertTrue(end["SUBAGENT_ANSWER"].endswith("e1.out.md"))
        wt = self.work / "repo-sa-e1"
        self.assertFalse(wt.exists())
        self.assertTrue((self.repo / "node_modules" / "dep.js").exists())  # the link's target stays
        self.assertNotIn("sa-e1", subprocess.run(["git", "branch"], cwd=self.repo, capture_output=True, text=True).stdout)
        self.assertEqual(json.loads(lines(self.tmp / "proj-hook.jsonl")[-1]["stdin"])["agent_id"], "t/e1")
        # cont brings the worktree back, at the same path and branch
        self.cli("cont", "--project", "t", "--session", "e1", "--parent-tools", "--ask-timeout", "2", "--prompt-file", self.brief("again"),
                 check=0)
        self.assertIn("best judgment", (sdir / "e1.out.md").read_text())  # ask_parent timed out
        args = json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])
        self.assertIn("--mcp-config", args)
        self.assertNotIn("--permission-prompt-tool", args)
        self.assertEqual(args[args.index("--permission-mode") + 1], "auto")  # the default without --ask-parent
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertFalse(wt.exists())  # unchanged again, so removed again
        self.assertTrue((transcripts / "earlier.jsonl").exists())
        out = self.cli("clean", "--project", "t", "--session", "e1", check=0).stdout
        self.assertIn("kept the child's transcripts", out)
        self.assertEqual(sorted(sdir.glob("e1.*")), [])
        self.assertTrue((transcripts / "earlier.jsonl").exists())

    def test_stop_while_pending(self):
        done = self.tmp / "done-stop.jsonl"
        self.cli("run", "--project", "t", "--session", "e6", "--isolation", "worktree", "--repo", str(self.repo),
                 "--ask-parent", "--background", "--on-done", f'{self.dump_cmd} "{done.as_posix()}"',
                 "--prompt-file", self.brief("x"), check=0)
        self.cli("wait", "--project", "t", "--session", "e6", "--timeout", "60", check=3)
        self.cli("stop", "--project", "t", "--session", "e6", check=0)
        self.assertEqual(lines(done)[-1]["env"]["SUBAGENT_STATE"], "stopped")
        st = self.cli("status", "--project", "t", "--session", "e6", check=0).stdout
        self.assertIn("stopped", st)
        self.assertIn("worktree removed", st)
        self.assertNotIn("permission request", st)
        sdir = self.home / "sessions" / "t"
        self.assertEqual(lines(sdir / "e6.requests.jsonl")[-1]["outcome"], "abandoned")
        self.assertFalse((sdir / "e6.inbox").exists())
        # the session's MCP config goes when the run is stopped
        self.assertFalse(Path(lines(Path(str(self.tmp / "fake.log") + ".mcp"))[-1]["file"]).exists())
        self.assertNotIn("mcp_file", json.loads((sdir / "e6.json").read_text()))
        self.cli("clean", "--project", "t", "--session", "e6", check=0)

    def test_changed_worktree_stays(self):
        self.cli("run", "--project", "t", "--session", "e2", "--isolation", "worktree", "--repo", str(self.repo),
                 "--no-parent-hooks", "--prompt-file", self.brief("WRITE a file"), check=0)
        wt = self.work / "repo-sa-e2"
        self.assertTrue((wt / "new-file.txt").exists())
        st = self.cli("status", "--project", "t", "--session", "e2", check=0)
        self.assertIn("worktree kept, 1 changed files and 0 new commits", st.stdout)
        args = json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])
        self.assertEqual(args[args.index("--permission-mode") + 1], "auto")
        self.assertNotIn("--mcp-config", args)
        self.cli("clean", "--project", "t", "--session", "e2", "--force", check=0)
        self.assertFalse(wt.exists())

    def test_keep_worktree(self):
        self.cli("run", "--project", "t", "--session", "e3", "--isolation", "worktree", "--repo", str(self.repo),
                 "--keep-worktree", "--prompt-file", self.brief("nothing"), check=0)
        self.assertTrue((self.work / "repo-sa-e3").exists())
        self.cli("clean", "--project", "t", "--session", "e3", check=0)
        self.assertFalse((self.work / "repo-sa-e3").exists())

    def test_agent_permission_mode(self):
        agents = self.repo / ".claude" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "b.md").write_text("---\nname: bypasser\npermissionMode: bypassPermissions\n---\nx\n")
        (agents / "e.md").write_text("---\nname: editor\npermissionMode: acceptEdits\nmcpServers:\n  - db:\n"
                                     "      command: x\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n"
                                     "          command: echo hi\n---\nx\n")
        r = self.cli("run", "--project", "t", "--session", "e4", "--cwd", str(self.repo), "--agent", "bypasser",
                     "--prompt-file", self.brief("x"), check=1)
        self.assertIn("allow_bypass", r.stderr)
        self.cli("run", "--project", "t", "--session", "e5", "--cwd", str(self.repo), "--agent", "editor",
                 "--no-parent-hooks", "--prompt-file", self.brief("x"), check=0)
        args = json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        agent = json.loads((self.home / "sessions" / "t" / "e5.agents.json").read_text())["editor"]
        self.assertEqual(agent["mcpServers"], [{"db": {"command": "x"}}])
        self.assertEqual(agent["hooks"]["Stop"][0]["hooks"][0]["command"], "echo hi")
        self.assertNotIn("permissionMode", agent)
        self.cli("clean", "--project", "t", "--session", "e5", check=0)
        shutil.rmtree(self.repo / ".claude")

    def last_args(self):
        return json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])

    def test_permission_modes(self):
        sdir = self.home / "sessions" / "t"
        # --permission-mode per run; "manual" is default, which only the run settings carry
        self.cli("run", "--project", "t", "--session", "m1", "--readonly", "--permission-mode", "manual",
                 "--prompt-file", self.brief("x"), check=0)
        self.assertNotIn("--permission-mode", self.last_args())
        self.assertEqual(json.loads((sdir / "m1.settings.json").read_text())["permissions"]["defaultMode"], "default")
        self.cli("cont", "--project", "t", "--session", "m1", "--permission-mode", "dontAsk",
                 "--prompt-file", self.brief("x"), check=0)
        self.assertEqual(self.last_args()[self.last_args().index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--permission-prompts", self.last_args())
        r = self.cli("cont", "--project", "t", "--session", "m1", "--permission-mode", "bypassPermissions",
                     "--prompt-file", self.brief("x"), check=1)
        self.assertIn("allow_bypass", r.stderr)
        # the project's permission_mode, and --ask-parent over it
        cfg = json.loads((self.home / "projects" / "t.json").read_text())
        (self.home / "projects" / "u.json").write_text(json.dumps({**cfg, "permission_mode": "dontAsk"}))
        self.addCleanup((self.home / "projects" / "u.json").unlink)
        self.cli("run", "--project", "u", "--session", "m2", "--readonly", "--prompt-file", self.brief("x"), check=0)
        self.assertEqual(self.last_args()[self.last_args().index("--permission-mode") + 1], "dontAsk")
        self.cli("cont", "--project", "u", "--session", "m2", "--ask-parent", "--ask-timeout", "1",
                 "--prompt-file", self.brief("x"), check=0)
        self.assertNotIn("--permission-mode", self.last_args())  # default, for the prompt tool
        for s in ("m1",):
            self.cli("clean", "--project", "t", "--session", s, check=0)
        self.cli("clean", "--project", "u", "--session", "m2", check=0)

    def test_auto_refused(self):
        sdir = self.home / "sessions" / "t"
        for session, brief in (("a1", "REFUSE_AUTO"), ("a2", "DIE_AUTO")):
            r = self.cli("run", "--project", "t", "--session", session, "--readonly", "--prompt-file",
                         self.brief(brief), check=1)
            self.assertIn("auto_mode_unavailable", r.stdout)
            self.assertIn('"permission_mode": "dontAsk"', r.stdout)
            self.assertIn("error", self.cli("status", "--project", "t", "--session", session).stdout)
        self.assertIn("started this session in default mode", (sdir / "a1.out.md").read_text())
        self.assertIn("refused auto mode", (sdir / "a2.out.md").read_text())
        # the same text in another mode is not an auto refusal
        r = self.cli("run", "--project", "t", "--session", "a3", "--readonly", "--permission-mode", "dontAsk",
                     "--prompt-file", self.brief("DIE_AUTO"), check=1)
        self.assertIn("claude gave no result", r.stdout)
        for s in ("a1", "a2", "a3"):
            self.cli("clean", "--project", "t", "--session", s, check=0)

    def test_claude_bin_and_transcripts(self):
        sdir = self.home / "sessions" / "t"
        cfg_file = self.home / "projects" / "t.json"
        cfg = json.loads(cfg_file.read_text())
        cfg_file.write_text(json.dumps({**cfg, "claude_bin": str(self.tmp / "missing" / "claude")}))
        self.addCleanup(cfg_file.write_text, json.dumps(cfg))
        r = self.cli("run", "--project", "t", "--session", "b1", "--cwd", str(self.repo), "--prompt-file",
                     self.brief("x"), check=1)
        self.assertIn("Claude Code binary not found", r.stderr)
        self.assertFalse((sdir / "b1.json").exists())  # refused before anything was made
        os.environ["SUBAGENT_CLAUDE_BIN"] = str(self.other_bin)  # wins over claude_bin
        self.addCleanup(os.environ.pop, "SUBAGENT_CLAUDE_BIN")
        self.cli("run", "--project", "t", "--session", "b1", "--cwd", str(self.repo), "--prompt-file",
                 self.brief("x"), check=0)
        log = (sdir / "b1.log").read_text()
        self.assertIn(str(self.other_bin), log)
        self.assertIn("8.8.8", log)
        st = self.cli("status", "--project", "t", "--session", "b1", check=0).stdout
        self.assertIn("claude: ", st)
        self.assertIn("8.8.8", st)
        # transcripts in a folder of the user's: kept by clean, removed by clean --transcripts (this session's only)
        meta = json.loads((sdir / "b1.json").read_text())
        folder = self.m.transcripts_dir(meta["cwd"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{meta['session_id']}.jsonl").write_text("{}")
        (folder / "someone-else.jsonl").write_text("{}")
        self.cli("clean", "--project", "t", "--session", "b1", "--transcripts", check=0)
        self.assertFalse((folder / f"{meta['session_id']}.jsonl").exists())
        self.assertTrue((folder / "someone-else.jsonl").exists())


class McpFolders(Base):
    """Local- and project-scope MCP servers of other folders: collection, path matching, the session file's merge with
    the parent channel, its permissions and removal, and the worktree defaults"""
    TOKEN = "tok-not-a-real-secret-123"

    def setUp(self):
        self.cj = self.cfg / ".claude.json"  # Claude Code's global config under CLAUDE_CONFIG_DIR
        self.addCleanup(self.cj.unlink, missing_ok=True)
        self.addCleanup((self.repo / ".mcp.json").unlink, missing_ok=True)
        self.sdir = self.home / "sessions" / "t"

    def key(self, path: Path) -> str:
        """The folder as Claude Code writes it in ~/.claude.json; on Windows with the drive letter's case flipped"""
        p = str(path).replace("\\", "/")
        return p[0].swapcase() + p[1:] if os.name == "nt" else p

    def write_folder_config(self, folder: Path, local: dict, shared=None, entry=None):
        projects = {self.key(folder): {"mcpServers": local, **(entry or {})}, "/elsewhere": {"mcpServers": {"x": {}}}}
        self.cj.write_text(json.dumps({"projects": projects}), encoding="utf-8")
        if shared is not None:
            (folder / ".mcp.json").write_text(json.dumps({"mcpServers": shared}), encoding="utf-8")

    def brief(self, text="x"):
        f = self.tmp / "brief.md"
        f.write_text(text)
        return str(f)

    def mcp_log(self) -> list:
        return lines(Path(str(self.tmp / "fake.log") + ".mcp"))

    def test_path_key(self):
        k = self.m.path_key
        self.assertEqual(k("/a/b/"), "/a/b")
        self.assertEqual(k("/"), "/")
        if os.name == "nt":
            self.assertEqual(k("D:\\Work\\Repo\\"), k("d:/work/repo"))
        else:
            self.assertNotEqual(k("/Work/repo"), k("/work/repo"))
        cj = {"projects": {self.key(self.repo): {"mcpServers": {"a": {"url": "1"}}},
                           self.key(self.repo) + "/": {"mcpServers": {"b": {"url": "2"}}},
                           self.key(self.repo) + "-sa-x": {"mcpServers": {"c": {}}}}}
        self.assertEqual([list(e["mcpServers"]) for e in self.m.project_entries(cj, self.repo)], [["a"], ["b"]])

    def test_collect(self):
        other = self.tmp / "other-folder"
        other.mkdir(exist_ok=True)
        (other / ".mcp.json").write_text(json.dumps({"mcpServers": {"db": {"command": "other-db"}}}))
        self.write_folder_config(
            self.repo,
            local={"db": {"type": "http", "url": "https://local", "headers": {"Authorization": self.TOKEN}},
                   "off": {"command": "x"}},
            shared={"db": {"command": "shared-db"}, "docs": {"command": "docs"}, "new": {"command": "pending"},
                    "no": {"command": "rejected"}, "bad": "not an object"},
            entry={"enabledMcpjsonServers": ["docs", "no", "bad"], "disabledMcpjsonServers": ["no"],
                   "disabledMcpServers": ["off"]})
        (other / ".claude").mkdir(exist_ok=True)
        (other / ".claude" / "settings.local.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
        notes = []
        got = self.m.collect_mcp([self.repo], None, notes)
        self.assertEqual(got, {"db": {"type": "http", "url": "https://local", "headers": {"Authorization": self.TOKEN}},
                               "docs": {"command": "docs"}})  # local beats .mcp.json; pending, rejected, off left out
        self.assertTrue(any("new" in n and "not approved" in n for n in notes), notes)
        self.assertFalse(any(self.TOKEN in n for n in notes))
        # a later folder wins, and the project's mcp_servers win over every folder
        got = self.m.collect_mcp([self.repo, other], {"docs": {"command": "mine"}}, [])
        self.assertEqual((got["db"], got["docs"]), ({"command": "other-db"}, {"command": "mine"}))
        # a committed .claude/settings.json can't approve its own servers
        (other / ".claude" / "settings.local.json").unlink()
        (other / ".claude" / "settings.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
        self.assertEqual(self.m.collect_mcp([other], None, []), {})
        self.cj.write_text("{broken")
        notes = []
        self.assertEqual(self.m.collect_mcp([self.repo], {"z": {"command": "z"}}, notes), {"z": {"command": "z"}})
        self.assertTrue(any("not valid JSON" in n for n in notes))

    def test_worktree_default_merge_and_removal(self):
        self.write_folder_config(self.repo, local={"gh": {"type": "http", "url": "https://x", "headers": {
            "Authorization": f"Bearer {self.TOKEN}"}}}, shared={"docs": {"command": "docs"}},
            entry={"enabledMcpjsonServers": ["docs"]})
        r = self.cli("run", "--project", "t", "--session", "mc1", "--isolation", "worktree", "--repo", str(self.repo),
                     "--parent-tools", "--ask-timeout", "1", "--no-parent-hooks", "--prompt-file", self.brief(),
                     check=0)
        rec = self.mcp_log()[-1]
        self.assertEqual(sorted(rec["servers"]), ["docs", "gh", "subagent_parent"])  # merged with the parent channel
        self.assertEqual(rec["servers"]["gh"]["headers"]["Authorization"], f"Bearer {self.TOKEN}")
        if os.name != "nt":
            self.assertEqual(rec["mode"], 0o600)
        args = json.loads((self.tmp / "fake.log").read_text().splitlines()[-1])
        self.assertIn("--mcp-config", args)
        self.assertNotIn("--strict-mcp-config", args)
        self.assertFalse(Path(rec["file"]).exists())  # removed when the run finished
        self.assertTrue(Path(rec["file"]).name.startswith("subagent-mcp-"))
        self.assertEqual(Path(rec["file"]).parent.resolve(), Path(tempfile.gettempdir()).resolve())  # not in sessions/
        self.assertFalse(any(self.TOKEN in str(p.read_bytes()) for p in self.sdir.glob("mc1.*") if p.is_file()))
        self.assertNotIn(self.TOKEN, r.stdout + r.stderr + json.dumps(args))
        meta = json.loads((self.sdir / "mc1.json").read_text())
        self.assertEqual(meta["mcp"]["servers"], ["docs", "gh"])
        self.assertNotIn("mcp_file", meta)  # dropped with the file
        # cont: the repo's servers again; --no-mcp-from-repo leaves them out (and with no server, no --mcp-config)
        self.cli("cont", "--project", "t", "--session", "mc1", "--no-mcp-from-repo", "--prompt-file", self.brief(),
                 check=0)
        self.assertNotIn("--mcp-config", json.loads((self.tmp / "fake.log").read_text().splitlines()[-1]))
        self.cli("clean", "--project", "t", "--session", "mc1", check=0)

    def test_write_root_and_mcp_from(self):
        wt = self.work / "repo-sa-wr"
        subprocess.run(["git", "worktree", "add", "-q", str(wt), "-b", "sa-wr"], cwd=self.repo, check=True)
        self.addCleanup(subprocess.run, ["git", "branch", "-D", "sa-wr"], cwd=self.repo, capture_output=True)
        self.addCleanup(subprocess.run, ["git", "worktree", "remove", "--force", str(wt)], cwd=self.repo,
                        capture_output=True)
        self.write_folder_config(self.repo, local={"main": {"command": "m"}})
        self.cli("run", "--project", "t", "--session", "mc2", "--write-root", str(wt), "--no-parent-hooks",
                 "--prompt-file", self.brief(), check=0)
        self.assertEqual(list(self.mcp_log()[-1]["servers"]), ["main"])  # the main checkout's
        # --mcp-from on a --readonly run, and a missing folder stops the run before anything is made
        extra = self.tmp / "extra"
        extra.mkdir(exist_ok=True)
        (extra / ".mcp.json").write_text(json.dumps({"mcpServers": {"e": {"command": "e"}}}))
        projects = json.loads(self.cj.read_text())["projects"]
        projects[self.key(extra)] = {"enabledMcpjsonServers": ["e"]}
        self.cj.write_text(json.dumps({"projects": projects}))
        self.cli("run", "--project", "t", "--session", "mc3", "--readonly", "--mcp-from", str(extra), "--no-parent-hooks",
                 "--prompt-file", self.brief(), check=0)
        self.assertEqual(list(self.mcp_log()[-1]["servers"]), ["e"])
        r = self.cli("run", "--project", "t", "--session", "mc4", "--readonly", "--mcp-from", str(self.tmp / "nope"),
                     "--prompt-file", self.brief(), check=1)
        self.assertIn("MCP folder not found", r.stderr)
        self.assertFalse((self.sdir / "mc4.json").exists())
        for s in ("mc2", "mc3"):
            self.cli("clean", "--project", "t", "--session", s, check=0)

    def test_removed_on_died_and_clean(self):
        # a run whose process is gone: status finds it died and removes the file
        meta = {"name": "mc5", "project": "t", "session_id": "0", "state": "running", "pid": 999999999, "model": "m",
                "cwd": None, "runs": [], "queued": "2026-01-01T00:00:00+00:00", "run_id": "r1", "parent_hooks": False,
                "started": "2026-01-01T00:00:00+00:00"}
        self.sdir.mkdir(parents=True, exist_ok=True)
        first = Path(self.m.write_mcp_file({"mcpServers": {"s": {"env": {"T": self.TOKEN}}}}))
        self.addCleanup(first.unlink, missing_ok=True)
        if os.name != "nt":
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
        (self.sdir / "mc5.json").write_text(json.dumps({**meta, "mcp_file": str(first)}))
        self.assertIn("died", self.cli("status", "--project", "t", "--session", "mc5", check=0).stdout)
        self.assertFalse(first.exists())
        self.assertNotIn("mcp_file", json.loads((self.sdir / "mc5.json").read_text()))
        # clean finds one left behind through meta
        second = Path(self.m.write_mcp_file({"mcpServers": {}}))
        self.addCleanup(second.unlink, missing_ok=True)
        saved = json.loads((self.sdir / "mc5.json").read_text())
        (self.sdir / "mc5.json").write_text(json.dumps({**saved, "mcp_file": str(second)}))
        out = self.cli("clean", "--project", "t", "--session", "mc5", check=0).stdout
        self.assertFalse(second.exists())
        self.assertIn("MCP config", out)
        self.assertEqual(sorted(self.sdir.glob("mc5.*")), [])
        # a path in meta that is not a session MCP config is never removed
        other = self.tmp / "keep.json"
        other.write_text("{}")
        self.m.drop_mcp_file({"mcp_file": str(other)})
        self.assertTrue(other.exists())


class EnvAndCache(Base):
    """--env, --cache-ttl / cache_ttl and the token counts recorded per run"""

    def brief(self, text="USAGE"):
        f = self.tmp / "brief-env.md"
        f.write_text(text)
        return str(f)

    def refused(self, fn, *args) -> str:
        with self.assertRaises(SystemExit) as cm:
            fn(*args)
        return str(cm.exception)

    def test_precedence(self):
        config = {"_name": "t", "auth": {"type": "gateway", "base_url": "https://gw.example",
                                         "env": {"A": "auth", "B": "auth", "C": "auth"}}}
        project_env = {"A": "proj", "B": "proj", "C": "proj", "D": "proj", "E": "proj"}
        env = self.m.settings_env(config, project_env, ["ANTHROPIC_MODEL", "OTHER"], "1h",
                                  {"B": "run", "D": "run", "ENABLE_PROMPT_CACHING_1H": "0"})
        self.assertEqual((env["A"], env["B"], env["C"], env["D"], env["E"]), ("auth", "run", "auth", "run", "proj"))
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://gw.example")
        self.assertEqual(env["ANTHROPIC_MODEL"], "")  # the user's routing variable, blanked
        self.assertNotIn("OTHER", env)  # other user variables are left to the user's settings
        self.assertEqual(env["CLAUDE_CODE_PROMPT_CACHE_TTL"], "1h")
        self.assertEqual(env["FORCE_PROMPT_CACHING_5M"], "")
        self.assertEqual(env["ENABLE_PROMPT_CACHING_1H"], "0")  # --env beats --cache-ttl
        # --env over the project settings file's env and the auth's own values, through the settings file
        (self.home / "projects" / "envp.settings.json").write_text(json.dumps({"env": {"P": "proj"}}))
        self.addCleanup((self.home / "projects" / "envp.settings.json").unlink)
        cfg = {"_name": "envp", "auth": {"type": "inherit", "env": {"P": "auth"}}}
        run = self.m.effective_settings(cfg, [], user_names=[], extra_env={"P": "run", "ANTHROPIC_BASE_URL": "x"})
        self.assertEqual(run["env"], {"P": "run", "ANTHROPIC_BASE_URL": "x"})

    def test_refused_auth_keys(self):
        gateway = {"auth": {"type": "gateway", "base_url": "https://gw.example"}}
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
                     "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_REGION"):
            msg = self.refused(self.m.run_env, [f"{name}=x"], gateway)
            self.assertIn(f"--env {name}", msg)
            self.assertIn("inherit", msg)
            self.assertNotIn("=x", msg)
        if os.name == "nt":  # Windows variable names ignore case
            self.refused(self.m.run_env, ["anthropic_base_url=x"], gateway)
        bedrock = {"auth": {"type": "bedrock"}}
        self.assertEqual(self.m.run_env(["AWS_REGION=eu-west-1"], bedrock), {"AWS_REGION": "eu-west-1"})
        self.refused(self.m.run_env, ["CLAUDE_CODE_USE_VERTEX=1"], bedrock)
        inherit = {"auth": {"type": "inherit"}}
        self.assertEqual(self.m.run_env(["ANTHROPIC_BASE_URL=https://x", "CLAUDE_CODE_USE_BEDROCK=1"], inherit),
                         {"ANTHROPIC_BASE_URL": "https://x", "CLAUDE_CODE_USE_BEDROCK": "1"})
        self.assertEqual(self.m.run_env(["A=b=c", "EMPTY="], gateway), {"A": "b=c", "EMPTY": ""})
        for bad in ("NOVALUE", "1X=y", "=y", "A B=c"):
            self.assertIn("KEY=VALUE", self.refused(self.m.run_env, [bad], gateway))

    def test_cache_env(self):
        self.assertEqual(self.m.cache_env(None), {})
        self.assertEqual(self.m.cache_env("1h"), {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "ENABLE_PROMPT_CACHING_1H": "1",
                                                  "FORCE_PROMPT_CACHING_5M": ""})
        self.assertEqual(self.m.cache_env("5m"), {"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m", "ENABLE_PROMPT_CACHING_1H": "",
                                                  "FORCE_PROMPT_CACHING_5M": "1"})
        self.assertIn("cache_ttl", self.refused(self.m.cache_env, "2h"))

    def test_usage_of(self):
        full = {"usage": {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3,
                          "cache_creation_input_tokens": 4, "service_tier": "standard",
                          "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 3}}}
        self.assertEqual(self.m.usage_of(full), {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3,
                                                 "cache_creation_input_tokens": 4, "ephemeral_5m_input_tokens": 1,
                                                 "ephemeral_1h_input_tokens": 3})
        self.assertEqual(self.m.usage_of({"usage": {"input_tokens": 5}}), {"input_tokens": 5})
        self.assertEqual(self.m.usage_of({}), {})
        self.assertEqual(self.m.usage_of({"usage": {"cache_creation": None}}), {})
        line = self.m.usage_line(2, {"cache_ttl": "1h", "usage": self.m.usage_of(full)})
        self.assertIn("run 2 (cache TTL 1h)", line)
        self.assertIn("(5m 1, 1h 3)", line)
        self.assertIn("no token counts", self.m.usage_line(1, {"cache_ttl": None}))

    def test_end_to_end(self):
        sdir = self.home / "sessions" / "t"
        user = self.cfg / "settings.json"  # the user's settings set the same variable; the run settings win
        user.write_text(json.dumps({"env": {"FOO": "user"}}))
        self.addCleanup(user.unlink)
        self.cli("run", "--project", "t", "--session", "c1", "--readonly", "--no-parent-hooks", "--cache-ttl", "1h",
                 "--env", "FOO=run", "--env", "BAR=", "--prompt-file", self.brief(), check=0)
        env = json.loads((sdir / "c1.settings.json").read_text())["env"]
        self.assertEqual((env["FOO"], env["BAR"]), ("run", ""))
        self.assertEqual(env["CLAUDE_CODE_PROMPT_CACHE_TTL"], "1h")
        self.assertEqual(env["ENABLE_PROMPT_CACHING_1H"], "1")
        run = json.loads((sdir / "c1.json").read_text())["runs"][-1]
        self.assertEqual(run["cache_ttl"], "1h")
        self.assertEqual(run["usage"], {"input_tokens": 12, "output_tokens": 345, "cache_read_input_tokens": 6789,
                                        "cache_creation_input_tokens": 1500, "ephemeral_5m_input_tokens": 0,
                                        "ephemeral_1h_input_tokens": 1500})
        st = self.cli("status", "--project", "t", "--session", "c1", check=0).stdout
        self.assertIn("run 1 (cache TTL 1h): 12 in, 345 out, 6,789 cache read, 1,500 cache write (5m 0, 1h 1,500)", st)
        self.assertIn("--env of the last run: BAR, FOO", st)
        # cont keeps neither --env nor --cache-ttl
        self.cli("cont", "--project", "t", "--session", "c1", "--no-parent-hooks", "--prompt-file", self.brief("x"),
                 check=0)
        env = json.loads((sdir / "c1.settings.json").read_text()).get("env", {})
        self.assertNotIn("FOO", env)
        self.assertNotIn("CLAUDE_CODE_PROMPT_CACHE_TTL", env)
        meta = json.loads((sdir / "c1.json").read_text())
        self.assertEqual([r["cache_ttl"] for r in meta["runs"]], ["1h", None])
        self.assertNotIn("usage", meta["runs"][-1])
        st = self.cli("status", "--project", "t", "--session", "c1", check=0).stdout
        self.assertIn("run 2 (default cache TTL): no token counts", st)
        self.assertNotIn("--env of the last run", st)
        self.cli("clean", "--project", "t", "--session", "c1", check=0)

    def test_project_cache_ttl_and_refusals(self):
        sdir = self.home / "sessions"
        cfg = json.loads((self.home / "projects" / "t.json").read_text())
        for name, extra in (("ttl5", {"cache_ttl": "5m"}), ("ttlbad", {"cache_ttl": "2h"}),
                            ("bedr", {"auth": {"type": "bedrock"}})):
            (self.home / "projects" / f"{name}.json").write_text(json.dumps({**cfg, **extra}))
            self.addCleanup((self.home / "projects" / f"{name}.json").unlink)
        self.cli("run", "--project", "ttl5", "--session", "c2", "--readonly", "--no-parent-hooks",
                 "--prompt-file", self.brief(), check=0)
        env = json.loads((sdir / "ttl5" / "c2.settings.json").read_text())["env"]
        self.assertEqual((env["CLAUDE_CODE_PROMPT_CACHE_TTL"], env["FORCE_PROMPT_CACHING_5M"]), ("5m", "1"))
        self.cli("cont", "--project", "ttl5", "--session", "c2", "--cache-ttl", "1h", "--no-parent-hooks",
                 "--prompt-file", self.brief(), check=0)  # the flag over the project's
        env = json.loads((sdir / "ttl5" / "c2.settings.json").read_text())["env"]
        self.assertEqual(env["CLAUDE_CODE_PROMPT_CACHE_TTL"], "1h")
        self.cli("clean", "--project", "ttl5", "--session", "c2", check=0)
        r = self.cli("run", "--project", "ttlbad", "--session", "c3", "--readonly", "--prompt-file", self.brief(), check=1)
        self.assertIn("cache_ttl must be one of", r.stderr)
        r = self.cli("run", "--project", "t", "--session", "c4", "--readonly", "--cache-ttl", "2h",
                     "--prompt-file", self.brief(), check=2)  # argparse
        r = self.cli("run", "--project", "bedr", "--session", "c5", "--readonly", "--env", "ANTHROPIC_API_KEY=sk-x",
                     "--prompt-file", self.brief(), check=1)
        self.assertIn("auth or routing variable", r.stderr)
        self.assertNotIn("sk-x", r.stderr)
        for project, s in (("ttlbad", "c3"), ("t", "c4"), ("bedr", "c5")):  # refused before anything was made
            self.assertFalse((sdir / project / f"{s}.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
