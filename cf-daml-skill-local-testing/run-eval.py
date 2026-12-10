#!/usr/bin/env python3
"""Hermetic A/B eval runner for CF-Daml-Skill on Claude Code and Codex CLI.

Guarantees zero leakage from host CLAUDE.md, AGENTS.md, user skills, plugins,
MCP servers, auto-memory, or prior session history.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from audit import audit_transcript
from grade import cleanup_runtime, grade_workspace
from tasks import TASKS, stage_workspace

REAL_HOME = Path.home()
DEFAULT_TOOLCHAIN = Path("/tmp/canton-eval/toolchain")
DEFAULT_RUN_ROOT = Path("/tmp/canton-eval/runs")
DEFAULT_RESULTS_ROOT = Path(__file__).resolve().parent / "results"


def _dir_digest(directory: Path) -> str:
    """Stable SHA-256 over all non-git files in a skill directory."""
    hasher = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if ".git" in path.parts or not path.is_file():
            continue
        rel = path.relative_to(directory).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()[:12]


def _build_eval_env(toolchain_dir: Path, home_dir: Path) -> dict[str, str]:
    """Construct a scrubbed environment pointing only at the staged toolchain."""
    java_home = toolchain_dir / "jdk21" / "Contents" / "Home"
    dpm_home = toolchain_dir / "dpm"
    assert (java_home / "bin" / "java").is_file(), f"missing java in {java_home}"
    assert (dpm_home / "bin" / "dpm").is_file(), f"missing dpm in {dpm_home}"

    # Keep standard system bins + user CLI bin paths for claude/codex/docker.
    path_entries = [
        str(java_home / "bin"),
        str(dpm_home / "bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    # Ensure docker compose/buildx CLI plugins work under a foreign HOME without
    # touching the host's ~/.docker/config.json.
    if home_dir != REAL_HOME:
        plugins_dir = home_dir / ".docker" / "cli-plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        for plugin in ("docker-compose", "docker-buildx"):
            src = Path("/Applications/OrbStack.app/Contents/MacOS/xbin") / plugin
            dst = plugins_dir / plugin
            if src.exists() and not dst.exists():
                os.symlink(src, dst)

    return {
        "PATH": ":".join(path_entries),
        "HOME": str(home_dir),
        "JAVA_HOME": str(java_home),
        "DPM_HOME": str(dpm_home),
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
    }


def _claude_command(model: str, prompt: str) -> list[str]:
    claude_bin = shutil.which("claude")
    assert claude_bin, "claude CLI not found on PATH"
    # Claude Code permission rules require a leading '//' for absolute filesystem paths.
    abs_home = f"/{REAL_HOME}"
    settings = {
        "autoMemoryEnabled": False,
        "permissions": {
            "deny": [
                f"Read({abs_home}/Code/**)",
                f"Grep({abs_home}/Code/**)",
                f"Glob({abs_home}/Code/**)",
                f"Read({abs_home}/.claude/**)",
                f"Read({abs_home}/.codex/**)",
                f"Read({abs_home}/.agents/**)",
                f"Read({abs_home}/.dpm/**)",
            ]
        },
    }
    return [
        claude_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--setting-sources",
        "project",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode",
        "bypassPermissions",
        "--settings",
        json.dumps(settings),
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def _agy_command(model: str, prompt: str) -> list[str]:
    agy_bin = shutil.which("agy")
    assert agy_bin, "agy CLI not found on PATH"
    settings = {"allowNonWorkspaceAccess": False}
    return [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--dangerously-skip-permissions",
        "--settings",
        json.dumps(settings),
        "--output-format",
        "stream-json",
    ]


def _codex_command(model: str | None, prompt: str) -> list[str]:
    codex_bin = shutil.which("codex")
    assert codex_bin, "codex CLI not found on PATH"
    cmd = [
        codex_bin,
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--disable",
        "memories",
        "--disable",
        "plugins",
        "--disable",
        "hooks",
        "--dangerously-bypass-approvals-and-sandbox",
        "--json",
    ]
    if model:
        cmd.extend(["-m", model])
    cmd.append(prompt)
    return cmd


def _save_workspace_artifacts(work_dir: Path, dest_dir: Path) -> None:
    """Copy key agent-authored files (excluding vendored dirs and build caches)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    skip_top = {".git", ".claude", ".agents", "vendor", "localnet", ".daml", "node_modules"}
    for item in work_dir.iterdir():
        if item.name in skip_top:
            continue
        target = dest_dir / item.name
        if item.is_file():
            shutil.copy2(item, target)
        elif item.is_dir():
            shutil.copytree(
                item,
                target,
                ignore=shutil.ignore_patterns(".daml", "node_modules", "__pycache__", "*.tar", "*.dar"),
            )


def run_trial(
    *,
    suite_dir: Path,
    harness: str,
    arm: str,
    task_id: str,
    trial: int,
    skill_dir: Path,
    toolchain_dir: Path,
    claude_model: str,
    codex_model: str | None,
    agy_model: str = "gemini-4-neon-medium",
) -> dict[str, object]:
    task = TASKS[task_id]
    run_id = f"{task_id}__{harness}__{arm}__r{trial}"
    run_out_dir = suite_dir / run_id
    run_out_dir.mkdir(parents=True, exist_ok=True)

    work_dir = DEFAULT_RUN_ROOT / run_id / "work"
    stage_workspace(
        work_dir=work_dir,
        task_id=task_id,
        harness=harness,
        skill_dir=skill_dir,
        toolchain_dir=toolchain_dir,
    )

    # Clean host Docker/Canton state before trial begins.
    cleanup_runtime(work_dir)

    # Prepare harness environment.
    tmp_home: Path | None = None
    if harness == "claude":
        # Claude Code reads macOS Keychain via standard HOME + USER/LOGNAME, while
        # --setting-sources project + --strict-mcp-config + autoMemoryEnabled:false isolate it.
        agent_env = _build_eval_env(toolchain_dir, REAL_HOME)
        if os.environ.get("USER"):
            agent_env["USER"] = os.environ["USER"]
            agent_env["LOGNAME"] = os.environ["USER"]
        if os.environ.get("TMPDIR"):
            agent_env["TMPDIR"] = os.environ["TMPDIR"]
        cmd = _claude_command(claude_model, task.prompt)
    elif harness == "agy":
        agent_env = _build_eval_env(toolchain_dir, REAL_HOME)
        if os.environ.get("USER"):
            agent_env["USER"] = os.environ["USER"]
            agent_env["LOGNAME"] = os.environ["USER"]
        if os.environ.get("TMPDIR"):
            agent_env["TMPDIR"] = os.environ["TMPDIR"]
        cmd = _agy_command(agy_model, task.prompt)
    else:
        # Codex CLI gets a foreign HOME + CODEX_HOME containing only a symlink to auth.json.
        tmp_home = Path(tempfile.mkdtemp(prefix=f"codex-home-{run_id}-"))
        codex_home = tmp_home / ".codex"
        codex_home.mkdir(parents=True)
        auth_src = REAL_HOME / ".codex" / "auth.json"
        assert auth_src.is_file(), f"missing Codex auth file at {auth_src}"
        os.symlink(auth_src, codex_home / "auth.json")
        agent_env = _build_eval_env(toolchain_dir, tmp_home)
        agent_env["CODEX_HOME"] = str(codex_home)
        cmd = _codex_command(codex_model, task.prompt)

    # Grader always runs with a scrubbed foreign HOME (never REAL_HOME).
    grade_home = Path(tempfile.mkdtemp(prefix=f"grade-home-{run_id}-"))
    grade_env = _build_eval_env(toolchain_dir, grade_home)

    meta = {
        "run_id": run_id,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "harness": harness,
        "arm": arm,
        "task_id": task_id,
        "trial": trial,
        "skill_dir": str(skill_dir),
        "skill_digest": _dir_digest(skill_dir),
        "work_dir": str(work_dir),
        "timeout_s": task.timeout_s,
    }
    (run_out_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    transcript_path = run_out_dir / "transcript.jsonl"
    stderr_path = run_out_dir / "agent.stderr.log"

    print(f"[{run_id}] starting (timeout={task.timeout_s}s)...", flush=True)
    started = time.monotonic()
    agent_timed_out = False
    try:
        with transcript_path.open("w", encoding="utf-8") as out_f, stderr_path.open(
            "w", encoding="utf-8"
        ) as err_f:
            proc = subprocess.run(
                cmd,
                cwd=work_dir,
                env=agent_env,
                stdout=out_f,
                stderr=err_f,
                timeout=task.timeout_s,
            )
            agent_rc = proc.returncode
    except subprocess.TimeoutExpired:
        agent_timed_out = True
        agent_rc = -1
    finally:
        agent_duration_s = round(time.monotonic() - started, 2)
        if tmp_home and tmp_home.exists():
            shutil.rmtree(tmp_home, ignore_errors=True)

    # Check if agent left containers running before independent grading.
    leftover_after_agent = subprocess.run(
        ["docker", "ps", "-q"], capture_output=True, text=True, timeout=15
    ).stdout.split()
    cleanup_runtime(work_dir)

    audit = audit_transcript(
        transcript_path=transcript_path,
        harness=harness,
        verify_script_path=work_dir / "verify.sh",
    )
    audit["agent_exit_code"] = agent_rc
    audit["agent_timed_out"] = agent_timed_out
    audit["agent_duration_s"] = agent_duration_s
    audit["leftover_containers_after_agent"] = len(leftover_after_agent)
    (run_out_dir / "audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")

    print(
        f"[{run_id}] agent done in {agent_duration_s}s "
        f"(rc={agent_rc}, turns={audit['turns']}, tools={audit['tool_calls']}, leaked={audit['contaminated']}); grading...",
        flush=True,
    )

    grade = grade_workspace(
        work_dir=work_dir,
        task_id=task_id,
        verify_timeout_s=task.verify_timeout_s,
        eval_env=grade_env,
        log_path=run_out_dir / "verify.log",
    )
    shutil.rmtree(grade_home, ignore_errors=True)
    (run_out_dir / "grade.json").write_text(json.dumps(grade, indent=2) + "\n", encoding="utf-8")
    _save_workspace_artifacts(work_dir, run_out_dir / "artifacts")

    row = {
        "run_id": run_id,
        "task_id": task_id,
        "harness": harness,
        "arm": arm,
        "trial": trial,
        "model": audit["model"]
        or (
            claude_model
            if harness == "claude"
            else (agy_model if harness == "agy" else (codex_model or "default"))
        ),
        "passed": grade["passed"],
        "grade_reason": grade["reason"],
        "contaminated": audit["contaminated"],
        "agent_duration_s": agent_duration_s,
        "verify_duration_s": grade["verify_duration_s"],
        "peak_docker_mib": grade["peak_docker_mib"],
        "turns": audit["turns"],
        "tool_calls": audit["tool_calls"],
        "input_tokens": audit["input_tokens"],
        "cached_input_tokens": audit["cached_input_tokens"],
        "output_tokens": audit["output_tokens"],
        "skill_loaded": audit["skill_loaded"],
        "local_testing_read": audit["local_testing_read"],
        "hit_traffic_error": audit["hit_traffic_error"],
        "hit_heap_limit_error": audit["hit_heap_limit_error"],
        "used_multi_sync": audit["used_multi_sync"],
        "used_g1gc": audit["used_g1gc"],
        "used_topup_1s": audit["used_topup_1s"],
    }

    tsv_path = suite_dir / "summary.tsv"
    cols = list(row.keys())
    write_header = not tsv_path.exists()
    with tsv_path.open("a", encoding="utf-8") as f:
        if write_header:
            f.write("\t".join(cols) + "\n")
        f.write("\t".join(str(row[c]) for c in cols) + "\n")

    print(
        f"[{run_id}] VERDICT passed={row['passed']} ({row['grade_reason']}) "
        f"agent={agent_duration_s}s verify={grade['verify_duration_s']}s "
        f"peak_ram={grade['peak_docker_mib']}MiB traffic_err={audit['hit_traffic_error']} "
        f"heap_err={audit['hit_heap_limit_error']}",
        flush=True,
    )
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description="Run isolated CF-Daml-Skill evals.")
    parser.add_argument("--suite", required=True, help="Result suite subdirectory name")
    parser.add_argument("--harness", choices=("claude", "codex", "agy", "both", "all"), default="both")
    parser.add_argument("--arm", choices=("baseline", "treatment", "both"), default="baseline")
    parser.add_argument("--task", choices=(*TASKS.keys(), "all"), default="all")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--toolchain", type=Path, default=DEFAULT_TOOLCHAIN)
    parser.add_argument(
        "--baseline-skill",
        type=Path,
        default=DEFAULT_TOOLCHAIN / "cf-daml-skill-baseline",
    )
    parser.add_argument(
        "--treatment-skill",
        type=Path,
        default=Path(__file__).resolve().parent / "cf-daml-skill-treatment",
    )
    parser.add_argument("--claude-model", default="sonnet")
    parser.add_argument("--codex-model", default=None)
    parser.add_argument("--agy-model", default="gemini-4-neon-medium")
    args = parser.parse_args()

    if args.harness == "all":
        harnesses = ["claude", "codex", "agy"]
    elif args.harness == "both":
        harnesses = ["claude", "codex"]
    else:
        harnesses = [args.harness]
    arms = ["baseline", "treatment"] if args.arm == "both" else [args.arm]
    task_ids = list(TASKS.keys()) if args.task == "all" else [args.task]

    suite_dir = DEFAULT_RESULTS_ROOT / args.suite
    suite_dir.mkdir(parents=True, exist_ok=True)

    # Interleave arms per trial so host load / API latency drift affects both equally.
    for trial in range(1, args.trials + 1):
        for task_id in task_ids:
            for harness in harnesses:
                for arm in arms:
                    skill_dir = args.baseline_skill if arm == "baseline" else args.treatment_skill
                    run_trial(
                        suite_dir=suite_dir,
                        harness=harness,
                        arm=arm,
                        task_id=task_id,
                        trial=trial,
                        skill_dir=skill_dir,
                        toolchain_dir=args.toolchain,
                        claude_model=args.claude_model,
                        codex_model=args.codex_model,
                        agy_model=args.agy_model,
                    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
