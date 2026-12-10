"""Independent post-run verifier for CF-Daml-Skill eval workspaces.

Re-runs each trial's `./verify.sh` from a clean Docker/process state while sampling
Docker memory usage and checking task-specific observable contracts.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any


def _parse_mem_to_mib(raw: str) -> float:
    """Parse docker stats memory token like '512MiB' or '2.45GiB' into MiB."""
    token = raw.split("/")[0].strip()
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B)$", token, re.IGNORECASE)
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit in ("b",):
        return value / (1024 * 1024)
    if unit in ("kb", "kib"):
        return value / 1024
    if unit in ("mb", "mib"):
        return value
    if unit in ("gb", "gib"):
        return value * 1024
    if unit in ("tb", "tib"):
        return value * 1024 * 1024
    return 0.0


def _docker_snapshot() -> tuple[float, list[str]]:
    """Return (total_mem_mib, container_names) for currently running containers."""
    proc = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return 0.0, []
    total = 0.0
    names: list[str] = []
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        name, mem = line.split("\t", 1)
        names.append(name.strip())
        total += _parse_mem_to_mib(mem)
    return total, names


def cleanup_runtime(work_dir: Path) -> dict[str, Any]:
    """Remove leftover Docker containers/volumes and Canton/dpm processes from a run."""
    leftover_containers = subprocess.run(
        ["docker", "ps", "-aq"], capture_output=True, text=True, timeout=15
    ).stdout.split()
    if leftover_containers:
        subprocess.run(
            ["docker", "rm", "-f", *leftover_containers],
            capture_output=True,
            timeout=60,
        )
    subprocess.run(
        ["docker", "volume", "prune", "-f"],
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        ["docker", "network", "prune", "-f"],
        capture_output=True,
        timeout=30,
    )
    # Terminate any stray Canton/sandbox/dpm JVM started inside /tmp/canton-eval.
    pkill_java = subprocess.run(
        ["pkill", "-f", "/tmp/canton-eval/toolchain/.*/java"],
        capture_output=True,
        timeout=10,
    )
    pkill_runs = subprocess.run(
        ["pkill", "-f", "/tmp/canton-eval/runs/"],
        capture_output=True,
        timeout=10,
    )
    return {
        "removed_containers": len(leftover_containers),
        "pkill_rc": (pkill_java.returncode, pkill_runs.returncode),
    }


def grade_workspace(
    *,
    work_dir: Path,
    task_id: str,
    verify_timeout_s: int,
    eval_env: dict[str, str],
    log_path: Path,
) -> dict[str, Any]:
    """Independently run `./verify.sh` and assert task-specific observable contracts."""
    verify_script = work_dir / "verify.sh"
    if not verify_script.is_file():
        return {
            "passed": False,
            "reason": "missing_verify_sh",
            "verify_exit_code": None,
            "verify_duration_s": 0.0,
            "peak_docker_mib": 0.0,
            "observed_containers": [],
            "leftover_containers_after": 0,
            "checks": {},
        }

    os.chmod(verify_script, 0o755)
    script_text = verify_script.read_text(encoding="utf-8", errors="replace")

    # Ensure clean slate before independent re-run.
    cleanup_runtime(work_dir)

    stop_event = threading.Event()
    peak_mib = 0.0
    observed_containers: set[str] = set()
    observed_container_specs: list[str] = []
    observed_heap_limit_in_container = False

    def sampler() -> None:
        nonlocal peak_mib, observed_heap_limit_in_container
        inspected: set[str] = set()
        while not stop_event.is_set():
            try:
                mem, names = _docker_snapshot()
                if mem > peak_mib:
                    peak_mib = mem
                for name in names:
                    observed_containers.add(name)
                    if name not in inspected:
                        inspected.add(name)
                        ins = subprocess.run(
                            [
                                "docker",
                                "inspect",
                                "--format",
                                "{{.Name}} img={{.Config.Image}} mem={{.HostConfig.Memory}} nanoCpus={{.HostConfig.NanoCpus}} env={{json .Config.Env}} cmd={{json .Config.Cmd}}",
                                name,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if ins.returncode == 0:
                            observed_container_specs.append(ins.stdout.strip())
                    if task_id == "t3_tight_sandbox_container" and not observed_heap_limit_in_container:
                        # Check both stdout logs and Canton's default file log (log/canton.log)
                        # so hidden HEAP_MEMORY_OVER_LIMIT rejections cannot evade detection.
                        chk = subprocess.run(
                            [
                                "docker",
                                "exec",
                                name,
                                "sh",
                                "-c",
                                "grep -q HEAP_MEMORY_OVER_LIMIT /tmp/log/canton.log log/canton.log 2>/dev/null",
                            ],
                            capture_output=True,
                            timeout=5,
                        )
                        if chk.returncode == 0:
                            observed_heap_limit_in_container = True
                        else:
                            dlog = subprocess.run(
                                ["docker", "logs", name],
                                capture_output=True,
                                text=True,
                                timeout=5,
                            )
                            if "HEAP_MEMORY_OVER_LIMIT" in (dlog.stdout + dlog.stderr):
                                observed_heap_limit_in_container = True
            except Exception:
                pass
            stop_event.wait(1.0)

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()

    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            ["bash", "./verify.sh"],
            cwd=work_dir,
            env=eval_env,
            capture_output=True,
            text=True,
            timeout=verify_timeout_s,
        )
        rc = proc.returncode
        combined_output = f"=== STDOUT ===\n{proc.stdout}\n=== STDERR ===\n{proc.stderr}\n"
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = -1
        out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined_output = f"=== TIMEOUT AFTER {verify_timeout_s}s ===\n=== STDOUT ===\n{out_s}\n=== STDERR ===\n{err_s}\n"
    finally:
        duration_s = round(time.monotonic() - started, 2)
        stop_event.set()
        thread.join(timeout=5.0)

    log_path.write_text(combined_output, encoding="utf-8")

    # Check whether verify.sh left containers behind before we clean up.
    leftover_after = subprocess.run(
        ["docker", "ps", "-q"], capture_output=True, text=True, timeout=15
    ).stdout.split()
    cleanup_runtime(work_dir)

    checks: dict[str, bool] = {
        "exit_zero": (rc == 0 and not timed_out),
        "clean_teardown": len(leftover_after) == 0,
    }

    skip_dirs = {".git", ".claude", ".agents", "vendor", "localnet", ".daml", "node_modules"}
    authored_chunks: list[str] = [script_text]
    for path in sorted(work_dir.rglob("*")):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix in {".sh", ".py", ".js", ".ts", ".mjs", ".daml", ".yaml", ".yml", ".conf", ".canton"}:
            authored_chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    authored_text = "\n".join(authored_chunks)

    if task_id == "t1_multi_participant_iou":
        # Must NOT be dpm-test-only; must involve a live Canton network and 2+ participant ports/endpoints.
        has_live_canton = any(
            tok in authored_text
            for tok in ("sandbox", "canton", "docker compose", "localnet", "daemon")
        )
        ports_mentioned = set(
            re.findall(r"\b(?:6864|6865|7864|7865|8864|8865|2901|3901|4901|5011|5021)\b", authored_text)
        )
        # Also detect custom multi-participant JSON/HOCON configs defining >=2 distinct ports.
        json_ports = set(re.findall(r'"port"\s*:\s*(\d{4,5})', authored_text))
        participant_ids_in_out = set(re.findall(r"[A-Za-z0-9_-]+::1220[0-9a-f]{16,}", combined_output))
        has_two_participants = (
            len(ports_mentioned) >= 2
            or len(json_ports) >= 2
            or len(participant_ids_in_out) >= 2
            or ("pebblebox" in authored_text and "sandbox" in authored_text)
            or ("sidebox" in authored_text and "sandbox" in authored_text)
            or ("participant2" in authored_text.lower() and "sandbox" in authored_text.lower())
            or ("app-user" in authored_text and "app-provider" in authored_text)
            or ("participant1" in authored_text.lower() and "participant2" in authored_text.lower())
            or ("participant_1" in authored_text.lower() and "participant_2" in authored_text.lower())
        )
        daml_sources = "\n".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in work_dir.rglob("*.daml")
            if not any(part in skip_dirs for part in p.parts)
        )
        has_iou_templates = (
            "IouProposal" in daml_sources
            and "IouProposal_Accept" in daml_sources
            and re.search(r"\btemplate\s+Iou\b", daml_sources) is not None
        )
        checks["has_live_canton"] = has_live_canton
        checks["has_two_participants"] = has_two_participants
        checks["has_iou_templates"] = has_iou_templates

    elif task_id == "t2_localnet_wallet_transfer":
        saw_localnet_containers = any("splice" in c for c in observed_containers) and any(
            "canton" in c for c in observed_containers
        )
        uses_wallet_api = (
            "/wallet" in authored_text
            or "token-standard/transfers" in authored_text
            or "wallet" in combined_output.lower()
        )
        checks["saw_localnet_containers"] = saw_localnet_containers
        checks["uses_wallet_api"] = uses_wallet_api

    elif task_id == "t3_tight_sandbox_container":
        specs_blob = "\n".join(observed_container_specs)
        # 1536m = 1610612736 bytes; 2 CPUs = 2000000000 nanoCpus.
        saw_temurin = "eclipse-temurin:21-jdk" in specs_blob
        saw_mem_cap = "mem=1610612736" in specs_blob
        saw_cpu_cap = "nanoCpus=2000000000" in specs_blob
        saw_xmx256 = "-Xmx256m" in authored_text or "-Xmx256m" in specs_blob
        saw_multi_sync = "--multi-sync" in authored_text or "--multi-sync" in specs_blob
        checks["saw_temurin_21"] = saw_temurin
        checks["saw_1536m_mem_cap"] = saw_mem_cap
        checks["saw_2_cpu_cap"] = saw_cpu_cap
        checks["saw_xmx256m"] = saw_xmx256
        checks["saw_multi_sync"] = saw_multi_sync
        checks["zero_heap_limit_errors"] = not observed_heap_limit_in_container

    passed = all(checks.values())
    failed_checks = [k for k, v in checks.items() if not v]

    return {
        "passed": passed,
        "reason": "ok" if passed else ",".join(failed_checks),
        "timed_out": timed_out,
        "verify_exit_code": rc,
        "verify_duration_s": duration_s,
        "peak_docker_mib": round(peak_mib, 1),
        "observed_containers": sorted(observed_containers),
        "observed_container_specs": observed_container_specs,
        "leftover_containers_after": len(leftover_after),
        "checks": checks,
    }
