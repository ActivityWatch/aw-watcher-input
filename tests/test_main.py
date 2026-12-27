import os
import signal
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from aw_transform.heartbeats import heartbeat_reduce
from click.testing import CliRunner

from aw_watcher_input.main import _disconnect, build_event, main, window_bounds

POLL_TIME = 5
TIMEOUT = POLL_TIME + 0.1
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
WINDOW = timedelta(seconds=POLL_TIME)


def build_windows(presses):
    """Build one event per poll window, as the watcher loop would."""
    events = []
    for seq, count in enumerate(presses):
        start = T0 + seq * WINDOW
        event, _ = build_event(
            start, start + WINDOW, {"presses": count}, {"clicks": 0}, seq, POLL_TIME
        )
        events.append(event)
    return events


class TestHeartbeatMerge(unittest.TestCase):
    def test_equal_count_input_windows_keep_all_presses(self):
        # #48: four 5 s windows with one key press each must not become a
        # single window that keeps only one press.
        events = build_windows([3, 3, 3, 3])
        merged = heartbeat_reduce(events, TIMEOUT)

        self.assertEqual(sum(e.data["presses"] for e in merged), 12)

    def test_equal_count_input_windows_do_not_merge(self):
        events = build_windows([3, 3])
        merged = heartbeat_reduce(events, 0.0)

        self.assertEqual(len(merged), 2)

    def test_idle_windows_still_merge(self):
        events = build_windows([0, 0, 0, 0])
        merged = heartbeat_reduce(events, TIMEOUT)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].duration, 4 * WINDOW)

    def test_input_windows_do_not_merge_across_idle_windows(self):
        # Input, an idle gap, then input again: the resumed window must not be
        # folded into either the earlier input or the merged idle event.
        events = build_windows([2, 2, 0, 0, 2])
        merged = heartbeat_reduce(events, TIMEOUT)

        self.assertEqual(sum(e.data["presses"] for e in merged), 6)
        self.assertEqual(len([e for e in merged if e.data["presses"]]), 3)

    def test_idle_window_data_is_unchanged(self):
        event, pulsetime = build_event(
            T0, T0 + WINDOW, {"presses": 0}, {"clicks": 0}, 1, POLL_TIME
        )

        self.assertEqual(event.data, {"presses": 0, "clicks": 0})
        self.assertEqual(pulsetime, TIMEOUT)

    def test_input_window_has_unique_data(self):
        first, pulsetime = build_event(
            T0, T0 + WINDOW, {"presses": 1}, {"clicks": 0}, 1, POLL_TIME
        )
        second, _ = build_event(
            T0 + WINDOW, T0 + 2 * WINDOW, {"presses": 1}, {"clicks": 0}, 2, POLL_TIME
        )

        self.assertNotEqual(first.data, second.data)
        self.assertEqual(pulsetime, 0.0)


class TestWindowBounds(unittest.TestCase):
    def test_windows_are_contiguous(self):
        for late in (0, 0.2, 4):
            now = T0 + timedelta(seconds=POLL_TIME + late)
            self.assertEqual(window_bounds(T0, now, POLL_TIME), (T0, now))

    def test_suspended_time_is_left_out(self):
        # Keys pressed just before closing the lid stay on that evening.
        now = T0 + timedelta(hours=8)
        self.assertEqual(window_bounds(T0, now, POLL_TIME), (T0, T0 + WINDOW))

    def test_clock_set_back(self):
        now = T0 - timedelta(hours=1)
        self.assertEqual(window_bounds(T0, now, POLL_TIME), (now - WINDOW, now))

    def test_idle_time_does_not_merge_across_a_suspend(self):
        now = T0 + timedelta(hours=8)
        windows = [
            (T0 - WINDOW, T0),
            window_bounds(T0, now, POLL_TIME),
            (now, now + WINDOW),
        ]
        events = [
            build_event(start, end, {"presses": 0}, {"clicks": 0}, 1, POLL_TIME)[0]
            for start, end in windows
        ]
        merged = heartbeat_reduce(events, TIMEOUT)
        self.assertEqual([e.duration for e in merged], [2 * WINDOW, WINDOW])


class TestStop(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows ends a process without a signal")
    def test_sigterm_disconnects_the_client(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        listener = mock.Mock()
        listener.next_event.return_value = {}

        def sigterm(_):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            raise RuntimeError("did not stop")

        with mock.patch(
            "aw_watcher_input.main.aw_client.ActivityWatchClient"
        ) as client, mock.patch(
            "aw_watcher_input.main._create_listeners",
            return_value=(listener, listener),
        ), mock.patch(
            "aw_watcher_input.main.sleep", side_effect=sigterm
        ):
            result = CliRunner().invoke(main, ["--poll-time", "5"])

        self.assertEqual(result.exit_code, 0, result.exception)
        client.return_value.disconnect.assert_called_once_with()

    def test_server_that_does_not_answer_does_not_block_stopping(self):
        answer = threading.Event()
        self.addCleanup(answer.set)
        client = mock.Mock()
        client.disconnect.side_effect = answer.wait

        start = time.monotonic()
        _disconnect(client, timeout=0.1)

        self.assertLess(time.monotonic() - start, 1)


class TestOrphanDetection(unittest.TestCase):
    def run_with_ppids(self, ppids):
        """Run the watcher with the given os.getppid() results, return heartbeats."""
        listener = mock.Mock()
        listener.next_event.return_value = {}
        with mock.patch(
            "aw_watcher_input.main.aw_client.ActivityWatchClient"
        ) as client, mock.patch(
            "aw_watcher_input.main._create_listeners",
            return_value=(listener, listener),
        ), mock.patch(
            # Fail rather than loop forever if the watcher never stops
            "aw_watcher_input.main.sleep",
            side_effect=[None] * len(ppids) + [RuntimeError("did not stop")],
        ), mock.patch(
            "aw_watcher_input.main.os.getppid", side_effect=ppids
        ):
            result = CliRunner().invoke(main, ["--poll-time", "5"])
        self.assertIsNone(result.exception)
        self.assertEqual(result.exit_code, 0)
        return client.return_value.heartbeat.call_count

    def test_stops_when_parent_dies(self):
        # Two polls with the parent alive, then it dies (reparented to PID 1).
        self.assertEqual(self.run_with_ppids([100, 100, 100, 1]), 2)

    def test_started_by_init_keeps_running(self):
        # Started by launchd/systemd: a parent PID of 1 is not an orphan.
        self.assertEqual(self.run_with_ppids([1, 1, 1, 2]), 2)


if __name__ == "__main__":
    unittest.main()
