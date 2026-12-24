# sazed-worker

Runs agent jobs for [Sazed](https://github.com/tharpep/sazed) on an isolated homelab container (CT 110). Research and second opinions run on Antigravity (`agy`, Gemini with Google Search grounding). Code reviews and PR-only code changes run on Claude Code.

Sazed owns the job queue, the prompts, the model allowlist, the daily caps and the approval gate. This service only:
- claims a job,
- runs the agent CLI in a fresh workspace,
- streams the agent's steps back (which also serves as the heartbeat and the cancel check),
- posts the result.

It runs one job at a time and uses only the Python standard library.

## Code layout

`worker.py` is the entry point the systemd unit runs; the code is in the `sazed_worker` package beside it:

| module | what it holds |
|---|---|
| `config` | environment, the agent user's paths, limits, the logger, the stop flag |
| `scrub`, `sazed_api` | secret scrubbing, and the three Sazed worker routes |
| `agent_process` | running children as the agent user, killing their process groups, `JobFailed` |
| `agy`, `claude`, `contract` | each CLI's command line from a run spec (and Claude's profiles) and how its event stream is read; the spec, normalized events, stop reasons and result they share |
| `job_spec`, `run` | a job's run spec; one agent process under the timeout and tool-call cap, its events streamed to Sazed (a job) or to a dispatch task's sink |
| `repo`, `changes`, `checks`, `pr_checks` | workspaces and checkouts (and the repo's CLAUDE.md/REVIEW.md for the prompt), the changed-file list, the checks on a change job's edits, and the same checks on a PR before its review |
| `report` | the shape check on a change job's closing JSON block, and its one repair prompt |
| `jail`, `deps`, `tests` | bubblewrap jail for dependency installs, checks and tests; dependency setup; the repo's tests run by the worker |
| `jobs` | one job from start to its finish payload |
| `main` | the claim loop and workspace cleanup |
| `dispatch` | the graph engine's local mode (My-AI plans/17): `probe` writes `CAPABILITIES.md` from headless `claude -p` runs; `rules`, `hook` and `settings` are the agent guardrails, a deny rule and a hook for each refusal; `plan` loads a plan, resolves each task's profile and refuses a bad plan in code; `preflight` says what is wrong with the machine before `validate` or `go` (it refuses a hand run without `DISPATCH_SAZED_URL` unless `--offline`); `workspace` (every git call), `board`, `run_agent`, `fake_agent` and `integrate` run a plan: `python -m sazed_worker.dispatch validate|init|run|land|go|board|export|clean plan.json`; `submit` sends a plan to Sazed as a job Pryce must approve, and `job` runs an approved one (below) |

## How it runs

- **Users:** `worker.py` runs as root under systemd (`sazed-worker.service`), but only so it can start every agent, and every git command, as the unprivileged `agent` user. The CLIs and their logins live in `/home/agent`.
- **Why a separate user:** an agent can't read the worker's `/proc/<pid>/environ` (worker key, Claude token) or the root-only `/etc/sazed-eco/sazed-worker.env`. A same-user agent could, as a Claude Code review of this repo pointed out.
- **Agent environment:** minimal. Claude Code gets only its own token.
- **Scrubbing:** known secret values are removed from the text posted to Sazed. A job whose changed files hold one fails instead of finishing or pausing, and none of its files are sent.
- **Review profile:** `--tools=Read,Grep,Glob` only (no Bash: even git diff can write files with `--output=`).
  - **PR checks** (`pr_checks.py`, My-AI plans/14): a fresh review of a PR first gets the same checks and tests a change job gets, with the PR's merge base as "before" and its head as "after", both as throwaway copies. What the PR introduced goes at the top of the reviewer's prompt, and the job records one `meta.check_result`. Measured on CT 110: about 17 s for ruff and pytest on sazed, 56 s for `bash -n`, `go vet` and `go test` on kelsier. A follow-up that resumes the review skips them.
  - It refuses reads of the agent's own logins and `/proc`.
  - `--setting-sources=user` ignores a repo's `.claude/settings.json` hooks.
- **Unit gotcha:** no explicit `User=root` in the unit. With `NoNewPrivileges=yes`, systemd then drops CAP_SETUID and the privilege drop fails.
- **Change profile:**
  - The agent edits a copy of the checkout with no `.git` folder, using `--tools=Read,Grep,Glob,Edit,Write` and edits limited to the working copy (`Edit(./**)`, `Write(./**)`). No shell.
  - **Checks:** before the PR, the worker runs fixed commands as the `agent` user on what the job changed. A finding counts only if the edit introduced it:
    - ruff on changed lines, with the repo's own config
    - `bash -n` on shell scripts
    - `gofmt`, applied to Go files that were formatted before
    - `go vet` (`GOTOOLCHAIN=local`, `GOFLAGS=-mod=readonly`), compared with the untouched checkout
    - `tsc --noEmit`, after `pnpm install --frozen-lockfile --ignore-scripts` (through corepack) or `npm ci --ignore-scripts` in the workspace folder, also compared with the untouched checkout

    Findings go into one fix round. A missing tool or a failed install skips that check and is named in `meta.checks_skipped`. `install-tools.sh` installs Go, Node, npm, corepack, bubblewrap, socat, Poetry, uv, and Pythons 3.12 and 3.13 on CT 110.
  - **Jail:** dependency installs and checks load repo-controlled code before or after the agent, with network. They run as the `agent` user inside bubblewrap: read-only system, only their own workspace writable, the agent's home hidden (`~/.claude`, `~/.gemini`, other jobs), a private `/tmp` and no other processes.
  - **The repo's tests, run by the worker** (no agent shell): pytest for a Poetry project with tests, `go test ./...` for a Go module with tests. Dependencies are installed first, in the jail: `poetry install --no-root` into a workspace virtualenv (Python 3.12 or 3.13 from uv when the system's 3.14 doesn't fit) or `go mod download`. The tests themselves run code the agent wrote, so they get the jail's untrusted mode:
    - throwaway copies of the untouched checkout and the working copy, plus a scratch folder, are the only writable paths, so a test can't change the PR's files or poison a cache
    - no network and an empty `/run`
    - at most 512 processes, and a 10-minute timeout

    Only tests that pass on the untouched copy and fail after the edit count. They join the check findings in the one fix round, and the tests run again after it. If new failures remain (`meta.tests.left`), Sazed opens the PR as a draft. Claude Code's own Bash sandbox was tried first (plans/10 P1.11) and dropped: on CT 110 it left the agent's home writable.
  - The worker then sends the changed files (path to base64, or null for a deletion) in the finish payload.
  - The reply ends with a JSON block that Sazed turns into the PR description. If its shape is off, the worker resumes the session once to fix it; if that fails, the first reply goes through and Sazed uses its prose.
  - A change job stopped by its timeout, the tool cap or a worker shutdown still sends the files it changed so far, with `meta.stop_reason`. Sazed pauses the job and saves them as a draft PR, and a resume continues in the same working copy.
- **Repo instructions:** `--setting-sources=user` doesn't load a repo's CLAUDE.md, so a fresh review or change session gets the checkout's CLAUDE.md and REVIEW.md (capped) at the top of its prompt.
  - The gateway's GitHub App commits them on `sazed/<job-id>` and opens the PR. Nothing here can push.
- **Private repos:** they clone with a read-only, single-repo token that Sazed gets from the gateway for the job. git reads it through a credential helper that takes it from the environment, so it never appears in argv or `.git/config`. (An `http.extraheader` with Basic auth didn't work with GitHub's newer long tokens.)
- **Dispatch jobs** (`dispatch/job.py`, kind `dispatch`): one approved plan, run unattended.
  - The plan and its config ride in the job's params with their sha256. The worker recomputes it and refuses a mismatch before it clones or writes anything.
  - The checkout, the plan and `DISPATCH_HOME` sit in `~/jobs/<job-id>`, owned by root. The agent user can pass through that folder and cannot list or change it.
  - Budgets are resolved again at the start. A task cap over the approved one refuses the job before any task starts.
  - A cancel, the plan's wall-clock cap or a shutdown kills the agents and any running check, and starts nothing else.
  - Rows, beats and steps go to Sazed's `/worker/dispatch/*` routes with the worker key and `X-Dispatch-Job`. The draft PR is opened by Sazed's export route, never pushed.
- **Hard limits per job:** a wall-clock timeout and a cap on tool calls. The worker kills the agent's whole process group past either one.
- **Empty answers:** agy can end empty when its last step was a tool that headless mode refused. The worker then resumes the same conversation once and asks for an answer from what it already found.
- **Workspaces:** `~/jobs/<job-id>`, kept 14 days so follow-up jobs can resume a session.

## Sazed API it uses

The job routes are authenticated with `X-Worker-Key`:
- `POST /worker/claim` sends the kinds this worker runs, and returns `204` when there is nothing to do, otherwise the job.
- `POST /worker/jobs/{id}/events` stores streamed events. It doubles as the heartbeat and answers `{"cancel": true}` if the job was cancelled. While the worker runs checks or tests itself (no agent streaming), it posts an empty batch every 20 s so Sazed doesn't time the job out after its 120 s grace.
- `POST /worker/jobs/{id}/finish` takes a status (`succeeded`, `failed` or `timed_out`), the result or error, the agent's session id, and meta (tools used, usage).

## Deploy

```bash
./deploy.sh
```

It copies `worker.py`, the `sazed_worker` package and the unit to CT 110 over SSH through the Proxmox host, then restarts the service. There's deliberately no GitHub runner on CT 110.

- **A bad version is undone:** the new version must stay up for 15 s. If it doesn't, the script prints its log, puts the previous version back, restarts it and exits with an error.
- **A copy that breaks off** changes nothing: the files are unpacked beside the running version first.
- The last version that ran before the current one stays in `/opt/sazed-worker.previous`.

No address is tracked in this repo:
- `PROXMOX_SSH` (`user@host` of the Proxmox host) comes from the environment or an untracked `.deploy.env` beside the scripts. `deploy.sh` and `install-tools.sh` both read it.
- `SAZED_URL` lives in `/etc/sazed-eco/sazed-worker.env` on CT 110, next to the worker key. The worker exits at startup without it, and `deploy.sh` refuses to deploy until it is there.

## License

MIT. See [LICENSE](LICENSE).

## Setup notes

- **agy:** headless runs need `read_url(*)` and `mcp(*)` in `permissions.allow` in `~worker/.gemini/antigravity-cli/settings.json`. Otherwise reading a page or calling an MCP tool is refused. Shell commands stay refused. MCP servers (such as `api-gateway`) are configured in `~worker/.gemini/config/mcp_config.json`. Its Google sign-in is cached in `~worker/.gemini/antigravity-cli/antigravity-oauth-token`.
- **Claude Code:** don't run it with `--bare`, which ignores `CLAUDE_CODE_OAUTH_TOKEN`.

The full design is in plans/07 of the My-AI workspace.
