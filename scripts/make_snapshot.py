#!/usr/bin/env python3
"""Generate docs/state.json for the scheduler dashboard.

The snapshot is published (GitHub Pages), so it contains only fields the
dashboard needs: job id/title/schedule, upcoming runs, digest file names
and heartbeat timing. Filesystem paths and raw log lines are NOT published.
"""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCHED = os.environ.get("SCHED_HOME", os.path.join(ROOT, "..", "agent", "sched"))
OUT = os.environ.get("SNAPSHOT_OUT", os.path.join(ROOT, "docs", "state.json"))
# Only these schedule keys are safe/needed on the public dashboard.
SCHEDULE_KEYS = ("type", "time", "days", "every_minutes", "anchor")


def load_schedule(path):
    """Load schedule.yaml; fail loudly instead of publishing empty jobs."""
    try:
        import yaml
    except ImportError:
        sys.exit("error: PyYAML is required to generate the snapshot "
                 "(pip install pyyaml); refusing to publish an empty job list")
    if not os.path.exists(path):
        sys.exit(f"error: schedule file not found: {path}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def main():
    now_dt = datetime.now(ZoneInfo("UTC"))
    now = now_dt.timestamp()
    cfg = load_schedule(os.path.join(SCHED, "schedule.yaml"))
    timezone = cfg.get("timezone", "UTC")
    tz = ZoneInfo(timezone)

    jobs = [
        {
            "id": j.get("id"),
            "title": j.get("title", j.get("id")),
            "schedule": {k: (j.get("schedule") or {})[k]
                         for k in SCHEDULE_KEYS
                         if k in (j.get("schedule") or {})},
            "enabled": j.get("enabled", True),
        }
        for j in cfg.get("jobs", [])
    ]

    upcoming = []
    due = os.path.join(SCHED, "due.tsv")
    if os.path.exists(due):
        with open(due, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2:
                    continue
                try:
                    ep = int(parts[0])
                except ValueError:
                    continue
                if ep <= now:  # past runs are not "next runs"
                    continue
                label = datetime.fromtimestamp(ep, tz).strftime("%Y-%m-%d %H:%M %Z")
                upcoming.append({"epoch": ep, "id": parts[1], "local": label})
    upcoming.sort(key=lambda r: r["epoch"])
    upcoming = upcoming[:20]

    # Publish the heartbeat epoch (not just its age at generation time) so
    # the dashboard can tell a stale snapshot from a live runner.
    heartbeat_epoch = None
    hb = os.path.join(SCHED, "heartbeat")
    if os.path.exists(hb):
        try:
            heartbeat_epoch = int(open(hb, encoding="utf-8").read().strip())
        except (OSError, ValueError):
            heartbeat_epoch = None

    digest_files = []
    summaries = os.path.abspath(os.path.join(ROOT, "..", "summaries"))
    if os.path.isdir(summaries):
        files = sorted(
            f for f in os.listdir(summaries) if f.startswith("football_summary_")
        )
        digest_files = files[-5:]

    sched = {
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "generated_epoch": int(now),
        "timezone": timezone,
        "jobs": jobs,
        "upcoming": upcoming,
        "digest_files": digest_files,
        "heartbeat_epoch": heartbeat_epoch,
        "heartbeat_age_s": (int(now - heartbeat_epoch)
                            if heartbeat_epoch is not None else None),
    }

    os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(sched, f, ensure_ascii=False, indent=2)
    print(f"wrote {os.path.basename(OUT)} "
          f"({len(jobs)} jobs, {len(upcoming)} upcoming)")


if __name__ == "__main__":
    main()
