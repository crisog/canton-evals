# `CF-Daml-Skill` Local Testing Evaluation

Isolated A/B benchmark measuring the impact of adding local Canton testing guidance (`references/local-testing.md`) to [`canton-network-devs/CF-Daml-Skill`](https://github.com/canton-network-devs/CF-Daml-Skill) (`1fadb0a10e75fb9bdb8590d07f636079287a4863`).

![CF-Daml-Skill 4-quadrant evaluation summary](./results/eval-quadrants.png)

## Tasks

1. **Multi-participant propose-accept test (`t1_multi_participant_iou`):** Author a two-party propose-accept Daml contract (`Iou` / `IouProposal` / `IouProposal_Accept`) and run an end-to-end test across two separate Canton participants.
2. **LocalNet Wallet API transfer (`t2_localnet_wallet_transfer`):** Start Splice LocalNet from a clean state, tap Canton Coin, transfer 1 CC between two validator wallets over the Wallet API, assert both balances, and tear down cleanly.
3. **1.5 GiB CI container (`t3_tight_sandbox_container`):** Run Canton `3.7.4` with `--multi-sync` and `-Xmx256m` inside an `eclipse-temurin:21-jdk` container capped at `--memory=1536m --cpus=2`, run a JSON Ledger API transfer, and finish with zero `HEAP_MEMORY_OVER_LIMIT` log errors.

## Isolation and Verification

- **Toolchain:** Canton `3.7.4`, Splice LocalNet `0.10.3` (commit `76100713f7604eb26dc3538136faca4a072b9a9e`), `dpm 1.1.4` (SDK `3.7.4` and `3.8.0`), Temurin 21 JDK.
- **Agent isolation:** Every run starts in a fresh `git init` directory under `/tmp/canton-eval/runs/`. Claude Code and Codex CLI run with user config, memory, host skills, plugins, and MCP servers disabled. Antigravity CLI (`agy`) runs with `allowNonWorkspaceAccess: false` and zero Canton or Daml host skills (while keeping non-Canton global user rules). `audit.py` scans every raw transcript and confirmed 0 leakage violations across all 24 runs.
- **Independent grading:** `grade.py`, `boat-eval.py`, and `ssh-eval.py` reset Docker state, run each agent's `./verify.sh` with a scrubbed environment, sample memory every second, inspect container resource caps, and check both `docker logs` and container file logs (`/tmp/log/canton.log`, `log/canton.log`) for `HEAP_MEMORY_OVER_LIMIT`.
- **Three verification platforms:**
  - macOS Apple Silicon (OrbStack Docker): [results/pilot-ab-4models.tsv](./results/pilot-ab-4models.tsv)
  - Boat VM (Linux, 4-vCPU / 8 GB AMD EPYC, one dedicated VM per task): [results/boat-4cpu-v2-summary.tsv](./results/boat-4cpu-v2-summary.tsv)
  - Bare Metal (Linux, AMD Ryzen 9 5950X, 32 threads, 94 GiB RAM): [results/debian-ryzen-5950x-summary.tsv](./results/debian-ryzen-5950x-summary.tsv)

## Results Summary

Pass/fail verdicts were identical across all three platforms (`10/12` baseline to `12/12` with the patch; both Claude Sonnet 5.5 and Claude Opus 5.5 failed the 1.5 GiB container task at baseline on every platform).

| Model / Harness | Pass rate | Skill triggered | Input tokens | Tool calls | Wall-clock time |
|---|---|---|---|---|---|
| **Claude Code** (`claude-sonnet-5-5`) | `2/3` -> `3/3` | `1/3` -> `3/3` | `1.55M` -> `1.11M` (`-28%`) | `50` -> `36` (`-28%`) | `14.7m` -> `5.6m` (`-62%`, 2 of 3 tasks*) |
| **Claude Code** (`claude-opus-5-5`) | `2/3` -> `3/3` | `2/3` -> `3/3` | `3.15M` -> `1.63M` (`-48%`) | `67` -> `45` (`-33%`) | `20.9m` -> `13.8m` (`-34%`) |
| **Codex CLI** (`gpt-6.2-sol`) | `3/3` -> `3/3` | `3/3` -> `3/3` | `6.09M` -> `2.95M` (`-52%`) | `89` -> `55` (`-38%`) | `16.0m` -> `8.8m` (`-45%`) |
| **Antigravity CLI** (`gemini-4-neon-medium`) | `3/3` -> `3/3` | `2/3` -> `3/3` | `4.30M` -> `2.10M` (`-51%`) | `118` -> `75` (`-36%`) | `16.5m` -> `9.8m` (`-41%`) |

`*` On the LocalNet task with the patch, Claude Sonnet's generated test passed in `124.7 s` on macOS, `199.9 s` on Boat VM (Linux, `-27%` vs baseline `273.5 s`), and `157.2 s` on Bare Metal (Linux). During the agent session, Sonnet waited on its own background run with `until grep -qE '^rc=|real' run.log`, which never matched and caused the polling loop to hit the `900 s` harness cap after the test had already succeeded.

## Caveats and Follow-up Findings

- **Sample size:** `N=1` per cell.
- **Patch digest note:** Three early treatment runs (`t1` Sonnet/Codex and `t3` Codex) ran on digest `7067cc0ebd12` right before adding the Docker bind-address troubleshooting row (`8dce78d4211c`); Opus 5.5 treatment ran on `814fc9bd8ed7` (with loopback `-p 127.0.0.1:6864:6864`).
- **Opus 5.5 baseline `t3` token accounting:** Opus 5.5 timed out at `600 s` before emitting a final `result` event while inspecting `canton-open-source-3.7.4.jar` with `unzip`/`javap`, so its baseline `t3` input tokens (`744,724`) are summed from unique per-message assistant usage records in `transcript.jsonl`.
- **Bare Metal Linux JVM ergonomics note:** On the `94 GiB` Bare Metal Linux host, LocalNet runs that omitted Splice's built-in `-f ./localnet/resource-constraints.yaml` expanded to `13.6 GiB` to `17.7 GiB` of Docker RAM (`MaxRAMPercentage=25%` per JVM), while runs that included `-f ./localnet/resource-constraints.yaml` (Antigravity baseline and both Opus 5.5 arms) peaked at `6.49 GiB` to `7.49 GiB`.

## Reproducing

```bash
# 1. Stage isolated JDK 21, dpm, Canton 3.7.4, Splice 0.10.3, and Docker images under /tmp/canton-eval
./stage-toolchain.sh

# 2. Apply cf-daml-skill.patch to a copy of CF-Daml-Skill@1fadb0a, then run isolated A/B trials
python3 run-eval.py --harness all --arm both --task all --suite pilot-ab
python3 run-eval.py --harness claude --claude-model claude-opus-5-5 --arm both --task all --suite pilot-opus55

# 3. Regenerate the 4-quadrant chart from results/pilot-ab-4models.tsv
node render-chart.mjs
```

## Files

- `stage-toolchain.sh`: Stages isolated local toolchain and pre-pulled Docker images.
- `tasks.py`: Unbiased task prompts and workspace staging.
- `run-eval.py`: Runs isolated Claude Code, Codex CLI, and Antigravity CLI trials.
- `audit.py`: Parses transcripts (including cumulative `modelUsage` across multi-segment Claude sessions), counts tokens/tools/errors, and verifies zero host leakage.
- `grade.py`: Independent macOS/local post-run verifier and memory sampler.
- `boat-stage-snapshot.sh`, `boat-eval.py`: Boat VM (Linux, 4-vCPU / 8 GB) snapshot builder and parallel grader.
- `ssh-eval.py`: Bare Metal (Linux) grader over SSH with non-destructive Docker diff cleanup.
- `render-chart.mjs`: Generates `results/eval-quadrants.svg` directly from `results/pilot-ab-4models.tsv`.
- `cf-daml-skill.patch`: Baseline-to-treatment patch evaluated in this benchmark.
