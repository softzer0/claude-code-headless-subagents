r"""Subagents over the Messages API, with saved sessions, for any project. Read SUBAGENTS.md next to this file first.

  python -I subagent.py run  --project NAME --session S --model haiku|sonnet|opus [--effort E] --prompt-file F
                             [--system-file F] [--write-root <scratch worktree>]
  python -I subagent.py cont --project NAME --session S --prompt-file F

NAME is projects/NAME.json next to this file (or a path to such a file). The API key is read inside this process from the
config's key_file (ANTHROPIC_API_KEY=...) and never printed or written anywhere. Sessions live in sessions/NAME/S.json (the
full history, sent again on each follow-up) and the last answer in sessions/NAME/S.out.md.
Tools: read_file, grep, list_files and read-only git, only inside the config's roots, never secret files or denied paths.
With --write-root, also edit_file, write_file, delete_file and the config's checks, all inside that tree only. It must be a
scratch git worktree whose folder name has "-sa-" in it (e.g. D:\myrepo-sa-fix1) of a repo inside the roots.
"""
import argparse, fnmatch, json, os, re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
DEFAULT_KEY_FILE = r"D:\opscrew\.env.e2e"
SECRET = re.compile(r"(^|[\\/])(\.env[^\\/]*|[^\\/]*\.env|[^\\/]*\.(ppk|pem|key|p12|pfx|kdbx)|id_(rsa|ed25519|ecdsa)[^\\/]*|"
                    r"pat\.txt|token\.txt|[^\\/]*secret[^\\/]*|credentials[^\\/]*|\.npmrc|\.pypirc|vault[^\\/]*\.(yml|yaml|txt))$", re.I)
SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".dart_tool", "Pods", ".gradle", "__pycache__", "vendor", ".next"}
GIT_READ = {"show", "log", "diff", "grep", "ls-tree", "blame", "ls-files", "rev-parse", "branch", "status"}
SCRATCH_NAME = re.compile(r"^[^\\/]+-sa-[a-z0-9-]+$", re.I)  # scratch worktrees: the only trees anything may be changed in
MAX_RESULT = 40_000
MAX_TURNS = 80

CONFIG: dict = {}
ROOTS: list[Path] = []
DENY: list[Path] = []
WRITE_ROOT: Path | None = None

READ_TOOLS = [
    {"name": "read_file", "description": "Read a text file (1-based line numbers). Use offset/limit for long files.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"},
                      "limit": {"type": "integer"}}, "required": ["path"], "additionalProperties": False}},
    {"name": "grep", "description": "Regex search (Python re) over files under path; returns path:line: text. glob filters file names, e.g. *.ts.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"},
                      "glob": {"type": "string"}, "ignore_case": {"type": "boolean"}, "max_results": {"type": "integer"}},
                      "required": ["pattern", "path"], "additionalProperties": False}},
    {"name": "list_files", "description": "List files under path whose names match glob (default *), recursively, at most 500.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "glob": {"type": "string"}},
                      "required": ["path"], "additionalProperties": False}},
    {"name": "git", "description": f"Run a read-only git command in a repo: {', '.join(sorted(GIT_READ))}. args excludes 'git'.",
     "input_schema": {"type": "object", "properties": {"repo": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}},
                      "required": ["repo", "args"], "additionalProperties": False}},
]
WRITE_TOOLS = [
    {"name": "edit_file", "description": "Replace one exact, unique occurrence of old_string with new_string in a file (inside the write root).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_string": {"type": "string"},
                      "new_string": {"type": "string"}}, "required": ["path", "old_string", "new_string"], "additionalProperties": False}},
    {"name": "write_file", "description": "Create or overwrite a whole file (inside the write root). Prefer edit_file for changes.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                      "required": ["path", "content"], "additionalProperties": False}},
    {"name": "delete_file", "description": "Delete a file inside the write root (a scratch worktree).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}},
]


def load_config(name: str) -> dict:
    path = Path(name) if name.endswith(".json") else HERE / "projects" / f"{name}.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["_name"] = path.stem
    return config


def setup(config: dict, write_root: str | None):
    global CONFIG, ROOTS, DENY, WRITE_ROOT
    CONFIG = config
    ROOTS = [Path(p).resolve() for p in config["roots"]]
    DENY = [Path(p).resolve() for p in config.get("deny", [])]
    WRITE_ROOT = Path(write_root).resolve() if write_root else None


def load_key() -> str:
    key_file = Path(CONFIG.get("key_file", DEFAULT_KEY_FILE))
    for line in key_file.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*(?:export\s+)?ANTHROPIC_API_KEY\s*=\s*(.+?)\s*$", line)
        if m:
            return m.group(1).strip().strip("'\"")
    raise SystemExit(f"ANTHROPIC_API_KEY not found in {key_file}")


def inside(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def allowed(path: str) -> Path:
    p = Path(path).resolve()
    if SECRET.search(str(p)) or any(inside(p, d) for d in DENY):
        raise ValueError(f"secret or denied path, not readable: {path}")
    if not any(inside(p, r) for r in ROOTS + ([WRITE_ROOT] if WRITE_ROOT else [])):
        raise ValueError(f"outside the allowed folders: {path}")
    return p


def walk(base: Path):
    if base.is_file():
        yield base
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not any(inside(Path(dirpath, d).resolve(), x) for x in DENY)]
        for name in filenames:
            f = Path(dirpath) / name
            if not SECRET.search(str(f)):
                yield f


def read_file(path, offset=1, limit=400):
    p = allowed(path)
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(offset, 1)
    body = "\n".join(f"{start + i}\t{line}" for i, line in enumerate(lines[start - 1:start - 1 + limit]))
    return body + (f"\n... ({len(lines)} lines total)" if start - 1 + limit < len(lines) else "")


def grep(pattern, path, glob=None, ignore_case=False, max_results=200):
    rx = re.compile(pattern, re.I if ignore_case else 0)
    out = []
    for f in walk(allowed(path)):
        if glob and not fnmatch.fnmatch(f.name, glob):
            continue
        try:
            with open(f, encoding="utf-8", errors="strict") as fh:
                for n, line in enumerate(fh, 1):
                    if rx.search(line):
                        out.append(f"{f}:{n}: {line.rstrip()[:300]}")
                        if len(out) >= max_results:
                            return "\n".join(out) + "\n... (max_results reached)"
        except (UnicodeDecodeError, OSError):
            continue
    return "\n".join(out) or "no matches"


def list_files(path, glob="*"):
    files = [str(f) for f in walk(allowed(path)) if fnmatch.fnmatch(f.name, glob)]
    return "\n".join(files[:500]) + (f"\n... ({len(files)} total)" if len(files) > 500 else "") if files else "no files"


def git(repo, args):
    if not args or args[0] not in GIT_READ or any(a.startswith(("--output", "-o", "--exec", "--upload-pack", "-c")) for a in args):
        raise ValueError(f"only read-only git commands: {sorted(GIT_READ)}")
    if any(SECRET.search(a.split(":", 1)[-1]) for a in args):  # also rev:path
        raise ValueError("secret file, not readable")
    res = subprocess.run(["git", "-c", "core.pager=cat", *args], cwd=allowed(repo), capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=120)
    out = re.sub(r"^diff --git a/(\S+) .*?(?=^diff --git |\Z)",  # whole-commit diffs can include a secret file: drop its section
                 lambda m: f"diff --git a/{m.group(1)} (secret file, left out)\n" if SECRET.search(m.group(1)) else m.group(0),
                 res.stdout, flags=re.M | re.S)
    return (out + (f"\n[stderr] {res.stderr}" if res.returncode else "")) or "(no output)"


def check_scratch(root: Path):
    """A write root is a git worktree named *-sa-*, of a repo inside the roots; nothing else is ever writable."""
    if not SCRATCH_NAME.match(root.name) or not (root / ".git").is_file():
        raise SystemExit(f"write root must be a scratch git worktree named <repo>-sa-<name>: {root}")
    # The repo's other checkouts (its main one may itself be outside the roots, e.g. a denied prod checkout)
    listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
    checkouts = [Path(line[len("worktree "):]).resolve() for line in listing.splitlines() if line.startswith("worktree ")]
    if root not in checkouts or not any(inside(c, r) for c in checkouts if c != root for r in ROOTS):
        raise SystemExit(f"write root is not a worktree of a repo with a checkout inside the project roots: {root}")


def writable(path: str) -> Path:
    p = Path(path).resolve()
    if SECRET.search(str(p)) or WRITE_ROOT is None or not SCRATCH_NAME.match(WRITE_ROOT.name) or not inside(p, WRITE_ROOT) \
            or p == WRITE_ROOT or any(part in SKIP_DIRS for part in p.relative_to(WRITE_ROOT).parts):
        raise ValueError(f"writes only inside {WRITE_ROOT}, never secrets, .git or dependency folders")
    return p


def edit_file(path, old_string, new_string):
    p = writable(path)
    text = p.read_text(encoding="utf-8")
    if text.count(old_string) != 1:
        raise ValueError(f"old_string found {text.count(old_string)} times; it must be unique")
    p.write_text(text.replace(old_string, new_string), encoding="utf-8", newline="")
    return "edited"


def write_file(path, content):
    p = writable(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="")
    return "written"


def delete_file(path):
    p = writable(path)
    if not p.is_file():
        raise ValueError("not a file")
    p.unlink()
    return "deleted"


def check_tools() -> list[dict]:
    tools = []
    for name, spec in CONFIG.get("checks", {}).items():
        props = {}
        if spec.get("files"):
            props["files"] = {"type": "array", "items": {"type": "string"}, "maxItems": spec.get("max_files", 6),
                              "description": f"files matching {spec['files']}"}
        tools.append({"name": f"check_{name}", "description": spec["description"],
                      "input_schema": {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}})
    return tools


def run_check(name, files=None):
    spec = CONFIG["checks"][name]
    args = []
    if spec.get("files"):
        args = [str(writable(f).relative_to(WRITE_ROOT)).replace("\\", "/") for f in files or []]
        if not args or not all(fnmatch.fnmatch(Path(a).name, spec["files"]) for a in args):
            raise ValueError(f"give 1 to {spec.get('max_files', 6)} files matching {spec['files']}")
    res = subprocess.run([*spec["cmd"], *args], cwd=WRITE_ROOT, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=spec.get("timeout", 900))
    return "\n".join((res.stdout + res.stderr).splitlines()[-spec.get("tail", 80):]) + f"\nexit {res.returncode}"


def run_tool(name, args):
    fns = {"read_file": read_file, "grep": grep, "list_files": list_files, "git": git,
           "edit_file": edit_file, "write_file": write_file, "delete_file": delete_file}
    text = run_check(name[len("check_"):], **args) if name.startswith("check_") and WRITE_ROOT else fns[name](**args)
    return text if len(text) <= MAX_RESULT else text[:MAX_RESULT] + f"\n... (cut at {MAX_RESULT} of {len(text)} characters; narrow the request)"


def client():
    import anthropic
    # Only this key, straight to the Anthropic API: never a gateway or another credential from the environment
    for var in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE"):
        os.environ.pop(var, None)
    return anthropic.Anthropic(api_key=load_key(), base_url="https://api.anthropic.com", max_retries=4)


def converse(session: dict, log) -> str:
    api = client()
    model = session["model"]
    extra = {} if model == MODELS["haiku"] else {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    usage = {"input": 0, "output": 0, "cache_read": 0}
    # The tool list must stay the same for the whole session, or the API rejects its earlier thinking blocks
    tools = READ_TOOLS + (WRITE_TOOLS + check_tools() if WRITE_ROOT else [])
    text = f"[stopped after {MAX_TURNS} turns]"
    for _ in range(MAX_TURNS):
        with api.beta.messages.stream(
            model=model, max_tokens=32000, system=session["system"], tools=tools, messages=session["messages"],
            output_config={"effort": session["effort"]}, cache_control={"type": "ephemeral"}, **extra,
        ) as stream:
            response = stream.get_final_message()
        u = response.usage
        usage["input"] += u.input_tokens; usage["output"] += u.output_tokens; usage["cache_read"] += u.cache_read_input_tokens or 0
        session["messages"].append({"role": "assistant", "content": [b.model_dump(mode="json", exclude_none=True) for b in response.content]})
        if response.stop_reason == "refusal":
            text = f"[refused: {getattr(response.stop_details, 'category', None)}]"
            break
        if response.stop_reason == "pause_turn":
            continue
        calls = [b for b in response.content if b.type == "tool_use"]
        if not calls:
            text = "\n".join(b.text for b in response.content if b.type == "text")
            if response.stop_reason == "max_tokens":
                text += "\n[cut at max_tokens]"
            break
        results = []
        for call in calls:
            try:
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": run_tool(call.name, dict(call.input))})
            except Exception as error:  # bad input, a denied path or a failed command: the model sees it and adjusts
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": f"Error: {error}", "is_error": True})
            log(f"  {call.name} {json.dumps(call.input)[:160]}")
        session["messages"].append({"role": "user", "content": results})
    session.setdefault("usage", []).append(usage)
    return text


DEFAULT_SYSTEM = """You are a careful engineer working for a lead developer who orchestrates you. Answer only from what the files
show; cite facts as path:line; say plainly when something isn't there. Keep the final report short and factual, with no code
dumps unless asked. Use absolute Windows paths with the tools. Never try to read secrets."""


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "cont"])
    ap.add_argument("--project", required=True, help="projects/<name>.json next to this script, or a path to a config")
    ap.add_argument("--session", required=True)
    ap.add_argument("--model", choices=list(MODELS), default="haiku")
    ap.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--system-file")
    ap.add_argument("--write-root", help="scratch git worktree <repo>-sa-<name> (run only); enables write tools and checks")
    a = ap.parse_args()
    config = load_config(a.project)
    sessions = HERE / "sessions" / config["_name"]
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"{a.session}.json"
    prompt = Path(a.prompt_file).read_text(encoding="utf-8")
    if a.cmd == "run":
        if path.exists():
            raise SystemExit(f"session {a.session} exists; use cont")
        system = Path(a.system_file).read_text(encoding="utf-8") if a.system_file else config.get("system", DEFAULT_SYSTEM)
        session = {"model": MODELS[a.model], "effort": a.effort, "system": system, "messages": []}
        if a.write_root:
            setup(config, None)
            check_scratch(Path(a.write_root).resolve())
            session["write_root"] = str(Path(a.write_root).resolve())
    else:
        session = json.loads(path.read_text(encoding="utf-8"))
        last = session["messages"][-1]
        if last["role"] == "assistant" and not any(b.get("type") in ("text", "tool_use") for b in last["content"]):
            session["messages"].pop()  # a turn cut at max_tokens inside thinking: drop it and ask again
    setup(config, session.get("write_root"))
    session["messages"].append({"role": "user", "content": prompt})
    started = time.time()
    log = lambda line: print(line, file=sys.stderr, flush=True)
    try:
        text = converse(session, log)
    finally:
        path.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
    (sessions / f"{a.session}.out.md").write_text(text, encoding="utf-8")
    u = session["usage"][-1]
    log(f"[{a.session}] {session['model']} done in {time.time() - started:.0f}s; tokens in {u['input']} (cache read {u['cache_read']}), out {u['output']}")
    print(text)


if __name__ == "__main__":
    main()
