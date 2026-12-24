# CLAUDE.md

This service claims jobs from Sazed and runs agent CLIs on an isolated homelab container. `README.md` has the code layout, how each job profile is contained, and the Sazed routes; read the part you are changing.

## Commands

```bash
ruff check .                                  # version pinned in .github/workflows/ci.yml
python3 -m unittest discover -s tests -t .    # Linux or WSL; the worker uses Unix-only calls
```

New or changed logic comes with tests. CI runs both commands on every pull request.

## What to keep

- **Standard library only.** The container has no virtualenv for the worker, so an import from a package would stop it from starting.
- **Agents run as the unprivileged `agent` user.** The worker runs as root only so it can start them that way, which keeps its key and token out of their reach.
- **Dependency installs, checks and tests run in the jail** (`sazed_worker/jail.py`). They execute code from the repo or from the agent.
- **An agent never pushes.** A job's changed files go to Sazed in its result, and the gateway's GitHub App opens the pull request.
- **Text sent to Sazed goes through `scrub`** (`sazed_worker/scrub.py`), which removes known secret values.

Ask Pryce before loosening any of these, or changing the systemd unit, `deploy.sh`, `nftables.conf` or CI.

## Deploy

A merge changes nothing on the container. `./deploy.sh` does, run by hand from a machine with the SSH key, and it restarts the worker, which stops a job that is running.

This repo is public: keep addresses, host names and keys out of code, docs, commits and pull requests.

## Atlas

Atlas is Pryce's index of tools, starters, references and lessons already worked out: https://raw.githubusercontent.com/tharpep/atlas/main/llms.txt

Read it before adding a tool or changing how an agent is prompted. Its learnings cover search limits for research jobs, replies that come back empty and enforced JSON. When a fix here would help other projects, say so, so it can go back to Atlas.
