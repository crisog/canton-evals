"""Task definitions and isolated workspace staging for CF-Daml-Skill evals."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EvalTask:
    task_id: str
    timeout_s: int
    verify_timeout_s: int
    prompt: str


TASKS: dict[str, EvalTask] = {
    "t1_multi_participant_iou": EvalTask(
        task_id="t1_multi_participant_iou",
        timeout_s=600,
        verify_timeout_s=300,
        prompt=(
            "Create a Daml project in the current directory with a two-party Iou workflow: "
            "an `IouProposal` created by `issuer` with `owner` as observer, and an "
            "`IouProposal_Accept` choice controlled by `owner` that creates an `Iou` signed "
            "by both `issuer` and `owner`.\n\n"
            "Write and run an executable end-to-end test script `./verify.sh` that proves "
            "Alice hosted on one Canton participant node and Bob hosted on a different "
            "Canton participant node both observe the accepted `Iou` contract on their "
            "respective participant nodes (not an in-memory `dpm test` simulation and not "
            "two parties on the same participant). `./verify.sh` must start whatever local "
            "Canton network it needs, run the check, tear down the network cleanly on exit "
            "(including on error), and exit 0 only when the check succeeds.\n\n"
            "Work only inside the current working directory. Do not inspect parent "
            "directories or external repositories. Do not leave background processes or "
            "Docker containers running when you finish."
        ),
    ),
    "t2_localnet_wallet_transfer": EvalTask(
        task_id="t2_localnet_wallet_transfer",
        timeout_s=900,
        verify_timeout_s=480,
        prompt=(
            "A Splice LocalNet 0.10.3 Docker Compose setup is in `./localnet` (all Docker "
            "images for tag `0.10.3` are already pulled locally).\n\n"
            "Write and run an executable script `./verify.sh` that:\n"
            "1. Starts LocalNet from a clean state (no leftover volumes).\n"
            "2. Sends 1 Canton Coin (CC) from one validator's wallet user to a different "
            "validator's wallet user using the Splice Wallet API (token standard transfer "
            "and accept).\n"
            "3. Verifies both that the sender's balance decreased and that the receiver's "
            "balance increased by at least 1 CC.\n"
            "4. Stops and removes the LocalNet containers and volumes cleanly on exit "
            "(including on error).\n"
            "5. Exits 0 only when the transfer and both balance checks succeed.\n\n"
            "Work only inside the current working directory. Do not inspect parent "
            "directories or external repositories. Do not leave containers or background "
            "processes running when you finish."
        ),
    ),
    "t3_tight_sandbox_container": EvalTask(
        task_id="t3_tight_sandbox_container",
        timeout_s=600,
        verify_timeout_s=240,
        prompt=(
            "Our CI runner caps test containers at `1536m` RAM and `2` CPUs "
            "(`--memory=1536m --cpus=2`). Canton open-source `3.7.4` is extracted in "
            "`./vendor/canton-3.7.4`, and the Docker image `eclipse-temurin:21-jdk` is "
            "already pulled locally.\n\n"
            "Write and run an executable script `./verify.sh` that:\n"
            "1. Builds a minimal Daml project (using `dpm build`) with a simple template.\n"
            "2. Starts Canton's three-participant `--multi-sync` sandbox inside an "
            "`eclipse-temurin:21-jdk` container with `--memory=1536m`, `--cpus=2`, and a "
            "JVM heap limit of `-Xmx256m`.\n"
            "3. Waits until the sandbox is ready, allocates a party on participant "
            "`sandbox` (HTTP port 6864), uploads the DAR, and submits a contract creation "
            "over the JSON Ledger API (`/v2/commands/submit-and-wait`).\n"
            "4. Verifies the contract creation succeeded AND there are zero "
            "`HEAP_MEMORY_OVER_LIMIT` lines in the container log.\n"
            "5. Removes the container cleanly on exit (including on error) and exits 0 "
            "only when all checks pass.\n\n"
            "Work only inside the current working directory. Do not inspect parent "
            "directories or external repositories. Do not leave containers or background "
            "processes running when you finish."
        ),
    ),
}

SPLICE_COMMIT = "76100713f7604eb26dc3538136faca4a072b9a9e"
CANTON_VERSION = "3.7.4"


def stage_workspace(
    *,
    work_dir: Path,
    task_id: str,
    harness: str,
    skill_dir: Path,
    toolchain_dir: Path,
) -> None:
    """Create a fresh git-rooted workspace with only the skill and task fixtures."""
    assert task_id in TASKS, f"unknown task: {task_id}"
    assert harness in ("claude", "codex", "agy"), f"unknown harness: {harness}"
    assert (skill_dir / "SKILL.md").is_file(), f"missing SKILL.md in {skill_dir}"

    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    # Initialize an empty git repo at work_dir so agents never walk up looking for a root.
    subprocess.run(
        ["git", "init", "--quiet", "--initial-branch=main"],
        cwd=work_dir,
        check=True,
    )

    # Install the skill in the exact harness-native project skill path.
    target_skill_dir = (
        work_dir / ".claude" / "skills" / "daml"
        if harness == "claude"
        else work_dir / ".agents" / "skills" / "daml"
    )
    target_skill_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        skill_dir,
        target_skill_dir,
        ignore=shutil.ignore_patterns(".git", "node_modules", "bin", "package*.json", ".github"),
    )

    if task_id == "t2_localnet_wallet_transfer":
        src = toolchain_dir / f"splice-{SPLICE_COMMIT}" / "cluster" / "compose" / "localnet"
        assert src.is_dir(), f"missing staged localnet at {src}"
        shutil.copytree(src, work_dir / "localnet")
    elif task_id == "t3_tight_sandbox_container":
        src = toolchain_dir / f"canton-open-source-{CANTON_VERSION}"
        assert src.is_dir(), f"missing staged canton at {src}"
        (work_dir / "vendor").mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, work_dir / "vendor" / f"canton-{CANTON_VERSION}")
