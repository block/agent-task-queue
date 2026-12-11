import json
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import sqlite3
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest

import psutil


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT
sys.path.insert(0, str(SOURCE))
import queue_core  # noqa: E402


def wait_for(predicate, message):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(message)


def fixture():
    mode, location = sys.argv[2:4]
    target = Path(location)
    if mode == "leaf":
        target.write_text(str(os.getpid()))
        time.sleep(30)
    elif mode == "tree":
        subprocess.Popen([sys.executable, __file__, "fixture", "leaf", str(target) + ".leaf"])
        target.write_text(str(os.getpid()))
        time.sleep(30)
    elif mode == "escaped":
        subprocess.Popen([sys.executable, __file__, "fixture", "leaf", str(target) + ".leaf"])
        wait_for(lambda: Path(str(target) + ".leaf").exists(), "Detached leaf not ready")
    elif mode == "event":
        label = sys.argv[4]
        with target.open("a") as out:
            out.write(json.dumps({"label": label, "event": "start", "time": time.monotonic()}) + "\n")
        time.sleep(2)
        with target.open("a") as out:
            out.write(json.dumps({"label": label, "event": "end", "time": time.monotonic()}) + "\n")
    elif mode == "fail":
        raise SystemExit(7)
    elif mode == "verify_gone":
        pids = [int(value) for value in sys.argv[4:]]
        assert all(not psutil.pid_exists(pid) for pid in pids), pids
        target.write_text("verified")
    else:
        raise ValueError(mode)


def main():
    run = Path(tempfile.mkdtemp(prefix="queue-validation-", dir=os.environ.get("QUEUE_TEST_OUTPUT_DIR")))
    data = run / "data"
    # Bypass the venv launcher so its private kill-on-close job cannot mask ours.
    env = os.environ.copy()
    env["PYTHONPATH"] = sysconfig.get_path("purelib") + os.pathsep + env.get("PYTHONPATH", "")
    base = [sys._base_executable, str(SOURCE / "tq.py"), "--data-dir", str(data), "run",
            "-q", "global", "-C", str(ROOT)]
    owned = []
    logs = []

    def launch(mode, name, extra=(), timeout=10):
        output = (run / (name + ("-" + extra[0] if extra else "") + ".log")).open("w")
        logs.append(output)
        process = subprocess.Popen(
            base + ["-t", str(timeout), sys.executable, __file__, "fixture",
                    mode, str(run / name)] + list(extra),
            stdout=output, stderr=subprocess.STDOUT,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        owned.append(process)
        return process

    def count_rows():
        if not (data / "queue.db").exists():
            return 0
        with sqlite3.connect(data / "queue.db") as conn:
            return conn.execute("SELECT COUNT(*) FROM queue").fetchone()[0]

    results = {"run_dir": str(run), "source_revision": "48d16da41f57801bbf9462ed2df923713978b6ae"}
    try:
        assert queue_core.is_process_alive(os.getpid())
        probe = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
        owned.append(probe)
        assert queue_core.is_process_alive(probe.pid)
        assert probe.wait(timeout=5) == 0
        assert not queue_core.is_process_alive(probe.pid)
        results["real_pid_liveness"] = "passed; owned process stayed alive until natural exit"

        first = launch("event", "events", ("A",))
        wait_for(lambda: (run / "events").exists(), "First FIFO command not started")
        second = launch("event", "events", ("B",))
        wait_for(lambda: count_rows() == 2, "Second command not queued")
        third = launch("event", "events", ("C",))
        for process in (first, second, third):
            assert process.wait(timeout=15) == 0
        events = [json.loads(line) for line in (run / "events").read_text().splitlines()]
        assert [(e["label"], e["event"]) for e in events] == [
            ("A", "start"), ("A", "end"), ("B", "start"), ("B", "end"),
            ("C", "start"), ("C", "end")]
        results["fifo_no_overlap"] = events

        failure = launch("fail", "failure")
        assert failure.wait(timeout=10) == 7
        results["failure_exit_7"] = "passed"

        timeout = launch("tree", "timeout", timeout=3)
        wait_for(lambda: (run / "timeout.leaf").exists(), "Timeout tree not created")
        timeout_pids = [int((run / name).read_text()) for name in ("timeout", "timeout.leaf")]
        assert timeout.wait(timeout=15) == 124
        wait_for(lambda: all(not psutil.pid_exists(pid) for pid in timeout_pids), "Timeout descendants survived")
        results["timeout_tree_exit_124"] = timeout_pids

        cancel = launch("tree", "cancel", timeout=30)
        wait_for(lambda: (run / "cancel.leaf").exists(), "Cancellation tree not created")
        cancel_pids = [int((run / name).read_text()) for name in ("cancel", "cancel.leaf")]
        cancel.kill()
        cancel.wait(timeout=10)
        wait_for(lambda: all(not psutil.pid_exists(pid) for pid in cancel_pids), "Owner-exit descendants survived")
        results["abrupt_owner_exit_kills_tree"] = cancel_pids

        interrupted = launch("tree", "interrupted", timeout=30)
        wait_for(lambda: (run / "interrupted.leaf").exists(), "Interrupted tree not ready")
        interrupted_pids = [int((run / name).read_text())
                            for name in ("interrupted", "interrupted.leaf")]
        interrupted.send_signal(signal.CTRL_BREAK_EVENT)
        assert interrupted.wait(timeout=15) == 130
        wait_for(lambda: all(not psutil.pid_exists(pid) for pid in interrupted_pids),
                 "Interrupted descendants survived")
        results["owned_ctrl_break_exit_130"] = interrupted_pids

        blocker = launch("tree", "blocker", timeout=30)
        wait_for(lambda: (run / "blocker.leaf").exists(), "Waiting-cancel blocker not ready")
        waiting = launch("event", "must_not_start", ("waiting",))
        wait_for(lambda: count_rows() == 2, "Waiting-cancel task not queued")
        waiting.send_signal(signal.CTRL_BREAK_EVENT)
        assert waiting.wait(timeout=15) == 130
        assert not (run / "must_not_start").exists()
        assert count_rows() == 1
        blocker.send_signal(signal.CTRL_BREAK_EVENT)
        assert blocker.wait(timeout=15) == 130
        results["waiting_cancellation_never_starts_command"] = "passed"

        retained = launch("tree", "retained", timeout=30)
        wait_for(lambda: (run / "retained.leaf").exists(), "Retained tree not ready")
        retained_pids = [int((run / name).read_text())
                         for name in ("retained", "retained.leaf")]
        with sqlite3.connect(data / "queue.db") as conn:
            job_name, owner_pid = conn.execute(
                "SELECT server_id, pid FROM queue WHERE status='running'").fetchone()
        owner = psutil.Process(owner_pid)
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        api.OpenJobObjectW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        held_job = api.OpenJobObjectW(4, False, job_name)
        assert held_job, ctypes.WinError(ctypes.get_last_error())
        try:
            follower = launch("verify_gone", "after_retained",
                              tuple(str(pid) for pid in retained_pids), timeout=10)
            wait_for(lambda: count_rows() == 2, "Retained follower not queued")
            owner.kill()
            retained.wait(timeout=10)
            time.sleep(1.2)
            assert not (run / "after_retained").exists(), "Released slot while job still active"
            assert any(psutil.pid_exists(pid) for pid in retained_pids), retained_pids
        finally:
            assert api.CloseHandle(held_job)
        assert follower.wait(timeout=15) == 0
        assert (run / "after_retained").read_text() == "verified"
        results["stale_owner_retains_slot_until_named_job_drained"] = retained_pids

        detached = launch("escaped", "detached")
        wait_for(lambda: (run / "detached.leaf").exists(), "Detached leaf not created")
        detached_pid = int((run / "detached.leaf").read_text())
        assert detached.wait(timeout=15) == 0
        wait_for(lambda: not psutil.pid_exists(detached_pid), "Detached leaf survived normal command exit")
        results["normal_exit_cleans_detached_child"] = detached_pid
        quoting = subprocess.run(
            base + [sys.executable, "-c",
                    "import sys; assert sys.argv[1:] == ['path with spaces', 'a&b', 'quote\"x']; print('ECHO_OK')",
                    "path with spaces", "a&b", 'quote"x'],
            capture_output=True, text=True, timeout=15, env=env)
        assert quoting.returncode == 0, quoting.stderr
        assert "ECHO_OK" in quoting.stdout
        results["argv_spaces_metacharacters_and_echo"] = "passed"
        missing = subprocess.run(base + [str(run / "missing-executable.exe")],
                                 capture_output=True, text=True, timeout=15, env=env)
        assert missing.returncode == 1, missing
        assert "Error" in missing.stderr
        results["launch_failure_exit_1"] = "passed"
        with sqlite3.connect(data / "queue.db") as conn:
            row = queue_core.insert_waiting_task(conn, "global", os.getpid(), "unverified-legacy-row")
            conn.commit()
        refused = subprocess.run(base + [sys.executable, "-c", "raise SystemExit(99)"],
                                 capture_output=True, text=True, timeout=15, env=env)
        assert refused.returncode == 1
        assert "lacks verified Windows job ownership" in refused.stderr
        with sqlite3.connect(data / "queue.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM queue WHERE id=?", (row,)).fetchone()[0] == 1
            conn.execute("DELETE FROM queue WHERE id=?", (row,))
            conn.commit()
        results["legacy_row_refused_and_preserved"] = "passed"

        corrupt_data = run / "corrupt"
        corrupt_data.mkdir()
        corrupt_db = corrupt_data / "queue.db"
        corrupt_db.write_bytes(b"owned-test-invalid-sqlite-database")
        original_hash = hashlib.sha256(corrupt_db.read_bytes()).hexdigest()
        corrupt_base = list(base)
        corrupt_base[corrupt_base.index(str(data))] = str(corrupt_data)
        refused = subprocess.run(corrupt_base + [sys.executable, "-c", "raise SystemExit(99)"],
                                 capture_output=True, text=True, timeout=15, env=env)
        assert refused.returncode != 0
        assert hashlib.sha256(corrupt_db.read_bytes()).hexdigest() == original_hash
        results["corrupt_database_preserved_fail_closed"] = original_hash
        with sqlite3.connect(data / "queue.db") as conn:
            conn.row_factory = sqlite3.Row
            row = queue_core.insert_waiting_task(conn, "global", probe.pid, "owned-refusal-test")
            conn.execute("UPDATE queue SET status='running', child_pid=? WHERE id=?",
                         (os.getpid(), row))
            conn.commit()
            try:
                queue_core.cleanup_queue(conn, "global", data / "refusal-metrics.json")
            except RuntimeError as error:
                assert "possibly reused PID" in str(error)
                results["stale_live_pid_cleanup_refused_without_signal"] = str(error)
            else:
                raise AssertionError("Cleanup did not reject unverified live child PID")
            conn.execute("DELETE FROM queue WHERE id=?", (row,))
            conn.commit()
        assert count_rows() == 0
        assert not any(process.poll() is None for process in owned)
        results["queue_empty_and_owned_executors_exited"] = True
        results["status"] = "passed"
    finally:
        for process in owned:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        for log in logs:
            log.close()
        (run / "results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))


@unittest.skipUnless(os.name == "nt", "Windows Job Object lifecycle coverage")
class WindowsCliLifecycle(unittest.TestCase):
    def test_owned_queue_lifecycle(self):
        main()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "fixture":
        fixture()
    else:
        unittest.main()
