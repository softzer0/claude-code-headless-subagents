#!/usr/bin/env python3
r"""Headless Claude Code (`claude -p`) subagents for any orchestrating agent. See README.md and SUBAGENTS.md.

  subagent.py run    --project P --session S --prompt-file F [--agent NAME] [--model M] [--effort E]
                     [--max-turns N] [--max-budget-usd X] [--allowed-tools T ...] [--disallowed-tools T ...]
                     [--json-schema FILE|JSON] [--isolation worktree --repo PATH [--base REF] | --write-root PATH]
                     [--permission-mode auto|default|acceptEdits|plan|dontAsk|bypassPermissions]
                     [--ask-parent | --parent-tools] [--ask-timeout SECONDS] [--no-parent-hooks] [--keep-worktree]
                     [--on-done COMMAND] [--mcp-from DIR ...] [--no-mcp-from-repo] [--env KEY=VALUE ...]
                     [--cache-ttl 5m|1h] [--background]
  subagent.py cont   --project P --session S --prompt-file F [--background] [per-run overrides as for run]
  subagent.py status [--project P] [--session S]          subagent.py list [--project P]
  subagent.py wait   --project P --session S [--timeout SECONDS]      (exit 0 done, 1 error, 2 timeout, 3 pending)
  subagent.py answer --project P --session S --id ID --allow|--deny [--message M]
  subagent.py reply  --project P --session S --id ID --text T
  subagent.py messages --project P --session S [--all]
  subagent.py stop   --project P --session S
  subagent.py clean  --project P --session S [--keep-branch] [--force] [--transcripts]
  subagent.py agents [--project P] [--repo PATH]

projects/P.json holds read_dirs, auth, system, defaults, links, models, env_passthrough_deny and cache_ttl;
projects/P.settings.json is a plain Claude Code settings file. Each run writes sessions/P/S.settings.json: the project
file, Edit/Write denies for every read_dir and dependency link, the auth (blanks for the user's auth and routing
variables, the project's own non-secret values, and an apiKeyHelper that runs `subagent.py key`), then the run's cache
TTL variables and its --env values. Claude Code loads the user's, the working folder's
and the local settings itself, as in a normal session. No secret is written to disk or argv.
Where a session may write: by default in its working folder (--cwd), under the settings rules, and the read_dir holding
that folder is writable too; with --isolation worktree or --write-root only in a scratch worktree (<repo>-sa-<x>); with
--readonly only in an empty per-session folder. Every other read_dir is read-only.
With --ask-parent the child gets a small MCP server (`subagent.py mcp`, internal) that sends permission prompts and the
child's questions to sessions/P/S.inbox/, where `answer` and `reply` answer them; `wait` returns 3 while one is pending.
MCP servers tied to another folder (local scope in ~/.claude.json, project scope in .mcp.json) reach the child through
the session's MCP config, an owner-only subagent-mcp-*.json in the user's temp folder: from the repo of a scratch
worktree, mcp_from, --mcp-from, plus the project's mcp_servers. It may hold tokens: only its path is in argv, and it is
removed when the run ends and by clean.
"""
import argparse, json, os, re, secrets, shlex, shutil, signal, stat, subprocess, sys, tempfile, threading, time, uuid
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
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Prompt cache TTL of the child's main conversation. CLAUDE_CODE_PROMPT_CACHE_TTL is the documented variable (it wins
# over the promptCacheTtl setting); the older pair is set as well, for Claude Code versions without it.
CACHE_TTLS = ("5m", "1h")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
CACHE_SPLIT_KEYS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
BIN_VAR = "SUBAGENT_CLAUDE_BIN"  # the Claude Code binary to run; wins over the project's claude_bin
KEY_VAR = "SUBAGENT_AUTH_KEY"  # a key from an orchestrator variable, handed to `subagent.py key` in the child's env
# Agent frontmatter passed on to Claude Code's --agents, which applies hooks and mcpServers to a main-thread agent
# itself; model and effort become --model/--effort, and permissionMode the run's permission mode
AGENT_KEYS = ("description", "tools", "disallowedTools", "skills", "maxTurns", "memory", "omitClaudeMd", "hooks",
              "mcpServers")
LIST_KEYS = ("tools", "disallowedTools", "skills")
MODES = ("auto", "default", "acceptEdits", "plan", "dontAsk", "bypassPermissions")
DEFAULT_MODE = "auto"  # what Claude Code's built-in subagents usually inherit: a classifier decides each call
ACTIVE = ("starting", "running")
# The child's channel to the orchestrator: an MCP server (`subagent.py mcp`) registered with --mcp-config
PARENT_SERVER = "subagent_parent"
PROMPT_TOOL = f"mcp__{PARENT_SERVER}__permission_prompt"
PARENT_TOOLS = (f"mcp__{PARENT_SERVER}__ask_parent", f"mcp__{PARENT_SERVER}__notify_parent")
ASK_TIMEOUT = 1200  # seconds a permission request or question waits for the orchestrator
HOOK_TIMEOUT = 600  # seconds, for a parent hook without its own timeout
PENDING = 3  # wait's exit code while a request or question is pending
PARENT_PROMPT = """\
You run as a subagent of an orchestrating agent (your parent), which reads only your final answer. You can reach it:
- mcp__subagent_parent__ask_parent(question): ask your parent and wait for the answer. Use it only when you are blocked \
on a decision the brief does not settle; an answer can take minutes. If none comes in time, continue with your best \
judgment and say in your final answer what you assumed.
- mcp__subagent_parent__notify_parent(message): send your parent a short note without waiting, for something it \
should know before your final answer (a blocker, a risk, a change of plan). Use it sparingly."""
PERMISSION_PROMPT = """\
Tool calls that no permission rule allows go to your parent for approval. A denial comes with a reason: don't try \
to get the same effect another way; adapt, or report it in your final answer."""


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


def claude_bin(config=None) -> str:
    """The Claude Code binary: SUBAGENT_CLAUDE_BIN, else the project's claude_bin (for example the one an IDE extension
    bundles, so subagents run the same version as your sessions), else `claude` on PATH"""
    chosen = os.environ.get(BIN_VAR) or (config or {}).get("claude_bin")
    if chosen:
        path = Path(chosen).expanduser()
        found = str(path) if path.is_file() else shutil.which(chosen)
        if not found:
            die(f"Claude Code binary not found: {chosen} (from {BIN_VAR if os.environ.get(BIN_VAR) else 'claude_bin'})")
    else:
        found = shutil.which("claude") or die("`claude` (Claude Code CLI) is not on PATH")
    if WIN and found.lower().endswith(".cmd"):  # npm shim: cmd.exe mangles quotes and cuts newlines, so call the exe
        exe = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.exists():
            return str(exe)
    return found


def claude_version(binary: str) -> str:
    """`<bin> --version`, or why it could not be read; it makes no API call"""
    try:
        res = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60, encoding="utf-8",
                             errors="replace", stdin=subprocess.DEVNULL)
        return (res.stdout.strip() or res.stderr.strip() or f"exit {res.returncode}").splitlines()[0]
    except (OSError, subprocess.SubprocessError) as e:
        return f"unknown ({e})"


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


def cache_env(ttl) -> dict:
    """The run settings' env for a prompt cache TTL ("5m" or "1h"); none leaves Claude Code's own default"""
    if not ttl:
        return {}
    if ttl not in CACHE_TTLS:
        die(f"cache_ttl must be one of {', '.join(CACHE_TTLS)}, not {ttl!r}")
    return {"CLAUDE_CODE_PROMPT_CACHE_TTL": ttl, "ENABLE_PROMPT_CACHING_1H": "1" if ttl == "1h" else "",
            "FORCE_PROMPT_CACHING_5M": "1" if ttl == "5m" else ""}


def run_env(pairs, config: dict) -> dict:
    """--env KEY=VALUE pairs. With the project's own auth, its auth and routing variables are refused: the run settings
    blank or set them, and another value would send the run to another account or host."""
    _, kind = auth_of(config)
    env = {}
    for pair in pairs or []:
        name, sep, value = pair.partition("=")
        if not sep or not ENV_NAME.match(name):
            die("--env needs KEY=VALUE, with a variable name as KEY")
        if kind != "inherit" and is_routing(name.upper() if WIN else name, kind):
            die(f"--env {name}: an auth or routing variable, which the project's {kind} auth sets or blanks; "
                f"changing it would break the run's auth. It is allowed only with auth type inherit.")
        env[name] = value
    return env


def settings_env(config: dict, project_env: dict, user_names: list, cache_ttl=None, extra=None) -> dict:
    """The run settings' env: blanks for the user's auth and routing variables, then the project settings file's env,
    the auth's own values, the project config's `env`, the run's cache TTL and its --env. Other user variables are left
    alone, so they still apply."""
    _, kind = auth_of(config)
    env = {}
    if kind != "inherit":
        env.update({k: "" for k in [*user_names, *ALWAYS_BLANK] if is_routing(k, kind)})
    env.update({k: str(v) for k, v in project_env.items()})
    env.update(auth_values(config))
    env.update({k: str(v) for k, v in (config.get("auth") or {}).get("env", {}).items()})  # plain overrides
    env.update(cache_env(cache_ttl))
    env.update(extra or {})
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


def effective_settings(config: dict, extra_denies: list, user_names=None, mode="dontAsk", extra_allows=(),
                       cache_ttl=None, extra_env=None) -> dict:
    """The run's --settings file: the project settings file, the read_dir and link denies, the permission mode
    (dontAsk unless the run asks its parent or the agent sets one), and the auth. Claude Code itself merges it with the
    user's, the working folder's and the local settings (--setting-sources user,project,local); a deny in any of them
    wins. Never holds a secret: the key comes from apiKeyHelper."""
    project = load_json(HERE / "projects" / f"{config['_name']}.settings.json", {})
    run = {k: v for k, v in project.items() if k not in ("permissions", "env") and not k.startswith("_")}
    perms = {k: v for k, v in project.get("permissions", {}).items() if not k.startswith("_")}
    perms["deny"] = list(dict.fromkeys([*perms.get("deny", []), *extra_denies]))
    if extra_allows:
        perms["allow"] = list(dict.fromkeys([*perms.get("allow", []), *extra_allows]))
    perms["defaultMode"] = mode
    run["permissions"] = perms
    _, kind = auth_of(config)
    env = settings_env(config, project.get("env") or {}, user_env_names() if user_names is None else user_names,
                       cache_ttl, extra_env)
    if env:
        run["env"] = env
    if kind in HELPER_AUTH:
        run["apiKeyHelper"] = helper_command(config["_name"])
    return run


def check_mode(mode: str, config: dict, source: str) -> str:
    """A permission mode from the config, a flag or an agent file; "manual" is the CLI's newer name for default"""
    mode = "default" if mode == "manual" else mode
    if mode not in MODES:
        die(f"{source}: unknown permission mode {mode}; use one of {', '.join(MODES)}")
    if mode == "bypassPermissions" and not config.get("allow_bypass"):
        die(f'{source} asks for bypassPermissions; the project config needs "allow_bypass": true for that')
    return mode


# ---------- agent definitions ----------

# A small YAML subset, enough for agent frontmatter: block mappings and lists nested by indentation (spaces), list
# items that are scalars or mappings ("- key: value" with more keys below), flow lists and mappings of scalars
# ([a, "b"], {a: 1}), plain, 'single' and "double" quoted scalars, numbers, true/false, null/~, | and > block scalars,
# and # comments. Not supported: anchors and aliases, tags, multi-line flow collections, multi-line plain scalars,
# tabs for indentation, several documents.
KEY = re.compile(r"""^("[^"]*"|'[^']*'|[^\s#'"\-\[\]{}][^:#]*?|-[^\s:#][^:#]*?)\s*:(?:\s+(.*)|\s*)$""")
BLOCK = re.compile(r"^[|>][+-]?$")


class YamlError(ValueError):
    pass


def strip_comment(v: str) -> str:
    """A value without its trailing # comment; a # inside quotes stays"""
    quote = None
    for i, ch in enumerate(v):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"" and (i == 0 or v[i - 1] in " \t[{,:"):
            quote = ch
        elif ch == "#" and (i == 0 or v[i - 1] in " \t"):
            return v[:i].rstrip()
    return v.strip()


def split_flow(v: str) -> list:
    """The comma-separated items of a flow collection's inside, commas within quotes or brackets kept"""
    items, depth, quote, cur = [], 0, None, ""
    for ch in v:
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            items.append(cur)
            cur = ""
            continue
        cur += ch
    return [x.strip() for x in [*items, cur] if x.strip()]


def scalar(v: str):
    v = v.strip()
    if len(v) > 1 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)  # the usual escapes
        except ValueError:
            return v[1:-1]
    if len(v) > 1 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if v.startswith("[") and v.endswith("]"):
        return [scalar(x) for x in split_flow(v[1:-1])]
    if v.startswith("{") and v.endswith("}"):
        out = {}
        for item in split_flow(v[1:-1]):
            k, _, val = item.partition(":")
            out[unquote(k)] = scalar(val) if val.strip() else None
        return out
    if re.fullmatch(r"[-+]?\d+", v):
        return int(v)
    if re.fullmatch(r"[-+]?(\d+\.\d*|\.\d+)", v):
        return float(v)
    return {"true": True, "false": False, "null": None, "~": None, "": None}.get(v.lower(), v)


def unquote(v: str) -> str:
    v = v.strip()
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"" else v


def parse_yaml(text: str):
    """The YAML subset above as Python values; YamlError for anything outside it"""
    lines = [ln.rstrip() for ln in text.splitlines()]
    for n, ln in enumerate(lines, 1):
        if ln[:len(ln) - len(ln.lstrip())].count("\t"):
            raise YamlError(f"line {n}: tab in indentation")

    def skip(i):  # the next line with content
        while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
            i += 1
        return i

    def indent(i):
        return len(lines[i]) - len(lines[i].lstrip(" "))

    def is_item(i):
        return re.match(r"^\s*-(\s|$)", lines[i]) is not None

    def node(i, min_indent):  # the block starting at line i, if indented at least min_indent
        i = skip(i)
        if i >= len(lines) or indent(i) < min_indent:
            return None, i
        return (seq if is_item(i) else mapping)(i, indent(i))

    def mapping(i, col):
        out = {}
        while (i := skip(i)) < len(lines) and indent(i) == col and not is_item(i):
            m = KEY.match(lines[i][col:])
            if not m:
                raise YamlError(f"line {i + 1}: expected `key: value`: {lines[i].strip()}")
            out[unquote(m.group(1))], i = value(i, col, (m.group(2) or "").strip())
        return out, i

    def seq(i, col):
        out = []
        while (i := skip(i)) < len(lines) and indent(i) == col and is_item(i):
            rest = lines[i][col + 1:]
            sub = col + 1 + len(rest) - len(rest.lstrip())  # the column of the item's content
            rest = rest.strip()
            if not rest:
                item, i = node(i + 1, col + 1)
            elif KEY.match(rest) and not rest.startswith(("[", "{")):
                lines[i] = " " * sub + rest  # "- key: v" opens a mapping whose keys sit at the content's column
                item, i = mapping(i, sub)
            else:
                item, i = scalar(strip_comment(rest)), i + 1
            out.append(item)
        return out, i

    def value(i, col, rest):  # the value after `key:` on line i
        if BLOCK.match(rest.split(" #")[0].strip()):
            return block(i + 1, col, rest.split(" #")[0].strip())
        rest = strip_comment(rest)
        if rest:
            return scalar(rest), i + 1
        j = skip(i + 1)
        if j < len(lines) and (indent(j) > col or (indent(j) == col and is_item(j))):
            return node(j, col)  # a nested block, or a list at the key's own indentation
        return None, i + 1

    def block(i, col, style):  # | keeps line breaks, > folds them; - strips the final break, + keeps all
        body = []
        while i < len(lines) and (not lines[i].strip() or indent(i) > col):
            body.append(lines[i])
            i += 1
        cut = min((len(b) - len(b.lstrip(" ")) for b in body if b.strip()), default=0)
        body = [b[cut:] for b in body]
        trailing = 0
        while body and not body[-1].strip():
            body.pop()
            trailing += 1
        if style[0] == "|":
            text = "\n".join(body)
        else:
            text = ""
            for b in body:
                text += ("\n" if not b.strip() else (" " if text and not text.endswith("\n") else "")) + b.strip()
        end = {"-": "", "+": "\n" * (trailing + 1)}.get(style[1:], "\n")
        return (text + end if text else ""), i

    result, i = node(0, 0)
    if skip(i) < len(lines):
        raise YamlError(f"line {skip(i) + 1}: unexpected indentation or content: {lines[skip(i)].strip()}")
    return result if result is not None else {}


def parse_agent(path: Path):
    """Claude Code agent file: YAML frontmatter (the subset parse_yaml reads) and a prompt body. None when the file is
    not an agent; a warning, and None, when its frontmatter is outside the subset."""
    m = re.match(r"^\ufeff?---\s*\n(.*?)\n---\s*(?:\n(.*))?$", path.read_text(encoding="utf-8"), re.S)
    if not m:
        return None
    try:
        meta = parse_yaml(m.group(1))
    except YamlError as e:
        print(f"subagent: skipping agent file {path}: {e}", file=sys.stderr)
        return None
    if not isinstance(meta, dict):
        return None
    for k in ("description", "name"):  # a block scalar's final line break means nothing here
        if isinstance(meta.get(k), str):
            meta[k] = meta[k].strip()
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


def main_checkout(root: Path):
    """The main checkout of the repo a worktree belongs to: the first entry of `git worktree list`"""
    res = git(root, "worktree", "list", "--porcelain", check=False)
    first = next((line[9:] for line in res.stdout.splitlines() if line.startswith("worktree ")), None)
    return Path(first).resolve() if res.returncode == 0 and first else None


# ---------- MCP servers tied to a folder ----------
# Claude Code keeps "local" scope servers in ~/.claude.json under projects["<abs path>"].mcpServers and "project" scope
# servers in <folder>/.mcp.json; a session gets them only when it starts in that folder. A subagent working elsewhere
# (a scratch worktree, --readonly) gets them through the session's --mcp-config file. Those definitions may hold
# tokens, so that file is owner-only, never printed, and removed when the run ends and by clean.

def claude_json() -> Path:
    """Claude Code's global config: $CLAUDE_CONFIG_DIR/.claude.json when that is set, else ~/.claude.json (a legacy
    .config.json in the config folder wins, as in Claude Code)"""
    legacy = CONFIG_DIR / ".config.json"
    if legacy.is_file():
        return legacy
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def path_key(path) -> str:
    """A folder as Claude Code's projects keys compare: forward slashes, no trailing slash, any case on Windows"""
    p = str(path).replace("\\", "/")
    p = p.rstrip("/") or "/"
    return p.lower() if WIN else p


def project_entries(cj: dict, folder: Path) -> list:
    """The ~/.claude.json project entries of a folder, matched by its absolute and its resolved path. On Windows
    several entries can match (D:/x and d:/x); later ones win when merged."""
    keys = {path_key(os.path.abspath(folder)), path_key(Path(folder).resolve())}
    projects = cj.get("projects") if isinstance(cj.get("projects"), dict) else {}
    return [v for k, v in projects.items() if path_key(k) in keys and isinstance(v, dict)]


def read_json_quiet(path: Path, what: str, notes: list):
    """A JSON object from a file, or {} with a note when it is missing or invalid (never its content)"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        notes.append(f"{what} {path} skipped: not valid JSON ({type(e).__name__})")
        return {}
    return data if isinstance(data, dict) else {}


def server_map(value, what: str, notes: list) -> dict:
    """name -> definition, keeping only object definitions"""
    if not isinstance(value, dict):
        return {}
    bad = [k for k, v in value.items() if not isinstance(v, dict)]
    if bad:
        notes.append(f"{what}: skipped servers that are not objects: {', '.join(bad)}")
    return {k: v for k, v in value.items() if isinstance(v, dict)}


def folder_servers(folder: Path, cj: dict, user_settings: list, notes: list) -> dict:
    """A folder's servers as a session started there gets them: .mcp.json (project scope) that the user approved for
    that folder, then local scope from ~/.claude.json, which wins on a name clash. Approval as Claude Code records it:
    enableAllProjectMcpServers or enabledMcpjsonServers, minus disabledMcpjsonServers, in the user settings, the
    folder's .claude/settings.local.json or its ~/.claude.json entry. A repo's committed .claude/settings.json can't
    approve its own servers here. Servers turned off in that folder (disabledMcpServers) are left out."""
    entries = project_entries(cj, folder)
    sources = [*user_settings, read_json_quiet(folder / ".claude" / "settings.local.json", "settings", notes), *entries]
    enabled, disabled, enable_all, off = set(), set(), False, set()
    for src in sources:
        enable_all = enable_all or src.get("enableAllProjectMcpServers") is True
        for key, into in (("enabledMcpjsonServers", enabled), ("disabledMcpjsonServers", disabled),
                          ("disabledMcpServers", off)):
            if isinstance(src.get(key), list):
                into.update(x for x in src[key] if isinstance(x, str))
    shared = server_map(read_json_quiet(folder / ".mcp.json", ".mcp.json", notes).get("mcpServers"),
                        f"{folder / '.mcp.json'}", notes)
    pending = sorted(n for n in shared if n not in disabled and not (enable_all or n in enabled))
    if pending:
        notes.append(f"{folder / '.mcp.json'}: not approved in that folder, left out: {', '.join(pending)} (approve "
                     "them in a Claude Code session there, or copy them into the project's mcp_servers)")
    servers = {n: v for n, v in shared.items() if n not in disabled and (enable_all or n in enabled)}
    for e in entries:
        servers.update(server_map(e.get("mcpServers"), f"local servers of {folder}", notes))
    return {n: v for n, v in servers.items() if n not in off}


def mcp_folders(a, config: dict, meta: dict) -> list:
    """Folders whose servers a run gets, in order (a later folder wins on a name clash): with --isolation worktree the
    repo, with --write-root the worktree's main checkout (unless --no-mcp-from-repo or "mcp_from_repo": false), then
    the project's mcp_from, then --mcp-from"""
    out = []
    wt = meta.get("worktree") or {}
    if not getattr(a, "no_mcp_from_repo", False) and config.get("mcp_from_repo", True) is not False:
        if meta.get("mode") == "worktree" and wt.get("repo"):
            out.append(Path(wt["repo"]))
        elif meta.get("mode") == "write_root" and Path(meta["cwd"]).is_dir():
            main = main_checkout(Path(meta["cwd"]))
            if main and main != Path(meta["cwd"]).resolve():
                out.append(main)
    out += config_mcp_folders(a, config)
    unique = {}
    for f in out:  # the same folder twice: its last position counts
        unique.pop(path_key(f), None)
        unique[path_key(f)] = f
    return list(unique.values())


def config_mcp_folders(a, config: dict) -> list:
    """mcp_from and --mcp-from as absolute folders; a missing folder stops the run before anything is made"""
    listed = config.get("mcp_from") or []
    if isinstance(listed, str) or not isinstance(listed, list) or not all(isinstance(x, str) for x in listed):
        die("mcp_from in the project config must be a list of folders")
    out = []
    for x in [*listed, *(getattr(a, "mcp_from", None) or [])]:
        p = Path(x).expanduser().resolve()
        if not p.is_dir():
            die(f"MCP folder not found: {x}")
        out.append(p)
    return out


def collect_mcp(folders: list, inline, notes: list) -> dict:
    """The servers of each folder, a later folder winning, then the project's mcp_servers on top"""
    if inline is not None and not isinstance(inline, dict):
        die("mcp_servers in the project config must be a mapping of name to server, as in .mcp.json")
    servers = {}
    if folders:
        cj = read_json_quiet(claude_json(), "Claude Code config", notes)
        user = [read_json_quiet(CONFIG_DIR / n, "settings", notes) for n in ("settings.json", "settings.local.json")]
        for f in folders:
            servers.update(folder_servers(f, cj, user, notes))
    servers.update(server_map(inline, "mcp_servers", notes))
    return servers


MCP_PREFIX = "subagent-mcp-"  # the session MCP config's name in the temp folder


def write_mcp_file(data) -> str:
    """The session's MCP config as a new file in the user's temp folder, made by mkstemp: owner-only (0600 on POSIX;
    on Windows %LOCALAPPDATA%\\Temp, which only the user and administrators can read). Returns its path."""
    fd, path = tempfile.mkstemp(prefix=MCP_PREFIX, suffix=".json", dir=tempfile.gettempdir())
    try:
        os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
    finally:
        os.close(fd)
    return path


def drop_mcp_file(meta: dict, log=None):
    """Remove the session's MCP config (it may hold tokens of folder servers) once the run is over. Only a file this
    tool made: named subagent-mcp-*.json, in the temp folder."""
    path = meta.pop("mcp_file", None)
    if not path:
        return
    f = Path(path)
    if not (f.name.startswith(MCP_PREFIX) and f.suffix == ".json"):
        return report(f"not removing {f}: not a session MCP config", log)
    for _ in range(40):
        try:
            f.unlink(missing_ok=True)
            return
        except PermissionError:  # Windows: still open for a moment
            time.sleep(0.05)
    meta["mcp_file"] = path  # clean tries again
    report(f"could not remove {f}; remove it by hand or with clean", log)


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
    config_mcp_folders(a, config)  # a missing --mcp-from folder ends the run now, too
    if config.get("mcp_servers") is not None and not isinstance(config["mcp_servers"], dict):
        die("mcp_servers in the project config must be a mapping of name to server, as in .mcp.json")
    # Per run, like the other options: cont gets neither the previous run's --env nor its --cache-ttl
    env = run_env(a.env, config)
    ttl = a.cache_ttl or config.get("cache_ttl")
    cache_env(ttl)
    return {"prompt": prompt, "schema": schema, "claude": claude_bin(config), "env": env, "cache_ttl": ttl}


def prepare(a, config: dict, meta: dict, sdir: Path, inputs: dict):
    """Write the run's settings, system prompt, agent and prompt files and the claude argument list into meta"""
    s, read_dirs, cwd = meta["name"], config["_read_dirs"], Path(meta["cwd"])
    # read_dirs are read-only, except the one a session works in by default (--cwd), as a built-in subagent would
    locked = [d for d in read_dirs if not (meta.get("mode") == "cwd" and inside(cwd, d))]
    denies = [f"{t}({rule_path(d)}/**)" for d in locked for t in ("Edit", "Write", "NotebookEdit")]
    for link in (meta.get("worktree") or {}).get("links", []):  # writes through a link would reach the real folder
        denies += [f"{t}({rule_path(Path(link))}/**)" for t in ("Edit", "Write", "NotebookEdit")]
    files = {k: sdir / f"{s}.{k}" for k in ("settings.json", "system.md", "agents.json", "prompt.md")}
    parent = meta["parent"]
    # dontAsk denies whatever no rule allows. Asking the parent needs a mode that asks (default), so the rules still
    # allow and deny first and only the rest goes to the permission prompt tool. An agent's permissionMode is kept
    # otherwise (bypassPermissions only with allow_bypass, checked when the run starts).
    # Which mode: the agent file's, else --permission-mode, else default with --ask-parent, else the project's, else
    # auto. dontAsk with --ask-parent becomes default, since dontAsk never asks.
    mode = meta.get("agent_permission_mode") or a.permission_mode or ("default" if parent["permissions"] else None) \
        or config.get("permission_mode") or DEFAULT_MODE
    mode = check_mode(mode, config, "--permission-mode" if a.permission_mode else "permission_mode")
    if parent["permissions"] and mode == "dontAsk":
        mode = "default"
    meta["permission_mode"] = mode
    meta["cache_ttl"] = inputs["cache_ttl"]  # this run's; None is Claude Code's default
    meta["run_env"] = sorted(inputs["env"])  # names only; the values are in the run settings file
    save_json(files["settings.json"], effective_settings(config, denies, mode=mode,
                                                         extra_allows=PARENT_TOOLS if parent["tools"] else (),
                                                         cache_ttl=inputs["cache_ttl"], extra_env=inputs["env"]))
    system = config.get("system", "")
    system = "\n".join(system) if isinstance(system, list) else system
    if parent["tools"]:
        system = "\n\n".join(x for x in (system, PARENT_PROMPT, PERMISSION_PROMPT if parent["permissions"] else "") if x)
    files["system.md"].write_text(system, encoding="utf-8")
    files["prompt.md"].write_text(inputs["prompt"], encoding="utf-8")
    d = config["defaults"]
    args = [inputs["claude"], "-p", "--output-format", "stream-json", "--verbose"]
    if mode != "default":  # default comes from the run settings' defaultMode (the flag now calls it "manual")
        args += ["--permission-mode", mode]
    args += ["--settings", str(files["settings.json"]), "--setting-sources", "user,project,local",
             "--model", meta["model"], "--effort", meta["effort"]]
    # The session's MCP config: servers tied to other folders (see mcp_folders), and the parent channel. Without
    # --strict-mcp-config, so the user's, plugin and working-folder servers still load; a server given here wins over
    # one of the same name from those, as local scope wins over project and user scope.
    notes, folders = [], mcp_folders(a, config, meta)
    servers = collect_mcp(folders, config.get("mcp_servers"), notes)
    if PARENT_SERVER in servers:
        notes.append(f"a folder server named {PARENT_SERVER} was replaced by this tool's own")
        servers.pop(PARENT_SERVER)
    meta["mcp"] = {"folders": [str(f) for f in folders], "servers": sorted(servers)}  # names only, never definitions
    for n in notes:
        print(f"subagent: {n}", file=sys.stderr)
    if parent["tools"]:  # how to start `subagent.py mcp` for this session
        servers[PARENT_SERVER] = {"type": "stdio", "command": sys.executable,
                                  "args": ["-I", str(Path(__file__).resolve()), "mcp", "--project", meta["project"],
                                           "--session", s, "--timeout", str(parent["timeout"]),
                                           *(["--permissions"] if parent["permissions"] else [])]}
    drop_mcp_file(meta)  # an earlier run's, if it was left
    if servers:  # owner-only, may hold tokens; only its path goes into argv, and meta records it for removal
        meta["mcp_file"] = write_mcp_file({"mcpServers": servers})
        args += ["--mcp-config", meta["mcp_file"]]
    if parent["permissions"]:
        args += ["--permission-prompt-tool", PROMPT_TOOL]
    elif mode not in ("dontAsk", "bypassPermissions"):  # auto, or a mode that asks: what would prompt is denied
        args += ["--permission-prompts", "none"]
    if system.strip():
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


def usage_of(result: dict) -> dict:
    """A result event's token counts, with the 5m/1h split of the cache writes when Claude Code reports it"""
    u = result.get("usage") or {}
    out = {k: u[k] for k in USAGE_KEYS if isinstance(u.get(k), int)}
    split = u.get("cache_creation") or {}
    out.update({k: split[k] for k in CACHE_SPLIT_KEYS if isinstance(split, dict) and isinstance(split.get(k), int)})
    return out


def usage_line(n: int, run: dict) -> str:
    """One run's tokens for `status --session`"""
    u = run.get("usage") or {}
    ttl = f"cache TTL {run['cache_ttl']}" if run.get("cache_ttl") else "default cache TTL"
    if not u:
        return f"    run {n} ({ttl}): no token counts"
    line = (f"    run {n} ({ttl}): {u.get('input_tokens', 0):,} in, {u.get('output_tokens', 0):,} out, "
            f"{u.get('cache_read_input_tokens', 0):,} cache read, {u.get('cache_creation_input_tokens', 0):,} cache write")
    if any(k in u for k in CACHE_SPLIT_KEYS):
        line += f" (5m {u.get('ephemeral_5m_input_tokens', 0):,}, 1h {u.get('ephemeral_1h_input_tokens', 0):,})"
    return line


def execute(meta_file: Path, foreground: bool) -> int:
    meta = load_json(meta_file)
    config = load_config(meta["project"])
    pend, sdir, s = meta["pending"], meta_file.parent, meta["name"]
    meta.update(state="running", pid=os.getpid(), pid_start=proc_start(os.getpid()), started=now(),
                progress={"turns": 0})
    save_json(meta_file, meta)
    started, result, last_save = time.time(), None, 0.0
    (sdir / f"{s}.out.json").unlink(missing_ok=True)  # from an earlier run of the session
    refused = None  # set when Claude Code did not start in the auto mode asked for
    with open(sdir / f"{s}.log", "a", encoding="utf-8") as log:
        log_start = log.tell()
        meta["claude"] = {"bin": pend["args"][0], "version": claude_version(pend["args"][0])}
        log.write(f"[{now()}] run {meta.get('run_id', '')}: {meta['claude']['bin']} ({meta['claude']['version']}), "
                  f"permission mode {meta.get('permission_mode')}\n")
        log.flush()
        save_json(meta_file, meta)
        if meta.get("parent_hooks"):
            run_parent_hooks("SubagentStart", meta, {}, log)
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
                if ev.get("type") == "system" and ev.get("subtype") == "init":
                    got = ev.get("permissionMode")
                    meta["progress"]["permission_mode"] = got
                    if meta.get("permission_mode") == "auto" and got in (*MODES, "manual") and got != "auto":
                        refused = f"Claude Code started this session in {got} mode, not auto"
                        kill_tree(proc.pid)
                        break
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
    with open(sdir / f"{s}.log", "rb") as f:  # this run's part of the log
        f.seek(log_start)
        tail = f.read().decode("utf-8", errors="replace")[-1500:]
    if result is None and meta.get("permission_mode") == "auto" and not refused and re.search(r"auto[ -]mode", tail, re.I):
        refused = "Claude Code refused auto mode at start"
    if refused:
        meta["runs"].append({"subtype": "auto_mode_unavailable", "is_error": True,
                             "duration_ms": int((time.time() - started) * 1000)})
        text = (f"[error: auto_mode_unavailable] {refused} (the account, provider, model or settings may not allow "
                'it). Set "permission_mode": "dontAsk" in the project config, or pass --permission-mode dontAsk, '
                f"to run deny-by-default instead.\n{tail}")
    elif result is None:
        meta["runs"].append({"subtype": "no_result", "is_error": True, "duration_ms": int((time.time() - started) * 1000)})
        text = f"[error: claude gave no result] {tail}"
    else:
        meta["runs"].append({k: result.get(k) for k in ("subtype", "is_error", "num_turns", "duration_ms",
                                                       "total_cost_usd")})
        usage = usage_of(result)
        if usage:
            meta["runs"][-1]["usage"] = usage
        text = result.get("result") or f"[{result.get('subtype')}]"
        if result.get("is_error"):
            text = f"[error: {result.get('subtype')}] {text}"
        if result.get("structured_output") is not None:
            save_json(sdir / f"{s}.out.json", result["structured_output"])
    meta["runs"][-1]["cache_ttl"] = meta.get("cache_ttl")
    (sdir / f"{s}.out.md").write_text(text, encoding="utf-8")
    finalize(meta_file, meta, "error" if meta["runs"][-1].get("is_error") else "done", text)
    print(summary(meta), file=sys.stderr)
    if foreground:
        print(text)
    return 1 if meta["state"] == "error" else 0


# ---------- after a run: requests left over, parent hooks, worktree auto-clean, on_done ----------

def report(msg: str, log=None):
    """A problem that must not stop anything: to stderr, and to the session log when one is open"""
    print(f"subagent: {msg}", file=sys.stderr)
    if log is not None:
        log.write(f"subagent: {msg}\n")
        log.flush()


def git_bash():
    """Git for Windows' bash, which Claude Code runs hook commands with on Windows; None elsewhere or if missing"""
    if not WIN:
        return None
    own = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if own and Path(own).is_file():
        return own
    found = shutil.which("git")
    if found:
        root = Path(found).resolve().parent.parent  # <git>/cmd/git.exe, <git>/bin/git.exe or <git>/mingw64/bin/git.exe
        for cand in (root / "bin" / "bash.exe", root.parent / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
            if cand.is_file():
                return str(cand)
    return None


def run_shell(command: str, **kw):
    """A configured command (hook, on_done) the way Claude Code runs hooks: sh, or Git Bash on Windows (else cmd)"""
    bash = git_bash()
    kw.setdefault("capture_output", True)
    if bash:
        return subprocess.run([bash, "-c", command], text=True, encoding="utf-8", errors="replace", **kw)
    return subprocess.run(command, shell=True, text=True, encoding="utf-8", errors="replace", **kw)


def hook_matches(matcher, value: str) -> bool:
    """Claude Code's matcher rules: none, "" or "*" match all; letters, digits, _ and | are exact names joined by |;
    anything else is a regular expression"""
    if not matcher or matcher == "*":
        return True
    if re.fullmatch(r"[A-Za-z0-9_|]+", matcher):
        return value in matcher.split("|")
    try:
        return re.search(matcher, value) is not None
    except re.error:
        return False


def hook_files(meta: dict) -> list:
    """Settings files whose SubagentStart/SubagentStop hooks fire for this tool's runs: the user's, the project's, and
    with --cwd that folder's"""
    files = [CONFIG_DIR / "settings.json", CONFIG_DIR / "settings.local.json",
             HERE / "projects" / f"{meta['project']}.settings.json"]
    if meta.get("hooks_cwd"):
        files += [Path(meta["hooks_cwd"]) / ".claude" / n for n in ("settings.json", "settings.local.json")]
    return files


def parent_hook_commands(event: str, agent_type: str, files: list) -> list:
    hooks, disabled = [], False
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
        except (OSError, ValueError):
            continue  # an invalid file: Claude Code ignores it too
        if not isinstance(data, dict):
            continue
        disabled = disabled or data.get("disableAllHooks") is True
        for group in (data.get("hooks") or {}).get(event) or []:
            if isinstance(group, dict) and hook_matches(group.get("matcher"), agent_type):
                hooks += [h for h in group.get("hooks") or [] if isinstance(h, dict) and h.get("command")
                          and h.get("type", "command") == "command"]
    unique = {}
    for h in hooks:  # identical commands run once, as in Claude Code
        unique.setdefault(h["command"], h)
    return [] if disabled else list(unique.values())


def run_parent_hooks(event: str, meta: dict, extra: dict, log=None):
    """Run the SubagentStart or SubagentStop command hooks with a payload close to Claude Code's. Outside Claude Code
    there is no parent session, so session_id and transcript_path are the subagent's own. Failures are reported."""
    agent_type = meta.get("agent") or "general-purpose"
    cwd = meta.get("parent_cwd") or str(HERE)
    cwd = cwd if Path(cwd).is_dir() else str(HERE)
    transcript = str(transcripts_dir(meta["cwd"]) / f"{meta['session_id']}.jsonl") if meta.get("cwd") else ""
    payload = {"session_id": meta["session_id"], "transcript_path": transcript, "cwd": cwd,
               "permission_mode": meta.get("permission_mode", "dontAsk"), "hook_event_name": event,
               "agent_id": f"{meta['project']}/{meta['name']}", "agent_type": agent_type, **extra}
    for h in parent_hook_commands(event, agent_type, hook_files(meta)):
        try:
            res = run_shell(h["command"], cwd=cwd, input=json.dumps(payload), timeout=float(h.get("timeout") or HOOK_TIMEOUT),
                            env={**os.environ, "CLAUDE_PROJECT_DIR": cwd})
            if res.returncode:
                report(f"{event} hook `{h['command']}` exited {res.returncode}: {(res.stderr or '').strip()[-500:]}", log)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            report(f"{event} hook `{h['command']}` failed: {e}", log)


def run_on_done(meta: dict, state: str, log=None, **extra):
    """The run's on_done command, with the session in its environment; reported, never fatal"""
    if not meta.get("on_done"):
        return
    sdir = HERE / "sessions" / meta["project"]
    env = {**os.environ, "SUBAGENT_PROJECT": meta["project"], "SUBAGENT_SESSION": meta["name"],
           "SUBAGENT_STATE": state, "SUBAGENT_ANSWER": str(sdir / f"{meta['name']}.out.md"), **extra}
    cwd = meta.get("parent_cwd") if meta.get("parent_cwd") and Path(meta["parent_cwd"]).is_dir() else str(HERE)
    try:
        res = run_shell(meta["on_done"], cwd=cwd, env=env, timeout=120, stdin=subprocess.DEVNULL)
        if res.returncode:
            report(f"on_done `{meta['on_done']}` exited {res.returncode}: {(res.stderr or '').strip()[-500:]}", log)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        report(f"on_done `{meta['on_done']}` failed: {e}", log)


def new_commits(wt: dict) -> int:
    """Commits on the session branch since the worktree was made"""
    if not wt.get("base_commit"):
        return unlanded_commits(wt)
    res = git(wt["repo"], "rev-list", "--count", f"{wt['base_commit']}..refs/heads/{wt['branch']}", check=False)
    return int(res.stdout.strip() or 0) if res.returncode == 0 else 0


def auto_clean(meta: dict, log=None):
    """Remove the worktree this tool made when the run left it unchanged: no changes (links aside) and no new
    commits. Links go first. A changed worktree stays, and meta records why. --keep-worktree skips all of this."""
    wt = meta.get("worktree") or {}
    if not wt.get("created") or meta.get("keep_worktree") or not Path(wt["path"]).is_dir():
        return
    try:
        links = [Path(link).relative_to(wt["path"]).as_posix() for link in wt.get("links", [])]
        res = git(wt["path"], "status", "--porcelain", "-z", check=False)
        if res.returncode:
            return report(f"auto-clean: git status failed in {wt['path']}; worktree kept", log)
        changes, commits = dirty_paths(res.stdout, links), new_commits(wt)
        if changes or commits:
            wt["kept"] = {"changes": len(changes), "commits": commits}
            return
        for link in list(wt.get("links", [])):
            remove_link(Path(link))
            wt["links"].remove(link)
        git(wt["repo"], "worktree", "remove", wt["path"])
        git(wt["repo"], "branch", "-D", wt["branch"], check=False)  # it holds no commit of its own
        wt.pop("kept", None)
        wt["removed"] = now()
    except (OSError, SystemExit) as e:  # die() raises SystemExit
        report(f"auto-clean of {wt['path']} failed: {e}", log)


def run_key(meta: dict):
    return meta.get("run_id") or meta.get("queued")  # metas from before run_id have only queued


def finalize(meta_file: Path, meta: dict, state: str, answer: str = ""):
    """Once per run, after it ended (done, error, stopped or died): close requests nobody answered, fire SubagentStop
    hooks, auto-clean an unchanged worktree, then record the final state, and run on_done for a background run. The
    state is saved only after the worktree step, so whoever sees it sees the worktree's outcome too."""
    drop_mcp_file(meta)  # first, every time: it may hold tokens (meta is saved below, or by the caller)
    if meta.get("finalized") == run_key(meta):
        return
    meta["finalized"] = run_key(meta)
    save_json(meta_file, meta)  # first, so a second caller (status and wait at once) skips
    sdir, s = meta_file.parent, meta["name"]
    with open(sdir / f"{s}.log", "a", encoding="utf-8") as log:
        close_requests(sdir, s, "abandoned")
        if meta.get("parent_hooks"):
            transcript = transcripts_dir(meta["cwd"]) / f"{meta['session_id']}.jsonl" if meta.get("cwd") else ""
            run_parent_hooks("SubagentStop", meta, {"stop_hook_active": False, "agent_transcript_path": str(transcript),
                                                    "last_assistant_message": answer, "subagent_state": state}, log)
        auto_clean(meta, log)
        meta.update(state=state, finished=now())
        save_json(meta_file, meta)
        if meta.get("background"):
            run_on_done(meta, state, log)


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


def kill_tree(pid: int):
    """End a process and the processes it started"""
    if WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    try:  # only a --background run leads its own process group; a foreground one is in its caller's
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # it ended meanwhile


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


# ---------- the child's channel to the orchestrator ----------
# A request (permission or question) is sessions/P/S.inbox/<id>.json; `answer` or `reply` writes <id>.answer.json;
# the MCP server reads it, logs both to S.requests.jsonl and removes them. notify_parent appends to S.messages.jsonl.

def inbox(sdir: Path, s: str) -> Path:
    return sdir / f"{s}.inbox"


def append_jsonl(path: Path, item: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def pending_requests(sdir: Path, s: str) -> list:
    """Requests and questions that wait for an answer, oldest first"""
    d, out = inbox(sdir, s), []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        if f.name.endswith(".answer.json") or (d / f"{f.stem}.answer.json").exists():
            continue
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue  # just answered and removed, or still being written
    return sorted(out, key=lambda r: r.get("created", ""))


def close_requests(sdir: Path, s: str, outcome: str):
    """Log and remove whatever is left in the inbox (the run ended); the inbox folder goes too"""
    d = inbox(sdir, s)
    if not d.is_dir():
        return
    for f in sorted(d.glob("*.json")):
        if not f.name.endswith(".answer.json"):
            try:
                append_jsonl(sdir / f"{s}.requests.jsonl", {**json.loads(f.read_text(encoding="utf-8")),
                                                            "outcome": outcome, "resolved": now()})
            except (OSError, ValueError):
                pass
    shutil.rmtree(d, ignore_errors=True)


def tool_cmd() -> str:
    return f"python -I {Path(__file__).resolve()}"


def describe_request(project: str, s: str, r: dict) -> str:
    where = f"--project {project} --session {s} --id {r['id']}"
    if r.get("kind") == "permission":
        shown = json.dumps(r.get("input"), ensure_ascii=False)
        shown = shown if len(shown) <= 800 else shown[:800] + " ..."
        return (f"[{project}/{s}] permission request {r['id']}: {r.get('tool_name')} {shown}\n"
                f"    answer: {tool_cmd()} answer {where} --allow   (or --deny --message \"why\")")
    return (f"[{project}/{s}] question {r['id']}: {r.get('question')}\n"
            f"    reply:  {tool_cmd()} reply {where} --text \"...\"")


def read_messages(sdir: Path, s: str) -> list:
    f = sdir / f"{s}.messages.jsonl"
    out = []
    for line in f.read_text(encoding="utf-8").splitlines() if f.is_file() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass  # a line still being written
    return out


def take_messages(sdir: Path, s: str, every=False) -> list:
    """Messages not shown yet (all with every=True); they count as shown from now on"""
    msgs, seen = read_messages(sdir, s), seen_count(sdir, s)
    if len(msgs) > seen:
        (sdir / f"{s}.messages.seen").write_text(str(len(msgs)))
    return msgs if every else msgs[seen:]


def format_message(project: str, s: str, m: dict) -> str:
    return f"[{project}/{s}] message {m.get('time', '')}: {m.get('message')}"


def text_result(text: str, error=False) -> dict:
    return {"content": [{"type": "text", "text": text}], **({"isError": True} if error else {})}


def cmd_mcp(a) -> int:
    """Internal: the stdio MCP server of a run with --ask-parent or --parent-tools (JSON-RPC 2.0, one message per
    line). Tools: permission_prompt (Claude Code's --permission-prompt-tool, with --permissions), ask_parent and
    notify_parent. Calls run in threads, so a blocked one does not hold up pings or the other calls."""
    sdir, meta_file = session_paths(a.project, a.session)
    s, timeout = a.session, a.timeout
    sys.stdout.reconfigure(newline="\n")
    lock, cancelled = threading.Lock(), set()

    def send(msg):
        with lock:
            sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    tools = [
        {"name": "ask_parent", "description": "Ask your parent (the orchestrating agent) a question and wait for its "
         "answer. Only when you are blocked on a decision the brief does not settle; it can take minutes. Without an "
         "answer in time you get a note to continue with your best judgment.",
         "inputSchema": {"type": "object", "properties": {"question": {"type": "string", "description":
                         "The question, with the context your parent needs to answer it"}}, "required": ["question"]}},
        {"name": "notify_parent", "description": "Send your parent (the orchestrating agent) a short note without "
         "waiting: a blocker, a risk or a change of plan it should know before your final answer.",
         "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}},
    ]
    if a.permissions:
        tools.append({"name": "permission_prompt", "description": "Internal: Claude Code sends permission prompts "
                      "here for the parent to answer. Do not call it yourself.",
                      "inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"},
                                      "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
                                      "required": ["tool_name", "input"]}})

    def ask(req: dict, rid) -> dict | None:
        """Put a request in the inbox and wait for its answer; None on timeout or cancellation"""
        d = inbox(sdir, s)
        d.mkdir(exist_ok=True)
        req.update(id=f"{req['kind'][0]}-{secrets.token_hex(3)}", created=now(), timeout_s=timeout)
        req_file, ans_file = d / f"{req['id']}.json", d / f"{req['id']}.answer.json"
        save_json(req_file, req)
        try:
            meta = load_json(meta_file, {})
            if meta.get("background"):
                run_on_done(meta, "pending", SUBAGENT_REQUEST=req["id"])
        except (OSError, ValueError):
            pass
        deadline, answer = time.time() + timeout, None
        while time.time() < deadline and str(rid) not in cancelled:
            if ans_file.exists():
                try:
                    answer = json.loads(ans_file.read_text(encoding="utf-8"))
                    break
                except (OSError, ValueError):
                    pass  # being written
            time.sleep(0.5)
        outcome = "answered" if answer else "cancelled" if str(rid) in cancelled else "timeout"
        append_jsonl(sdir / f"{s}.requests.jsonl", {**req, "outcome": outcome, "answer": answer, "resolved": now()})
        for f in (req_file, ans_file):
            f.unlink(missing_ok=True)
        return answer

    def call(name: str, args: dict, rid) -> dict:
        if name == "permission_prompt" and a.permissions:
            answer = ask({"kind": "permission", "tool_name": args.get("tool_name"), "input": args.get("input"),
                          "tool_use_id": args.get("tool_use_id")}, rid)
            if answer and answer.get("behavior") == "allow":
                decision = {"behavior": "allow", "updatedInput": args.get("input") or {}}
            elif answer:
                decision = {"behavior": "deny", "message": answer.get("message") or "Denied by the orchestrator."}
            else:
                decision = {"behavior": "deny", "message": f"No answer from the orchestrator within {timeout:g}s, so "
                            "this was not run."}
            return text_result(json.dumps(decision))
        if name == "ask_parent":
            question = str(args.get("question") or "").strip()
            if not question:
                return text_result("question is empty", error=True)
            answer = ask({"kind": "question", "question": question}, rid)
            if answer:
                return text_result(str(answer.get("text", "")))
            return text_result(f"No answer from the orchestrator within {timeout:g}s. Continue with your best "
                               "judgment, and say in your final answer what you assumed.")
        if name == "notify_parent":
            message = str(args.get("message") or "").strip()
            if not message:
                return text_result("message is empty", error=True)
            append_jsonl(sdir / f"{s}.messages.jsonl", {"time": now(), "message": message})
            return text_result("Sent to the orchestrator.")
        return text_result(f"unknown tool {name}", error=True)

    def handle(rid, params):
        try:
            result = call(params.get("name", ""), params.get("arguments") or {}, rid)
        except Exception as e:  # a broken call must not take the server down
            result = text_result(f"error: {e}", error=True)
        if str(rid) not in cancelled:
            send({"jsonrpc": "2.0", "id": rid, "result": result})

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(msg, dict) or "method" not in msg:
            continue  # a response or a batch: this server sends no requests and takes no batches
        method, rid, params = msg["method"], msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": PARENT_SERVER, "version": "1"}}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
        elif method == "tools/call":
            threading.Thread(target=handle, args=(rid, params), daemon=True).start()
        elif method == "notifications/cancelled":
            cancelled.add(str(params.get("requestId")))
        elif "id" in msg and not method.startswith("notifications/"):
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})
    return 0  # stdin closed: the session ended; a request still waiting is closed by the run's finalize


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
    wt = meta.get("worktree") or {}
    if st not in ACTIVE and wt.get("kept"):
        live += (f"; worktree kept, {wt['kept']['changes']} changed files and {wt['kept']['commits']} new commits: "
                 f"{wt['path']}")
    elif st not in ACTIVE and wt.get("removed"):
        live += "; worktree removed, it was unchanged"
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
            servers = meta["agent_def"].get("mcpServers")
            if isinstance(servers, (str, dict)):  # Claude Code wants a list of names and {name: config} items
                meta["agent_def"]["mcpServers"] = [servers] if isinstance(servers, str) else [{k: v} for k, v in servers.items()]
            if agent_def.get("permissionMode") is not None:
                meta["agent_permission_mode"] = check_mode(str(agent_def["permissionMode"]), config,
                                                           f"agent {a.agent}'s permissionMode")
            skipped = [k for k in agent_def if not k.startswith("_") and k not in
                       (*AGENT_KEYS, "name", "prompt", "model", "effort", "isolation", "color", "background",
                        "permissionMode")]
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
        wt = meta.get("worktree") or {}
        if wt.get("removed"):  # auto-cleaned after an earlier run: the same path and branch again, from the base
            git(wt["repo"], "worktree", "prune", check=False)
            kept_branch = git(wt["repo"], "rev-parse", "--verify", "--quiet", f"refs/heads/{wt['branch']}",
                              check=False).returncode == 0  # its deletion failed earlier
            git(wt["repo"], "worktree", "add", wt["path"],
                *([wt["branch"]] if kept_branch else ["-b", wt["branch"], wt["base_commit"]]))
            wt.pop("removed")
            wt["links"] = []
            save_json(meta_file, meta)
            try:
                add_links(config, wt)
            finally:
                save_json(meta_file, meta)
    # Per-run choices; the project config gives the defaults
    meta["parent"] = {"permissions": bool(a.ask_parent or config.get("ask_parent")),
                      "timeout": a.ask_timeout or config.get("ask_timeout") or ASK_TIMEOUT}
    meta["parent"]["tools"] = bool(meta["parent"]["permissions"] or a.parent_tools or config.get("parent_tools"))
    meta["parent_hooks"] = not a.no_parent_hooks and config.get("parent_hooks", True) is not False
    meta["keep_worktree"] = bool(a.keep_worktree or config.get("keep_worktree"))
    meta["on_done"] = a.on_done or config.get("on_done")
    meta["background"] = bool(a.background)
    meta["parent_cwd"] = os.getcwd()
    if a.cmd == "run" and a.cwd:
        meta["hooks_cwd"] = str(Path(a.cwd).expanduser().resolve())
    (meta.get("worktree") or {}).pop("kept", None)
    prepare(a, config, meta, sdir, inputs)
    meta.update(state="starting", queued=now(), run_id=uuid.uuid4().hex[:12], pid=None, pid_start=None)
    save_json(meta_file, meta)
    if meta["parent"]["tools"] and not a.background:
        print("subagent: in the foreground nobody can answer while this command blocks, unless the orchestrator "
              "can run `answer`/`reply` alongside it; requests time out after "
              f"{meta['parent']['timeout']:g}s (use --background and wait)", file=sys.stderr)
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
            if not f.name.endswith((".settings.json", ".agents.json", ".out.json", ".mcp.json")):
                yield f


def load_session(meta_file: Path) -> dict:
    """A session's meta; a run whose process is gone gets its after-run steps now (once)"""
    meta = load_json(meta_file)
    if state_of(meta) == "died" and meta.get("run_id") and meta.get("finalized") != meta["run_id"]:
        finalize(meta_file, meta, "died")
    return meta


def cmd_status(a) -> int:
    files = [session_paths(a.project, a.session)[1]] if a.session else list(all_sessions(a.project))
    for f in files:
        if not f.exists():
            die(f"no session {a.session}")
        meta = load_session(f)
        print(summary(meta))
        if a.session and meta.get("claude"):  # the last run's binary, as the run log records it for every run
            print(f"    claude: {meta['claude']['bin']} ({meta['claude']['version']}), permission mode "
                  f"{meta.get('permission_mode')}")
        if a.session and (meta.get("mcp") or {}).get("servers"):  # names only; the definitions are never shown
            print(f"    MCP servers from folders: {', '.join(meta['mcp']['servers'])}")
        if a.session:
            for n, run in enumerate(meta.get("runs", []), 1):
                print(usage_line(n, run))
            if meta.get("run_env"):  # names only
                print(f"    --env of the last run: {', '.join(meta['run_env'])}")
        sdir, s = f.parent, meta["name"]
        for r in pending_requests(sdir, s) if state_of(meta) in ACTIVE else []:
            print(describe_request(meta["project"], s, r))
        msgs = read_messages(sdir, s)
        if msgs:
            unread = max(0, len(msgs) - seen_count(sdir, s))
            print(f"    {len(msgs)} messages ({unread} unread; `messages` shows them), last: {msgs[-1].get('message')}")
    if not files:
        print("no sessions")
    return 0


def seen_count(sdir: Path, s: str) -> int:
    try:
        return int((sdir / f"{s}.messages.seen").read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def cmd_wait(a) -> int:
    """Blocks until the session ends (0 done, 1 error, stopped or died), the timeout passes (2) or a permission request
    or question waits for the orchestrator (3, printed with the command that answers it). New messages are printed."""
    sdir, meta_file = session_paths(a.project, a.session)
    deadline = time.time() + a.timeout if a.timeout else None
    while True:
        meta = load_session(meta_file)
        st = state_of(meta)
        for m in take_messages(sdir, a.session):
            print(format_message(a.project, a.session, m), flush=True)
        if st not in ACTIVE:
            print(summary(meta))
            print(sdir / f"{a.session}.out.md")
            return 0 if st == "done" else 1
        pending = pending_requests(sdir, a.session)
        if pending:
            print(summary(meta))
            for r in pending:
                print(describe_request(a.project, a.session, r))
            return PENDING
        if deadline and time.time() > deadline:
            print(summary(meta))
            return 2
        time.sleep(1)


def cmd_answer(a) -> int:
    """answer (a permission request) and reply (a question): write the answer file the MCP server waits for"""
    sdir, meta_file = session_paths(a.project, a.session)
    if not NAME.match(a.id):
        die(f"bad request id {a.id}")
    d = inbox(sdir, a.session)
    req_file, ans_file = d / f"{a.id}.json", d / f"{a.id}.answer.json"
    if not req_file.is_file():
        die(f"no pending request {a.id} in {a.project}/{a.session}: answered, timed out, or the run ended")
    if ans_file.exists():
        die(f"{a.id} is answered already")
    req = load_json(req_file)
    if a.cmd == "answer":
        if req.get("kind") != "permission":
            die(f"{a.id} is a question; use reply")
        answer = {"behavior": "allow"} if a.allow else {"behavior": "deny", "message": a.message or "Denied by the orchestrator."}
    else:
        if req.get("kind") != "question":
            die(f"{a.id} is a permission request; use answer")
        text = sys.stdin.read() if a.text == "-" else a.text
        if not text.strip():
            die("the reply is empty")
        answer = {"text": text}
    save_json(ans_file, {**answer, "answered": now()})
    print(f"[{a.project}/{a.session}] {a.id}: {answer.get('behavior', 'replied')}")
    return 0


def cmd_messages(a) -> int:
    sdir, meta_file = session_paths(a.project, a.session)
    if not meta_file.exists():
        die(f"no session {a.session}")
    msgs = take_messages(sdir, a.session, every=a.all)
    for m in msgs:
        print(format_message(a.project, a.session, m))
    if not msgs:
        print("no messages" if a.all else "no new messages")
    return 0


def cmd_stop(a) -> int:
    _, meta_file = session_paths(a.project, a.session)
    meta = load_json(meta_file)
    if state_of(meta) not in ACTIVE:
        print(f"[{a.project}/{a.session}] is not running")
        return 0
    kill_tree(int(meta["pid"]))
    meta.update(state="stopped", finished=now())
    meta.pop("pending", None)
    save_json(meta_file, meta)
    finalize(meta_file, meta, "stopped")
    print(f"[{a.project}/{a.session}] stopped")
    if (meta.get("worktree") or {}).get("kept") or (meta.get("worktree") or {}).get("removed"):
        print(summary(meta))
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
    if a.transcripts:
        remove_transcripts(meta, done)
    elif meta.get("cwd"):
        done.append(f"no: kept the child's transcripts in {transcripts_dir(meta['cwd'])} (clean --transcripts removes them)")
    mcp_file = meta.get("mcp_file")
    if mcp_file and Path(mcp_file).exists():  # left by a run that ended without its after-run steps
        drop_mcp_file(meta)
        done.append(f"MCP config {mcp_file}")
    for folder in (sdir / f"{a.session}.cwd", inbox(sdir, a.session)):
        if folder.is_dir():
            shutil.rmtree(folder)  # does not follow links or junctions
            done.append(f"folder {folder.name}")
    for f in sorted(sdir.glob(f"{a.session}.*")):
        if f.is_file() and f.name[len(a.session) + 1:] in ("json", "settings.json", "system.md", "agents.json",
                                                               "prompt.md", "out.md", "out.json", "log", "json.tmp",
                                                               "mcp.json", "messages.jsonl",
                                                               "messages.seen", "requests.jsonl"):
            f.unlink()
            done.append(f"file {f.name}")
    print("\n".join(x.removeprefix("no: ") if x.startswith("no") else f"removed {x}" for x in done))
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
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) == 3 and sys.argv[1] == "_exec":  # the detached half of --background
        return execute(Path(sys.argv[2]), foreground=False)
    ap = argparse.ArgumentParser(description="Headless Claude Code subagents")
    sub = ap.add_subparsers(dest="cmd", required=True,
                            metavar="{run,cont,status,list,wait,answer,reply,messages,stop,clean,agents}")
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
        p.add_argument("--permission-mode", choices=[*MODES, "manual"],
                       help=f"default: the agent file's permissionMode, else the project's permission_mode, else "
                            f"{DEFAULT_MODE}; bypassPermissions needs allow_bypass")
        p.add_argument("--ask-parent", action="store_true",
                       help="send permission prompts to the orchestrator (answer), and give the child ask_parent and "
                            "notify_parent; default: the project's ask_parent, else deny what no rule allows")
        p.add_argument("--parent-tools", action="store_true",
                       help="only give the child ask_parent and notify_parent (permission prompts stay denied)")
        p.add_argument("--ask-timeout", type=float, metavar="SECONDS",
                       help=f"how long a request or question waits for an answer (default {ASK_TIMEOUT})")
        p.add_argument("--no-parent-hooks", action="store_true",
                       help="don't run the SubagentStart/SubagentStop hooks of the settings files")
        p.add_argument("--keep-worktree", action="store_true",
                       help="keep a worktree this tool made even when the run left it unchanged")
        p.add_argument("--on-done", metavar="COMMAND",
                       help="shell command run when a background run ends or waits for an answer")
        p.add_argument("--mcp-from", action="append", metavar="DIR",
                       help="also give the child the local- and project-scope MCP servers of this folder (repeatable)")
        p.add_argument("--no-mcp-from-repo", action="store_true",
                       help="don't add the MCP servers of --repo's folder (worktree) or of the main checkout "
                            "(--write-root)")
        p.add_argument("--env", action="append", metavar="KEY=VALUE",
                       help="a variable in this run's settings env, over every other source (repeatable); non-secret "
                            "values only, they are written to the session's settings file. Not kept for cont")
        p.add_argument("--cache-ttl", choices=CACHE_TTLS,
                       help="prompt cache TTL of the child's conversation; default: the project's cache_ttl, else "
                            "Claude Code's own")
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
            p.add_argument("--transcripts", action="store_true",
                           help="also remove the child's transcripts (kept by default, as Claude Code keeps them)")
            p.add_argument("--force", action="store_true",
                           help="remove a worktree that still has changes, and a branch with commits nothing else has")
        p.set_defaults(fn=fn)
    for name in ("answer", "reply"):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        p.add_argument("--session", required=True)
        p.add_argument("--id", required=True, help="the request's id, as status and wait print it")
        if name == "answer":
            g = p.add_mutually_exclusive_group(required=True)
            g.add_argument("--allow", action="store_true")
            g.add_argument("--deny", action="store_true")
            p.add_argument("--message", help="the reason the child gets with a deny")
        else:
            p.add_argument("--text", required=True, help="the answer, or - for stdin")
        p.set_defaults(fn=cmd_answer)
    p = sub.add_parser("messages")
    p.add_argument("--project", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--all", action="store_true", help="all messages, not only the new ones")
    p.set_defaults(fn=cmd_messages)
    p = sub.add_parser("mcp", description=argparse.SUPPRESS)  # internal: the child's channel to the orchestrator
    p.add_argument("--project", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--timeout", type=float, default=ASK_TIMEOUT)
    p.add_argument("--permissions", action="store_true")
    p.set_defaults(fn=cmd_mcp)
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
