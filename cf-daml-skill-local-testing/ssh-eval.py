#!/usr/bin/env python3
"""Stage an isolated Canton/Splice toolchain and grade saved eval runs over SSH.

Designed for bare-metal Linux hosts reachable via SSH (for example over Tailscale)
without modifying system packages, host ~/.dpm, or pre-existing Docker state:
  - Toolchain lives solely under /tmp/canton-eval-ssh/toolchain (no sudo needed).
  - Pre-existing Docker containers, volumes, and networks are snapshotted before each
    run and preserved; cleanup removes only objects created during that run.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tasks import CANTON_VERSION, SPLICE_COMMIT, TASKS

SPLICE_VERSION = "0.10.3"

REMOTE_ROOT = "/tmp/canton-eval-ssh"
REMOTE_TOOLCHAIN = f"{REMOTE_ROOT}/toolchain"
DEFAULT_RESULTS_ROOT = Path(__file__).resolve().parent / "results"
TEMURIN_21_LINUX_X64_URL = (
    "https://api.adoptium.net/v3/binary/latest/21/ga/linux/x64/jdk/hotspot/normal/eclipse?project=jdk"
)
CANTON_URL = (
    f"https://github.com/digital-asset/canton/releases/download/v{CANTON_VERSION}/"
    f"canton-open-source-{CANTON_VERSION}.tar.gz"
)
SPLICE_URL = f"https://github.com/canton-network/splice/archive/{SPLICE_COMMIT}.tar.gz"

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30"]


def ssh_exec(host: str, script: str, *, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ssh", *SSH_OPTS, host, "bash", "-s"],
        input=script,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def scp_to(host: str, local_path: Path, remote_path: str, *, timeout: int = 180) -> None:
    subprocess.run(
        ["scp", *SSH_OPTS, str(local_path), f"{host}:{remote_path}"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )


def scp_from(host: str, remote_path: str, local_path: Path, *, timeout: int = 180) -> None:
    subprocess.run(
        ["scp", *SSH_OPTS, f"{host}:{remote_path}", str(local_path)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )


STAGE_SCRIPT = f"""
set -euo pipefail
ROOT="{REMOTE_ROOT}"
TC="{REMOTE_TOOLCHAIN}"
mkdir -p "$TC"

if [ ! -x "$TC/jdk21/bin/java" ]; then
  echo "==> Downloading Temurin 21 JDK (linux/x64)"
  rm -rf "$TC/jdk21" "$TC/jdk21.tar.gz" "$TC/jdk21-extract"
  curl -fsSL "{TEMURIN_21_LINUX_X64_URL}" -o "$TC/jdk21.tar.gz"
  mkdir -p "$TC/jdk21-extract"
  tar -xzf "$TC/jdk21.tar.gz" -C "$TC/jdk21-extract"
  mv "$TC/jdk21-extract"/* "$TC/jdk21"
  rm -rf "$TC/jdk21.tar.gz" "$TC/jdk21-extract"
fi

export JAVA_HOME="$TC/jdk21"
export DPM_HOME="$TC/dpm"
export PATH="$JAVA_HOME/bin:$DPM_HOME/bin:/usr/local/bin:/usr/bin:/bin"

if [ ! -x "$DPM_HOME/bin/dpm" ]; then
  echo "==> Installing isolated dpm"
  curl -fsSL https://get.digitalasset.com/install/install.sh | DPM_HOME="$DPM_HOME" sh
fi

for ver in 3.7.4 3.8.0; do
  if ! dpm version 2>/dev/null | grep -q "$ver"; then
    echo "==> Installing dpm SDK $ver"
    dpm install "$ver"
  fi
done

if [ ! -d "$TC/canton-open-source-{CANTON_VERSION}" ]; then
  echo "==> Downloading Canton {CANTON_VERSION}"
  curl -fsSL "{CANTON_URL}" -o "$TC/canton.tar.gz"
  tar -xzf "$TC/canton.tar.gz" -C "$TC"
  rm -f "$TC/canton.tar.gz"
fi

if [ ! -d "$TC/splice-{SPLICE_COMMIT}" ]; then
  echo "==> Downloading Splice {SPLICE_VERSION} ({SPLICE_COMMIT})"
  curl -fsSL "{SPLICE_URL}" -o "$TC/splice.tar.gz"
  tar -xzf "$TC/splice.tar.gz" -C "$TC"
  rm -f "$TC/splice.tar.gz"
fi

echo "==> Pulling Docker images (eclipse-temurin:21-jdk + LocalNet {SPLICE_VERSION})"
docker pull --quiet eclipse-temurin:21-jdk
LOCALNET_DIR="$TC/splice-{SPLICE_COMMIT}/cluster/compose/localnet"
IMAGE_TAG={SPLICE_VERSION} SV_PROFILE=on APP_PROVIDER_PROFILE=on APP_USER_PROFILE=on \\
  docker compose \\
    --env-file "$LOCALNET_DIR/compose.env" \\
    --env-file "$LOCALNET_DIR/env/common.env" \\
    --file "$LOCALNET_DIR/compose.yaml" \\
    --profile sv --profile app-provider --profile app-user \\
    pull --quiet

CPU=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | xargs || uname -m)
CPUS=$(nproc)
MEM_KIB=$(awk '$1=="MemTotal:" {{print $2}}' /proc/meminfo)
SWAP_KIB=$(awk '$1=="SwapTotal:" {{print $2}}' /proc/meminfo)
export CPU CPUS MEM_KIB SWAP_KIB
python3 - <<'PY'
import json, os, platform
print("HOST_INFO_JSON=" + json.dumps({{
  "cpu": os.environ["CPU"],
  "cpus": int(os.environ["CPUS"]),
  "mem_mib": round(int(os.environ["MEM_KIB"]) / 1024, 1),
  "swap_mib": round(int(os.environ["SWAP_KIB"]) / 1024, 1),
  "kernel": platform.release(),
}}))
PY
"""

# Executed on the remote bare-metal host to grade one workspace with safe pre/post Docker diff cleanup.
REMOTE_GRADE_PY = r"""
import json, os, re, subprocess, sys, threading, time
from pathlib import Path

work_dir = Path(sys.argv[1])
task_id = sys.argv[2]
verify_timeout_s = int(sys.argv[3])
out_json = Path(sys.argv[4])
out_log = Path(sys.argv[5])

TOOLCHAIN = Path("/tmp/canton-eval-ssh/toolchain")
JAVA_HOME = str(TOOLCHAIN / "jdk21")
DPM_HOME = str(TOOLCHAIN / "dpm")

eval_env = {
    "PATH": f"{JAVA_HOME}/bin:{DPM_HOME}/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "HOME": "/tmp/canton-eval-ssh/grade-home",
    "JAVA_HOME": JAVA_HOME,
    "DPM_HOME": DPM_HOME,
    "TERM": "xterm-256color",
    "LANG": "C.UTF-8",
}
Path(eval_env["HOME"]).mkdir(parents=True, exist_ok=True)


def docker_ids(args: list[str]) -> set[str]:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30)
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def parse_mib(raw: str) -> float:
    tok = raw.split("/")[0].strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B)$", tok, re.I)
    if not m:
        return 0.0
    v, u = float(m.group(1)), m.group(2).lower()
    scale = {"b": 1 / (1024 * 1024), "kb": 1 / 1024, "kib": 1 / 1024, "mb": 1, "mib": 1, "gb": 1024, "gib": 1024}
    return v * scale.get(u, 0.0)


def read_meminfo() -> tuple[float, float]:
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


pre_containers = docker_ids(["ps", "-aq"])
pre_volumes = docker_ids(["volume", "ls", "-q"])
pre_networks = docker_ids(["network", "ls", "-q"])


def cleanup_new_objects() -> None:
    new_containers = sorted(docker_ids(["ps", "-aq"]) - pre_containers)
    if new_containers:
        subprocess.run(["docker", "rm", "-f", *new_containers], capture_output=True, timeout=60)
    new_volumes = sorted(docker_ids(["volume", "ls", "-q"]) - pre_volumes)
    if new_volumes:
        subprocess.run(["docker", "volume", "rm", "-f", *new_volumes], capture_output=True, timeout=60)
    new_networks = sorted(docker_ids(["network", "ls", "-q"]) - pre_networks)
    if new_networks:
        subprocess.run(["docker", "network", "rm", *new_networks], capture_output=True, timeout=30)
    subprocess.run(["pkill", "-u", str(os.getuid()), "-f", "java.*canton"], capture_output=True)


verify_sh = work_dir / "verify.sh"
if not verify_sh.is_file():
    out_json.write_text(json.dumps({"passed": False, "reason": "missing_verify_sh"}))
    sys.exit(0)
os.chmod(verify_sh, 0o755)

stop_ev = threading.Event()
peak_docker_mib = 0.0
peak_host_used_mib = 0.0
peak_swap_mib = 0.0
observed_containers: set[str] = set()
observed_specs: list[str] = []
observed_heap_err = False
inspected: set[str] = set()


def sampler() -> None:
    global peak_docker_mib, peak_host_used_mib, peak_swap_mib, observed_heap_err
    while not stop_ev.is_set():
        try:
            used, swap = read_meminfo()
            peak_host_used_mib = max(peak_host_used_mib, used)
            peak_swap_mib = max(peak_swap_mib, swap)
            st = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.ID}}\t{{.Name}}\t{{.MemUsage}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if st.returncode == 0:
                tot = 0.0
                for line in st.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) != 3:
                        continue
                    cid, name, mem = parts[0].strip(), parts[1].strip(), parts[2].strip()
                    if cid in pre_containers:
                        continue
                    observed_containers.add(name)
                    tot += parse_mib(mem)
                    if name not in inspected:
                        inspected.add(name)
                        ins = subprocess.run(
                            [
                                "docker",
                                "inspect",
                                "--format",
                                "{{.Name}} img={{.Config.Image}} mem={{.HostConfig.Memory}} nanoCpus={{.HostConfig.NanoCpus}}",
                                name,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if ins.returncode == 0:
                            observed_specs.append(ins.stdout.strip())
                    if task_id == "t3_tight_sandbox_container" and not observed_heap_err:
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
leftover = sorted(docker_ids(["ps", "-q"]) - pre_containers)
cleanup_new_objects()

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
        len(ports) >= 2
        or len(jports) >= 2
        or len(pids_out) >= 2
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
        "IouProposal" in daml_src
        and "IouProposal_Accept" in daml_src
        and re.search(r"\btemplate\s+Iou\b", daml_src) is not None
    )
elif task_id == "t2_localnet_wallet_transfer":
    checks["saw_localnet_containers"] = any("splice" in c for c in observed_containers) and any(
        "canton" in c for c in observed_containers
    )
    checks["uses_wallet_api"] = (
        "/wallet" in authored or "token-standard/transfers" in authored or "wallet" in combined.lower()
    )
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
    "observed_containers": sorted(observed_containers),
    "leftover_containers_after": len(leftover),
    "checks": checks,
}
out_json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
"""


def stage_remote(host: str) -> dict[str, Any]:
    print(f"[{host}] staging isolated toolchain under {REMOTE_TOOLCHAIN}...", flush=True)
    proc = ssh_exec(host, STAGE_SCRIPT, timeout=1800)
    if proc.returncode != 0:
        raise RuntimeError(f"Staging failed on {host}:\n{proc.stdout}\n{proc.stderr}")
    for line in proc.stdout.splitlines():
        if line.startswith("HOST_INFO_JSON="):
            return json.loads(line.split("=", 1)[1])
    raise RuntimeError(f"HOST_INFO_JSON missing from staging output:\n{proc.stdout}\n{proc.stderr}")


def collect_runs(args: argparse.Namespace) -> list[tuple[str, str, str, Path]]:
    task_ids = list(TASKS.keys()) if args.task == "all" else [args.task]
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

    runs: list[tuple[str, str, str, Path]] = []
    for task_id in task_ids:
        for harness, arm, src_suite in sources:
            run_dir = DEFAULT_RESULTS_ROOT / src_suite / f"{task_id}__{harness}__{arm}__r1"
            if (run_dir / "artifacts" / "verify.sh").is_file():
                runs.append((task_id, harness, arm, run_dir))
    return runs


def main() -> int:
    parser = argparse.ArgumentParser(description="Grade saved Canton eval runs on a bare-metal Linux host over SSH.")
    parser.add_argument("--host", required=True, help="SSH target, e.g. debian@debian")
    parser.add_argument("--suite", default="debian-ryzen-5950x")
    parser.add_argument("--task", choices=(*TASKS.keys(), "all"), default="all")
    parser.add_argument("--harness", choices=("claude", "codex", "agy", "both", "all"), default="all")
    parser.add_argument("--baseline-suite", default="pilot-baseline")
    parser.add_argument("--treatment-suite", default="pilot-treatment-v2")
    args = parser.parse_args()

    out_root = DEFAULT_RESULTS_ROOT / args.suite
    out_root.mkdir(parents=True, exist_ok=True)

    host_info = stage_remote(args.host)
    print(
        f"[{args.host}] ready: {host_info['cpu']} ({host_info['cpus']} CPUs, "
        f"{host_info['mem_mib']} MiB RAM, kernel {host_info['kernel']})",
        flush=True,
    )

    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(REMOTE_GRADE_PY)
        grade_py_local = Path(tf.name)
    try:
        scp_to(args.host, grade_py_local, f"{REMOTE_ROOT}/remote_grade.py")
    finally:
        grade_py_local.unlink(missing_ok=True)

    runs = collect_runs(args)
    rows: list[dict[str, Any]] = []
    for task_id, harness, arm, run_dir in runs:
        run_id = f"{task_id}__{harness}__{arm}__r1"
        artifacts_dir = run_dir / "artifacts"
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
            tar_local = Path(tf.name)
        try:
            with tarfile.open(tar_local, "w:gz") as tar:
                for item in artifacts_dir.iterdir():
                    tar.add(item, arcname=item.name)
                orig_work = Path("/tmp/canton-eval/runs") / run_id / "work"
                edited_conf = orig_work / "localnet" / "conf" / "splice" / "app.conf"
                if task_id == "t2_localnet_wallet_transfer" and edited_conf.is_file():
                    tar.add(edited_conf, arcname="_edited_splice_app.conf")
            scp_to(args.host, tar_local, f"{REMOTE_ROOT}/{run_id}.tar.gz")
        finally:
            tar_local.unlink(missing_ok=True)

        stage_and_grade = f"""
set -euo pipefail
WORK="{REMOTE_ROOT}/work-{run_id}"
rm -rf "$WORK"
mkdir -p "$WORK"
tar -xzf "{REMOTE_ROOT}/{run_id}.tar.gz" -C "$WORK"
rm -f "{REMOTE_ROOT}/{run_id}.tar.gz"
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
        run_timeout = max(TASKS[task_id].verify_timeout_s, 600 if task_id == "t2_localnet_wallet_transfer" else 300)
        stage_and_grade += f"""
python3 "{REMOTE_ROOT}/remote_grade.py" "$WORK" "{task_id}" "{run_timeout}" "{REMOTE_ROOT}/{run_id}.grade.json" "{REMOTE_ROOT}/{run_id}.verify.log"
rm -rf "$WORK"
"""
        print(f"[{args.host}] grading {run_id} (timeout={run_timeout}s)...", flush=True)
        proc = ssh_exec(args.host, stage_and_grade, timeout=run_timeout + 120)
        out_dir = out_root / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "host.json").write_text(json.dumps(host_info, indent=2) + "\n")

        if proc.returncode != 0:
            (out_dir / "exec.err.log").write_text(f"{proc.stdout}\n{proc.stderr}\n")
            grade: dict[str, Any] = {"passed": False, "reason": f"ssh_exec_rc_{proc.returncode}"}
        else:
            scp_from(args.host, f"{REMOTE_ROOT}/{run_id}.grade.json", out_dir / "grade.json")
            scp_from(args.host, f"{REMOTE_ROOT}/{run_id}.verify.log", out_dir / "verify.log")
            ssh_exec(args.host, f"rm -f '{REMOTE_ROOT}/{run_id}.grade.json' '{REMOTE_ROOT}/{run_id}.verify.log'", timeout=30)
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
            "containers": len(grade.get("observed_containers") or []),
        }
        rows.append(row)
        print(
            f"[{run_id}] BARE-METAL passed={row['passed']} ({row['reason']}) "
            f"verify={row['verify_s']}s docker_ram={row['peak_docker_mib']}MiB "
            f"containers={row['containers']}",
            flush=True,
        )

    tsv = out_root / "summary.tsv"
    cols = [
        "run_id",
        "task_id",
        "harness",
        "arm",
        "cpu",
        "passed",
        "reason",
        "verify_s",
        "peak_docker_mib",
        "peak_host_used_mib",
        "peak_swap_mib",
        "containers",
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
    for r in rows:
        existing[r["run_id"]] = r
    merged = sorted(existing.values(), key=lambda r: (r["task_id"], r["harness"], r["arm"]))
    with tsv.open("w", encoding="utf-8") as f:
        f.write("\t".join(cols) + "\n")
        for r in merged:
            f.write("\t".join(str(r[c]) for c in cols) + "\n")
    print("\n=== BARE-METAL LINUX SUMMARY ===")
    print(tsv.read_text(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
