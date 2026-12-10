#!/usr/bin/env python3
"""Re-audit all transcripts with the current audit.py and print a clean 4-model A/B summary."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit import audit_transcript


def _agent_label(harness: str, model: str) -> str:
    if harness == "claude":
        return "claude-opus" if "opus" in model.lower() else "claude-sonnet"
    return harness


def collect(suite_dir: Path) -> list[dict]:
    rows = []
    if not suite_dir.is_dir():
        return rows
    for run_dir in sorted(suite_dir.iterdir()):
        if not run_dir.is_dir() or not (run_dir / "meta.json").is_file():
            continue
        meta = json.loads((run_dir / "meta.json").read_text())
        old_audit = json.loads((run_dir / "audit.json").read_text())
        grade = json.loads((run_dir / "grade.json").read_text())
        verify_sh = run_dir / "artifacts" / "verify.sh"
        fresh_audit = audit_transcript(
            transcript_path=run_dir / "transcript.jsonl",
            harness=meta["harness"],
            verify_script_path=verify_sh if verify_sh.is_file() else None,
        )
        for k in ("agent_exit_code", "agent_timed_out", "agent_duration_s", "leftover_containers_after_agent"):
            fresh_audit[k] = old_audit.get(k)
        (run_dir / "audit.json").write_text(json.dumps(fresh_audit, indent=2) + "\n")
        rows.append({"meta": meta, "audit": fresh_audit, "grade": grade})
    return rows


def main() -> int:
    root = Path(__file__).resolve().parent / "results"
    suites = (
        sys.argv[1:]
        if len(sys.argv) > 1
        else ["pilot-baseline", "pilot-treatment-v2", "pilot-agy", "pilot-opus55"]
    )

    by_key: dict[tuple[str, str, str], dict] = {}
    for s in suites:
        for r in collect(root / s):
            m = r["meta"]
            label = _agent_label(m["harness"], r["audit"].get("model", ""))
            by_key[(m["task_id"], label, m["arm"])] = r

    header = [
        "task", "harness", "arm", "skill_digest", "passed", "reason", "leaked",
        "skill", "ref_read", "agent_s", "verify_s", "tools",
        "in_tok", "out_tok", "cost_usd", "peak_mib",
        "multi_sync", "g1gc", "topup1s", "hit_traffic", "hit_heap", "containers",
    ]
    print("\t".join(header))
    for task in ("t1_multi_participant_iou", "t2_localnet_wallet_transfer", "t3_tight_sandbox_container"):
        for label in ("claude-sonnet", "claude-opus", "codex", "agy"):
            for arm in ("baseline", "treatment"):
                r = by_key.get((task, label, arm))
                if not r:
                    continue
                m = r["meta"]
                a = r["audit"]
                g = r["grade"]
                cost = f"{a['cost_usd']:.3f}" if a["cost_usd"] is not None else "-"
                total_in = (
                    a["input_tokens"]
                    if m["harness"] == "codex"
                    else a["input_tokens"] + a["cached_input_tokens"]
                )
                vals = [
                    task, label, arm, m.get("skill_digest", "-"),
                    str(g["passed"]), g["reason"], str(a["contaminated"]),
                    str(a["skill_loaded"]), str(a["local_testing_read"]),
                    f"{a['agent_duration_s']:.1f}", f"{g['verify_duration_s']:.1f}",
                    str(a["tool_calls"]),
                    str(total_in),
                    str(a["output_tokens"]),
                    cost,
                    f"{g['peak_docker_mib']:.0f}",
                    str(a["used_multi_sync"]), str(a["used_g1gc"]), str(a["used_topup_1s"]),
                    str(a["hit_traffic_error"]), str(a["hit_heap_limit_error"]),
                    str(len(g.get("observed_containers") or [])),
                ]
                print("\t".join(vals))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
