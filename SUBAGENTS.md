# Working with headless Claude Code subagents

You are the **orchestrator**. You decide, brief, verify, and do the irreversible steps yourself. Subagents do the reading, building, testing, reviewing and writing. Each subagent is a headless Claude Code session (`claude -p`) started by `subagent.py` (in the folder that holds this file). It has the same setup as a normal session of the user's: Claude Code's tools and the user's `CLAUDE.md`, skills, agents, MCP servers, plugins, hooks, permissions and `env`. It runs under the project's permission rules too. When the project has its own auth, only the auth and routing settings are replaced, and the key is never written to disk. Anything no rule allows is denied, because nobody is there to approve it.

Why: a subagent's file reads and tool loops stay in its own session. You read only its final answer. Start long tasks in the background and wait for them, and run independent tasks in parallel.

## Commands

`<tool>` is the path to `subagent.py`. `<p>` is the project name the user gave you. `<s>` is a session name you choose: letters, digits and dashes, unique per task.

```
python -I <tool> run    --project <p> --session <s> --prompt-file <brief> [--model haiku|sonnet|opus|fable] [--effort low|medium|high|xhigh|max]
                        [--readonly | --cwd <dir> | --isolation worktree [--repo <repo>] [--base <ref>] | --write-root <repo>-sa-<x>]
                        [--agent <name>] [--max-turns N] [--max-budget-usd X] [--json-schema <file>] [--background]
python -I <tool> cont   --project <p> --session <s> --prompt-file <follow-up> [--background]
python -I <tool> status --project <p> [--session <s>]
python -I <tool> wait   --project <p> --session <s> [--timeout <seconds>]
python -I <tool> stop   --project <p> --session <s>
python -I <tool> clean  --project <p> --session <s> [--keep-branch] [--force]
python -I <tool> agents --project <p>
```

- **Answer:** `sessions/<p>/<s>.out.md` next to the tool; with `--json-schema`, also `<s>.out.json`. In the foreground the answer is printed too. `wait` prints the answer path when the session ends.
- **Background:** `--background` returns at once. Use `wait` (blocking, with a timeout) or `status` to see progress, turns and cost. Nothing is pushed to you when a session finishes. If your harness can run a command in the background and tell you when it exits, run `wait` that way.
- **Follow-ups:** `cont` resumes the same Claude session with its full history. Use it to correct or extend a task, instead of a new brief.
- **Agents:** `--agent <name>` uses the agent file whose frontmatter says `name: <name>` (the file name doesn't matter), the same format Claude Code uses. It searches `.claude/agents/` of `--repo`, `--write-root`, the working folder and the project's `read_dirs`, then `~/.claude/agents/`; the first match wins. `agents` lists them.

## Where a subagent works

- **Default:** the working folder is `--cwd`, else the project's `default_cwd`, else your current folder. The subagent may edit there, like a built-in Claude Code subagent. Projects can forbid this with `require_isolation`; then a run without `--cwd` is read-only and a run with `--cwd` is refused.
- **Readers:** `--readonly` gives an empty folder of its own. The project's `read_dirs` stay readable.
- **Builders on real code:** `--isolation worktree` makes a scratch git worktree `<repo>-sa-<s>` on branch `sa-<s>`, with dependency folders linked if the project config lists them. The subagent edits only there. You review the diff and land it yourself.

## Which model

- **Haiku:** lookups and fact finding. Fan out one reader per question group, in parallel; ask for `path:line` facts.
- **Sonnet:** writing, such as docs, messages or answer files, and routine edits.
- **Opus, effort high:** building and reviewing. A reviewer gets the diff and the intent, not your conclusions.

## How to brief

The brief is the subagent's only context. Write it to a file and include:

- the goal, and why
- the exact files, folders and commands that matter, and the project's conventions
- what is already known or ruled out
- what it may and may not do: which checks to run, whether MCP tools may be used, that it must not commit
- the answer format, for example: "changed files with one line each, check results, anything undone or uncertain, no code dump"

Never put secrets in a brief.

## The loop

1. **Brief** the task in a file.
2. **Build:** `run --isolation worktree --model opus --effort high --background`. It edits and runs the allowed checks until they pass.
3. **Wait**, then read the answer.
4. **Review:** a separate reader with `--readonly` on the worktree's diff: save `git diff` to a file and name it, and the worktree path, in the brief. Or `cont` the builder with a review brief. Don't point a reviewer at the worktree with `--cwd`: in that mode it may edit there.
5. **Fix:** `cont` the builder with the review findings, if any.
6. **Land:** take the diff into the real branch yourself: commit, PR, push.
7. **Clean up** right after each task: `clean --session <s>`. It removes the dependency links first (never their targets), then the worktree and its branch, the session files and the child's transcripts. It refuses, and removes nothing, while the worktree has uncommitted changes or the branch has commits no other branch holds. Land those first. Use `--force` only when you mean to discard them, or after a squash merge or cherry-pick. Delete your brief files too.

## Rules

- **Git writes and anything outward-facing stay with you:** commits, rebases, pushes, PRs, deploys, messages to people. The example settings deny git writes, `rm`, `curl` and `wget`.
- **Treat answers as unreviewed model output.** Check the key claims before relying on them.
- **One writer per folder.** Do not run two writing subagents in the same working folder at once.
- **Keep costs in view.** Read the cost in each summary line; use `--max-budget-usd` and `--max-turns` for open-ended tasks.

## Caveats

- **Rules, not a sandbox.** Whatever the user's `~/.claude/settings.json` allows carries over to subagents, so broad allows there widen what they may do. An allowed shell command can still write files outside the working folder.
- **MCP tools act on real accounts.** Subagents load the user's MCP servers. Say in the brief which may be used, if any.
- **No claude.ai connectors with API-key auth.** That is Claude Code's rule. A subagent billed to an API key, a gateway or a cloud provider gets the configured MCP servers, but not the user's claude.ai connectors.
- **Transcripts:** each child keeps its transcript and auto-memory under `~/.claude/projects/<slug of its working folder>/`. `clean` removes them. In a folder of the user's (`--cwd`, `--write-root`) it removes only that session's transcript.
- **No live channel:** a subagent cannot ask you questions or message you mid-task. Brief it fully, and use `cont` for follow-ups.
