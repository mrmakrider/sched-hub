# Agent Scheduler Hub

Shareable web dashboard for the AndroidHarness scheduler
([scheduling-reminders](../.. skill) running at `agent/sched`).

- `sched/` — the scheduler itself (schedule.yaml, compile.py, runner.sh).
- `docs/` — static dashboard published to GitHub Pages:
  - `index.html` — the interface
  - `state.json` — minimized snapshot: jobs, next runs, digest file names,
    heartbeat timing. No filesystem paths, no raw log lines.
- `scripts/make_snapshot.py` — regenerates `docs/state.json` from the current
  scheduler state (requires PyYAML; fails loudly instead of publishing an
  empty job list):
  ```bash
  python3 sched-hub/scripts/make_snapshot.py
  ```

## Update & publish

```bash
cd sched-hub
python3 scripts/make_snapshot.py
git add docs/state.json && git commit -m "refresh snapshot" && git push
```

The dashboard is served by GitHub Pages from `/docs` (see repo settings).
Runtime files (`sched/logs/`, `sched/outbox/`, `done.log`, `due.tsv`,
heartbeat, lock, …) are gitignored and untracked — do not `git add -A`
them back in.

> **Before pulling the untracking change on the device:** back up
> `sched/done.log` (and any outbox files you still need). Git will delete
> the previously tracked copies on pull; without `done.log` the runner may
> re-fire jobs still inside their grace window. `due.tsv` is recompiled
> automatically.

## Runner behaviour

- **Locking:** the heartbeat is refreshed during long shell jobs and the
  lock only counts as stale after `job timeout + 120s` (default 300s job /
  420s stale), so a second runner cannot overlap a running job. Only the
  lock owner removes the lock.
- **Compile failure:** if `compile.py` fails, that tick dispatches
  nothing — the previous schedule is never run as a fallback.
- **Completion & retry:** a job is written to `done.log` only after it
  succeeds (shell exit 0, or the outbox/notification emit succeeds).
  Failures are retried after `SCHED_RETRY_DELAY_S` (default 300s) until
  the grace window expires, then reported missed. Attempts are recorded
  in `attempts.log`.
- **Interval validation:** `every_minutes` must be a positive integer;
  zero/negative values fail compilation instead of dividing by zero or
  looping forever.
- Tunables (env): `SCHED_JOB_TIMEOUT_S`, `SCHED_LOCK_STALE_S` (forced
  above the job timeout), `SCHED_RETRY_DELAY_S`, `SCHED_TICK_S`,
  `SCHED_REEXEC=0` to disable self-restart (e.g. under a supervisor).

## Notes

- State is a snapshot taken at push time; it is not live. The dashboard
  shows green "alive" only for a fresh snapshot (≤5 min) with a fresh
  heartbeat (≤90 s) at view time; older snapshots are shown as stale.
- To pause/stop/restart the runner, use the flag files (see `sched/README.md`
  or the skill).

## Tests

```bash
python3 -m unittest discover -s tests -v   # requires PyYAML
```

No CI workflow is included: adding `.github/workflows/*` needs the
Workflows permission on the GitHub App / a manual commit by the repo
owner. Suggested workflow once permitted: checkout, setup-python,
`pip install pyyaml`, run the unittest command above on push/PR.
