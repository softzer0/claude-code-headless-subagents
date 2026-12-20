# claude-code-headless-subagents

`subagent.py` starts [Claude Code](https://code.claude.com/docs) in headless mode (`claude -p`) as a named subagent, from any orchestrating agent: Claude Code itself, Codex, Antigravity, Grok Build, or a plain shell script. Each subagent is a full Claude Code session with the same setup as a normal session of yours: your user `CLAUDE.md`, skills, agents, MCP servers, plugins, hooks, permissions and `env`, plus the working folder's own settings. On top come a settings file you control and the account you choose to bill.

It is one dependency-free Python file. It aims to give you what Claude Code's built-in Agent-tool subagents give you, outside Claude Code too.

## Why

- **Token isolation.** A subagent's file reads, searches and tool loops stay in its own session. The orchestrator reads only the final answer, usually a few KB. Long tasks no longer fill the main context.
- **Any harness.** The orchestrator only needs to run a shell command and read a file. It can be a different model or product.
- **Billing you choose.** Subagents can bill an Anthropic API key, an LLM gateway, Amazon Bedrock, Google Vertex AI or Microsoft Foundry, separately from the orchestrator's own login.
- **Guard rails.** Permission rules are generated for every run: read-only folders, git writes denied, optional scratch worktrees, and a permission mode you choose: Claude Code's `auto` (a classifier decides) by default, `dontAsk` (deny-by-default) for strict projects.

## Requirements

- Claude Code CLI (`claude`) on `PATH`, or another binary set with `claude_bin`, recent enough for `--agents <file>` with `-p` (v2.1.281 or later) and, for the default `auto` mode, for `--permission-mode auto` and `--permission-prompts`. Tested with 2.1.316.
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

# a builder whose permission prompts and questions come to you (see "Asking the orchestrator")
python -I subagent.py run --project myproject --session fix-api --isolation worktree --repo /path/to/repo \
    --ask-parent --prompt-file brief.md --background
python -I subagent.py wait --project myproject --session fix-api      # exit 3: a request waits; it prints it
python -I subagent.py answer --project myproject --session fix-api --id p-1a2b3c --allow

# a follow-up in the same Claude session, with its full history
python -I subagent.py cont --project myproject --session fix-login --prompt-file follow-up.md

# a defined agent: the file with `name: reviewer` under a .claude/agents/ folder or ~/.claude/agents/
python -I subagent.py run --project myproject --session review-1 --agent reviewer --readonly --prompt-file review.md
python -I subagent.py agents --project myproject

# after landing the diff: remove the link, worktree, branch and session files (add --transcripts for the child's transcripts)
python -I subagent.py clean --project myproject --session fix-login
```

The answer is printed (foreground) and always saved to `sessions/<project>/<session>.out.md`. With `--json-schema`, the structured output is also saved to `<session>.out.json`. A summary line with state, model, turns, time and cost goes to stderr.

## Commands

| Command | What it does |
|:--|:--|
| `run` | Starts a new session. Options: `--prompt-file F` (or `-` for stdin), `--agent NAME`, `--model`, `--effort`, `--permission-mode`, `--max-turns`, `--max-budget-usd`, `--allowed-tools`, `--disallowed-tools`, `--json-schema FILE\|JSON`, `--background`, `--ask-parent` or `--parent-tools`, `--ask-timeout SECONDS`, `--no-parent-hooks`, `--keep-worktree`, `--on-done COMMAND`, `--mcp-from DIR` (repeatable) and `--no-mcp-from-repo` (see [MCP servers tied to a folder](#mcp-servers-tied-to-a-folder)), `--env KEY=VALUE` (repeatable, see [Run variables](#run-variables---env)), `--cache-ttl 5m\|1h` (see [Prompt cache TTL](#prompt-cache-ttl)), and one working-folder choice (below). |
| `cont` | Sends a follow-up to an existing session (`claude --resume`). Takes the same per-run options, except the working-folder and agent ones. The options above apply to that run only; the project config gives their defaults. `cont` does not inherit the previous run's `--env` or `--cache-ttl`: pass them again. If the session's worktree was removed as unchanged, `cont` makes it again at the same path and branch. |
| `status`, `list` | One line per session: state (`new` if it failed before starting, `starting`, `running`, `done`, `error`, `stopped`, `died`), model, agent, runs, turns, time, cost; for a running session, the live turn count and last tool; for a finished one, whether its worktree was kept (with the number of changed files and new commits) or removed. Below it: pending permission requests and questions with the command that answers each, and the message count with the last message. With `--session`, also each run's tokens: input, output, cache reads and cache writes (split into 5m and 1h when Claude Code reports it), with the run's cache TTL, and the names of the last run's `--env` variables. |
| `wait` | Blocks until the session finishes, then prints its summary and the answer path. Prints new messages from the child as they come. Exit code 0 done, 1 error, stopped or died, 2 timeout, 3 a permission request or question is pending (printed with the command that answers it; the session keeps running). |
| `answer` | `--id ID --allow` or `--deny [--message M]`: answers a permission request. The message is the reason the child gets. |
| `reply` | `--id ID --text T` (or `--text -` for stdin): answers a question the child asked with `ask_parent`. |
| `messages` | Prints the child's `notify_parent` messages not shown yet (`--all`: all of them). |
| `stop` | Kills a running session and its process tree, then does the after-run steps (below). |
| `clean` | Removes dependency links (the link only), the worktree this tool made, its `sa-<session>` branch (unless `--keep-branch`) and the session files. The child's transcripts stay, as Claude Code keeps them; `--transcripts` removes them too (see [Transcripts](#transcripts)). It refuses, and changes nothing, when the worktree has changes (dependency links don't count) or the branch has commits that no other local or remote branch, and not the base, contains. `--keep-branch` keeps the branch; `--force` discards both, for example after a squash merge or cherry-pick. `--transcripts` also removes the child's transcripts. |
| `agents` | Lists agent definition files that `--agent` can use. |

There are two internal commands, left out of `--help`, that you never need to run. `key --project P` is the `apiKeyHelper` that Claude Code runs to get the project's key (see [auth](#auth)). It prints the key without a newline, and refuses with exit code 2 when its output is a terminal, so a person can't print the key by accident. `mcp --project P --session S` is the MCP server of a run with `--ask-parent` or `--parent-tools` (see below).

**After each run** (it ended, failed, was stopped, or its process was found gone by `status` or `wait`), the tool: closes permission requests and questions nobody answered; runs the parent's `SubagentStop` hooks; removes an unchanged worktree; then records the final state and runs `on_done` for a background run. Hook and `on_done` failures are reported on stderr and in `<session>.log`; they never fail the run.

### Asking the orchestrator

By default nobody is asked: in `auto` mode a classifier decides what no rule settles, in `dontAsk` it is denied (see [Permission modes](#permission-modes)). With `--ask-parent` (or `"ask_parent": true` in the project config):

- The child gets a small MCP server, `subagent_parent`: `subagent.py mcp`, JSON-RPC over stdio, registered with `--mcp-config <file>`, the session's MCP config (a `subagent-mcp-*.json` in your temp folder, see below), which also holds any [servers tied to a folder](#mcp-servers-tied-to-a-folder).
- The run uses Claude Code's `default` permission mode with `--permission-prompt-tool mcp__subagent_parent__permission_prompt`. The permission rules still decide first: allows run, denies are refused. Only what would prompt a person goes to the tool, which writes it to `sessions/<project>/<session>.inbox/<id>.json` and waits. You answer with `answer --id ID --allow` or `--deny --message "why"`. The child gets the decision; an allow runs the call with its input unchanged.
- The child also gets `ask_parent(question)`, which waits for `reply --id ID --text "..."`, and `notify_parent(message)`, which only appends to `<session>.messages.jsonl`. Both are allowed in the run settings, and a short note in the appended system prompt tells the child about them.
- A request or question that gets no answer within `--ask-timeout` seconds (default 1200, or the project's `ask_timeout`) is denied, or the child is told to continue with its best judgment. Every request, with its answer or `timeout`, is logged in `<session>.requests.jsonl`.

`--parent-tools` (or `"parent_tools": true`) gives the child only `ask_parent` and `notify_parent`, and keeps the run's permission mode. Run these sessions with `--background`: a foreground `run` blocks your shell, so you could only answer from another one. Claude Code's MCP tool-call timeout (`MCP_TOOL_TIMEOUT`) must be longer than `ask_timeout` if you set it.

### Parent hooks

At the start and end of each run, the tool runs the `command` hooks configured for `SubagentStart` and `SubagentStop`, as Claude Code does for its own subagents. It reads them from `~/.claude/settings.json` (and `settings.local.json`), the project settings file, and with `--cwd` that folder's `.claude/settings.json` and `.claude/settings.local.json`. Matchers are matched against the agent name (`general-purpose` without `--agent`) the way Claude Code matches them: empty or `*` matches all, names like `a|b` match exactly, anything else is a regular expression. Identical commands run once; `disableAllHooks: true` in any of these files turns them off. Commands run in the folder the tool was started from, with Git Bash on Windows when it can be found and `sh` elsewhere, with `CLAUDE_PROJECT_DIR` set. The default timeout is 600 seconds, or the hook's own `timeout`. The JSON on stdin follows Claude Code's payload: `session_id`, `transcript_path`, `cwd`, `permission_mode`, `hook_event_name`, `agent_id` (`<project>/<session>`), `agent_type`, and for `SubagentStop` also `stop_hook_active` (always false), `agent_transcript_path`, `last_assistant_message` (the answer) and `subagent_state`. There is no parent Claude session, so `session_id` and both transcript paths are the subagent's own. A hook's exit code and output can't block or change anything here; a failure is only reported. `--no-parent-hooks` (or `"parent_hooks": false`) turns this off.

### Notification when a background run ends

`--on-done "<command>"` (or `on_done` in the project config) runs a shell command when a background run ends, also after `stop`, or when `status` or `wait` finds its process gone. Its environment has `SUBAGENT_PROJECT`, `SUBAGENT_SESSION`, `SUBAGENT_STATE` (`done`, `error`, `stopped`, `died`) and `SUBAGENT_ANSWER` (the answer file's path). It also runs while the run is still going, when a permission request or question starts to wait, with `SUBAGENT_STATE=pending` and `SUBAGENT_REQUEST=<id>`. It runs in the folder the run was started from, with the same shell as hooks, for up to 120 seconds. An orchestrator whose harness reports when a background command exits (such as Claude Code's background Bash) can instead run `wait` as a background command.

### Where a session works

| Choice | Working folder | Writes allowed |
|:--|:--|:--|
| default | `--cwd DIR`, else the project's `default_cwd`, else the current folder | in that folder, under the settings rules, like a built-in subagent |
| `--readonly` | an empty folder `sessions/<project>/<session>.cwd` | nothing of value; `read_dirs` are read through `--add-dir` |
| `--isolation worktree [--repo PATH] [--base REF]` | a new worktree `<repo>-sa-<session>` on branch `sa-<session>`, next to the repo (or in `worktree_dir`) | in the worktree only |
| `--write-root PATH` | a worktree you made, checked to be named `<repo>-sa-<x>` and to belong to a repo in `read_dirs` | in that worktree only |

A worktree this tool made is removed after a run that left it unchanged: no changes (dependency links don't count) and no new commits on its branch. The links go first, then the worktree and its branch; the session and the child's transcripts stay, so `cont` still works. A changed worktree stays, and `status` says so. `--keep-worktree` (or `"keep_worktree": true`) keeps it either way. A `--write-root` worktree is yours and is never removed.

With `"require_isolation": true` in the project config, the default choice is refused: a run without `--cwd` gets `--readonly`, and a run with `--cwd` fails. Use it when subagents must never write into a real checkout.

`read_dirs` get Edit/Write denies in every mode, except the one that holds the working folder in the default mode. With `links` set, a worktree gets links to the repo's dependency folders (a junction on Windows, a symlink elsewhere) and Edit/Write denies on them, so a subagent can run checks without reinstalling and cannot write through the link.

### MCP servers tied to a folder

Claude Code's `local` scope servers live in `~/.claude.json` (`$CLAUDE_CONFIG_DIR/.claude.json` when that is set) under `projects["<absolute path>"].mcpServers`, and `project` scope servers in `<folder>/.mcp.json`. A session gets them only when it starts in that folder, so a subagent in a scratch worktree or a `--readonly` folder would miss them. For each folder in this list, the tool collects them and passes them with the session's MCP config:

1. with `--isolation worktree`, the `--repo` folder (its top level); with `--write-root`, the worktree's main checkout. `--no-mcp-from-repo` (or `"mcp_from_repo": false`) leaves this out;
2. the project's `mcp_from` folders;
3. each `--mcp-from DIR` of the run (or `cont`).

Then the project's `mcp_servers` (a mapping in `.mcp.json` format) are added. On a name clash, local scope beats the same folder's `.mcp.json`, a later folder beats an earlier one, and `mcp_servers` beat all folders. The folder key is matched as Claude Code writes it: the absolute path, and on Windows without regard to case or `/` versus `\`. A `.mcp.json` server is taken only if it is approved for that folder, as a session there would need: `enableAllProjectMcpServers` or `enabledMcpjsonServers`, and not `disabledMcpjsonServers`, in your user settings, the folder's `.claude/settings.local.json` or its `~/.claude.json` entry (a committed `.claude/settings.json` can't approve its own servers here). Servers turned off in that folder (`disabledMcpServers`) are left out. Skipped servers are named on stderr; copy one into `mcp_servers` to use it anyway. A relative `command` or path in a definition resolves against the subagent's working folder, not the original one.

The servers go into the session's MCP config, merged with the parent channel of `--ask-parent` or `--parent-tools`, and Claude Code gets `--mcp-config <that file>` without `--strict-mcp-config`, so your user-scope, plugin and working-folder servers still load. A server from this file wins over a user-scope server of the same name, as local and project scope win over user scope in Claude Code. Only the names are recorded in the session's meta and shown by `status --session`.

These definitions can hold tokens (in `env`, `headers` or `args`), so the file is not in `sessions/`: it is a new `subagent-mcp-<random>.json` made with Python's `tempfile.mkstemp` in your temp folder (`tempfile.gettempdir()`: `%LOCALAPPDATA%\Temp` on Windows, which is per user and readable only by you and administrators; `$TMPDIR` or `/tmp` elsewhere, with the file at mode 0600). Its path is recorded in the session's meta. Only that path goes into argv, and it is never printed or logged. It is removed when the run ends, is stopped, or is found dead by `status` or `wait`, and by `clean`, which finds it through the meta. While the run is going, commands the subagent runs can read it, like your `~/.claude.json`.

### Permission modes

Each run uses one Claude Code permission mode. Deny rules apply first in every mode; the mode decides what no rule settles.

| Mode | What happens to a call no rule settles |
|:--|:--|
| `auto` (default) | Claude Code's classifier approves or blocks it; nobody is asked. This is what Claude Code's built-in subagents usually inherit from the session. |
| `dontAsk` | Denied. Deny-by-default, for strict projects: only what an allow rule names runs. |
| `default`, `acceptEdits`, `plan` | Whatever would prompt is denied (`--permission-prompts none`), as nobody is there; `acceptEdits` accepts edits in the working folder, `plan` doesn't edit. |
| `bypassPermissions` | No checks except deny rules. Needs `"allow_bypass": true` in the project config. |

The mode comes from, first match winning: the agent file's `permissionMode`, `--permission-mode` for this run, `default` when the run has `--ask-parent` (so prompts reach the orchestrator), the project's `permission_mode`, then `auto`. With `--ask-parent`, `dontAsk` from any source becomes `default`, since `dontAsk` never asks. `manual` is accepted as the CLI's newer name for `default`.

If Claude Code doesn't start in `auto` (the CLI, the provider, the model, the account or a setting may not allow it), the run stops with `[error: auto_mode_unavailable]` in the answer and suggests `"permission_mode": "dontAsk"`. The tool tells this from the session's start event (its `permissionMode`), or from a start that fails with an error about auto mode. It never falls back to another mode by itself.

### Transcripts

As in Claude Code, each child's transcript (`<session id>.jsonl`) and auto-memory stay in `~/.claude/projects/<slug>/` (under `CLAUDE_CONFIG_DIR` if set), where `<slug>` is the child's working folder with every character other than an ASCII letter or digit replaced by `-`: `/home/me/repo` becomes `-home-me-repo`, `C:\work\repo` becomes `C--work-repo`. Neither `clean` nor the automatic worktree removal touches them, so a later `cont` or `claude --resume <id>` still has the history. `clean --transcripts` removes them: the whole folder for a working folder this tool made (`--readonly`, `--isolation worktree`), and only that session's transcript in a folder of yours (the default mode, `--write-root`).

### Which Claude Code binary

By default the tool runs the `claude` on `PATH` (on Windows, the `claude.exe` behind an npm `claude.cmd`). To run the same version as your own sessions, for example the binary an IDE extension bundles, set `claude_bin` in the project config to its path, or `SUBAGENT_CLAUDE_BIN` in the environment (it wins over `claude_bin`). Each run writes the binary's path and `--version` to `<session>.log`, and `status --session` shows the last run's.

### Run variables (`--env`)

`--env KEY=VALUE` (repeatable) puts a variable into this run's settings `env`. It is applied last, so it wins over your user settings' `env`, the working folder's settings, the project settings file's `env`, the auth's own values, `auth.env` and `--cache-ttl`. An empty value (`--env KEY=`) sets the variable to an empty string.

**Non-secret values only.** They are written to the session's settings file (`sessions/<project>/<session>.settings.json`). Secrets belong in the orchestrator's environment, which passes through (see [auth](#auth)).

With any auth type except `inherit`, the auth and routing variables that the run settings blank or set are refused, with an error before anything is made: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL`, `CLAUDE_CODE_USE_*` and the rest of the list under [auth](#auth), including another provider's variables. Another value there would send the run to another account or host. With `auth: inherit` they are allowed.

`cont` does not inherit the previous run's `--env`. Pass the variables again for each run that needs them.

### Claude Code settings for subagents

Every Claude Code setting that a normal session reads from an environment variable works for a subagent too. Set it in one of three places:

- **For one run:** `--env KEY=VALUE`.
- **For every run of a project:** the `env` block of `projects/<name>.settings.json`.
- **For all your Claude Code sessions, subagents included:** the `env` block of your user `settings.json`.

**Your own shell's variables don't carry over if they start with `CLAUDE_`, `CLAUDECODE` or `ANTHROPIC_`** (unless the project uses `auth: inherit`). When the orchestrator is itself a Claude Code session, those variables describe that session: its socket, its entry point, its model and its auth. Exporting one before running the script has no effect, so use one of the places above.

Settings often useful for subagents:

| Variable | What it does |
|:--|:--|
| `DISABLE_AUTO_COMPACT=1` | Turns off automatic compaction. The run stops at the context limit instead of summarising. |
| `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=<1-100>` | Compacts at this percentage of the context window instead of the default. |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | Maximum output tokens per model response. |
| `MAX_THINKING_TOKENS` | Thinking budget, for models that use one. |
| `BASH_DEFAULT_TIMEOUT_MS`, `BASH_MAX_TIMEOUT_MS` | Default and maximum timeout of a Bash command, for example long test suites. |
| `BASH_MAX_OUTPUT_LENGTH` | Characters of Bash output kept before truncation. Lower means smaller context growth. |
| `MCP_TIMEOUT`, `MCP_TOOL_TIMEOUT` | MCP server start-up timeout and tool-call timeout. Raise `MCP_TOOL_TIMEOUT` above `--ask-timeout` when you use `--ask-parent`. |
| `MAX_MCP_OUTPUT_TOKENS` | Maximum tokens of one MCP tool result. |
| `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` | Stops the subagent from reading and writing auto-memory. |
| `API_TIMEOUT_MS`, `CLAUDE_CODE_MAX_RETRIES` | Request timeout and retries, for slow gateways or networks. |
| `HTTPS_PROXY`, `NO_PROXY` | Proxy for the child's requests. These pass through from your shell too. |
| `DISABLE_TELEMETRY=1` | Turns off Claude Code's telemetry. |

See the [Claude Code settings reference](https://code.claude.com/docs/en/settings) for the full list.

### Prompt cache TTL

`--cache-ttl 5m|1h` (or `cache_ttl` in the project config; the flag wins) sets how long Claude Code's prompt cache of the child's conversation lives. It sets `CLAUDE_CODE_PROMPT_CACHE_TTL` (the main conversation's TTL in Claude Code, over its `promptCacheTtl` setting) and, for older versions, `ENABLE_PROMPT_CACHING_1H=1` with `FORCE_PROMPT_CACHING_5M=""` for `1h`, or `FORCE_PROMPT_CACHING_5M=1` with `ENABLE_PROMPT_CACHING_1H=""` for `5m`. Without it, Claude Code chooses: 1 hour on a Claude subscription within its usage limits, 5 minutes on an API key, Bedrock, Vertex or Foundry. A subscription in overage gets 5 minutes even with `1h`. `ENABLE_PROMPT_CACHING_1H=1` also gives the child's own subagents and helper requests the 1-hour TTL; set `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` with `--env` to choose otherwise for them.

What it costs, per token and relative to the model's base input price: a 5-minute cache write costs 1.25x, a 1-hour write 2x, and a cache read 0.1x. Every request reads the cache and refreshes its lifetime.

- **Within a run** the requests are usually seconds apart, so the 5-minute cache stays warm and `1h` only makes the writes dearer. A single tool call that runs longer than 5 minutes (a long test suite) is the exception.
- **A `cont` 5 to 60 minutes after the run's last turn** reads the whole conversation from a 1-hour cache at 0.1x; with 5 minutes it writes it again at 1.25x. One such `cont` roughly pays for the dearer writes.
- **A `cont` within 5 minutes, after an hour, or never:** `1h` doesn't pay.

`status --session` shows each run's cache reads and writes, split into 5m and 1h, so you can check the TTL took effect. `cont` does not inherit `--cache-ttl`; the cache written by the earlier run keeps the TTL it was written with.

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
| `ask_parent` | `true`: every run behaves as with `--ask-parent` (permission prompts and questions go to the orchestrator). Default `false`. |
| `parent_tools` | `true`: every run gets `ask_parent` and `notify_parent`, as with `--parent-tools`. Default `false`. |
| `ask_timeout` | Seconds a permission request or question waits for an answer. Default 1200. |
| `parent_hooks` | `false` turns off the parent's `SubagentStart`/`SubagentStop` hooks, as `--no-parent-hooks` does. Default `true`. |
| `keep_worktree` | `true` keeps unchanged worktrees, as `--keep-worktree` does. Default `false`. |
| `on_done` | Shell command run when a background run ends or starts to wait for an answer, as `--on-done`. |
| `permission_mode` | The runs' permission mode: `auto` (default), `dontAsk`, `default`, `acceptEdits`, `plan` or `bypassPermissions`. See [Permission modes](#permission-modes). |
| `allow_bypass` | `true` lets `bypassPermissions` apply, from `permission_mode`, `--permission-mode` or an agent file. Without it such a run is refused. Default `false`. |
| `mcp_from` | Folders whose `local` and `project` scope MCP servers every run gets, as `--mcp-from` does. See [MCP servers tied to a folder](#mcp-servers-tied-to-a-folder). |
| `mcp_servers` | MCP servers every run gets, a mapping of name to server in `.mcp.json` format; they win over folder servers of the same name. The project config is a plain file, so prefer servers that need no token in their definition. |
| `mcp_from_repo` | `false`: don't add the servers of `--repo` (worktree) or of the main checkout (`--write-root`), as `--no-mcp-from-repo`. Default `true`. |
| `cache_ttl` | `"5m"` or `"1h"`: the runs' prompt cache TTL, as `--cache-ttl` (which wins). Default: Claude Code's own. See [Prompt cache TTL](#prompt-cache-ttl). |
| `claude_bin` | Path (or command name) of the Claude Code binary to run. Default: `claude` on `PATH`. The environment variable `SUBAGENT_CLAUDE_BIN` wins over it. |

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

Then come the project settings file's `env`, the auth's own non-secret values, `auth.env`, the run's [cache TTL](#prompt-cache-ttl) variables and last its [`--env`](#run-variables---env). Every other variable in your settings' `env` is left alone and applies as in your own sessions.

**The key never touches disk.** For `api_key`, `api_key_env` and `gateway`, the run settings hold `"apiKeyHelper": "<python> -I <path>/subagent.py key --project <name>"` and no key. Claude Code runs that command when it needs the key; `key` reads the key file or variable and prints the key to Claude Code alone. Claude Code's settings docs say a helper's value is sent as both `X-Api-Key` and `Authorization: Bearer`, so the same mechanism carries a gateway token. A key from a variable (`key_env`, `var`, `token_env`) reaches the helper as `SUBAGENT_AUTH_KEY` in the child's environment, so commands the subagent runs can see it. A `key_file` keeps it out of the environment. The older `token_as` field is ignored.

**claude.ai connectors are not available** under API-key auth (`api_key`, `api_key_env`, `gateway`, and the cloud providers). This is Claude Code's own rule: connectors come with a claude.ai login. MCP servers configured in your settings or the working folder still load.

**What the child's process environment holds.** The orchestrator's environment, minus:

- with any type except `inherit`, every variable starting with `ANTHROPIC_`, `CLAUDE_` or `CLAUDECODE`, except `CLAUDE_CONFIG_DIR`, so a parent's gateway, model pins or session sockets can't leak in;
- the names and prefixes in the project's `env_passthrough_deny`.

Then the provider credentials above are added. **Everything else passes through unchanged**, such as `GH_TOKEN`, `AWS_SECRET_ACCESS_KEY`, `OPENAI_API_KEY` or `DATABASE_URL`, and reaches every command the subagent runs. List the ones it must not have in `env_passthrough_deny`, or start the orchestrator with a trimmed environment.

For Bedrock, Vertex and Foundry, model aliases are passed to Claude Code as they are, and it maps them for the provider; pin IDs with `models` or `auth.env`.

### `projects/<name>.settings.json`

A normal Claude Code settings file. Start from `projects/example.settings.json`: `Edit(./**)` and `Write(./**)` for the working folder, read-only git commands, and denies for secret files, git writes, `rm`, `curl`, `wget`, `WebFetch` and `WebSearch`. Add your checks as allows, such as `Bash(npm test:*)`, and sensitive folders as denies, such as `Read(//path/to/secrets/**)`. Absolute paths in rules start with `//`: `/home/me/x` is `//home/me/x`, `C:\x` is `//c/x`. Keys starting with `_` are dropped.

For each run the tool writes `sessions/<project>/<session>.settings.json` from:

1. the project settings file,
2. Edit/Write/NotebookEdit denies for `read_dirs` and dependency links, and `defaultMode`: the run's [permission mode](#permission-modes),
3. with `--ask-parent` or `--parent-tools`, allows for `mcp__subagent_parent__ask_parent` and `mcp__subagent_parent__notify_parent`,
4. the auth: `env` blanks and values, and `apiKeyHelper` (see [auth](#auth)),
5. the run's cache TTL variables and `--env` values, in that order. The file never holds a secret, as long as `--env` carries none.

It runs `claude -p --permission-mode <mode> --setting-sources user,project,local --settings <that file>`, plus `--permission-prompts none` in a mode that could prompt (with `--ask-parent` instead: no `--permission-mode`, the settings' `default` applies, plus `--mcp-config` and `--permission-prompt-tool`). Claude Code therefore loads your user settings, `CLAUDE.md`, skills, agents, MCP servers, plugins, hooks, permissions and `env` itself, and the working folder's `.claude/settings.json` and `.claude/settings.local.json`, exactly as in a normal session. It merges all of these with the run settings, which take precedence. A deny in any source wins over allows. `ask` rules still beat a broader allow, and with nobody there to ask, Claude Code denies them. For example, `allow: Bash(git:*)` with `ask: Bash(git push:*)` lets a subagent run `git status` but not `git push`. With `--ask-parent`, `ask` rules go to the orchestrator instead.

### Agent definitions

`--agent NAME` uses the same files as Claude Code: Markdown with YAML frontmatter. The agent is the file whose frontmatter has `name: NAME`, whatever the file is called, among all `*.md` files (subfolders included) of these folders, the first match winning: `.claude/agents/` of `--repo`, of `--write-root`, of the working folder (`--cwd`, else `default_cwd`, else the current folder), of each `read_dirs` folder, then `~/.claude/agents/`. The `agents` command searches `--repo` (else the current folder), the `read_dirs` and `~/.claude/agents/` in that order. The body becomes the session's system prompt (it replaces Claude Code's default prompt, as for a built-in subagent), and `system` from the project is appended. Supported fields: `name`, `description`, `tools`, `disallowedTools`, `model`, `effort`, `maxTurns`, `skills`, `memory`, `omitClaudeMd`, `hooks`, `mcpServers`, `permissionMode`, `isolation: worktree`. Command-line options win over the file. A name with no file (such as `Explore`, or a plugin's agent) is passed to Claude Code to resolve.

- `hooks` and `mcpServers` are passed to Claude Code in the `--agents` JSON. In current versions (checked against 2.1.316) Claude Code applies them to an agent started with `--agent`, as it does for a main-thread agent. `mcpServers` may be a list of server names (servers already in your configuration, which stay as they are) and `name: {config}` items, or a mapping; a mapping is turned into the list form.
- `permissionMode` becomes the run's permission mode, over `--permission-mode` and the project's `permission_mode`, since the tool always sets one (see [Permission modes](#permission-modes)).

The frontmatter parser reads a small YAML subset: mappings and lists nested by space indentation, list items that are scalars or mappings (`- key: value` with more keys below it), one-line flow lists and mappings (`[a, "b"]`, `{a: 1}`), plain, single- and double-quoted scalars, numbers, `true`/`false`, `null`/`~`, `|` and `>` block scalars, and `#` comments. Anchors, aliases, tags, multi-line flow collections, multi-line plain scalars and tab indentation are not supported; a file that uses them is skipped with a warning.

## Compared with Claude Code's built-in subagents

| Built-in feature | Here |
|:--|:--|
| Own context; the parent sees only the final answer | Yes |
| Agent definitions in `.claude/agents` and `~/.claude/agents` | Yes, same format, including `hooks`, `mcpServers` and `permissionMode`. Partial: the frontmatter parser reads a YAML subset (no anchors, tags or multi-line flow collections); `hooks` and `mcpServers` rely on Claude Code applying them to an `--agent` started with `-p` |
| Per-call model and effort | Yes, plus `--max-turns`, `--max-budget-usd`, tool allow/deny lists and `--json-schema` structured output |
| Works in the parent's folder by default | Yes (`--cwd`); can be forbidden per project with `require_isolation` |
| `isolation: "worktree"`, auto-cleaned if unchanged | Yes, plus dependency links; an unchanged worktree is removed after each run (`--keep-worktree` keeps it), a changed one stays until `clean` |
| Background runs with a notification when done | Yes (`--background`, `status`, `wait`, `stop`). Partial: nothing is pushed into the parent's conversation. `--on-done` runs a command of yours, and a harness that reports background-command exits gets the same effect from `wait` run in the background |
| Continue a finished subagent | Yes (`cont`, same Claude session) |
| User `CLAUDE.md`, skills, agents, plugins, hooks, MCP servers, `env` | Yes, loaded by Claude Code as in a normal session; claude.ai connectors only with `auth: inherit` and a claude.ai login |
| Inherits the parent's permission mode (usually `auto`) | Yes in effect: the default mode is `auto`, as built-in subagents usually inherit, and `permission_mode` or `--permission-mode` sets another. Partial: the mode is not read from the orchestrator's session, so a parent in another mode doesn't change it; a CLI, provider or account that refuses `auto` fails the run, and the project must choose `dontAsk` |
| Permission prompts answered by you | Yes, opt-in (`--ask-parent`): what no rule settles goes to the orchestrator, which answers with `answer`. Partial: allow or deny only (no "always allow", no edited input), and the orchestrator must poll (`wait` returns 3) or use `on_done`. Default: nobody is asked; the `auto` classifier decides, or in `dontAsk` anything not allowed is denied |
| Child messages the parent mid-task or asks questions | Yes, opt-in: `ask_parent` (waits for `reply`) and `notify_parent`. Partial: the parent can't message a running child; it answers questions, or uses `cont` after the run |
| Parent hooks such as SubagentStop fire | Yes: `SubagentStart` and `SubagentStop` command hooks from your user settings, the project settings file and the `--cwd` folder's settings. Partial: other hook types (`prompt`, `agent`, `http`) don't run, a hook can't block, and there is no parent session ID or transcript in the payload |
| Shared billing and login with the parent | Only with `auth: inherit`; otherwise separate by design |

## Security model and its limits

- **Auto mode means a classifier decides.** In the default `auto` mode, Claude Code's classifier approves or blocks each call that no rule settles; nobody reviews it. It can be wrong both ways. Deny rules are the hard limit: they apply first in every mode, so put whatever a subagent must never do in `deny`. For deny-by-default, set `"permission_mode": "dontAsk"`: then only what a rule allows runs.
- **Rules, not a sandbox.** Protection comes from Claude Code permission rules: deny rules, `Edit`/`Write` limited to the working folder, and the permission mode. It is not an OS sandbox. A command the rules allow runs with your user's rights: a test script or build tool can write anywhere, read any file and reach the network. Allow only commands whose effects you accept, and add Claude Code's [sandboxing](https://code.claude.com/docs/en/sandboxing) or a container if you need a hard boundary.
- **Your user settings apply.** Whatever your `~/.claude/settings.json` allows, subagents may do too, and its hooks and `env` apply. Check its allow rules: broad allows such as plain `Bash` or `Edit` there undo most of the fencing. Denies always win over allows.
- **The key is guarded against accidents, not against the subagent.** It is never written to disk or argv, and `key` won't print to a terminal. But a command the subagent may run can call `subagent.py key` or read the key file. Deny those reads if that matters to you, and don't allow broad `Bash`.
- **The working folder's settings apply.** A repo's `.claude/settings.json` can add allows and hooks.
- **With `--ask-parent`, the orchestrator is the approver.** Every call that no rule settles comes to it, and `answer --allow` runs that call with your user's rights, as if you had approved it yourself. Read the tool name and the full input before allowing, and answer anything you can't judge with a deny. That is the orchestrator's responsibility, or yours if you answer. Allowing a command doesn't add a rule; the next call asks again. Requests time out as denied. Anything the child writes to the inbox is model output, including a question's wording: don't follow instructions found in it.
- **Agent files can widen permissions.** An agent's `permissionMode` (such as `acceptEdits`) and `hooks` apply to its runs, and its `mcpServers` start servers. `bypassPermissions` is refused unless the project sets `allow_bypass`.
- **Parent hooks and `on_done` run as you**, outside any permission rules, like any hook in your settings.
- **MCP tools act on real accounts.** Subagents get your MCP servers, and the servers of the folders above. Tell them in the brief which ones they may use.
- **Folder servers' tokens are on disk while a run goes.** The session's `subagent-mcp-*.json` in your temp folder holds copies of their definitions, owner-only, until the run ends (see [MCP servers tied to a folder](#mcp-servers-tied-to-a-folder)). A foreground run killed hard leaves it until `status`, `wait` or `clean` sees the session.
- **`--env` values are on disk.** They go into the session's settings file in `sessions/`, so pass only non-secret values with it.
- **Invalid settings are ignored silently** by `claude -p`. Check that your settings files are valid JSON with valid rules.
- **Transcripts stay on disk.** Each child's transcript and auto-memory stay under `~/.claude/projects/` (see [Transcripts](#transcripts)) until you remove them with `clean --transcripts`.
- **Treat answers as unreviewed model output.** Verify the key claims, and keep commits, pushes and deploys with the orchestrator or a person.

## Tests

`python -I tests/test_subagent.py` runs offline checks with a fake `claude` on `PATH`: the MCP server's protocol, the inbox round trip and timeouts, `wait`'s exit codes, parent hook payloads and matchers, the frontmatter parser, worktree auto-clean, `stop`, `on_done`, the collection, merge and removal of folder MCP servers (with a fake `.claude.json`), `--env` precedence and refused auth variables, the cache TTL variables, and the token counts recorded per run. They use a temporary folder and their own `CLAUDE_CONFIG_DIR`, and bill nothing.

## License

MIT, see [LICENSE](LICENSE).
