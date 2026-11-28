"""Parent-console EOF cancellation using native pipes, without child apps."""
from contextlib import contextmanager
import io
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import campus_run


@contextmanager
def watched_pipe():
    read_fd, write_fd = os.pipe()
    try:
        reader = os.fdopen(read_fd, "rb", buffering=0)
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    try:
        try:
            writer = os.fdopen(write_fd, "wb", buffering=0)
        except BaseException:
            os.close(write_fd)
            raise
        closed = None
        try:
            closed = campus_run._watch_parent_input(reader)
            yield writer, closed
        finally:
            # Release the writer first so the daemon's blocking read sees EOF.
            # Wait for its completion event before closing its reader handle.
            writer.close()
            if closed is not None:
                closed.wait(1.0)
                closed.close()
    finally:
        reader.close()


class ParentInputWatchTests(unittest.TestCase):
    def test_open_writer_keeps_parent_alive_then_eof_requests_stop(self):
        with watched_pipe() as (writer, closed):
            self.assertFalse(closed.wait(0.05))
            writer.close()
            self.assertTrue(closed.wait(1.0), "parent EOF must request cancellation within one second")

    def test_data_without_eof_is_not_a_stop_request(self):
        with watched_pipe() as (writer, closed):
            writer.write(b"parent still alive\n")
            writer.flush()
            self.assertFalse(closed.wait(0.1))
            writer.write(b"more data")
            writer.flush()
            self.assertFalse(closed.wait(0.1))
            writer.close()
            self.assertTrue(closed.wait(1.0))

    def test_empty_in_memory_stream_requests_stop_at_eof(self):
        with io.BytesIO(b"") as source:
            closed = campus_run._watch_parent_input(source)
            self.assertTrue(closed.wait(1.0))

    def test_closed_stream_value_error_still_requests_stop(self):
        source = io.BytesIO(b"unread")
        source.close()
        closed = campus_run._watch_parent_input(source)
        self.assertTrue(closed.wait(1.0))

    def test_default_stream_uses_stdin_binary_buffer(self):
        with io.BytesIO(b"") as source:
            stdin = SimpleNamespace(buffer=source)
            with patch.object(campus_run.sys, "stdin", stdin):
                closed = campus_run._watch_parent_input()
                self.assertTrue(closed.wait(1.0))

    def test_monitor_can_close_while_parent_writer_stays_open(self):
        with watched_pipe() as (writer, closed):
            self.assertFalse(closed.wait(0.05))
            closed.close()
            self.assertTrue(closed.wait(1.0))
            self.assertFalse(writer.closed)

    def test_monitor_never_calls_buffered_stream_read_or_close(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as reader, \
                os.fdopen(write_fd, "wb", buffering=0) as writer:
            stream = Mock()
            stream.fileno.return_value = reader.fileno()
            stream.read.side_effect = AssertionError("buffered read must never run in the monitor")
            closed = campus_run._watch_parent_input(stream)
            try:
                writer.write(b"alive")
                self.assertFalse(closed.wait(0.05))
                writer.close()
                self.assertTrue(closed.wait(1.0))
            finally:
                closed.close()
            stream.read.assert_not_called()
            stream.close.assert_not_called()

    def test_parent_eof_callback_cancels_runner_before_any_device_read(self):
        with watched_pipe() as (writer, closed):
            writer.close()
            self.assertTrue(closed.wait(1.0))
            # Constructing a real runner would discover a device. The actual
            # state()/cancellation methods can be exercised without doing so.
            runner = campus_run.CampusRunner.__new__(campus_run.CampusRunner)
            runner.stop_requested = closed.is_set
            runner.reader = Mock()
            runner.c = Mock()
            runner._read = Mock()
            with self.assertRaises(KeyboardInterrupt):
                runner.state()
            runner._read.assert_not_called()
            self.assertEqual(runner.reader.mock_calls, [])
            self.assertEqual(runner.c.mock_calls, [])


class RealChildShutdownTests(unittest.TestCase):
    """Keep stdin open until after wait(): communicate() would mask the bug."""

    def start_child(self, source):
        options = {
            "cwd": str(Path(campus_run.__file__).resolve().parent),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8"),
        }
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        process = subprocess.Popen([sys.executable, "-u", "-c", textwrap.dedent(source)], **options)
        self.addCleanup(self.close_child, process)
        return process

    @staticmethod
    def close_child(process):
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3.0)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def assert_clean_exit(self, process, expected_code):
        try:
            code = process.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3.0)
            self.fail("Python child hung during parent-input monitor shutdown")
        output = process.stdout.read()
        self.assertNotIn("Fatal Python error", output)
        self.assertNotIn("_enter_buffered_busy", output)
        self.assertEqual(code, expected_code, output)
        return output

    def test_normal_exit_with_open_stdin_has_no_fatal_error_or_hang(self):
        process = self.start_child("""
            import campus_run
            watch = campus_run._watch_parent_input()
            assert not watch.wait(0.15), 'open parent pipe was treated as EOF'
            print('normal exit', flush=True)
        """)
        output = self.assert_clean_exit(process, 0)
        self.assertFalse(process.stdin.closed)
        self.assertIn("normal exit", output)

    def test_uncaught_exception_with_open_stdin_has_only_expected_traceback(self):
        process = self.start_child("""
            import campus_run
            watch = campus_run._watch_parent_input()
            assert not watch.wait(0.15), 'open parent pipe was treated as EOF'
            raise RuntimeError('synthetic child failure')
        """)
        output = self.assert_clean_exit(process, 1)
        self.assertFalse(process.stdin.closed)
        self.assertIn("RuntimeError: synthetic child failure", output)

    def test_actual_main_check_exit_cleans_up_parent_watch_without_device_work(self):
        process = self.start_child("""
            import sys
            from unittest.mock import Mock, patch
            import campus_run
            sys.argv = ['campus_run.py', '--app', 'sports-world', '--check', '--parent-stdin']
            with patch.object(campus_run, 'discover_mumu', return_value={}), \
                    patch.object(campus_run.os.path, 'exists', return_value=False), \
                    patch.object(campus_run, 'MuMuLocationClient', return_value=Mock()), \
                    patch.object(campus_run, 'run_preflight_check', return_value={'ok': True}), \
                    patch.object(campus_run.subprocess, 'run', side_effect=AssertionError('device process forbidden')):
                campus_run.main()
        """)
        self.assert_clean_exit(process, 0)
        self.assertFalse(process.stdin.closed)

    def test_main_early_exception_also_has_no_buffer_lock_shutdown_failure(self):
        process = self.start_child("""
            import sys
            from unittest.mock import patch
            import campus_run
            sys.argv = ['campus_run.py', '--app', 'sports-world', '--check', '--parent-stdin']
            with patch.object(campus_run, 'discover_mumu', side_effect=RuntimeError('synthetic startup failure')):
                campus_run.main()
        """)
        output = self.assert_clean_exit(process, 1)
        self.assertIn("RuntimeError: synthetic startup failure", output)
        self.assertFalse(process.stdin.closed)

    def test_real_parent_pipe_eof_still_notifies_the_child(self):
        process = self.start_child("""
            import campus_run
            watch = campus_run._watch_parent_input()
            assert watch.wait(5), 'parent EOF was not observed'
            print('EOF observed', flush=True)
        """)
        process.stdin.write("parent channel data\n")
        process.stdin.flush()
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=0.15)
        process.stdin.close()
        self.assertIn("EOF observed", self.assert_clean_exit(process, 0))


if __name__ == "__main__":
    unittest.main()
