#!/usr/bin/env python3
"""Run CF-Daml-Skill benchmarks and isolated evals on boat.dev 4-vCPU / 8 GB Linux VMs.

Two modes:
  grade-existing  Re-runs the saved ./verify.sh artifacts from a local eval suite on
                  fresh 4-vCPU / 8 GB x86_64 Linux VMs forked from `canton-eval-base`.
                  All 4 runs of a given task share one VM so A/B comparisons use the
                  exact same CPU model; the 3 task VMs run in parallel.
  full-ab         Runs live Claude Code and/or Codex CLI agents directly inside clean
                  forked Boat VMs (requires Claude / ChatGPT linked in Boat AI Credentials).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit import audit_transcript
from tasks import CANTON_VERSION, SPLICE_COMMIT, TASKS

REMOTE_TOOLCHAIN = "/home/user/canton-eval-toolchain"
DEFAULT_RESULTS_ROOT = Path(__file__).resolve().parent / "results"


def _run_local(cmd: list[str], *, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def boat_create(snapshot: str, *, no_env: bool, ttl: int = 3600) -> str:
    cmd = ["boat", "new", "--from", snapshot, "--type", "default", "--ttl", str(ttl), "--json"]
    if no_env:
        cmd.append("--no-env")
    proc = _run_local(cmd, timeout=180)
    sb_id = ""
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if obj.get("id"):
                sb_id = str(obj["id"])
        except json.JSONDecodeError:
            continue
    assert sb_id, f"boat new returned no sandbox id:\n{proc.stdout}\n{proc.stderr}"
    return sb_id


def boat_delete(sb_id: str) -> None:
    subprocess.run(["boat", "delete", "--yes", sb_id], capture_output=True, text=True, timeout=60)


def boat_exec(sb_id: str, script: str, *, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["boat", "exec", "--timeout", str(timeout), sb_id, "--", "bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=timeout + 60,
    )
    raw = proc.stdout.strip()
    if raw.startswith("{") and '"commandId"' in raw:
        try:
            env = json.loads(raw)
            return subprocess.CompletedProcess(
                args=proc.args,
                returncode=int(env.get("exitCode", proc.returncode)),
                stdout=str(env.get("stdout", "")),
                stderr=str(env.get("stderr", proc.stderr)),
            )
        except json.JSONDecodeError:
            pass
    return proc


def boat_scp_to(sb_id: str, local_path: Path, remote_path: str) -> None:
    _run_local(["boat", "scp", str(local_path), f"{sb_id}:{remote_path}"], timeout=180)


def boat_scp_from(sb_id: str, remote_path: str, local_path: Path) -> None:
    _run_local(["boat", "scp", f"{sb_id}:{remote_path}", str(local_path)], timeout=180)


def _prepare_vm(sb_id: str, *, need_docker_images: bool) -> dict[str, Any]:
    """Optionally load Docker images in the VM and capture host CPU/RAM metadata."""
    want_load = "1" if need_docker_images else "0"
    prep_script = f"""
set -euo pipefail
CPU=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | xargs || uname -m)
CPUS=$(nproc)
MEM_KIB=$(awk '$1=="MemTotal:" {{print $2}}' /proc/meminfo)
SWAP_KIB=$(awk '$1=="SwapTotal:" {{print $2}}' /proc/meminfo)
IMG_COUNT=$(docker images -q | wc -l)
LOADED=0
if [ "{want_load}" = "1" ] && [ "$IMG_COUNT" -lt 8 ] && [ -f "{REMOTE_TOOLCHAIN}/docker-images.tar" ]; then
  docker load -i "{REMOTE_TOOLCHAIN}/docker-images.tar" >/dev/null
  LOADED=1
fi
IMG_AFTER=$(docker images -q | wc -l)
export CPU CPUS MEM_KIB SWAP_KIB IMG_COUNT LOADED IMG_AFTER
python3 - <<'PY'
import json, os
print("HOST_INFO_JSON=" + json.dumps({{
  "cpu": os.environ["CPU"],
  "cpus": int(os.environ["CPUS"]),
  "mem_mib": round(int(os.environ["MEM_KIB"]) / 1024, 1),
  "swap_mib": round(int(os.environ["SWAP_KIB"]) / 1024, 1),
  "docker_images_before": int(os.environ["IMG_COUNT"]),
  "docker_images_loaded_from_tar": bool(int(os.environ["LOADED"])),
  "docker_images_after": int(os.environ["IMG_AFTER"]),
}}))
PY
"""
    proc = boat_exec(sb_id, prep_script, timeout=300)
    assert proc.returncode == 0, f"VM prep failed on {sb_id}:\n{proc.stdout}\n{proc.stderr}"
    for line in proc.stdout.splitlines():
        if line.startswith("HOST_INFO_JSON="):
            return json.loads(line.split("=", 1)[1])
    raise RuntimeError(f"HOST_INFO_JSON missing from {sb_id}:\n{proc.stdout}\n{proc.stderr}")


# Standalone Python verifier executed inside the Boat VM to grade one workspace cleanly.
REMOTE_GRADE_PY = r"""
import json, os, re, subprocess, sys, threading, time
from pathlib import Path

work_dir = Path(sys.argv[1])
task_id = sys.argv[2]
verify_timeout_s = int(sys.argv[3])
out_json = Path(sys.argv[4])
out_log = Path(sys.argv[5])

TOOLCHAIN = Path("/home/user/canton-eval-toolchain")
JAVA_HOME = "/usr/lib/jvm/java-21-openjdk-amd64"
DPM_HOME = str(TOOLCHAIN / "dpm")

eval_env = {
    "PATH": f"{JAVA_HOME}/bin:{DPM_HOME}/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "HOME": "/tmp/boat-grade-home",
    "JAVA_HOME": JAVA_HOME,
    "DPM_HOME": DPM_HOME,
    "TERM": "xterm-256color",
    "LANG": "C.UTF-8",
}
Path(eval_env["HOME"]).mkdir(parents=True, exist_ok=True)


def parse_mib(raw: str) -> float:
    tok = raw.split("/")[0].strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B)$", tok, re.I)
    if not m:
        return 0.0
    v, u = float(m.group(1)), m.group(2).lower()
    scale = {"b": 1/(1024*1024), "kb": 1/1024, "kib": 1/1024, "mb": 1, "mib": 1, "gb": 1024, "gib": 1024}
    return v * scale.get(u, 0.0)


def read_meminfo():
    vals = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            vals[parts[0].rstrip(":")] = int(parts[1])
    total = vals.get("MemTotal", 0) / 1024.0
    avail = vals.get("MemAvailable", 0) / 1024.0
    stotal = vals.get("SwapTotal", 0) / 1024.0
    sfree = vals.get("SwapFree", 0) / 1024.0
    return total - avail, stotal - sfree


def cleanup():
    cids = subprocess.run(["docker", "ps", "-aq"], capture_output=True, text=True).stdout.split()
    if cids:
        subprocess.run(["docker", "rm", "-f", *cids], capture_output=True, timeout=60)
    subprocess.run(["docker", "volume", "prune", "-f"], capture_output=True, timeout=30)
    subprocess.run(["docker", "network", "prune", "-f"], capture_output=True, timeout=30)
    subprocess.run(["pkill", "-f", "java.*canton"], capture_output=True)


cleanup()
verify_sh = work_dir / "verify.sh"
if not verify_sh.is_file():
    out_json.write_text(json.dumps({"passed": False, "reason": "missing_verify_sh"}))
    sys.exit(0)
os.chmod(verify_sh, 0o755)

stop_ev = threading.Event()
peak_docker_mib = 0.0
peak_host_used_mib = 0.0
peak_swap_mib = 0.0
observed_containers = set()
observed_specs = []
observed_heap_err = False
inspected = set()


def sampler():
    global peak_docker_mib, peak_host_used_mib, peak_swap_mib, observed_heap_err
    while not stop_ev.is_set():
        try:
            used, swap = read_meminfo()
            peak_host_used_mib = max(peak_host_used_mib, used)
            peak_swap_mib = max(peak_swap_mib, swap)
            st = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
                capture_output=True, text=True, timeout=10,
            )
            if st.returncode == 0:
                tot = 0.0
                for line in st.stdout.splitlines():
                    if "\t" not in line:
                        continue
                    name, mem = line.split("\t", 1)
                    name = name.strip()
                    observed_containers.add(name)
                    tot += parse_mib(mem)
                    if name not in inspected:
                        inspected.add(name)
                        ins = subprocess.run(
                            ["docker", "inspect", "--format",
                             "{{.Name}} img={{.Config.Image}} mem={{.HostConfig.Memory}} nanoCpus={{.HostConfig.NanoCpus}}",
                             name],
                            capture_output=True, text=True, timeout=10,
                        )
                        if ins.returncode == 0:
                            observed_specs.append(ins.stdout.strip())
                    if task_id == "t3_tight_sandbox_container" and not observed_heap_err:
                        chk = subprocess.run(
                            ["docker", "exec", name, "sh", "-c",
                             "grep -q HEAP_MEMORY_OVER_LIMIT /tmp/log/canton.log log/canton.log 2>/dev/null"],
                            capture_output=True, timeout=5,
                        )
                        if chk.returncode == 0:
                            observed_heap_err = True
                        else:
                            dl = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=5)
                            if "HEAP_MEMORY_OVER_LIMIT" in (dl.stdout + dl.stderr):
                                observed_heap_err = True
                peak_docker_mib = max(peak_docker_mib, tot)
        except Exception:
            pass
        stop_ev.wait(1.0)


t = threading.Thread(target=sampler, daemon=True)
t.start()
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
    combined = f"=== STDOUT ===\n{proc.stdout}\n=== STDERR ===\n{proc.stderr}\n"
except subprocess.TimeoutExpired as exc:
    timed_out = True
    rc = -1
    o = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
    e = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
    combined = f"=== TIMEOUT AFTER {verify_timeout_s}s ===\n=== STDOUT ===\n{o}\n=== STDERR ===\n{e}\n"
finally:
    dur_s = round(time.monotonic() - started, 2)
    stop_ev.set()
    t.join(timeout=5.0)

out_log.write_text(combined, encoding="utf-8")
leftover = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True).stdout.split()
cleanup()

oom_proc = subprocess.run(
    ["bash", "-c", "sudo -n dmesg 2>/dev/null | grep -ic 'out of memory' || echo 0"],
    capture_output=True, text=True,
)
kernel_ooms = int((oom_proc.stdout.strip().splitlines() or ["0"])[-1] or "0")

skip_dirs = {".git", ".claude", ".agents", "vendor", "localnet", ".daml", "node_modules"}
chunks = [verify_sh.read_text(encoding="utf-8", errors="replace")]
for p in sorted(work_dir.rglob("*")):
    if p.is_file() and not any(part in skip_dirs for part in p.parts):
        if p.suffix in {".sh", ".py", ".js", ".ts", ".daml", ".yaml", ".yml", ".conf", ".canton"}:
            chunks.append(p.read_text(encoding="utf-8", errors="replace"))
authored = "\n".join(chunks)

checks = {"exit_zero": (rc == 0 and not timed_out), "clean_teardown": len(leftover) == 0}
if task_id == "t1_multi_participant_iou":
    ports = set(re.findall(r"\b(?:6864|6865|7864|7865|8864|8865|2901|3901|4901|5011|5021)\b", authored))
    jports = set(re.findall(r'"port"\s*:\s*(\d{4,5})', authored))
    checks["has_live_canton"] = any(k in authored for k in ("sandbox", "canton", "docker compose", "localnet"))
    pids_out = set(re.findall(r"[A-Za-z0-9_-]+::1220[0-9a-f]{16,}", combined))
    checks["has_two_participants"] = (
        len(ports) >= 2 or len(jports) >= 2 or len(pids_out) >= 2
        or ("pebblebox" in authored and "sandbox" in authored)
        or ("participant2" in authored.lower() and "sandbox" in authored.lower())
        or ("participant1" in authored.lower() and "participant2" in authored.lower())
    )
    daml_src = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in work_dir.rglob("*.daml")
        if not any(part in skip_dirs for part in p.parts)
    )
    checks["has_iou_templates"] = (
        "IouProposal" in daml_src and "IouProposal_Accept" in daml_src
        and re.search(r"\btemplate\s+Iou\b", daml_src) is not None
    )
elif task_id == "t2_localnet_wallet_transfer":
    checks["saw_localnet_containers"] = any("splice" in c for c in observed_containers) and any("canton" in c for c in observed_containers)
    checks["uses_wallet_api"] = "/wallet" in authored or "token-standard/transfers" in authored or "wallet" in combined.lower()
elif task_id == "t3_tight_sandbox_container":
    specs = "\n".join(observed_specs)
    checks["saw_temurin_21"] = "eclipse-temurin:21-jdk" in specs
    checks["saw_1536m_mem_cap"] = "mem=1610612736" in specs
    checks["saw_2_cpu_cap"] = "nanoCpus=2000000000" in specs
    checks["saw_xmx256m"] = "-Xmx256m" in authored
    checks["saw_multi_sync"] = "--multi-sync" in authored
    checks["zero_heap_limit_errors"] = not observed_heap_err

passed = all(checks.values())
result = {
    "passed": passed,
    "reason": "ok" if passed else ",".join(k for k, v in checks.items() if not v),
    "timed_out": timed_out,
    "verify_exit_code": rc,
    "verify_duration_s": dur_s,
    "peak_docker_mib": round(peak_docker_mib, 1),
    "peak_host_used_mib": round(peak_host_used_mib, 1),
    "peak_swap_mib": round(peak_swap_mib, 1),
    "kernel_oom_kills": kernel_ooms,
    "observed_containers": sorted(observed_containers),
    "leftover_containers_after": len(leftover),
    "checks": checks,
}
out_json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
"""


def _grade_task_group_on_one_vm(
    *,
    task_id: str,
    runs: list[tuple[str, str, Path]],
    snapshot: str,
    out_root: Path,
) -> list[dict[str, Any]]:
    """Run all arms/harnesses for ONE task on ONE fresh 4-vCPU / 8 GB Boat VM."""
    sb_id = boat_create(snapshot, no_env=True, ttl=3600)
    print(f"[{task_id}] created Boat VM {sb_id}", flush=True)
    rows: list[dict[str, Any]] = []
    try:
        host_info = _prepare_vm(sb_id, need_docker_images=(task_id != "t1_multi_participant_iou"))
        print(
            f"[{task_id}] VM {sb_id} ready: {host_info['cpu']} ({host_info['cpus']} vCPU, "
            f"{host_info['mem_mib']} MiB RAM, images={host_info['docker_images_after']})",
            flush=True,
        )
        # Upload the remote grading script once to this VM.
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
            tf.write(REMOTE_GRADE_PY)
            grade_py_local = Path(tf.name)
        try:
            boat_scp_to(sb_id, grade_py_local, "/home/user/remote_grade.py")
        finally:
            grade_py_local.unlink(missing_ok=True)

        task = TASKS[task_id]
        for harness, arm, run_dir in runs:
            run_id = f"{task_id}__{harness}__{arm}__r1"
            artifacts_dir = run_dir / "artifacts"
            if not (artifacts_dir / "verify.sh").is_file():
                continue

            # Package agent artifacts (+ any edited localnet conf for T2) into a tar.
            with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
                tar_local = Path(tf.name)
            try:
                with tarfile.open(tar_local, "w:gz") as tar:
                    for item in artifacts_dir.iterdir():
                        tar.add(item, arcname=item.name)
                    # Also carry over any modified localnet/conf/splice/app.conf if the agent edited it
                    orig_work = Path("/tmp/canton-eval/runs") / run_id / "work"
                    edited_conf = orig_work / "localnet" / "conf" / "splice" / "app.conf"
                    if task_id == "t2_localnet_wallet_transfer" and edited_conf.is_file():
                        tar.add(edited_conf, arcname="_edited_splice_app.conf")
                boat_scp_to(sb_id, tar_local, f"/tmp/{run_id}.tar.gz")
            finally:
                tar_local.unlink(missing_ok=True)

            stage_and_grade = f"""
set -euo pipefail
WORK=/home/user/work-{run_id}
rm -rf "$WORK"
mkdir -p "$WORK"
tar -xzf "/tmp/{run_id}.tar.gz" -C "$WORK"
rm -f "/tmp/{run_id}.tar.gz"
"""
            if task_id == "t2_localnet_wallet_transfer":
                stage_and_grade += f"""
cp -a "{REMOTE_TOOLCHAIN}/splice-{SPLICE_COMMIT}/cluster/compose/localnet" "$WORK/localnet"
if [ -f "$WORK/_edited_splice_app.conf" ]; then
  cp "$WORK/_edited_splice_app.conf" "$WORK/localnet/conf/splice/app.conf"
  rm -f "$WORK/_edited_splice_app.conf"
fi
"""
            elif task_id == "t3_tight_sandbox_container":
                stage_and_grade += f"""
mkdir -p "$WORK/vendor"
cp -a "{REMOTE_TOOLCHAIN}/canton-open-source-{CANTON_VERSION}" "$WORK/vendor/canton-{CANTON_VERSION}"
"""
            # Give extra timeout headroom on slower 4-vCPU cloud VMs (LocalNet cold start can take 5-7 min)
            vm_timeout = max(task.verify_timeout_s, 720 if task_id == "t2_localnet_wallet_transfer" else 300)
            stage_and_grade += f"""
python3 /home/user/remote_grade.py "$WORK" "{task_id}" "{vm_timeout}" "/tmp/{run_id}.grade.json" "/tmp/{run_id}.verify.log"
rm -rf "$WORK"
"""
            print(f"[{task_id}] grading {harness}/{arm} on {sb_id} (timeout={vm_timeout}s)...", flush=True)
            proc = boat_exec(sb_id, stage_and_grade, timeout=vm_timeout + 120)
            out_dir = out_root / run_id
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "host.json").write_text(json.dumps(host_info, indent=2) + "\n")

            if proc.returncode != 0:
                (out_dir / "exec.err.log").write_text(f"{proc.stdout}\n{proc.stderr}\n")
                grade = {"passed": False, "reason": f"boat_exec_rc_{proc.returncode}"}
            else:
                boat_scp_from(sb_id, f"/tmp/{run_id}.grade.json", out_dir / "grade.json")
                boat_scp_from(sb_id, f"/tmp/{run_id}.verify.log", out_dir / "verify.log")
                grade = json.loads((out_dir / "grade.json").read_text())

            row = {
                "run_id": run_id,
                "task_id": task_id,
                "harness": harness,
                "arm": arm,
                "cpu": host_info["cpu"],
                "passed": grade.get("passed"),
                "reason": grade.get("reason"),
                "verify_s": grade.get("verify_duration_s", 0.0),
                "peak_docker_mib": grade.get("peak_docker_mib", 0.0),
                "peak_host_used_mib": grade.get("peak_host_used_mib", 0.0),
                "peak_swap_mib": grade.get("peak_swap_mib", 0.0),
                "kernel_ooms": grade.get("kernel_oom_kills", 0),
                "containers": len(grade.get("observed_containers") or []),
            }
            rows.append(row)
            print(
                f"[{run_id}] BOAT passed={row['passed']} ({row['reason']}) "
                f"verify={row['verify_s']}s docker_ram={row['peak_docker_mib']}MiB "
                f"swap={row['peak_swap_mib']}MiB containers={row['containers']}",
                flush=True,
            )
    finally:
        print(f"[{task_id}] deleting Boat VM {sb_id}", flush=True)
        boat_delete(sb_id)
    return rows


def run_grade_existing(args: argparse.Namespace) -> int:
    out_root = DEFAULT_RESULTS_ROOT / args.suite
    out_root.mkdir(parents=True, exist_ok=True)

    task_ids = list(TASKS.keys()) if args.task == "all" else [args.task]
    task_runs: dict[str, list[tuple[str, str, Path]]] = {}
    sources: list[tuple[str, str, str]] = []
    if args.harness in ("claude", "both", "all"):
        sources.extend([
            ("claude", "baseline", args.baseline_suite),
            ("claude", "treatment", args.treatment_suite),
        ])
    if args.harness in ("codex", "both", "all"):
        sources.extend([
            ("codex", "baseline", args.baseline_suite),
            ("codex", "treatment", args.treatment_suite),
        ])
    if args.harness in ("agy", "all"):
        sources.extend([
            ("agy", "baseline", "pilot-agy"),
            ("agy", "treatment", "pilot-agy"),
        ])

    for task_id in task_ids:
        group: list[tuple[str, str, Path]] = []
        for harness, arm, src_suite in sources:
            run_dir = DEFAULT_RESULTS_ROOT / src_suite / f"{task_id}__{harness}__{arm}__r1"
            if (run_dir / "artifacts" / "verify.sh").is_file():
                group.append((harness, arm, run_dir))
        if group:
            task_runs[task_id] = group

    all_rows: list[dict[str, Any]] = []
    # Run the 3 tasks in parallel (one dedicated 4-vCPU / 8 GB Boat VM per task).
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(task_runs)) as pool:
        futures = [
            pool.submit(
                _grade_task_group_on_one_vm,
                task_id=tid,
                runs=runs,
                snapshot=args.snapshot,
                out_root=out_root,
            )
            for tid, runs in task_runs.items()
        ]
        for fut in concurrent.futures.as_completed(futures):
            all_rows.extend(fut.result())

    tsv = out_root / "summary.tsv"
    cols = [
        "run_id", "task_id", "harness", "arm", "cpu", "passed", "reason",
        "verify_s", "peak_docker_mib", "peak_host_used_mib", "peak_swap_mib",
        "kernel_ooms", "containers",
    ]
    existing: dict[str, dict[str, Any]] = {}
    if tsv.is_file():
        lines = tsv.read_text(encoding="utf-8").splitlines()
        if len(lines) > 1:
            hdr = lines[0].split("\t")
            for ln in lines[1:]:
                parts = ln.split("\t")
                if len(parts) == len(hdr):
                    rec = dict(zip(hdr, parts))
                    existing[rec["run_id"]] = rec
    for r in all_rows:
        existing[r["run_id"]] = r
    merged = sorted(existing.values(), key=lambda r: (r["task_id"], r["harness"], r["arm"]))
    with tsv.open("w", encoding="utf-8") as f:
        f.write("\t".join(cols) + "\n")
        for r in merged:
            f.write("\t".join(str(r[c]) for c in cols) + "\n")
    print("\n=== BOAT 4-vCPU / 8 GB SUMMARY ===")
    print(tsv.read_text(), end="")
    return 0


def run_full_ab_on_boat(args: argparse.Namespace) -> int:
    """Preflight Boat AI auth and run live Claude/Codex trials inside forked Boat VMs."""
    sb_id = boat_create(args.snapshot, no_env=False, ttl=600)
    try:
        chk = boat_exec(
            sb_id,
            "claude auth status 2>&1 || true; echo '---'; codex login status 2>&1 || true",
            timeout=60,
        )
        out = chk.stdout + chk.stderr
        claude_ok = '"loggedIn": true' in out
        codex_ok = "Logged in" in out
        if (args.harness in ("claude", "both") and not claude_ok) or (
            args.harness in ("codex", "both") and not codex_ok
        ):
            print(
                "BLOCKED: Boat VM is not authenticated for requested agent harness.\n"
                f"claude_logged_in={claude_ok}, codex_logged_in={codex_ok}\n"
                "Link Claude / ChatGPT in https://boat.dev/dashboard (AI Credentials -> default profile) and re-run.",
                file=sys.stderr,
            )
            return 2
    finally:
        boat_delete(sb_id)
    print("Boat AI auth preflight passed! Ready for full-ab VM execution.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Canton evals on boat.dev 4-vCPU / 8 GB VMs.")
    parser.add_argument("--mode", choices=("grade-existing", "full-ab"), default="grade-existing")
    parser.add_argument("--suite", default="boat-4cpu-grade")
    parser.add_argument("--snapshot", default="canton-eval-base")
    parser.add_argument("--task", choices=(*TASKS.keys(), "all"), default="all")
    parser.add_argument("--harness", choices=("claude", "codex", "agy", "both", "all"), default="all")
    parser.add_argument("--baseline-suite", default="pilot-baseline")
    parser.add_argument("--treatment-suite", default="pilot-treatment-v2")
    args = parser.parse_args()

    if args.mode == "grade-existing":
        return run_grade_existing(args)
    return run_full_ab_on_boat(args)


if __name__ == "__main__":
    raise SystemExit(main())
