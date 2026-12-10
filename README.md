# Canton Evals

Isolated agent evaluations and runtime footprint benchmarks for Canton, Daml, and Splice LocalNet.

## Contents

### 1. [`cf-daml-skill-local-testing/`](./cf-daml-skill-local-testing/)

A/B evaluation of adding local testing guidance (`references/local-testing.md`) to [`canton-network-devs/CF-Daml-Skill`](https://github.com/canton-network-devs/CF-Daml-Skill) (baseline commit `1fadb0a10e75fb9bdb8590d07f636079287a4863`, [PR #2](https://github.com/canton-network-devs/CF-Daml-Skill/pull/2)).

![CF-Daml-Skill 4-quadrant evaluation summary](./cf-daml-skill-local-testing/results/eval-quadrants.png)

- **Scope:** 3 tasks, 4 models across 3 coding agents (Claude Code `claude-sonnet-5-5` and `claude-opus-5-5`, Codex CLI `gpt-6.2-sol`, Antigravity CLI `gemini-4-neon-medium`), 24 isolated runs (`N=1` per cell), 0 host-leakage violations.
- **Verification platforms:** macOS Apple Silicon (OrbStack), Boat VM (Linux, 4-vCPU / 8 GB AMD EPYC), and Bare Metal (Linux, AMD Ryzen 9 5950X, 32 threads, 94 GiB RAM).

### 2. [`canton-footprint/`](./canton-footprint/)

Underlying Canton `3.7.4` and Splice LocalNet `0.10.3` startup, idle-memory, traffic-readiness, saved-ledger, and JVM garbage-collector benchmarks (including the `post/figure-kit.mjs` figure generator and raw Boat/local benchmark logs).
