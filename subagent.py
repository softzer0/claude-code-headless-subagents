#!/usr/bin/env python3
r"""Headless Claude Code (`claude -p`) subagents for any orchestrating agent. See README.md and SUBAGENTS.md.

  subagent.py run    --project P --session S --prompt-file F [--agent NAME] [--model M] [--effort E]
                     [--max-turns N] [--max-budget-usd X] [--allowed-tools T ...] [--disallowed-tools T ...]
                     [--json-schema FILE|JSON] [--isolation worktree --repo PATH [--base REF] | --write-root PATH]
                     [--background]
  subagent.py cont   --project P --session S --prompt-file F [--background] [per-run overrides as for run]
  subagent.py status [--project P] [--session S]          subagent.py list [--project P]
  subagent.py wait   --project P --session S [--timeout SECONDS]
  subagent.py stop   --project P --session S
  subagent.py clean  --project P --session S [--keep-branch] [--force]
  subagent.py agents [--project P] [--repo PATH]

projects/P.json holds read_dirs, auth, system, defaults, links, models and env_passthrough_deny; projects/P.settings.json
is a plain Claude Code settings file. Each run writes sessions/P/S.settings.json: the project file, Edit/Write denies for
every read_dir and dependency link, and the auth (blanks for the user's auth and routing variables, the project's own
non-secret values, and an apiKeyHelper that runs `subagent.py key`). Claude Code loads the user's, the working folder's
and the local settings itself, as in a normal session. No secret is written to disk or argv.
Where a session may write: by default in its working folder (--cwd), under the settings rules, and the read_dir holding
that folder is writable too; with --isolation worktree or --write-root only in a scratch worktree (<repo>-sa-<x>); with
--readonly only in an empty per-session folder. Every other read_dir is read-only.
"""
import argparse, json, os, re, shlex, shutil, signal, stat, subprocess, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIN = os.name == "nt"
CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$", re.I)
SCRATCH = re.compile(r"^.+-sa-[a-z0-9-]+$", re.I)
# First-party model IDs for the aliases; a project's `models` map overrides them (Bedrock, Vertex and Foundry use other IDs)
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
          "fable": "claude-fable-5-2"}
THIRD_PARTY = ("bedrock", "vertex", "foundry")
# Auth types whose secret Claude Code fetches through apiKeyHelper (`subagent.py key`), so it never touches disk or argv
HELPER_AUTH = ("api_key", "api_key_env", "gateway")
# Auth and routing variables. With a project's own auth they are blanked in the run settings when the user's settings
# set them, so the user's gateway, model pins or provider can't take over the subagent's requests.
ROUTING = re.compile(r"^(ANTHROPIC_(API_KEY|AUTH_TOKEN|BASE_URL|MODEL|DEFAULT_\w+_MODEL|SMALL_FAST_MODEL\w*|CUSTOM_HEADERS"
                     r"|BEDROCK_\w+|VERTEX_\w+|FOUNDRY_\w+)|CLAUDE_CODE_USE_\w+|CLAUDE_CODE_SKIP_\w+_AUTH"
                     r"|CLAUDE_CODE_OAUTH_TOKEN|CLAUDE_CODE_SUBAGENT_MODEL|CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY)$")
PROVIDER_VARS = {"bedrock": re.compile(r"^AWS_"), "vertex": re.compile(r"^(CLOUD_ML_REGION|GOOGLE_\w+|VERTEX_REGION_\w+)$")}
# Blanked always: the process environment may set them even when no settings file does. ANTHROPIC_BASE_URL too, so no
# settings file of a working folder can send the subagent's key to another host (a gateway sets its own).
ALWAYS_BLANK = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
KEY_VAR = "SUBAGENT_AUTH_KEY"  # a key from an orchestrator variable, handed to `subagent.py key` in the child's env
# Agent frontmatter passed on to Claude Code's --agents; model and effort become --model/--effort
AGENT_KEYS = ("description", "tools", "disallowedTools", "skills", "maxTurns", "memory", "omitClaudeMd")
LIST_KEYS = ("tools", "disallowedTools", "skills")
ACTIVE = ("starting", "running")


def die(msg):
    raise SystemExit(f"subagent: {msg}")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def inside(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def load_json(path: Path, default=None):
    for _ in range(20):  # a background run may be replacing the file right now
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if default is not None:
                return default
            raise
        except (json.JSONDecodeError, PermissionError):
            time.sleep(0.05)
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for _ in range(40):
        try:
            return os.replace(tmp, path)
        except PermissionError:  # Windows: a reader has the file open
            time.sleep(0.05)
    os.replace(tmp, path)


def rule_path(path: Path) -> str:
    """Absolute path in a permission rule: C:\\x -> //c/x, /home/x -> //home/x"""
    p = str(path).replace("\\", "/")
    return "//" + p[0].lower() + p[2:] if re.match(r"^[A-Za-z]:/", p) else "/" + p


def git(cwd, *args, check=True):
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and res.returncode:
        die(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res


def claude_bin() -> str:
    found = shutil.which("claude") or die("`claude` (Claude Code CLI) is not on PATH")
    if WIN and found.lower().endswith(".cmd"):  # npm shim: cmd.exe mangles quotes and cuts newlines, so call the exe
        exe = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.exists():
            return str(exe)
    return found


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def transcripts_dir(cwd: str) -> Path:
    """Where Claude Code keeps the transcripts and auto-memory of sessions started in cwd"""
    return CONFIG_DIR / "projects" / slug(cwd)


# ---------- config, auth and settings ----------

def load_config(project: str) -> dict:
    if not NAME.match(project):
        die(f"bad project name: {project}")
    path = HERE / "projects" / f"{project}.json"
    if not path.exists():
        die(f"no project config {path}; copy projects/example.json")
    c = load_json(path)
    c["_name"] = project
    d = c.setdefault("defaults", {})
    for old, new in (("default_model", "model"), ("default_effort", "effort"), ("max_turns", "max_turns"),
                     ("max_budget_usd", "max_budget_usd")):  # the old flat layout
        if old in c:
            d.setdefault(new, c[old])
    if "auth" not in c and "key_file" in c:
        c["auth"] = {"type": "api_key", "key_file": c["key_file"], "key_var": c.get("key_var", "ANTHROPIC_API_KEY")}
    c["_read_dirs"] = [Path(x).expanduser().resolve() for x in c.get("read_dirs", [])]
    return c


def read_secret(file: str, var: str) -> str:
    """VAR=value line from an env-style file, or the whole file when it holds a single bare value"""
    text = Path(file).expanduser().read_text(encoding="utf-8")
    for line in text.splitlines():
        m = re.match(rf"\s*(?:export\s+)?{re.escape(var)}\s*=\s*(.+?)\s*$", line)
        if m:
            return m.group(1).strip().strip("'\"")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if len(lines) == 1 and "=" not in lines[0]:
        return lines[0]
    die(f"{var} not found in {file}")


def secret(auth: dict, file_key: str, env_key: str, var: str, required=True):
    if auth.get(file_key):
        return read_secret(auth[file_key], auth.get(file_key.replace("_file", "_var"), var))
    if auth.get(env_key):
        return os.environ.get(auth[env_key]) or die(f"environment variable {auth[env_key]} is not set")
    if required:
        die(f"auth needs {file_key} or {env_key}")


def auth_of(config: dict) -> tuple:
    auth = config.get("auth") or die("project config has no auth")
    kind = auth.get("type", "api_key")
    if kind not in (*HELPER_AUTH, *THIRD_PARTY, "inherit"):
        die(f"unknown auth type {kind}")
    return auth, kind


def auth_secret(config: dict) -> str:
    """The key or gateway token that `subagent.py key` prints for Claude Code's apiKeyHelper"""
    auth, kind = auth_of(config)
    if kind == "api_key":
        return secret(auth, "key_file", "key_env", "ANTHROPIC_API_KEY")
    if kind == "api_key_env":
        return os.environ.get(auth.get("var", "")) or die(f"environment variable {auth.get('var')} is not set")
    if kind == "gateway":
        return secret(auth, "token_file", "token_env", "ANTHROPIC_AUTH_TOKEN")
    die(f"auth type {kind} has no key for apiKeyHelper")


def secret_from_env(auth: dict, kind: str) -> bool:
    """The helper's secret comes from an orchestrator variable, not a file"""
    return (kind == "api_key_env" or (kind == "api_key" and not auth.get("key_file"))
            or (kind == "gateway" and not auth.get("token_file")))


def auth_values(config: dict) -> dict:
    """The auth's own non-secret variables, for the run settings' env"""
    auth, kind = auth_of(config)
    env = {}
    if kind == "gateway":
        env["ANTHROPIC_BASE_URL"] = auth.get("base_url") or die("gateway auth needs base_url")
    elif kind == "bedrock":
        env["CLAUDE_CODE_USE_BEDROCK"] = "1"  # AWS_* credentials and profile pass through from the environment
        for k, var in (("region", "AWS_REGION"), ("profile", "AWS_PROFILE")):
            if auth.get(k):
                env[var] = auth[k]
    elif kind == "vertex":  # Google credentials pass through from the environment
        env["CLAUDE_CODE_USE_VERTEX"] = "1"
        env["CLOUD_ML_REGION"] = auth.get("region", "global")
        env["ANTHROPIC_VERTEX_PROJECT_ID"] = auth.get("project_id") or die("vertex auth needs project_id")
    elif kind == "foundry":
        env["CLAUDE_CODE_USE_FOUNDRY"] = "1"
        if auth.get("resource"):
            env["ANTHROPIC_FOUNDRY_RESOURCE"] = auth["resource"]
        elif auth.get("base_url"):
            env["ANTHROPIC_FOUNDRY_BASE_URL"] = auth["base_url"]
        else:
            die("foundry auth needs resource or base_url")
    return env


def is_routing(name: str, kind: str) -> bool:
    """An auth or routing variable that the project's own auth replaces; another provider's variables count too"""
    return bool(ROUTING.match(name)) or any(p.match(name) for prov, p in PROVIDER_VARS.items() if prov != kind)


def user_env_names() -> list:
    """Names (never values) of the variables the user's own settings files set"""
    names = []
    for f in ("settings.json", "settings.local.json"):
        try:
            names += list(load_json(CONFIG_DIR / f, {}).get("env") or {})
        except (ValueError, AttributeError):  # an invalid file: Claude Code ignores it as well
            pass
    return names


def settings_env(config: dict, project_env: dict, user_names: list) -> dict:
    """The run settings' env: blanks for the user's auth and routing variables, then the project settings file's env,
    the auth's own values and the project config's `env`. Other user variables are left alone, so they still apply."""
    _, kind = auth_of(config)
    env = {}
    if kind != "inherit":
        env.update({k: "" for k in [*user_names, *ALWAYS_BLANK] if is_routing(k, kind)})
    env.update({k: str(v) for k, v in project_env.items()})
    env.update(auth_values(config))
    env.update({k: str(v) for k, v in (config.get("auth") or {}).get("env", {}).items()})  # plain overrides
    return env


def helper_command(project: str) -> str:
    """`subagent.py key` as a shell command that cmd.exe and sh both run as written"""
    def q(p: str) -> str:
        if not WIN:
            return shlex.quote(p)
        p = p.replace("\\", "/")  # sh would eat backslashes; Windows accepts forward slashes
        return f'"{p}"' if re.search(r"[^\w./:-]", p) else p  # bare when possible: cmd /c without /s mangles quotes
    return f"{q(sys.executable)} -I {q(str(Path(__file__).resolve()))} key --project {project}"


def child_env(config: dict) -> dict:
    """The child process environment. Secrets never go into the run settings file; only Bedrock, Vertex and Foundry
    credentials, and a variable the key helper reads, travel in this environment."""
    auth, kind = auth_of(config)

    def keep(k):
        if k == "CLAUDE_CONFIG_DIR" or kind == "inherit":
            return True
        # Nothing else from a parent harness: its gateway, model pins, tokens or session sockets would leak in
        return not k.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE"))

    # Everything else passes through, unless the project lists it: "NAME" exactly, or "PREFIX*"
    fold = str.upper if WIN else str  # Windows variable names ignore case
    deny = [fold(x) for x in config.get("env_passthrough_deny", [])]

    def denied(k):
        k = fold(k)
        return any(k.startswith(x[:-1]) if x.endswith("*") else k == x for x in deny)

    env = {k: v for k, v in os.environ.items() if keep(k) and not denied(k)}
    if secret_from_env(auth, kind):
        # `subagent.py key` runs as Claude Code's child. The original variable may be one the run settings blank
        # (ANTHROPIC_API_KEY), so the helper gets the value under its own name.
        env[KEY_VAR] = auth_secret(config)
    if kind == "bedrock":
        token = secret(auth, "token_file", "token_env", "AWS_BEARER_TOKEN_BEDROCK", required=False)
        if token:
            env["AWS_BEARER_TOKEN_BEDROCK"] = token
    elif kind == "foundry":
        key = secret(auth, "key_file", "key_env", "ANTHROPIC_FOUNDRY_API_KEY", required=False)
        if key:  # else Microsoft Entra ID through the Azure credential chain
            env["ANTHROPIC_FOUNDRY_API_KEY"] = key
    return env


def resolve_model(config: dict, model: str) -> str:
    if (config.get("auth") or {}).get("type") in THIRD_PARTY:  # Claude Code maps aliases per provider itself
        return config.get("models", {}).get(model, model)
    return {**MODELS, **config.get("models", {})}.get(model, model)


def effective_settings(config: dict, extra_denies: list, user_names=None) -> dict:
    """The run's --settings file: the project settings file, the read_dir and link denies, dontAsk, and the auth.
    Claude Code itself merges it with the user's, the working folder's and the local settings (--setting-sources
    user,project,local); a deny in any of them wins. Never holds a secret: the key comes from apiKeyHelper."""
    project = load_json(HERE / "projects" / f"{config['_name']}.settings.json", {})
    run = {k: v for k, v in project.items() if k not in ("permissions", "env") and not k.startswith("_")}
    perms = {k: v for k, v in project.get("permissions", {}).items() if not k.startswith("_")}
    perms["deny"] = list(dict.fromkeys([*perms.get("deny", []), *extra_denies]))
    perms["defaultMode"] = "dontAsk"
    run["permissions"] = perms
    _, kind = auth_of(config)
    env = settings_env(config, project.get("env") or {}, user_env_names() if user_names is None else user_names)
    if env:
        run["env"] = env
    if kind in HELPER_AUTH:
        run["apiKeyHelper"] = helper_command(config["_name"])
    return run


# ---------- agent definitions ----------

def unquote(v: str) -> str:
    v = v.strip()
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"" else v


def parse_agent(path: Path):
    """Claude Code agent file: YAML frontmatter (flat keys, inline or dash lists, block scalars) and a prompt body"""
    m = re.match(r"^\ufeff?---\s*\n(.*?)\n---\s*(?:\n(.*))?$", path.read_text(encoding="utf-8"), re.S)
    if not m:
        return None
    meta, key, block = {}, None, False
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        kv = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if kv:
            key, val = kv.group(1), kv.group(2).strip()
            block = val in ("|", ">", "|-", ">-", "|+", ">+")
            if block:
                meta[key] = ""
            elif val == "":
                meta[key] = []
            elif val.startswith("[") and val.endswith("]"):
                meta[key] = [unquote(x) for x in val[1:-1].split(",") if x.strip()]
            else:
                v = unquote(val)
                meta[key] = int(v) if v.isdigit() else {"true": True, "false": False}.get(v.lower(), v)
        elif key and block:
            meta[key] = (meta[key] + "\n" + line.strip()).strip()
        elif key and isinstance(meta.get(key), list) and re.match(r"^\s+-\s+", line):
            meta[key].append(unquote(re.sub(r"^\s+-\s+", "", line)))
        elif key:
            meta[key] = None  # a nested mapping (hooks, mcpServers): not supported here
    for k in LIST_KEYS:
        if isinstance(meta.get(k), str):
            meta[k] = [t.strip() for t in meta[k].split(",") if t.strip()]
    meta["prompt"] = (m.group(2) or "").strip()
    meta["_path"] = str(path)
    return meta if meta.get("name") else None


def agent_dirs(config: dict, extra=()) -> list:
    dirs = [Path(x).resolve() / ".claude" / "agents" for x in extra if x]
    dirs += [d / ".claude" / "agents" for d in config.get("_read_dirs", [])]
    return list(dict.fromkeys(dirs + [CONFIG_DIR / "agents"]))


def find_agents(dirs: list) -> dict:
    found = {}
    for d in dirs:  # earlier folders win, as project agents beat user agents in Claude Code
        for f in sorted(d.rglob("*.md")) if d.is_dir() else []:
            a = parse_agent(f)
            if a and a["name"] not in found:
                found[a["name"]] = a
    return found


# ---------- worktrees and links ----------

def check_scratch(root: Path, read_dirs: list):
    if not SCRATCH.match(root.name) or not (root / ".git").is_file():
        die(f"write root must be a scratch git worktree named <repo>-sa-<x>: {root}")
    listing = git(root, "worktree", "list", "--porcelain").stdout
    checkouts = [Path(line[9:]).resolve() for line in listing.splitlines() if line.startswith("worktree ")]
    if root not in checkouts or not any(inside(c, r) for c in checkouts if c != root for r in read_dirs):
        die(f"write root is not a worktree of a repo with a checkout inside read_dirs: {root}")
    if any(inside(root, r) for r in read_dirs):
        die(f"write root is inside read_dirs, where edits are denied: {root}")


def make_worktree(config: dict, repo: str, session: str, base) -> dict:
    top = Path(git(Path(repo).expanduser(), "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if not any(inside(top, r) for r in config["_read_dirs"]):
        die(f"--repo must be inside the project's read_dirs: {top}")
    parent = Path(config.get("worktree_dir") or top.parent).expanduser().resolve()
    path, branch = parent / f"{top.name}-sa-{session}", f"sa-{session}"
    if path.exists():
        die(f"{path} already exists")
    if any(inside(path, r) for r in config["_read_dirs"]):
        die(f"{path} would be inside read_dirs, where edits are denied; set worktree_dir in the project config")
    git(top, "worktree", "add", str(path), "-b", branch, *([base] if base else []))
    base_commit = git(path, "rev-parse", "HEAD").stdout.strip()  # clean checks the branch against it
    return {"path": str(path), "repo": str(top), "branch": branch, "base_commit": base_commit, "created": True,
            "links": []}


def add_links(config: dict, wt: dict):
    """Link the repo's dependency folders into the worktree; wt["links"] grows as each one is made"""
    top, path = Path(wt["repo"]), Path(wt["path"])
    for rel in config.get("links", []):
        src, dst = top / rel, path / rel
        if not src.exists() or os.path.lexists(dst):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if WIN and src.is_dir():  # a junction needs no admin rights or developer mode
            make_junction(src, dst)
        else:
            os.symlink(src, dst, target_is_directory=src.is_dir())
        wt["links"].append(str(dst))


def make_junction(src: Path, dst: Path):
    import _winapi
    if hasattr(_winapi, "CreateJunction"):
        _winapi.CreateJunction(str(src), str(dst))
    else:  # quoted, so & ^ | in a path stay literal for cmd.exe
        subprocess.run(f'cmd /d /c mklink /J "{dst}" "{src}"', check=True, capture_output=True)


def is_link(p: Path) -> bool:
    """A symlink, or a Windows junction (os.path.islink misses junctions, and is_dir fails when the target is gone)"""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def remove_link(link: Path) -> bool:
    """Remove a junction or symlink itself, never what it points to; False when there was nothing to remove"""
    if not os.path.lexists(link):
        return False
    if not is_link(link):
        die(f"{link} is not a link; left in place")
    if WIN and getattr(os.lstat(link), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY:
        os.rmdir(link)  # removes the junction or directory symlink, never the folder it points to
    else:
        os.unlink(link)
    return True


def dirty_paths(porcelain_z: str, skip=()) -> list:
    """Changed paths from `git status --porcelain -z`, minus the dependency links in skip (git lists a symlink to a
    folder as untracked even when the folder's name is git-ignored)"""
    out, entries, i = [], porcelain_z.split("\0"), 0
    while i < len(entries):
        entry, i = entries[i], i + 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if "R" in xy or "C" in xy:
            i += 1  # the original path of a rename or copy follows
        p = path.rstrip("/")
        if not any(p == s or p.startswith(s + "/") for s in skip):
            out.append(path)
    return out


def unlanded_commits(wt: dict) -> int:
    """Commits on the session branch that no other local or remote branch, and not the base, contains"""
    repo, branch = wt["repo"], wt["branch"]
    if git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode:
        return 0
    res = git(repo, "rev-list", "--count", f"refs/heads/{branch}", "--not", f"--exclude={branch}", "--branches",
              "--remotes", *([wt["base_commit"]] if wt.get("base_commit") else []))
    return int(res.stdout.strip() or 0)


# ---------- running ----------

def session_paths(project: str, session: str):
    for kind, value in (("project", project), ("session", session)):
        if not NAME.match(value or ""):
            die(f"bad {kind} name {value}: use letters, digits and dashes")
    d = HERE / "sessions" / project
    d.mkdir(parents=True, exist_ok=True)
    return d, d / f"{session}.json"


def parse_schema(value: str) -> dict:
    """--json-schema as inline JSON, else as a file. Inline first: a long JSON string tried as a path can raise."""
    try:
        schema = json.loads(value)
    except json.JSONDecodeError:
        try:
            schema = json.loads(Path(value).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            die(f"--json-schema is neither inline JSON nor a readable JSON file: {e}")
    if not isinstance(schema, dict):
        die("--json-schema must be a JSON object")
    return schema


def read_inputs(a, config: dict) -> dict:
    """Everything a run needs from outside, checked before anything is created on disk"""
    try:
        prompt = sys.stdin.read() if a.prompt_file == "-" else Path(a.prompt_file).read_text(encoding="utf-8")
    except (OSError, ValueError) as e:
        die(f"cannot read the prompt file {a.prompt_file}: {e}")
    if not prompt.strip():
        die("the prompt is empty")
    schema = parse_schema(a.json_schema) if a.json_schema else None
    # Auth problems (a missing key file or variable, no base_url) end the run now, not after a worktree exists
    if auth_of(config)[1] in HELPER_AUTH:
        auth_secret(config)
    auth_values(config)
    child_env(config)
    return {"prompt": prompt, "schema": schema, "claude": claude_bin()}


def prepare(a, config: dict, meta: dict, sdir: Path, inputs: dict):
    """Write the run's settings, system prompt, agent and prompt files and the claude argument list into meta"""
    s, read_dirs, cwd = meta["name"], config["_read_dirs"], Path(meta["cwd"])
    # read_dirs are read-only, except the one a session works in by default (--cwd), as a built-in subagent would
    locked = [d for d in read_dirs if not (meta.get("mode") == "cwd" and inside(cwd, d))]
    denies = [f"{t}({rule_path(d)}/**)" for d in locked for t in ("Edit", "Write", "NotebookEdit")]
    for link in (meta.get("worktree") or {}).get("links", []):  # writes through a link would reach the real folder
        denies += [f"{t}({rule_path(Path(link))}/**)" for t in ("Edit", "Write", "NotebookEdit")]
    files = {k: sdir / f"{s}.{k}" for k in ("settings.json", "system.md", "agents.json", "prompt.md")}
    save_json(files["settings.json"], effective_settings(config, denies))
    system = config.get("system", "")
    files["system.md"].write_text("\n".join(system) if isinstance(system, list) else system, encoding="utf-8")
    files["prompt.md"].write_text(inputs["prompt"], encoding="utf-8")
    d = config["defaults"]
    args = [inputs["claude"], "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
            "--settings", str(files["settings.json"]), "--setting-sources", "user,project,local",
            "--model", meta["model"], "--effort", meta["effort"]]
    if files["system.md"].read_text(encoding="utf-8").strip():
        args += ["--append-system-prompt-file", str(files["system.md"])]
    if meta.get("agent_def"):
        save_json(files["agents.json"], {meta["agent"]: meta["agent_def"]})
        args += ["--agents", str(files["agents.json"]), "--agent", meta["agent"]]
    elif meta.get("agent"):  # a built-in or plugin agent: Claude Code resolves the name
        args += ["--agent", meta["agent"]]
    # Resume only a session Claude Code has a transcript of: a stopped first run has one, a failed start has none
    started = (transcripts_dir(meta["cwd"]) / f"{meta['session_id']}.jsonl").is_file()
    args += ["--resume" if started else "--session-id", meta["session_id"]]
    for x in read_dirs:
        args += ["--add-dir", str(x)]
    turns = a.max_turns or (meta.get("agent_def") or {}).get("maxTurns") or d.get("max_turns")
    if turns:
        args += ["--max-turns", str(turns)]
    budget = a.max_budget_usd or d.get("max_budget_usd")
    if budget:
        args += ["--max-budget-usd", str(budget)]
    if a.allowed_tools:
        args += ["--allowedTools", *a.allowed_tools]
    if a.disallowed_tools:
        args += ["--disallowedTools", *a.disallowed_tools]
    if inputs["schema"] is not None:
        args += ["--json-schema", json.dumps(inputs["schema"], separators=(",", ":"))]
    meta["pending"] = {"args": args, "prompt_file": str(files["prompt.md"])}


def execute(meta_file: Path, foreground: bool) -> int:
    meta = load_json(meta_file)
    config = load_config(meta["project"])
    pend, sdir, s = meta["pending"], meta_file.parent, meta["name"]
    meta.update(state="running", pid=os.getpid(), pid_start=proc_start(os.getpid()), started=now(),
                progress={"turns": 0})
    save_json(meta_file, meta)
    started, result, last_save = time.time(), None, 0.0
    (sdir / f"{s}.out.json").unlink(missing_ok=True)  # from an earlier run of the session
    with open(sdir / f"{s}.log", "a", encoding="utf-8") as log:
        try:
            proc = subprocess.Popen(pend["args"], cwd=meta["cwd"], env=child_env(config), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=log, text=True, encoding="utf-8", errors="replace")
            # The prompt goes on stdin: argv would need quoting through shims and has length limits
            proc.stdin.write(Path(pend["prompt_file"]).read_text(encoding="utf-8"))
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    log.write(line)
                    continue
                if ev.get("type") == "assistant" and not ev.get("parent_tool_use_id"):
                    meta["progress"]["turns"] += 1
                    tools = [c.get("name") for c in ev.get("message", {}).get("content", []) if c.get("type") == "tool_use"]
                    if tools:
                        meta["progress"]["last_tool"] = tools[-1]
                    if time.time() - last_save > 2:
                        save_json(meta_file, meta)
                        last_save = time.time()
                elif ev.get("type") == "result":
                    result = ev
            proc.wait()
        except (OSError, SystemExit) as e:
            log.write(f"{e}\n")
    meta.pop("pending", None)
    if result is None:
        tail = (sdir / f"{s}.log").read_text(encoding="utf-8", errors="replace")[-1500:]
        meta["runs"].append({"subtype": "no_result", "is_error": True, "duration_ms": int((time.time() - started) * 1000)})
        text = f"[error: claude gave no result] {tail}"
    else:
        meta["runs"].append({k: result.get(k) for k in ("subtype", "is_error", "num_turns", "duration_ms",
                                                       "total_cost_usd")})
        text = result.get("result") or f"[{result.get('subtype')}]"
        if result.get("is_error"):
            text = f"[error: {result.get('subtype')}] {text}"
        if result.get("structured_output") is not None:
            save_json(sdir / f"{s}.out.json", result["structured_output"])
    (sdir / f"{s}.out.md").write_text(text, encoding="utf-8")
    meta.update(state="error" if meta["runs"][-1].get("is_error") else "done", finished=now())
    save_json(meta_file, meta)
    print(summary(meta), file=sys.stderr)
    if foreground:
        print(text)
    return 1 if meta["state"] == "error" else 0


def spawn(meta_file: Path):
    cmd = [sys.executable, "-I", str(Path(__file__).resolve()), "_exec", str(meta_file)]
    log = open(meta_file.with_suffix(".log"), "a", encoding="utf-8")
    kw = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=str(HERE), close_fds=True)
    if WIN:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:  # leave the caller's job object, so the run outlives the shell that started it
            subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            subprocess.Popen(cmd, creationflags=flags, **kw)
    else:
        subprocess.Popen(cmd, start_new_session=True, **kw)


def proc_start(pid):
    """A process's start time as an opaque string, or None when it can't be read. It tells a reused pid apart."""
    try:
        if WIN:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return None
            times = [ctypes.c_ulonglong() for _ in range(4)]  # creation, exit, kernel, user (FILETIMEs)
            ok = k32.GetProcessTimes(h, *map(ctypes.byref, times))
            k32.CloseHandle(h)
            return str(times[0].value) if ok else None
        stat_file = Path(f"/proc/{int(pid)}/stat")
        if stat_file.exists():  # Linux: field 22, start time in clock ticks after boot
            return stat_file.read_text().rsplit(")", 1)[1].split()[19]
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True).stdout
        return out.strip() or None
    except (OSError, ValueError, IndexError):
        return None


def alive(pid, start=None) -> bool:
    """pid is running and, when its recorded start time is known, is still the same process"""
    if not running(pid):
        return False
    return not start or proc_start(pid) in (None, start)


def running(pid) -> bool:
    if not pid:
        return False
    if WIN:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def state_of(meta: dict) -> str:
    st = meta.get("state", "?")
    if st == "starting" and not meta.get("pid"):  # the detached process has not recorded itself yet
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(meta["queued"])).total_seconds()
        return st if age < 60 else "died"
    return "died" if st in ACTIVE and not alive(meta.get("pid"), meta.get("pid_start")) else st


def summary(meta: dict) -> str:
    runs = meta.get("runs", [])
    st = state_of(meta)
    if st in ACTIVE:
        p = meta.get("progress", {})
        secs = (datetime.now(timezone.utc) - datetime.fromisoformat(meta["started"])).total_seconds() if meta.get("started") else 0
        live = f"run {len(runs) + 1}: {p.get('turns', 0)} turns, {secs:.0f}s" + (f", last tool {p['last_tool']}" if p.get("last_tool") else "")
    else:
        live = f"last: {runs[-1].get('subtype')}" if runs else "no runs"
    turns = sum(r.get("num_turns") or 0 for r in runs)
    secs = sum(r.get("duration_ms") or 0 for r in runs) / 1000
    cost = sum(r.get("total_cost_usd") or 0 for r in runs)
    agent = f" agent={meta['agent']}" if meta.get("agent") else ""
    return (f"[{meta['project']}/{meta['name']}] {st} {meta['model']}{agent}: {len(runs)} runs, {turns} turns, "
            f"{secs:.0f}s, ${cost:.3f} ({live})")


# ---------- commands ----------

def cmd_run(a) -> int:
    config = load_config(a.project)
    sdir, meta_file = session_paths(a.project, a.session)
    d = config["defaults"]
    if a.cmd == "run":
        if meta_file.exists():
            die(f"session {a.session} exists; use cont, or clean it first")
        agent_def, base_dir = None, Path(a.cwd or config.get("default_cwd") or os.getcwd()).expanduser().resolve()
        if a.agent:
            found = find_agents(agent_dirs(config, [a.repo, a.write_root, base_dir]))
            if a.agent in found:
                agent_def = found[a.agent]
            else:
                print(f"subagent: no agent file named {a.agent}; passing it to Claude Code as a built-in or plugin agent",
                      file=sys.stderr)
        isolation = a.isolation or (agent_def or {}).get("isolation")
        worktree, cwd = None, None
        if a.write_root:
            cwd, mode = Path(a.write_root).resolve(), "write_root"
            check_scratch(cwd, config["_read_dirs"])
            worktree = {"path": str(cwd), "created": False, "links": []}
        elif isolation == "worktree":
            mode = "worktree"
        elif a.readonly or (config.get("require_isolation") and not a.cwd):
            mode = "readonly"
        elif config.get("require_isolation"):
            die("this project requires isolation: use --isolation worktree, --write-root or --readonly")
        else:  # like Claude Code's built-in subagents: work in place, under the settings' rules
            cwd, mode = (base_dir if base_dir.is_dir() else die(f"no folder {base_dir}")), "cwd"
        inputs = read_inputs(a, config)
        model = a.model or (agent_def or {}).get("model") or d.get("model", "sonnet")
        if model == "inherit":
            model = d.get("model", "sonnet")
        meta = {"name": a.session, "project": a.project, "session_id": str(uuid.uuid4()), "state": "new",
                "cwd": str(cwd) if cwd else None, "model": resolve_model(config, model),
                "effort": a.effort or (agent_def or {}).get("effort") or d.get("effort", "medium"),
                "agent": a.agent, "mode": mode, "worktree": worktree, "created": now(), "runs": []}
        if agent_def:
            meta["agent_def"] = {k: agent_def[k] for k in AGENT_KEYS if agent_def.get(k) is not None}
            meta["agent_def"]["prompt"] = agent_def["prompt"]
            meta["agent_def"].setdefault("description", agent_def["name"])
            skipped = [k for k in agent_def if not k.startswith("_") and k not in
                       (*AGENT_KEYS, "name", "prompt", "model", "effort", "isolation", "color", "background")]
            if skipped:
                print(f"subagent: agent fields not applied: {', '.join(skipped)}", file=sys.stderr)
        # From here on things are created on disk; meta is saved at once, so `clean` can remove them after a failure
        if mode == "worktree":
            meta["worktree"] = make_worktree(config, a.repo or str(base_dir), a.session, a.base)
            meta["cwd"] = meta["worktree"]["path"]
            save_json(meta_file, meta)
            try:
                add_links(config, meta["worktree"])
            finally:
                save_json(meta_file, meta)
        elif mode == "readonly":  # an empty folder: a reader has nothing of value it may change
            cwd = sdir / f"{a.session}.cwd"
            if cwd.exists():
                die(f"{cwd} already exists; remove it first")
            meta["cwd"] = str(cwd)
            save_json(meta_file, meta)
            cwd.mkdir()
    else:
        meta = load_json(meta_file) if meta_file.exists() else die(f"no session {a.session}")
        if state_of(meta) in ACTIVE:
            die(f"session {a.session} is still running; wait for it first")
        inputs = read_inputs(a, config)
        if a.model:
            meta["model"] = resolve_model(config, a.model)
        if a.effort:
            meta["effort"] = a.effort
    prepare(a, config, meta, sdir, inputs)
    meta.update(state="starting", queued=now(), pid=None, pid_start=None)
    save_json(meta_file, meta)
    if not a.background:
        return execute(meta_file, foreground=True)
    spawn(meta_file)  # it records its own pid; writing meta here would race with it
    print(f"[{a.project}/{a.session}] started in the background; answer will be in {sdir / (a.session + '.out.md')}")
    return 0


def all_sessions(project=None):
    if project and not NAME.match(project):
        die(f"bad project name {project}")
    root = HERE / "sessions"
    dirs = [root / project] if project else sorted(p for p in root.glob("*") if p.is_dir())
    for d in dirs:
        for f in sorted(d.glob("*.json")):
            if not f.name.endswith((".settings.json", ".agents.json", ".out.json")):
                yield f


def cmd_status(a) -> int:
    files = [session_paths(a.project, a.session)[1]] if a.session else list(all_sessions(a.project))
    for f in files:
        if not f.exists():
            die(f"no session {a.session}")
        print(summary(load_json(f)))
    if not files:
        print("no sessions")
    return 0


def cmd_wait(a) -> int:
    sdir, meta_file = session_paths(a.project, a.session)
    deadline = time.time() + a.timeout if a.timeout else None
    while True:
        meta = load_json(meta_file)
        st = state_of(meta)
        if st not in ACTIVE:
            print(summary(meta))
            print(sdir / f"{a.session}.out.md")
            return 0 if st == "done" else 1
        if deadline and time.time() > deadline:
            print(summary(meta))
            return 2
        time.sleep(2)


def cmd_stop(a) -> int:
    _, meta_file = session_paths(a.project, a.session)
    meta = load_json(meta_file)
    if state_of(meta) not in ACTIVE:
        print(f"[{a.project}/{a.session}] is not running")
        return 0
    pid = int(meta["pid"])
    if WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:  # only a --background run leads its own process group; a foreground one is in its caller's
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # it ended meanwhile
    meta.update(state="stopped", finished=now())
    meta.pop("pending", None)
    save_json(meta_file, meta)
    print(f"[{a.project}/{a.session}] stopped")
    return 0


def remove_transcripts(meta: dict, log: list):
    """The child's ~/.claude/projects/<slug of its cwd> folder, by exact name. A folder this tool made (--readonly,
    --isolation worktree) is the session's alone, so all of it goes; in a folder of the user's (default mode,
    --write-root, or an old meta without a mode) only this session's transcript goes."""
    if not meta.get("cwd"):
        return log.append("no working folder recorded")
    folder = transcripts_dir(meta["cwd"])
    if not folder.is_dir():
        return log.append(f"no transcripts folder {folder.name}")
    if meta.get("mode", "cwd") in ("readonly", "worktree"):
        shutil.rmtree(folder)
        return log.append(f"transcripts {folder}")
    for item in (folder / f"{meta['session_id']}.jsonl", folder / meta["session_id"]):
        if item.is_dir():
            shutil.rmtree(item)
        elif item.exists():
            item.unlink()
        else:
            continue
        log.append(f"transcript {item}")
    if not any(folder.iterdir()):
        folder.rmdir()


def cmd_clean(a) -> int:
    sdir, meta_file = session_paths(a.project, a.session)
    meta = load_json(meta_file) if meta_file.exists() else die(f"no session {a.session}")
    if state_of(meta) in ACTIVE:
        die(f"session {a.session} is running; stop or wait for it first")
    done, wt = [], meta.get("worktree") or {}
    # Checks first, so a refusal leaves everything in place
    if wt.get("created") and Path(wt["path"]).exists() and not a.force:
        links = [Path(link).relative_to(wt["path"]).as_posix() for link in wt.get("links", [])]
        changes = dirty_paths(git(wt["path"], "status", "--porcelain", "-z").stdout, links)
        if changes:
            die(f"worktree {wt['path']} has changes ({', '.join(changes[:5])}{', ...' if len(changes) > 5 else ''}); "
                "land them first, or pass --force to discard them")
    if wt.get("created") and not a.force and not a.keep_branch:
        n = unlanded_commits(wt)
        if n:
            die(f"branch {wt['branch']} has {n} commit(s) that no other branch or the base contains; merge or push "
                "them, or pass --keep-branch to keep the branch, or --force to delete it (also after a squash or "
                "cherry-pick)")
    for link in wt.get("links", []):
        src = Path(wt["repo"]) / Path(link).relative_to(wt["path"])
        had_src = src.exists()  # a dangling link's target was gone already
        removed = remove_link(Path(link))
        if had_src and not src.exists():
            die(f"{src} is missing after removing the link {link}; stopping")
        if removed:
            done.append(f"link {link}")
    if wt.get("created"):
        path, repo = Path(wt["path"]), wt["repo"]
        if path.exists():
            git(repo, "worktree", "remove", *(["--force"] if a.force else []), str(path))
            done.append(f"worktree {path}")
        git(repo, "worktree", "prune", check=False)  # a worktree deleted by hand still blocks its branch
        if not a.keep_branch and git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{wt['branch']}",
                                     check=False).returncode == 0:
            git(repo, "branch", "-D", wt["branch"])
            done.append(f"branch {wt['branch']}")
    remove_transcripts(meta, done)
    cwd_dir = sdir / f"{a.session}.cwd"
    if cwd_dir.is_dir():
        shutil.rmtree(cwd_dir)  # does not follow links or junctions
        done.append(f"folder {cwd_dir.name}")
    for f in sorted(sdir.glob(f"{a.session}.*")):
        if f.is_file() and f.name[len(a.session) + 1:] in ("json", "settings.json", "system.md", "agents.json",
                                                               "prompt.md", "out.md", "out.json", "log", "json.tmp"):
            f.unlink()
            done.append(f"file {f.name}")
    print("\n".join(f"removed {x}" if not x.startswith("no ") else x for x in done))
    return 0


def cmd_agents(a) -> int:
    config = load_config(a.project) if a.project else {}
    found = find_agents(agent_dirs(config, [a.repo or os.getcwd()]))
    for name, ag in sorted(found.items()):
        tools = ",".join(ag.get("tools") or []) or "all"
        print(f"{name}  model={ag.get('model', 'default')}  tools={tools}  {ag['_path']}\n    {(ag.get('description') or '')[:150]}")
    if not found:
        print("no agent files found (Claude Code's built-in and plugin agents can still be named with --agent)")
    return 0


def cmd_key(a) -> int:
    """Internal: the apiKeyHelper of a run. Prints the key without a newline, and never to a terminal."""
    if sys.stdout.isatty():
        print("subagent: `key` is Claude Code's apiKeyHelper for subagent runs; it won't print a key to a terminal",
              file=sys.stderr)
        return 2
    config = load_config(a.project)
    auth, kind = auth_of(config)
    value = os.environ.get(KEY_VAR) if secret_from_env(auth, kind) else None
    sys.stdout.write(value or auth_secret(config))
    sys.stdout.flush()
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) == 3 and sys.argv[1] == "_exec":  # the detached half of --background
        return execute(Path(sys.argv[2]), foreground=False)
    ap = argparse.ArgumentParser(description="Headless Claude Code subagents")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="{run,cont,status,list,wait,stop,clean,agents}")
    for name in ("run", "cont"):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        p.add_argument("--session", required=True)
        p.add_argument("--prompt-file", required=True, help="brief file, or - for stdin")
        p.add_argument("--model", help="haiku, sonnet, opus, fable or a model ID")
        p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
        p.add_argument("--max-turns", type=int)
        p.add_argument("--max-budget-usd", type=float)
        p.add_argument("--allowed-tools", nargs="+")
        p.add_argument("--disallowed-tools", nargs="+")
        p.add_argument("--json-schema", help="JSON Schema file or inline JSON for structured output")
        p.add_argument("--background", action="store_true")
        if name == "run":
            p.add_argument("--agent")
            p.add_argument("--isolation", choices=["worktree"])
            p.add_argument("--repo")
            p.add_argument("--base")
            p.add_argument("--write-root")
            p.add_argument("--cwd", help="folder to work in (default: the project's default_cwd, else the current one)")
            p.add_argument("--readonly", action="store_true", help="work in an empty per-session folder")
        p.set_defaults(fn=cmd_run, agent=None, isolation=None, repo=None, base=None, write_root=None, cwd=None,
                       readonly=False)
    for name in ("status", "list"):
        p = sub.add_parser(name)
        p.add_argument("--project")
        p.add_argument("--session")
        p.set_defaults(fn=cmd_status)
    for name, fn in (("wait", cmd_wait), ("stop", cmd_stop), ("clean", cmd_clean)):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        p.add_argument("--session", required=True)
        if name == "wait":
            p.add_argument("--timeout", type=float)
        if name == "clean":
            p.add_argument("--keep-branch", action="store_true", help="keep the sa-<session> branch")
            p.add_argument("--force", action="store_true",
                           help="remove a worktree that still has changes, and a branch with commits nothing else has")
        p.set_defaults(fn=fn)
    p = sub.add_parser("agents")
    p.add_argument("--project")
    p.add_argument("--repo")
    p.set_defaults(fn=cmd_agents)
    p = sub.add_parser("key", description=argparse.SUPPRESS)  # internal, left out of the listing above
    p.add_argument("--project", required=True)
    p.set_defaults(fn=cmd_key)
    a = ap.parse_args()
    if a.cmd in ("status", "list") and a.session and not a.project:
        die("--session needs --project")
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
