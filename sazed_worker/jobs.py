"""One job from start to the finish payload Sazed receives."""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .adapters import agy, claude
from .agent_process import JobFailed
from .changes import changed_files, without_secrets
from .check_result import check_result
from .checks import Checks, checks_prompt
from .config import JOBS_DIR, log
from .dispatch.job import run_dispatch
from .job_spec import job_limits, job_spec
from .pr_checks import pr_checks, pr_diff
from .repo import prepare_repo, repo_instructions, workspace
from .report import repair_prompt, report_problem
from .run import JobEvents, Run
from .tests import TestRun

# Stops that don't mean "give up": Sazed pauses a change job stopped this way (plans/10 P1.7),
# and a rate_limit one resumes on its own after the reset (P1.2).
PAUSING_STOPS = ("timed_out", "tool_cap", "shutdown", "rate_limit")

_EMPTY_RETRY_PROMPT = (
    "Some tools you tried are not available here. Using only what you have already found, "
    "answer the original question now in the requested format, with sources."
)


def _review_checks(
    job: dict[str, Any], run: Run, repo_dir: Path, ws: Path
) -> tuple[str, dict[str, Any]]:
    """A PR review starts with the worker's checks and tests on the PR; any other job, none."""
    if job.get("profile") != "review" or not (job.get("params") or {}).get("pr_number"):
        return "", {}
    with run.heartbeat():
        try:
            diff = pr_diff(job, repo_dir)
        except Exception:  # the diff only adds to a review; never let it fail it
            log.exception("job %s: PR diff crashed", job["id"])
            diff = ""
        try:
            section, meta = pr_checks(job, repo_dir, ws)
        except Exception as e:  # the checks only add to a review; never let them fail it
            log.exception("job %s: PR checks crashed", job["id"])
            section, meta = "", {"pr_checks_skipped": f"worker error: {type(e).__name__}"}
    return diff + section, meta | {"pr_diff_chars": len(diff)}


def run_job(job: dict[str, Any]) -> dict[str, Any]:
    """Run one job to completion and return the finish payload for Sazed."""
    if job.get("kind") == "dispatch":
        return run_dispatch(job)
    ws = workspace(job["id"])
    job_limits(job)
    run = Run(JobEvents(job["id"]), f"job {job['id']}")
    changes: dict[str, str | None] = {}
    lint_meta: dict[str, Any] = {}

    if job["agent"] == "agy":
        resume = job.get("resume_session_id")
        target_dir = ws
        prompt = job["prompt"]
        if job.get("profile") == "review":
            # Read-only rests on agy's print mode (pinned by test_worker_launch_pins).
            repo_dir, target_dir, resume = prepare_repo(job, ws)
            if job.get("resume_session_id") and not resume:
                prompt = f"(The earlier session could not be resumed; start fresh.)\n\n{prompt}"
            if not resume:
                section, lint_meta = _review_checks(job, run, repo_dir, ws)
                prompt = repo_instructions(repo_dir, agy.READS_CONTEXT) + section + prompt
        elif resume and job.get("parent_id"):
            parent = JOBS_DIR / str(uuid.UUID(str(job["parent_id"])))
            target_dir = parent if parent.is_dir() else ws
        code = run.run(job_spec(job, prompt, resume, target_dir))
        result = run.result or {}
        # agy ends with an empty answer when its last step was a tool headless mode refused.
        # Resume the same conversation once and ask it to answer with what it has.
        if (not result.get("response") and not run.stop_reason and run.session_id
                and result.get("denied")):
            log.info("job %s: empty answer after denied %s, resuming once", job["id"],
                     result.get("denied"))
            run.result = None
            code = run.run(job_spec(job, _EMPTY_RETRY_PROMPT, run.session_id, target_dir))
    elif job["agent"] == "claude":
        if job["profile"] not in claude.CAPABILITIES:
            return {"status": "failed", "error": f"profile '{job['profile']}' is not supported yet"}
        repo_dir, cwd, resume = prepare_repo(job, ws)
        prompt = job["prompt"]
        if job.get("resume_session_id") and not resume:
            prompt = f"(The earlier session could not be resumed; start fresh.)\n\n{prompt}"
        if not resume:
            section, lint_meta = _review_checks(job, run, repo_dir, ws)
            prompt = repo_instructions(repo_dir, claude.READS_CONTEXT) + section + prompt
        code = run.run(job_spec(job, prompt, resume, cwd))
        if job["profile"] == "change" and (run.result or {}).get("ok"):
            # The worker's checks and the repo's own tests (both run by the worker; the agent has
            # no shell) feed one fix round.
            checks, tests = Checks(repo_dir, cwd), TestRun(repo_dir, cwd)
            with run.heartbeat():
                try:
                    changes = changed_files(repo_dir, cwd)
                    issues = checks.run(changes)
                    if checks.formatted:
                        changes = changed_files(repo_dir, cwd)  # gofmt rewrote some files
                    failures = tests.run() or []
                    lint_meta = {"lint_found": len(issues), "tests_failing": len(failures)}
                    if (issues or failures) and not run.stop_reason and run.session_id:
                        log.info(
                            "job %s: %d check finding(s), %d new test failure(s), one fix round",
                            job["id"], len(issues), len(failures),
                        )
                        first = run.result
                        run.result = None
                        fix = checks_prompt(issues + failures)
                        code = run.run(job_spec(job, fix, run.session_id, cwd))
                        if (run.result or {}).get("ok"):
                            changes = changed_files(repo_dir, cwd)
                        else:
                            run.result = first  # keep the original answer if the fix round failed
                        lint_meta["lint_left"] = checks.run(changes)
                        if failures:
                            tests.run()
                        changes = changed_files(repo_dir, cwd)
                    lint_meta |= checks.meta() | {"tests": tests.meta()}
                finally:
                    checks.cleanup()
                    tests.cleanup()
            # Sazed builds the PR description from the reply's JSON block: one repair round if
            # its shape is off. A failed repair keeps the reply (Sazed falls back to its prose).
            problem = report_problem((run.result or {}).get("response") or "")
            if problem and not run.stop_reason and run.session_id:
                log.info("job %s: result block unusable (%s), one repair round", job["id"],
                         problem)
                first = run.result
                run.result = None
                code = run.run(job_spec(job, repair_prompt(problem), run.session_id, cwd))
                repaired = run.result or {}
                if repaired.get("ok") and not report_problem(repaired.get("response") or ""):
                    changes = changed_files(repo_dir, cwd)  # in case it edited anyway
                else:
                    run.result = first
                lint_meta["result_repaired"] = run.result is not first
        if job["profile"] == "change" and run.stop_reason in PAUSING_STOPS:
            # Sazed pauses the job and saves this as a draft PR, so a resume picks it up.
            try:
                changes = changed_files(repo_dir, cwd)
            except JobFailed as e:
                log.warning("job %s: couldn't collect the work so far: %s", job["id"], e)
    else:
        return {"status": "failed", "error": f"agent '{job['agent']}' is not supported"}

    result = run.result or {}
    response = result.get("response") or ""
    meta = lint_meta | {
        "tool_calls": run.tool_calls,
        "tools_used": run.tools_used,
        "usage": run.usage or None,
        "duration_seconds": round(run.duration_seconds, 3) if run.rounds else None,
        "denied": result.get("denied"),
        "turns": run.turns if run.rounds else None,
        "rounds": run.rounds,
        "exit_code": code,
        "rate_limits": run.rate_limits or None,
        "rate_limited": run.rate_limited,
        "stop_reason": run.stop_reason,
    }
    if (summary := check_result(lint_meta)) is not None:
        meta["check_result"] = summary
    base = {"agent_session_id": run.session_id, "meta": meta}
    partial = {"result": response or None}
    if job.get("profile") == "change" and run.stop_reason in PAUSING_STOPS:
        base["changes"] = without_secrets(changes)
        meta["changed_files"] = sorted(changes)
    if run.stop_reason in ("cancelled", "shutdown"):
        return base | {"status": "failed", "error": run.stop_reason}
    if run.stop_reason == "timed_out":
        return base | partial | {"status": "timed_out", "error": "hit the job timeout"}
    if run.stop_reason == "rate_limit":
        limited = run.rate_limited or {}
        window = (limited.get("window") or "usage").replace("_", " ")
        error = f"hit Pryce's {window} plan limit"
        if isinstance(limited.get("resets_at"), (int, float)):
            reset = datetime.fromtimestamp(limited["resets_at"], UTC).strftime("%Y-%m-%d %H:%M")
            error += f"; it resets at {reset} UTC"
        return base | partial | {"status": "failed", "error": error}
    if run.stop_reason == "tool_cap":
        return base | partial | {"status": "failed",
                                 "error": f"stopped at the {run.spec.max_tool_calls}-tool-call cap"}
    if result.get("ok") and response:
        out = base | {"status": "succeeded", "result": response}
        if job.get("profile") == "change":
            out["changes"] = without_secrets(changes)
            meta["changed_files"] = sorted(changes)
        return out
    error = (
        result.get("error") or run.stderr.strip()[-1000:] or f"agent exited {code} with no answer"
    )
    return base | partial | {"status": "failed", "error": error}
