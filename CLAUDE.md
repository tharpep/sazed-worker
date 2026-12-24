# CLAUDE.md

This service claims jobs from Sazed and runs agent CLIs on an isolated homelab container. `README.md` has the code layout, how each job profile is contained, and the Sazed routes; read the part you are changing.

## Commands

```bash
ruff check .                                  # version pinned in .github/workflows/ci.yml
python3 -m unittest discover -s tests -t .    # Python 3.12+, on Linux or WSL
```

New or changed logic comes with tests. CI runs both commands on every pull request.

## What to keep

- **Standard library only.** The container has no virtualenv for the worker, so an import from a package would stop it from starting.
- **A job's agent runs as the unprivileged `agent` user**, so it can't read the worker's key or env file. A Claude agent is given the Claude token; git, checks and tests never are.
- **A job's dependency installs, checks and tests run in the jail** (`sazed_worker/jail.py`), because they execute code from the repo or from the agent. A dispatch plan run by hand has no jail: it runs them directly on your machine.
- **A job never pushes.** Its changed files go to Sazed, and the gateway's GitHub App opens the pull request.
- **The worker's POSTs to Sazed go through `sazed_api.post`**, which removes known secret values from the JSON text. Changed files travel as base64, so `without_secrets` checks each one first, and a job whose files hold a known secret fails instead of finishing or pausing.

Ask Pryce before loosening any of these, or changing the systemd unit, `deploy.sh`, a firewall file (`nftables.conf`, `browse/box/nftables.conf`) or CI.

## Deploy

A merge changes nothing on the container. `./deploy.sh` ships `worker.py`, the package's `.py` files (not `fake_agent.py` or `probe.py`) and the systemd unit, then restarts the worker, which stops a job that is running. Run it only when Pryce says to. Changes to `nftables.conf`, `install-tools.sh` and `browse/` don't go out with it.

This repo is public: keep addresses, host names and keys out of code, docs, commits and pull requests.

## Atlas

Atlas is Pryce's index of tools, starters, references and lessons already worked out: https://raw.githubusercontent.com/tharpep/atlas/main/llms.txt

Read it before adding a tool or changing how an agent is prompted. Its learnings include search limits for research jobs, replies that come back empty and enforced JSON. When a fix here would help other projects, say so, so it can go back to Atlas.
