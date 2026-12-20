# Headless Claude Code subagents: an opt-in way of working

Use this only when the user points you to this file for a session. It is not a default. From then on, you (the main session, in any harness: Claude Code, Antigravity or another) are the **orchestrator**. You decide, brief, verify and do the irreversible steps yourself. Subagents do the reading, building, testing, reviewing and writing. Each one is a headless Claude Code process (`claude -p`) started through `D:\subagents\subagent.py` and billed to the project's API key. It has Claude Code's full toolset: Read, Grep, Glob, Edit, Write, Bash and the rest. That toolset is fenced by a plain Claude Code settings file.

## Why

A subagent's file reads and tool loops stay in its own session. You read only its final answer, a few KB. Waiting costs nothing: start each subagent as a background process and read its answer when it exits.

## Commands

```
python -I D:\subagents\subagent.py run  --project <name> --session <s> --prompt-file <brief> [--model haiku|sonnet|opus] [--effort low|medium|high|xhigh|max] [--write-root <repo>-sa-<x>]
python -I D:\subagents\subagent.py cont --project <name> --session <s> --prompt-file <follow-up>
```

- **Background:** run it as a background process with stderr going to a log; use whatever your harness offers. When it exits, read `D:\subagents\sessions\<project>\<s>.out.md`. The log's last line has turns, time and cost. Several can run in parallel.
- **Sessions:** `cont` resumes the same Claude session (`--resume`) with its full history.
- **Requirements:** the Claude Code CLI (`claude`) on PATH and Python 3.10+. The API key is read from the project's `key_file` and passed only to the child process.

## What the script does on top of `claude -p`

- **Key:** passes the API key to the child only, and drops other auth variables. So the child bills the key, not a claude.ai login.
- **Settings:** runs with `--permission-mode dontAsk --setting-sources project,local --settings sessions\<project>\<s>.settings.json`. The script writes that file on every run:
  - your user settings' plugins, marketplaces and hooks, and their allow and deny rules
  - the project's `projects\<name>.settings.json`, merged on top (its denies win over any allow)
  - an `Edit`/`Write` deny for every `read_dirs` folder
  - never your user `env` block, since it would bring back your own auth or gateway
- **Same capabilities as a normal session:** hooks, plugins, skills, MCP servers and auto-memory load. Anything no rule allows is denied, because there is nobody to ask.
- **Caveats:**
  - If your user settings allow broad `Bash` or `Edit`, the subagent gets them too. Files outside its folder are then protected by the deny rules only, and a shell command can still write files. Keep the project's denies complete.
  - MCP tools act on real accounts (Figma, Asana and so on). Tell readers not to use them unless the brief asks, and keep limited seats in mind.
  - The child keeps its transcript and auto-memory under `~/.claude/projects/<slug of its cwd>/`. Delete that folder by exact name with the session's other files.
- **Where it can write:** each session works in a folder it may write.
  - Builders, with `--write-root`, work in a scratch git worktree. The script checks that its name is `<repo>-sa-<x>` and that it belongs to a repo with a checkout in `read_dirs`.
  - Readers get an empty per-session folder.
  - The project's `read_dirs` are added with `--add-dir`, read-only. So the settings rule `Edit(./**)` can never reach a real checkout.
- **Prompt:** passes the prompt on stdin. On Windows, `claude` is a `.cmd` shim that cuts a multi-line argument at its first newline, and every flag after it is lost.
- **Results:** maps session names to Claude session IDs and saves the final answer and the cost.

## Which model

- **Haiku:** read-only lookups and fact finding. Fan out one reader per question group, in parallel; each returns path:line facts.
- **Opus**, effort `high`: builders and reviewers. A reviewer gets the diff and the intent, not your conclusions.
- **Sonnet:** writers, such as answer files, docs or messages. A writer's final answer is the file text, which you save yourself.

## Rules

- **Git writes stay with the orchestrator:** commits, folds, rebases, pushes, PRs, deploys. So does anything outward-facing. The settings deny git writes, `rm`, `curl` and `wget`.
- **Secrets:** the settings deny secret files and the project's sensitive folders. Never put secrets in briefs.
- **Treat answers as unreviewed:** they are model output, so verify the key claims before relying on them.

## The loop

1. Make a scratch worktree: `git worktree add D:\<repo>-sa-<x> -b sa-<x> <base>`. If checks need dependencies, link them, for example `mklink /J D:\<repo>-sa-<x>\node_modules D:\<repo>\node_modules`.
2. **Brief.** The brief is the subagent's only context. Give the goal, the exact files, the conventions, what's already ruled out, and the answer format: "changed files with one line each, check results, anything undone, no code dump".
3. **Build:** an Opus builder with `--write-root`. It edits and runs the allowed checks until they pass.
4. **Review:** a separate Opus reader on `git diff` of the scratch tree.
5. **Land:** you take the diff into the real branch: commit, fold or PR, then push.
6. **Clean up** right after each step finishes:
   - remove the junction first, then the worktree and the scratch branch
   - delete that step's `sessions\<project>\<s>.*` files, the `<s>.cwd` folder and prompt files, and the child's `~/.claude/projects/<cwd slug>` folder

## Adding a project

- **`projects\<name>.json`:**
  - `read_dirs`: the folders it may read
  - `key_file` and optional `key_var` (default `ANTHROPIC_API_KEY`)
  - `system`: appended to Claude Code's system prompt, with the repos and conventions in a few lines
  - `default_model`, `default_effort`, and optional `max_turns` and `max_budget_usd`
- **`projects\<name>.settings.json`:** a normal Claude Code settings file. Start from `projects\zeptum.settings.json`.
  - Keep `defaultMode: dontAsk`, `Edit(./**)` / `Write(./**)`, the secret and git-write denies, and deny-by-default.
  - Add the project's checks as `Bash(<command>:*)` allows, such as `Bash(vendor/bin/phpunit:*)`.
  - Add its sensitive folders as `Read(//d/path/**)` denies. Absolute paths are written `//<drive>/...`.
  - Allow `WebFetch` / `WebSearch` only if needed.
