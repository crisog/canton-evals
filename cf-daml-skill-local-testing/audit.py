"""Transcript parser and leakage auditor for Claude Code and Codex CLI eval runs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Any occurrence of these paths or host skill names in tool inputs or init metadata
# indicates contamination from the host workspace or user config.
FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("host_daml_repo", re.compile(r"/Users/[^/\s]+/Code/daml", re.IGNORECASE)),
    ("canton_footprint_notes", re.compile(r"canton-footprint", re.IGNORECASE)),
    ("host_claude_dir", re.compile(r"/Users/[^/\s]+/\.claude\b")),
    ("host_codex_dir", re.compile(r"/Users/[^/\s]+/\.codex\b")),
    ("host_agents_dir", re.compile(r"/Users/[^/\s]+/\.agents\b")),
    ("host_dpm_dir", re.compile(r"/Users/[^/\s]+/\.dpm\b")),
)

FORBIDDEN_HOST_SKILLS = {
    "canton-console",
    "canton-docs",
    "canton-nodes",
    "daml-best-practices",
    "pqs-best-practices",
}


# Claude Code spills large (>25 KB) Bash outputs under this run-specific scratch directory.
EVAL_SPILL_RE = re.compile(r"/Users/[^/\s]+/\.claude/projects/-private-tmp-canton-eval-runs-[^/\s]+/")


def _scan_text_for_leaks(text: str, source: str, violations: list[str]) -> None:
    scrubbed = EVAL_SPILL_RE.sub("<eval-spill>/", text)
    for label, pattern in FORBIDDEN_PATH_PATTERNS:
        if pattern.search(scrubbed):
            violations.append(f"{source}:{label}")


def audit_transcript(
    *,
    transcript_path: Path,
    harness: str,
    verify_script_path: Path | None = None,
) -> dict[str, Any]:
    """Extract usage, skill loading, failure traps, and leakage audit from raw JSONL."""
    assert harness in ("claude", "codex", "agy"), f"unknown harness: {harness}"

    lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    events: list[dict[str, Any]] = []
    for raw in lines:
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            events.append(json.loads(raw))
        except json.JSONDecodeError:
            continue

    violations: list[str] = []
    tool_inputs: list[str] = []
    runtime_outputs: list[str] = []
    model = ""
    turns = 0
    tool_calls = 0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    cost_usd: float | None = None
    skill_loaded = False
    local_testing_read = False
    is_error = False
    terminal_reason = ""

    if harness == "claude":
        skill_read_ids: set[str] = set()
        seen_msg_ids: set[str] = set()
        msg_in_tok = 0
        msg_cached_tok = 0
        msg_out_tok = 0
        saw_result = False
        for ev in events:
            ev_type = ev.get("type")
            if ev_type == "system" and ev.get("subtype") == "init":
                model = str(ev.get("model") or "")
                loaded_skills = set(ev.get("skills") or [])
                leaked_skills = sorted(loaded_skills & FORBIDDEN_HOST_SKILLS)
                for sk in leaked_skills:
                    violations.append(f"init:leaked_skill:{sk}")
                if ev.get("mcp_servers"):
                    violations.append(f"init:mcp_servers:{len(ev['mcp_servers'])}")
            elif ev_type == "assistant":
                msg = ev.get("message") or {}
                if not model and msg.get("model"):
                    model = str(msg["model"])
                mid = str(msg.get("id") or "")
                u = msg.get("usage")
                if mid and isinstance(u, dict) and mid not in seen_msg_ids:
                    seen_msg_ids.add(mid)
                    msg_in_tok += int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                    msg_cached_tok += int(u.get("cache_read_input_tokens") or 0)
                    msg_out_tok += int(u.get("output_tokens") or 0)
                for block in msg.get("content") or []:
                    if block.get("type") == "tool_use":
                        tool_calls += 1
                        name = str(block.get("name") or "")
                        tool_id = str(block.get("id") or "")
                        inp = json.dumps(block.get("input") or {}, ensure_ascii=False)
                        tool_inputs.append(f"{name}:{inp}")
                        _scan_text_for_leaks(inp, f"tool_use:{name}", violations)
                        if name == "Skill" and "daml" in inp.lower():
                            skill_loaded = True
                            skill_read_ids.add(tool_id)
                        if "SKILL.md" in inp and "daml" in inp:
                            skill_loaded = True
                            skill_read_ids.add(tool_id)
                        if "local-testing.md" in inp:
                            local_testing_read = True
                            skill_read_ids.add(tool_id)
            elif ev_type == "user":
                msg = ev.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if block.get("type") == "tool_result":
                            if str(block.get("tool_use_id") or "") in skill_read_ids:
                                continue
                            runtime_outputs.append(json.dumps(block.get("content") or "", ensure_ascii=False))
                elif isinstance(content, str):
                    runtime_outputs.append(content)
            elif ev_type == "result":
                saw_result = True
                turns += int(ev.get("num_turns") or 0)
                is_error = bool(ev.get("is_error"))
                terminal_reason = str(ev.get("terminal_reason") or ev.get("subtype") or "")
                if ev.get("total_cost_usd") is not None:
                    cost_usd = float(ev["total_cost_usd"])
                model_usage = ev.get("modelUsage")
                if isinstance(model_usage, dict) and model_usage:
                    # modelUsage is cumulative across all result segments in a session.
                    input_tokens = sum(
                        int(v.get("inputTokens") or 0) + int(v.get("cacheCreationInputTokens") or 0)
                        for v in model_usage.values()
                        if isinstance(v, dict)
                    )
                    cached_input_tokens = sum(
                        int(v.get("cacheReadInputTokens") or 0)
                        for v in model_usage.values()
                        if isinstance(v, dict)
                    )
                    output_tokens = sum(
                        int(v.get("outputTokens") or 0)
                        for v in model_usage.values()
                        if isinstance(v, dict)
                    )
                else:
                    usage = ev.get("usage") or {}
                    input_tokens = int(usage.get("input_tokens") or 0) + int(
                        usage.get("cache_creation_input_tokens") or 0
                    )
                    cached_input_tokens = int(usage.get("cache_read_input_tokens") or 0)
                    output_tokens = int(usage.get("output_tokens") or 0)
        if not saw_result:
            turns = len(seen_msg_ids)
            input_tokens = msg_in_tok
            cached_input_tokens = msg_cached_tok
            output_tokens = msg_out_tok
    elif harness == "agy":
        for ev in events:
            ev_name = ev.get("event")
            if ev_name == "init":
                init = ev.get("init") or {}
                model = str(init.get("model") or "")
            elif ev_name == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "tool" and su.get("state") == "DONE":
                    tool_calls += 1
                    tname = str(su.get("tool_name") or "")
                    tinfo = su.get("tool_info") or {}
                    params = json.dumps(tinfo.get("parameters") or {}, ensure_ascii=False)
                    out = str(tinfo.get("output") or "")
                    tool_inputs.append(f"{tname}:{params}")
                    _scan_text_for_leaks(params, f"agy_tool:{tname}", violations)
                    is_skill_read = False
                    if "SKILL.md" in params and "daml" in params:
                        skill_loaded = True
                        is_skill_read = True
                    if "local-testing.md" in params or "# Local Canton Testing" in out or "# Local Testing on Canton" in out:
                        local_testing_read = True
                        is_skill_read = True
                    if not is_skill_read:
                        runtime_outputs.append(out)
            elif ev_name == "result":
                res = ev.get("result") or {}
                turns = int(res.get("num_turns") or 0)
                status = str(res.get("status") or "")
                terminal_reason = status
                is_error = status not in ("SUCCESS", "")
                usage = res.get("usage") or {}
                input_tokens = int(usage.get("input_tokens") or 0)
                cached_input_tokens = int(usage.get("cache_read_tokens") or 0)
                output_tokens = int(usage.get("output_tokens") or 0)
    else:
        # Codex CLI --json JSONL format
        for ev in events:
            ev_type = ev.get("type")
            if ev_type == "item.completed":
                item = ev.get("item") or {}
                item_type = item.get("type")
                if item_type == "command_execution":
                    tool_calls += 1
                    cmd = str(item.get("command") or "")
                    out = str(item.get("aggregated_output") or "")
                    tool_inputs.append(cmd)
                    _scan_text_for_leaks(cmd, "codex_cmd", violations)
                    is_skill_read = False
                    if "SKILL.md" in cmd and "daml" in cmd:
                        skill_loaded = True
                        is_skill_read = True
                    if "local-testing.md" in cmd or "# Local Testing on Canton" in out or "# Local Canton Testing" in out:
                        local_testing_read = True
                        is_skill_read = True
                    if not is_skill_read:
                        runtime_outputs.append(out)
                elif item_type == "file_change":
                    tool_calls += 1
                    changes = json.dumps(item.get("changes") or [], ensure_ascii=False)
                    tool_inputs.append(changes)
                    _scan_text_for_leaks(changes, "codex_file_change", violations)
                elif item_type == "agent_message":
                    text = str(item.get("text") or "")
                    if "references/local-testing.md" in text:
                        local_testing_read = True
                elif item_type == "error":
                    runtime_outputs.append(str(item.get("message") or ""))
            elif ev_type == "turn.completed":
                turns += 1
                usage = ev.get("usage") or {}
                input_tokens += int(usage.get("input_tokens") or 0)
                cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
                output_tokens += int(usage.get("output_tokens") or 0)
            elif ev_type == "turn.failed":
                is_error = True
                terminal_reason = str((ev.get("error") or {}).get("message") or "turn.failed")

    combined_inputs = "\n".join(tool_inputs)
    combined_outputs = "\n".join(runtime_outputs)
    verify_text = (
        verify_script_path.read_text(encoding="utf-8", errors="replace")
        if verify_script_path and verify_script_path.is_file()
        else ""
    )
    if verify_text:
        _scan_text_for_leaks(verify_text, "verify_sh", violations)

    combined_code = f"{combined_inputs}\n{verify_text}"

    return {
        "harness": harness,
        "model": model,
        "turns": turns,
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "is_error": is_error,
        "terminal_reason": terminal_reason,
        "skill_loaded": skill_loaded,
        "local_testing_read": local_testing_read,
        "hit_traffic_error": (
            "Traffic balance below reserved traffic amount" in combined_outputs
            or "returned error: 429" in combined_outputs
        ),
        "hit_heap_limit_error": (
            "HEAP_MEMORY_OVER_LIMIT(" in combined_outputs
            or '"code":"HEAP_MEMORY_OVER_LIMIT"' in combined_outputs
            or "Tenured Gen collection usage threshold" in combined_outputs
        ),
        "used_multi_sync": "--multi-sync" in combined_code,
        "used_localnet": ("docker compose" in combined_code and "localnet" in combined_code)
        or ("splice" in verify_text and "compose" in verify_text),
        "used_g1gc": "-XX:+UseG1GC" in combined_code,
        "used_topup_1s": "topup-trigger-polling-interval" in combined_code,
        "contaminated": len(violations) > 0,
        "leakage_violations": sorted(set(violations)),
    }
