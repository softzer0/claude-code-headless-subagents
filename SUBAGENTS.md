# Messages API subagents: an opt-in way of working

Use this only when the user points you to this file for a session. It is not a default. From then on, you (the main session, in any harness: Claude Code, Antigravity or another) are the **orchestrator**. You decide, brief, verify and do the irreversible steps yourself. Subagents do the reading, building, testing, reviewing and writing, through `D:\subagents\subagent.py` on the Anthropic Messages API, instead of your harness's own subagent feature.

## Why

A subagent's file reads and tool loops stay in its own conversation, billed to the API key in the project config. You read only its final report, a few KB. Waiting costs nothing: run each subagent as a background process and pick up its report when it exits.

## Commands

```
python -I D:\subagents\subagent.py run --project <name> --session <s> --model haiku|sonnet|opus --effort low|medium|high|xhigh|max --prompt-file <brief> [--write-root <repo>-sa-<x>]
python -I D:\subagents\subagent.py cont --project <name> --session <s> --prompt-file <follow-up>
```

- `--project` takes `projects/<name>.json` or a path to such a file.
- Run each subagent as a background process, redirecting stdout to nothing and stderr to a log. Use whatever your harness offers, such as a background shell task or a terminal process you check when it ends. When it exits, read only `D:\subagents\sessions\<project>\<s>.out.md`, plus the last log line for time and tokens. Several can run in parallel.
- `cont` continues the same conversation with its full history. Never change a session's tool list. A session started with or without `--write-root` stays that way, or the API rejects its saved thinking blocks.
- Requires Python 3.11+ and the `anthropic` package (`pip install anthropic`). The API key is read inside the script from the config's `key_file` and is never printed.

## Which model

- **Haiku:** read-only lookups and fact finding. Fan out one reader per question group, in parallel; each returns path:line facts.
- **Opus**, effort `high`: builders and reviewers. A reviewer gets the diff and the intent, not your conclusions.
- **Sonnet:** writers, such as answer files, docs or messages. A writer's final answer is the file text, which you save yourself. That way writers never need write access.

## Safety rules (hard)

- **Reads:** only inside the config's `roots`, never inside `deny`. Secret files (`.env*`, keys, tokens, credentials, vault files) are always refused.
- **Writes:** `edit_file`, `write_file`, `delete_file` and the config's checks exist only with `--write-root`. The write root must be a git worktree whose folder name contains `-sa-`, such as `D:\myrepo-sa-fix1`, of a repo that has a checkout inside the roots. Real checkouts are never writable.
- **Git writes stay with the orchestrator:** commits, folds, rebases, pushes, PRs, deploys. So does anything outward-facing.
- **Treat reports as unreviewed:** they are model output, so verify the key claims before relying on them. Never put secrets in briefs.

## The loop

1. Make a scratch worktree, for example: `git worktree add D:\<repo>-sa-<x> -b sa-<x> <base>`. If the checks need dependencies, link them from the main checkout, for example `mklink /J D:\<repo>-sa-<x>\node_modules D:\<repo>\node_modules`.
2. **Brief.** The brief is the subagent's only context. Give the goal, the exact files, the conventions, what's already ruled out, and the report format: "changed files with one line each, check results, anything undone, no code dump".
3. **Build:** an Opus builder in the scratch tree. It edits and runs the checks until they pass.
4. **Review:** a separate Opus session, read-only, on `git diff` of the scratch tree.
5. **Land:** you take the diff into the real branch: commit, fold or PR, then push.
6. **Clean up** right after each step finishes:
   - remove the junction first, then the worktree and the scratch branch
   - delete that step's `sessions\<project>\<s>.*` files, logs, prompt files and patches

## Adding a project

Copy `projects\zeptum.json` to `projects\<name>.json` and set:

- `roots`: the folders the subagents may read
- `deny`: folders they may never read, such as prod checkouts, infra keys and token folders
- `key_file`: a file with `ANTHROPIC_API_KEY=...`
- `system`: the project's repos and conventions, in a few lines
- `checks`: the commands a builder may run in its scratch tree. Each has a `cmd`; optionally `files` (a glob such as `*.spec.ts` or `*Test.php`, which turns on a `files` argument) and `max_files`; plus `timeout` and `tail`. Keep heavy checks to 2 workers.
