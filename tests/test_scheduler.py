"""Regression tests for the River review findings in sched-hub.

Run: python3 -m unittest discover -s tests -v   (requires PyYAML)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ROOT, "sched", "bin", "runner.sh")
COMPILE = os.path.join(ROOT, "sched", "bin", "compile.py")
SNAPSHOT = os.path.join(ROOT, "scripts", "make_snapshot.py")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sched-hub-test-")
        self.base = os.path.join(self.tmp, "sched")
        os.makedirs(os.path.join(self.base, "bin"))
        os.makedirs(os.path.join(self.base, "logs"))
        os.makedirs(os.path.join(self.base, "outbox"))
        shutil.copy(COMPILE, os.path.join(self.base, "bin", "compile.py"))
        write(os.path.join(self.base, "schedule.yaml"),
              "version: 1\ntimezone: UTC\njobs: []\n")
        # schedule older than due.tsv so the runner does not recompile
        old = time.time() - 3600
        os.utime(os.path.join(self.base, "schedule.yaml"), (old, old))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra):
        e = dict(os.environ, SCHED_HOME=self.base, SCHED_TICK_S="1",
                 SCHED_REEXEC="0")
        e.update(extra)
        return e

    def run_runner(self, **extra):
        return subprocess.run(["sh", RUNNER, "1"], env=self.env(**extra),
                              capture_output=True, text=True, timeout=30)

    def due_job(self, payload, kind="shell", grace=3600, job_id="job1",
                epoch=None):
        epoch = int(time.time()) - 10 if epoch is None else epoch
        write(os.path.join(self.base, "due.tsv"),
              f"{epoch}\t{job_id}\t{kind}\t{grace}\t{payload}\n")
        return f"{job_id}@{epoch}"

    def done_keys(self):
        path = os.path.join(self.base, "done.log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines()


class TestLock(SchedulerCase):
    def plant_lock(self, heartbeat_age, lock_age):
        lock = os.path.join(self.base, "runner.lock")
        os.makedirs(lock)
        write(os.path.join(lock, "owner"), "other-runner\n")
        write(os.path.join(self.base, "heartbeat"),
              f"{int(time.time()) - heartbeat_age}\n")
        t = time.time() - lock_age
        os.utime(lock, (t, t))
        return lock

    def test_heartbeat_older_than_old_120s_stale_still_blocks(self):
        # Regression: 300s job vs 120s stale lock allowed overlapping
        # runners. A 200s-old heartbeat must NOT be taken over.
        marker = os.path.join(self.tmp, "ran")
        self.due_job(f"touch {marker}")
        lock = self.plant_lock(heartbeat_age=200, lock_age=200)
        self.run_runner()
        self.assertFalse(os.path.exists(marker))
        self.assertTrue(os.path.isdir(lock))

    def test_fresh_heartbeat_blocks(self):
        marker = os.path.join(self.tmp, "ran")
        self.due_job(f"touch {marker}")
        self.plant_lock(heartbeat_age=5, lock_age=300)
        self.run_runner()
        self.assertFalse(os.path.exists(marker))

    def test_truly_stale_lock_is_taken_over(self):
        marker = os.path.join(self.tmp, "ran")
        self.due_job(f"touch {marker}")
        self.plant_lock(heartbeat_age=1000, lock_age=1000)
        self.run_runner()
        self.assertTrue(os.path.exists(marker))


class TestCompileFailure(SchedulerCase):
    def test_failed_compile_does_not_run_previous_schedule(self):
        marker = os.path.join(self.tmp, "ran")
        self.due_job(f"touch {marker}")
        # Make schedule newer than due.tsv and compilation fail.
        write(os.path.join(self.base, "bin", "compile.py"),
              "import sys; sys.exit(1)\n")
        now = time.time() + 5
        os.utime(os.path.join(self.base, "schedule.yaml"), (now, now))
        self.run_runner()
        self.assertFalse(os.path.exists(marker),
                         "old schedule ran despite failed compile")


class TestCompletionAndRetry(SchedulerCase):
    def test_failed_shell_job_not_marked_complete_then_retries(self):
        key = self.due_job("false")
        self.run_runner()
        self.assertNotIn(key, self.done_keys())
        # Retry (delay 0) with a now-succeeding payload for the same key.
        epoch = int(key.split("@")[1])
        marker = os.path.join(self.tmp, "ran")
        self.due_job(f"touch {marker}", epoch=epoch)
        self.run_runner(SCHED_RETRY_DELAY_S="0")
        self.assertTrue(os.path.exists(marker))
        self.assertIn(key, self.done_keys())

    def test_successful_shell_job_marked_complete(self):
        marker = os.path.join(self.tmp, "ran")
        key = self.due_job(f"touch {marker}")
        self.run_runner()
        self.assertTrue(os.path.exists(marker))
        self.assertIn(key, self.done_keys())

    def test_failed_emit_not_marked_complete(self):
        # outbox as a regular file makes emit fail.
        shutil.rmtree(os.path.join(self.base, "outbox"))
        write(os.path.join(self.base, "outbox"), "not a dir")
        key = self.due_job("hello", kind="notify")
        self.run_runner()
        self.assertNotIn(key, self.done_keys())


class TestIntervalValidation(SchedulerCase):
    def compile_with(self, every):
        write(os.path.join(self.base, "schedule.yaml"), f"""version: 1
timezone: UTC
jobs:
  - id: ticker
    enabled: true
    schedule: {{type: interval, every_minutes: {every}, anchor: "2027-01-01T00:00:00"}}
    action: {{type: notify, text: tick}}
""")
        return subprocess.run([sys.executable, COMPILE], env=self.env(),
                              capture_output=True, text=True, timeout=30)

    def test_zero_interval_rejected(self):
        r = self.compile_with(0)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("positive integer", r.stderr + r.stdout)

    def test_negative_interval_rejected_without_hanging(self):
        r = self.compile_with(-5)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("positive integer", r.stderr + r.stdout)

    def test_positive_interval_compiles(self):
        r = self.compile_with(60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.base, "due.tsv")))


class TestSnapshotMinimization(SchedulerCase):
    def test_snapshot_has_no_paths_or_log_tail(self):
        write(os.path.join(self.base, "schedule.yaml"), """version: 1
timezone: UTC
jobs:
  - id: daily
    title: Daily
    enabled: true
    schedule: {type: daily, time: "03:00"}
    action: {type: shell, cmd: "secret-command"}
""")
        write(os.path.join(self.base, "logs", "sched.log"),
              "raw log line that must not be published\n")
        write(os.path.join(self.base, "heartbeat"), f"{int(time.time())}\n")
        out = os.path.join(self.tmp, "state.json")
        r = subprocess.run([sys.executable, SNAPSHOT],
                           env=self.env(SNAPSHOT_OUT=out),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(out, encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text)
        self.assertNotIn("sched_home", data)
        self.assertNotIn("log_tail", data)
        self.assertNotIn("must not be published", text)
        self.assertNotIn("secret-command", text)
        self.assertNotIn(self.base, text)
        self.assertIsInstance(data["heartbeat_epoch"], int)
        self.assertIsInstance(data["generated_epoch"], int)


class TestDashboardStaleness(unittest.TestCase):
    def test_dashboard_ages_snapshot_at_view_time(self):
        with open(os.path.join(ROOT, "docs", "index.html"),
                  encoding="utf-8") as f:
            html = f.read()
        self.assertIn("SNAPSHOT_FRESH_S", html)
        self.assertIn("stale snapshot", html)
        self.assertIn("x.epoch > nowS", html)  # not the frozen due flag
        self.assertNotIn("log_tail", html)


if __name__ == "__main__":
    unittest.main()
