r"""Named, sandboxed headless Claude Code (`claude -p`) subagents. Read SUBAGENTS.md first.

  python -I subagent.py run  --project NAME --session S --prompt-file F [--model haiku|sonnet|opus] [--effort E]
                             [--write-root <repo>-sa-<x>]
  python -I subagent.py cont --project NAME --session S --prompt-file F

projects/NAME.json holds read_dirs, key_file, the system prompt addition and defaults; projects/NAME.settings.json is a plain
Claude Code settings file (permissions). Each run writes sessions/NAME/S.settings.json: the user's plugins, marketplaces and
hooks plus their allow/deny rules, merged with the project file, plus Edit/Write denies for every read_dir; never the user's
`env` (it would bring back their auth). Hooks, plugins, MCP servers and auto-memory load as in a normal session.
This script only adds what `claude -p` leaves to you:
- the API key from key_file goes to the child process only (never printed or stored);
- a session works in a folder it may write: the scratch worktree (checked to be a <repo>-sa-<x> git worktree) or an empty
  per-session folder, with read_dirs added read-only, so the settings' Edit(./**) can never reach a real checkout;
- session names map to Claude session ids for `cont`; the final answer goes to sessions/NAME/S.out.md, cost and turns to S.json.
"""
import argparse, json, os, re, shutil, subprocess, sys, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRATCH_NAME = re.compile(r"^[^\\/]+-sa-[a-z0-9-]+$", re.I)
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}


def inside(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def check_scratch(root: Path, read_dirs: list[Path]):
    if not SCRATCH_NAME.match(root.name) or not (root / ".git").is_file():
        raise SystemExit(f"write root must be a scratch git worktree named <repo>-sa-<x>: {root}")
    listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
    checkouts = [Path(line[9:]).resolve() for line in listing.splitlines() if line.startswith("worktree ")]
    if root not in checkouts or not any(inside(c, r) for c in checkouts if c != root for r in read_dirs):
        raise SystemExit(f"write root is not a worktree of a repo with a checkout inside read_dirs: {root}")


USER_SETTINGS = Path.home() / ".claude" / "settings.json"
# Taken from the user's settings, so subagents get the same plugins, hooks and permission rules as ordinary ones. Never `env`
# (a parent's gateway URL, auth token and model names would replace the project's key) or other keys.
USER_KEYS = ("enabledPlugins", "extraKnownMarketplaces", "hooks")


def posix(path: Path) -> str:
    """Claude Code permission rules write an absolute Windows path as //d/dir"""
    p = str(path).replace("\\", "/")
    return "//" + p[0].lower() + p[2:] if re.match(r"^[A-Za-z]:/", p) else "/" + p


def effective_settings(project_settings: Path, read_dirs: list[Path]) -> dict:
    """The project's settings plus the user's permissions, plugins and hooks; the project's denies and the real checkouts'
    edit denies always apply (a deny beats any allow)"""
    project = json.loads(project_settings.read_text(encoding="utf-8"))
    user = json.loads(USER_SETTINGS.read_text(encoding="utf-8")) if USER_SETTINGS.exists() else {}
    merged = {k: user[k] for k in USER_KEYS if k in user}
    merged.update({k: v for k, v in project.items() if k != "permissions"})
    perms, user_perms = project.get("permissions", {}), user.get("permissions", {})
    allow = user_perms.get("allow", []) + perms.get("allow", [])
    deny = user_perms.get("deny", []) + perms.get("deny", [])
    deny += [f"{tool}({posix(d)}/**)" for d in read_dirs for tool in ("Edit", "Write", "NotebookEdit")]
    merged["permissions"] = {"allow": list(dict.fromkeys(allow)), "deny": list(dict.fromkeys(deny)), "defaultMode": "dontAsk"}
    return merged


def child_env(config: dict) -> dict:
    # Nothing from a parent harness: its gateway URL, model mappings, auth tokens or session sockets would leak into the child
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE"))}
    key_file, var = Path(config["key_file"]), config.get("key_var", "ANTHROPIC_API_KEY")
    for line in key_file.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"\s*(?:export\s+)?{re.escape(var)}\s*=\s*(.+?)\s*$", line)
        if m:
            env["ANTHROPIC_API_KEY"] = m.group(1).strip().strip("'\"")
            return env
    raise SystemExit(f"{var} not found in {key_file}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "cont"])
    ap.add_argument("--project", required=True)
    ap.add_argument("--session", required=True)
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--write-root")
    a = ap.parse_args()
    config = json.loads((HERE / "projects" / f"{a.project}.json").read_text(encoding="utf-8"))
    settings = HERE / "projects" / f"{a.project}.settings.json"
    read_dirs = [Path(d).resolve() for d in config["read_dirs"]]
    sessions = HERE / "sessions" / a.project
    sessions.mkdir(parents=True, exist_ok=True)
    meta_file = sessions / f"{a.session}.json"
    if a.cmd == "run":
        if meta_file.exists():
            raise SystemExit(f"session {a.session} exists; use cont")
        if a.write_root:
            cwd = Path(a.write_root).resolve()
            check_scratch(cwd, read_dirs)
        else:
            cwd = sessions / f"{a.session}.cwd"  # empty, so the read-only session has nothing it may change
            cwd.mkdir()
        model = a.model or config.get("default_model", "haiku")
        session = {"session_id": str(uuid.uuid4()), "cwd": str(cwd), "model": {**MODELS, **config.get("models", {})}.get(model, model),
                   "effort": a.effort or config.get("default_effort", "medium"), "runs": []}
    else:
        session = json.loads(meta_file.read_text(encoding="utf-8"))
    # Regenerated on every run, so changes to the user's or the project's settings apply to cont too; holds no secrets
    run_settings = sessions / f"{a.session}.settings.json"
    run_settings.write_text(json.dumps(effective_settings(settings, read_dirs), indent=2), encoding="utf-8")
    args = [shutil.which("claude") or "claude", "-p", "--output-format", "json",
            "--permission-mode", "dontAsk", "--settings", str(run_settings), "--setting-sources", "project,local",
            "--model", session["model"], "--effort", session["effort"], "--append-system-prompt", config.get("system", ""),
            "--resume" if session["runs"] else "--session-id", session["session_id"]]
    for d in config["read_dirs"]:
        args += ["--add-dir", d]
    if config.get("max_turns"):
        args += ["--max-turns", str(config["max_turns"])]
    if config.get("max_budget_usd"):
        args += ["--max-budget-usd", str(config["max_budget_usd"])]
    # The prompt goes on stdin: on Windows `claude` is a .cmd shim, which cuts a multi-line argument at its first newline
    prompt = Path(a.prompt_file).read_text(encoding="utf-8")
    res = subprocess.run(args, input=prompt, cwd=session["cwd"], env=child_env(config), capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError:
        raise SystemExit(f"claude exited {res.returncode} without a JSON result: {(res.stdout + res.stderr)[-2000:]}")
    session["runs"].append({k: out.get(k) for k in ("subtype", "is_error", "num_turns", "duration_ms", "total_cost_usd")})
    meta_file.write_text(json.dumps(session, indent=2), encoding="utf-8")
    text = out.get("result") or f"[{out.get('subtype')}]"
    if out.get("is_error"):
        text = f"[error: {out.get('subtype')}] {text}"
    (sessions / f"{a.session}.out.md").write_text(text, encoding="utf-8")
    print(f"[{a.session}] {session['model']} {out.get('subtype')}: {out.get('num_turns')} turns, "
          f"{(out.get('duration_ms') or 0) / 1000:.0f}s, ${out.get('total_cost_usd') or 0:.3f}", file=sys.stderr)
    print(text)


if __name__ == "__main__":
    main()
