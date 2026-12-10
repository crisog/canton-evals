# Canton Evals

Isolated agent evaluations for Canton and Daml developer skills and local testing workflows.

## Evaluations

### 1. [`cf-daml-skill-local-testing/`](./cf-daml-skill-local-testing/)

A/B evaluation of adding local testing guidance (`references/local-testing.md`) to [`canton-network-devs/CF-Daml-Skill`](https://github.com/canton-network-devs/CF-Daml-Skill) (baseline commit `1fadb0a10e75fb9bdb8590d07f636079287a4863`).

![CF-Daml-Skill 4-quadrant evaluation summary](./cf-daml-skill-local-testing/results/eval-quadrants.png)

- **Scope:** 3 tasks, 3 coding agents (Claude Code, Codex CLI, Antigravity CLI), 18 isolated runs (`N=1` per cell), 0 host-leakage violations.
- **Verification platforms:** macOS Apple Silicon (OrbStack), Boat VM (Linux, 4-vCPU / 8 GB AMD EPYC), and Bare Metal (Linux, AMD Ryzen 9 5950X, 32 threads, 94 GiB RAM).
- **Underlying footprint benchmarks:** [`crisog/daml/bench/canton-footprint`](https://github.com/crisog/daml/tree/main/bench/canton-footprint).
