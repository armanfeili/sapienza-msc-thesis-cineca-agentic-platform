# PR 2 Specification: Reversible Research-Only Mode for VPS Host

**Status:** Design & Rollback Plan Ready for Owner Review (No destructive or operational changes executed yet).  
**Frozen Checkpoints:** JobWiz `deb5c9e64ca35db15a080e7b0f5bc7fb82466023`, Thesis `35700f01f2bd1169b4353160a87d2be610e08cfd`.

## 1. Objective & Safety Invariants
Preserve JobWiz code, PostgreSQL database, backups, firewall, TLS, and remote management/recovery channels intact while keeping JobWiz application workloads (Node.js server, workers, schedulers) **inactive** during controlled CAP-Guard research runs.

**Hard Prohibitions:**
- Never run `cineca.sandbox` `action: "destroy"` or delete `/opt/jobwiz` or JobWiz databases/backups.
- Never stop shared networking, SSH, firewall (`ufw`), or the GitHub Ops Bridge executor (`jobwiz-ops` / management transport).

## 2. Proposed `cineca_sandbox.py` Research Profile (`profile="research_only"`)
Keep existing default `verify_jobwiz_healthy()` behavior unchanged for standard deployments. Add an explicit opt-in `profile: "research_only"` to `ops/autonomous/cineca_sandbox.py`:

1. **Preflight Checks (Hard Abort on Violation):**
   - Assert JobWiz app workloads (`jobwiz-web`, `jobwiz-worker`, `jobwiz-scheduler` / app `node` processes on `:3000`) are **inactive** (`cpu_pct < 1.0`, port `:3000` closed or in maintenance stub).
   - Assert management transport (GitHub Ops executor + SSH) is **healthy** and rollback script is verified.
   - Assert disk headroom (`>= 4.5 GiB` free; last observed in `#3891`: `4.74 GiB` — do NOT pull `>3 GiB` models on this host without expanding disk).
   - Pin thesis checkout to an explicit 40-char commit SHA (`thesis_sha`), never a moving branch.
2. **Workload-Level Telemetry (No Double Counting, No Process-Name Guessing):**
   - Discover cgroup v2 paths via `systemctl show -p ControlGroup` and Docker container IDs (`cineca-sandbox-pg`, `cineca-sandbox-redis`, `cineca-sandbox-memgraph`).
   - Record `memory.current` and `memory.peak` per workload (`pg`, `redis`, `memgraph`, `ollama`, `api`, `ui`, `caddy`). Persist unavailable fields explicitly as `null` (never zero-fill).
   - Time-sample CPU deltas, steal (`%st`), cgroup `cpu.stat` (`nr_throttled`, `throttled_usec`), swap, and I/O every 5 seconds.
3. **Append-Only Run Artifacts & Provenance:**
   - Write to `/opt/cineca-sandbox/runs/<utc_timestamp>_<thesis_sha8>_<model>/report.json` (never overwrite `eval_100q_report.json`).
   - Log immutable metadata: `thesis_sha`, `jobwiz_ops_sha`, Docker image digests, Ollama model digest & quantization, `OLLAMA_NUM_CTX`, `OLLAMA_NUM_PARALLEL`, kernel version, vCPU count.
4. **Postflight Checks:**
   - Verify unexpected co-tenancy did not occur during the run (`jobwiz_app_restarted == False`); if a systemd timer restarted JobWiz mid-run, mark `quality_gate_passed = False` (`co_tenancy_contamination`).

## 3. Rollback Plan
1. Before switching to `research_only`, record prior `systemctl is-enabled` and `is-active` states of all JobWiz units and timers to `/opt/jobwiz/backups/pre_research_mode_state.json`.
2. Verify independent management channel connectivity before stopping app units.
3. To revert: `systemctl start` all recorded JobWiz units/timers and confirm `GET http://127.0.0.1:3000/health` and `/ready` return HTTP `200`.
