# claude-code-headless-subagents

`subagent.py` starts [Claude Code](https://code.claude.com/docs) in headless mode (`claude -p`) as a named subagent, from any orchestrating agent: Claude Code itself, Codex, Antigravity, Gemini CLI, or a plain shell script. Each subagent is a full Claude Code session with the same setup as a normal session of yours: your user `CLAUDE.md`, skills, agents, MCP servers, plugins, hooks, permissions and `env`, plus the working folder's own settings. On top come a settings file you control and the account you choose to bill.

It is one dependency-free Python file. It aims to give you what Claude Code's built-in Agent-tool subagents give you, outside Claude Code too.

## Why

- **Token isolation.** A subagent's file reads, searches and tool loops stay in its own session. The orchestrator reads only the final answer, usually a few KB. Long tasks no longer fill the main context.
- **Any harness.** The orchestrator only needs to run a shell command and read a file. It can be a different model or product.
- **Billing you choose.** Subagents can bill an Anthropic API key, an LLM gateway, Amazon Bedrock, Google Vertex AI or Microsoft Foundry, separately from the orchestrator's own login.
- **Guard rails.** Permission rules are generated for every run: deny-by-default, read-only folders, git writes denied, optional scratch worktrees.

## Requirements

- Claude Code CLI (`claude`) on `PATH`, recent enough for `--agents <file>` with `-p` (v2.1.281 or later). Tested with 2.1.316.
- Python 3.10 or later. No packages.
- git, for worktree isolation.
- Tested on Windows. macOS and Linux are untested; the code has paths for them, but expect rough edges.

## Install

```
git clone https://github.com/softzer0/claude-code-headless-subagents.git subagents
cd subagents
cp projects/example.json projects/myproject.json
cp projects/example.settings.json projects/myproject.settings.json
```

Edit both files (see [Configuration](#configuration)). Put the API key in a file outside the repository, such as `~/keys/anthropic.env` with the line `ANTHROPIC_API_KEY=sk-ant-...`. Everything in `projects/` except the `example.*` files is git-ignored, and so is `sessions/`.

## Using it from your agent

[SUBAGENTS.md](SUBAGENTS.md) is the file your orchestrating agent reads. It covers the commands, how to brief a subagent, model choice, the rules and the cleanup steps. To use it:

- point your agent's session at it ("follow /path/to/subagents/SUBAGENTS.md for this session"), or
- add one line to your `CLAUDE.md`, `AGENTS.md` or `GEMINI.md`, for example: `Delegate reading, building and reviewing to subagents as described in /path/to/subagents/SUBAGENTS.md (project: myproject).`

Then the agent writes briefs to files and runs the commands below.

## Quick start

```
# a reader: an empty folder of its own, read_dirs readable
python -I subagent.py run --project myproject --session find-auth --readonly --model haiku --prompt-file brief.md

# a builder in a scratch git worktree <repo>-sa-fix-login on branch sa-fix-login, in the background
python -I subagent.py run --project myproject --session fix-login --isolation worktree --repo /path/to/repo \
    --model opus --effort high --prompt-file brief.md --background
python -I subagent.py status --project myproject
python -I subagent.py wait --project myproject --session fix-login --timeout 1800   # prints the answer file path

# a follow-up in the same Claude session, with its full history
python -I subagent.py cont --project myproject --session fix-login --prompt-file follow-up.md

# a defined agent: the file with `name: reviewer` under a .claude/agents/ folder or ~/.claude/agents/
python -I subagent.py run --project myproject --session review-1 --agent reviewer --readonly --prompt-file review.md
python -I subagent.py agents --project myproject

# after landing the diff: remove the link, worktree, branch, session files and the child's transcripts
python -I subagent.py clean --project myproject --session fix-login
```

The answer is printed (foreground) and always saved to `sessions/<project>/<session>.out.md`. With `--json-schema`, the structured output is also saved to `<session>.out.json`. A summary line with state, model, turns, time and cost goes to stderr.

## Commands

| Command | What it does |
|:--|:--|
| `run` | Starts a new session. Options: `--prompt-file F` (or `-` for stdin), `--agent NAME`, `--model`, `--effort`, `--max-turns`, `--max-budget-usd`, `--allowed-tools`, `--disallowed-tools`, `--json-schema FILE\|JSON`, `--background`, and one working-folder choice (below). |
| `cont` | Sends a follow-up to an existing session (`claude --resume`). Takes the same per-run options, except the working-folder and agent ones. |
| `status`, `list` | One line per session: state (`new` if it failed before starting, `starting`, `running`, `done`, `error`, `stopped`, `died`), model, agent, runs, turns, time, cost; for a running session, the live turn count and last tool. |
| `wait` | Blocks until the session finishes, then prints its summary and the answer path. Exit code 0 done, 1 error, 2 timeout. |
| `stop` | Kills a running session and its process tree. |
| `clean` | Removes dependency links (the link only), the worktree this tool made, its `sa-<session>` branch (unless `--keep-branch`), the session files and the child's transcripts. It refuses, and changes nothing, when the worktree has changes (dependency links don't count) or the branch has commits that no other local or remote branch, and not the base, contains. `--keep-branch` keeps the branch; `--force` discards both, for example after a squash merge or cherry-pick. |
| `agents` | Lists agent definition files that `--agent` can use. |

There is also an internal `key --project P` command, left out of `--help`. It is the `apiKeyHelper` that Claude Code runs to get the project's key (see [auth](#auth)). It prints the key without a newline. It refuses with exit code 2 when its output is a terminal, so a person can't print the key by accident. You never need to run it.

### Where a session works

| Choice | Working folder | Writes allowed |
|:--|:--|:--|
| default | `--cwd DIR`, else the project's `default_cwd`, else the current folder | in that folder, under the settings rules, like a built-in subagent |
| `--readonly` | an empty folder `sessions/<project>/<session>.cwd` | nothing of value; `read_dirs` are read through `--add-dir` |
| `--isolation worktree [--repo PATH] [--base REF]` | a new worktree `<repo>-sa-<session>` on branch `sa-<session>`, next to the repo (or in `worktree_dir`) | in the worktree only |
| `--write-root PATH` | a worktree you made, checked to be named `<repo>-sa-<x>` and to belong to a repo in `read_dirs` | in that worktree only |

With `"require_isolation": true` in the project config, the default choice is refused: a run without `--cwd` gets `--readonly`, and a run with `--cwd` fails. Use it when subagents must never write into a real checkout.

`read_dirs` get Edit/Write denies in every mode, except the one that holds the working folder in the default mode. With `links` set, a worktree gets links to the repo's dependency folders (a junction on Windows, a symlink elsewhere) and Edit/Write denies on them, so a subagent can run checks without reinstalling and cannot write through the link.

## Configuration

### `projects/<name>.json`

| Key | Meaning |
|:--|:--|
| `read_dirs` | Folders the subagent may read (added with `--add-dir`). Edits there are denied, as above. |
| `auth` | Who pays, see below. The older top-level `key_file` and `key_var` still work. |
| `system` | Text, or a list of lines, appended to Claude Code's system prompt for every session: the repos, conventions and answer rules. |
| `defaults` | `model`, `effort`, `max_turns`, `max_budget_usd`. The older top-level `default_model`, `default_effort`, `max_turns` and `max_budget_usd` still work. |
| `default_cwd` | Working folder for the default mode. |
| `require_isolation` | `true` refuses the default in-place mode (see above). Default `false`. |
| `worktree_dir` | Parent folder for scratch worktrees. Default: the repo's parent folder. It must be outside `read_dirs`. |
| `links` | Paths inside the repo to link into each new worktree, such as `["node_modules"]` or `[".venv"]`. |
| `models` | Alias to model ID map, overriding the built-in one (`haiku`, `sonnet`, `opus`, `fable` to the current first-party IDs). Needed for provider-specific IDs. |
| `env_passthrough_deny` | Orchestrator environment variables to keep from the child: exact names such as `"GH_TOKEN"`, or prefixes ending in `*` such as `"AWS_SECRET_*"`. See below. |

### `auth`

| `type` | Fields | How the child gets it |
|:--|:--|:--|
| `api_key` | `key_file` (env-style file, or a file holding only the key), `key_var` (default `ANTHROPIC_API_KEY`); or `key_env` | `apiKeyHelper` |
| `api_key_env` | `var`: an environment variable of the orchestrator holding the key | `apiKeyHelper` |
| `gateway` | `base_url`; `token_file` (+ `token_var`) or `token_env` | `ANTHROPIC_BASE_URL` in the run settings, the token by `apiKeyHelper` |
| `bedrock` | optional `region`, `profile`, `token_file`/`token_env` (a Bedrock API key) | `CLAUDE_CODE_USE_BEDROCK=1`, `AWS_REGION`, `AWS_PROFILE` in the run settings; `AWS_BEARER_TOKEN_BEDROCK` and other `AWS_*` credentials in the process environment |
| `vertex` | `project_id`, optional `region` (default `global`) | `CLAUDE_CODE_USE_VERTEX=1`, `CLOUD_ML_REGION`, `ANTHROPIC_VERTEX_PROJECT_ID` in the run settings; Google credentials in the process environment |
| `foundry` | `resource` or `base_url`; optional `key_file`/`key_env` (else Microsoft Entra ID) | `CLAUDE_CODE_USE_FOUNDRY=1`, `ANTHROPIC_FOUNDRY_RESOURCE` or `ANTHROPIC_FOUNDRY_BASE_URL` in the run settings; `ANTHROPIC_FOUNDRY_API_KEY` in the process environment |
| `inherit` | none | nothing changes: your settings' `env`, the orchestrator's environment or its saved login, as in your own sessions |

Every type also takes `env`, a map of plain, non-secret overrides applied last in the run settings' `env`, for example `{"ANTHROPIC_DEFAULT_OPUS_MODEL": "<bedrock-model-id>"}`.

**Only auth and routing are replaced.** With any type except `inherit`, the run settings set these variables to `""`:

- every auth or routing variable that your `~/.claude/settings.json` (and `~/.claude/settings.local.json`, if present) sets in `env`. These are `ANTHROPIC_API_KEY`, `_AUTH_TOKEN`, `_BASE_URL`, `_MODEL`, `_DEFAULT_*_MODEL`, `_SMALL_FAST_MODEL*`, `_CUSTOM_HEADERS`, `ANTHROPIC_BEDROCK_*`, `_VERTEX_*` and `_FOUNDRY_*`, plus `CLAUDE_CODE_USE_*`, `CLAUDE_CODE_SKIP_*_AUTH`, `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY`. Another provider's variables count too: `AWS_*` unless the type is `bedrock`; `CLOUD_ML_REGION`, `GOOGLE_*` and `VERTEX_REGION_*` unless it is `vertex`. Only the names are read from your settings, never the values;
- always `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL`, which a process environment or a working folder's settings could set (a gateway then sets its own URL).

Then come the project settings file's `env`, the auth's own non-secret values and `auth.env`. Every other variable in your settings' `env` is left alone and applies as in your own sessions.

**The key never touches disk.** For `api_key`, `api_key_env` and `gateway`, the run settings hold `"apiKeyHelper": "<python> -I <path>/subagent.py key --project <name>"` and no key. Claude Code runs that command when it needs the key; `key` reads the key file or variable and prints the key to Claude Code alone. Claude Code's settings docs say a helper's value is sent as both `X-Api-Key` and `Authorization: Bearer`, so the same mechanism carries a gateway token. A key from a variable (`key_env`, `var`, `token_env`) reaches the helper as `SUBAGENT_AUTH_KEY` in the child's environment, so commands the subagent runs can see it. A `key_file` keeps it out of the environment. The older `token_as` field is ignored.

**claude.ai connectors are not available** under API-key auth (`api_key`, `api_key_env`, `gateway`, and the cloud providers). This is Claude Code's own rule: connectors come with a claude.ai login. MCP servers configured in your settings or the working folder still load.

**What the child's process environment holds.** The orchestrator's environment, minus:

- with any type except `inherit`, every variable starting with `ANTHROPIC_`, `CLAUDE_` or `CLAUDECODE`, except `CLAUDE_CONFIG_DIR`, so a parent's gateway, model pins or session sockets can't leak in;
- the names and prefixes in the project's `env_passthrough_deny`.

Then the provider credentials above are added. **Everything else passes through unchanged**, such as `GH_TOKEN`, `AWS_SECRET_ACCESS_KEY`, `OPENAI_API_KEY` or `DATABASE_URL`, and reaches every command the subagent runs. List the ones it must not have in `env_passthrough_deny`, or start the orchestrator with a trimmed environment.

For Bedrock, Vertex and Foundry, model aliases are passed to Claude Code as they are, and it maps them for the provider; pin IDs with `models` or `auth.env`.

### `projects/<name>.settings.json`

A normal Claude Code settings file. Start from `projects/example.settings.json`: deny-by-default (`dontAsk`), `Edit(./**)` and `Write(./**)` for the working folder, read-only git commands, and denies for secret files, git writes, `rm`, `curl`, `wget`, `WebFetch` and `WebSearch`. Add your checks as allows, such as `Bash(npm test:*)`, and sensitive folders as denies, such as `Read(//path/to/secrets/**)`. Absolute paths in rules start with `//`: `/home/me/x` is `//home/me/x`, `C:\x` is `//c/x`. Keys starting with `_` are dropped.

For each run the tool writes `sessions/<project>/<session>.settings.json` from:

1. the project settings file,
2. Edit/Write/NotebookEdit denies for `read_dirs` and dependency links, and `defaultMode: dontAsk`,
3. the auth: `env` blanks and values, and `apiKeyHelper` (see [auth](#auth)). The file never holds a secret.

It runs `claude -p --permission-mode dontAsk --setting-sources user,project,local --settings <that file>`. Claude Code therefore loads your user settings, `CLAUDE.md`, skills, agents, MCP servers, plugins, hooks, permissions and `env` itself, and the working folder's `.claude/settings.json` and `.claude/settings.local.json`, exactly as in a normal session. It merges all of these with the run settings, which take precedence. A deny in any source wins over allows. `ask` rules still beat a broader allow, and with nobody there to ask (`dontAsk`), Claude Code denies them. For example, `allow: Bash(git:*)` with `ask: Bash(git push:*)` lets a subagent run `git status` but not `git push`.

### Agent definitions

`--agent NAME` uses the same files as Claude Code: Markdown with YAML frontmatter. The agent is the file whose frontmatter has `name: NAME`, whatever the file is called, among all `*.md` files (subfolders included) of these folders, the first match winning: `.claude/agents/` of `--repo`, of `--write-root`, of the working folder (`--cwd`, else `default_cwd`, else the current folder), of each `read_dirs` folder, then `~/.claude/agents/`. The `agents` command searches `--repo` (else the current folder), the `read_dirs` and `~/.claude/agents/` in that order. The body becomes the session's system prompt (it replaces Claude Code's default prompt, as for a built-in subagent), and `system` from the project is appended. Supported fields: `name`, `description`, `tools`, `disallowedTools`, `model`, `effort`, `maxTurns`, `skills`, `memory`, `omitClaudeMd`, `isolation: worktree`. Command-line options win over the file. A name with no file (such as `Explore`, or a plugin's agent) is passed to Claude Code to resolve.

## Compared with Claude Code's built-in subagents

| Built-in feature | Here |
|:--|:--|
| Own context; the parent sees only the final answer | Yes |
| Agent definitions in `.claude/agents` and `~/.claude/agents` | Yes, same format; nested `hooks` and `mcpServers` in the frontmatter, and `permissionMode`, are not applied |
| Per-call model and effort | Yes, plus `--max-turns`, `--max-budget-usd`, tool allow/deny lists and `--json-schema` structured output |
| Works in the parent's folder by default | Yes (`--cwd`); can be forbidden per project with `require_isolation` |
| `isolation: "worktree"` | Yes, plus dependency links; cleanup is an explicit `clean`, not automatic |
| Background runs | Yes (`--background`, `status`, `wait`, `stop`), but no notification is pushed into the parent; it polls or waits |
| Continue a finished subagent | Yes (`cont`, same Claude session) |
| User `CLAUDE.md`, skills, agents, plugins, hooks, MCP servers, `env` | Yes, loaded by Claude Code as in a normal session; claude.ai connectors only with `auth: inherit` and a claude.ai login |
| Permission prompts answered by you | No: nobody is asked; anything not allowed is denied |
| Child messages the parent mid-task (SendMessage) or asks questions | No |
| Parent hooks such as SubagentStop fire | No |
| Shared billing and login with the parent | Only with `auth: inherit`; otherwise separate by design |

## Security model and its limits

- **Rules, not a sandbox.** Protection comes from Claude Code permission rules: deny-by-default, `Edit`/`Write` limited to the working folder, explicit denies. It is not an OS sandbox. A command the rules allow runs with your user's rights: a test script or build tool can write anywhere, read any file and reach the network. Allow only commands whose effects you accept, and add Claude Code's [sandboxing](https://code.claude.com/docs/en/sandboxing) or a container if you need a hard boundary.
- **Your user settings apply.** Whatever your `~/.claude/settings.json` allows, subagents may do too, and its hooks and `env` apply. Check its allow rules: broad allows such as plain `Bash` or `Edit` there undo most of the fencing. Denies always win over allows.
- **The key is guarded against accidents, not against the subagent.** It is never written to disk or argv, and `key` won't print to a terminal. But a command the subagent may run can call `subagent.py key` or read the key file. Deny those reads if that matters to you, and don't allow broad `Bash`.
- **The working folder's settings apply.** A repo's `.claude/settings.json` can add allows and hooks.
- **MCP tools act on real accounts.** Subagents get your MCP servers. Tell them in the brief which ones they may use.
- **Invalid settings are ignored silently** by `claude -p`. Check that your settings files are valid JSON with valid rules.
- **Transcripts stay on disk.** Each child keeps its transcript and auto-memory under `~/.claude/projects/<slug of its working folder>/`. `clean` deletes the whole folder only for a working folder this tool made (`--readonly`, `--isolation worktree`). For a folder of yours (the default mode, `--write-root`) it deletes only that session's transcript.
- **Treat answers as unreviewed model output.** Verify the key claims, and keep commits, pushes and deploys with the orchestrator or a person.

## License

MIT, see [LICENSE](LICENSE).
