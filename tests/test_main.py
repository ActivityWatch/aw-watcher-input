import os
import signal
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from aw_transform.heartbeats import heartbeat_reduce
from aw_watcher_afk.listeners import KeyboardListener, MouseListener
from click.testing import CliRunner

from aw_watcher_input.main import (
    _disconnect,
    _restart_dead_listeners,
    build_event,
    main,
    window_bounds,
)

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


class TestInputWhenStopping(unittest.TestCase):
    """Input since the last poll is sent before the watcher stops (#56)."""

    def run_until(self, sleep, **patches):
        """Run with a poll time of an hour, return the heartbeats and the result."""
        keyboard, mouse = mock.Mock(), mock.Mock()
        keyboard.next_event.return_value = {"presses": 7}
        mouse.next_event.return_value = {"clicks": 1}
        with mock.patch(
            "aw_watcher_input.main.aw_client.ActivityWatchClient"
        ) as client, mock.patch(
            "aw_watcher_input.main._create_listeners", return_value=(keyboard, mouse)
        ), mock.patch(
            "aw_watcher_input.main.sleep", side_effect=sleep
        ), mock.patch(
            "aw_watcher_input.main.os.getppid",
            side_effect=patches.get("ppids") or (lambda: 100),
        ):
            result = CliRunner().invoke(main, ["--poll-time", "1h"])
        # Sent before disconnecting, which is when aw-client saves its queue.
        names = [call[0] for call in client.return_value.method_calls]
        self.assertEqual(names[-2:], ["heartbeat", "disconnect"])
        events = [call.args[1] for call in client.return_value.heartbeat.mock_calls]
        return events, result

    def assert_one_window(self, events):
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data, {"presses": 7, "clicks": 1, "seq": 1})

    @unittest.skipIf(os.name == "nt", "Windows ends a process without a signal")
    def test_sigterm(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))

        def sigterm(_):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            raise RuntimeError("did not stop")

        events, result = self.run_until(sigterm)
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assert_one_window(events)

    def test_ctrl_c(self):
        events, result = self.run_until([KeyboardInterrupt])
        self.assertEqual(result.exit_code, 1)  # click's "Aborted!", as before
        self.assert_one_window(events)

    def test_window_covers_the_time_really_slept(self):
        # Not the hour it was meant to sleep: suspended time would then count.
        with mock.patch(
            "aw_watcher_input.main.monotonic", side_effect=[100, 110]
        ), mock.patch(
            "aw_watcher_input.main.window_bounds", wraps=window_bounds
        ) as bounds:
            events, _ = self.run_until([KeyboardInterrupt])
        self.assert_one_window(events)
        self.assertEqual(bounds.call_args.args[2], 10)

    def test_stopped_while_restarting_a_listener(self):
        # A restart waits for the new listener. The counts are read by then.
        with mock.patch(
            "aw_watcher_input.main._restart_dead_listeners", side_effect=SystemExit(0)
        ):
            events, result = self.run_until([None])
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assert_one_window(events)

    def test_parent_died(self):
        events, result = self.run_until([None], ppids=[100, 1])
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assert_one_window(events)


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
        # The window that ends then is sent as well.
        self.assertEqual(self.run_with_ppids([100, 100, 100, 1]), 3)

    def test_started_by_init_keeps_running(self):
        # Started by launchd/systemd: a parent PID of 1 is not an orphan.
        self.assertEqual(self.run_with_ppids([1, 1, 1, 2]), 3)


class FakeKeyboard(KeyboardListener):
    """A pynput keyboard listener without pynput, that can be dead."""

    started = []

    def __init__(self, alive=False):
        super().__init__()
        self.alive = alive

    def start(self):
        self.alive = True
        FakeKeyboard.started.append(self)

    def is_alive(self):
        return self.alive


class FakeMouse(MouseListener):
    def __init__(self, alive=True):
        super().__init__()
        self.alive = alive

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive


class TestDeadListener(unittest.TestCase):
    def setUp(self):
        FakeKeyboard.started = []
        patcher = mock.patch.multiple(
            "aw_watcher_input.main",
            LISTENER_STARTUP_GRACE=0,
            KeyboardListener=FakeKeyboard,
            MouseListener=FakeMouse,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dead_listener_is_replaced(self):
        dead = FakeKeyboard(alive=False)
        mouse = FakeMouse()

        keyboard, same_mouse = _restart_dead_listeners(dead, mouse)

        self.assertIsNot(keyboard, dead)
        self.assertTrue(keyboard.is_alive())
        self.assertIs(same_mouse, mouse)

    def test_live_listeners_are_kept(self):
        keyboard, mouse = FakeKeyboard(alive=True), FakeMouse()

        self.assertEqual(_restart_dead_listeners(keyboard, mouse), (keyboard, mouse))
        self.assertEqual(FakeKeyboard.started, [])

    def test_other_listeners_are_not_restarted(self):
        # The evdev listeners rescan for devices themselves.
        other = mock.Mock()
        other.is_alive.return_value = False

        self.assertEqual(_restart_dead_listeners(other, other), (other, other))
        other.start.assert_not_called()

    def test_failed_restart_is_retried_at_the_next_poll(self):
        dead = FakeKeyboard(alive=False)
        with mock.patch.object(FakeKeyboard, "start", side_effect=OSError("no X")):
            keyboard, _ = _restart_dead_listeners(dead, FakeMouse())
        self.assertIs(keyboard, dead)

        keyboard, _ = _restart_dead_listeners(dead, FakeMouse())
        self.assertIsNot(keyboard, dead)

    def test_replacement_that_dies_on_start_is_not_adopted(self):
        # pynput's start() returns normally and the thread dies afterwards
        # when the X server is down.
        dead = FakeKeyboard(alive=False)

        def start_then_die(self):
            self.alive = False

        with mock.patch.object(FakeKeyboard, "start", start_then_die):
            keyboard, _ = _restart_dead_listeners(dead, FakeMouse())
        self.assertIs(keyboard, dead)

    def test_input_after_the_listener_died_is_counted(self):
        # #49: the listener dies after the first poll window; input typed
        # after that must still reach the heartbeats.
        first = FakeKeyboard(alive=True)
        # Once dead, the old listener reports nothing: the second heartbeat's
        # count can only come from the replacement.
        first.next_event = mock.Mock(
            side_effect=lambda: {"presses": 1 if first.alive else 0}
        )
        replacements = []

        def start(self):
            self.alive = True
            self.event_data["presses"] = 1
            replacements.append(self)

        sleeps = []

        def sleep(_):
            sleeps.append(None)
            if len(sleeps) == 1:
                first.alive = False
            elif len(sleeps) > 3:
                raise RuntimeError("did not stop")

        with mock.patch(
            "aw_watcher_input.main.aw_client.ActivityWatchClient"
        ) as client, mock.patch(
            "aw_watcher_input.main._create_listeners",
            return_value=(first, FakeMouse()),
        ), mock.patch.object(
            FakeKeyboard, "start", start
        ), mock.patch(
            "aw_watcher_input.main.sleep",
            side_effect=sleep,
        ), mock.patch(
            "aw_watcher_input.main.os.getppid", side_effect=[100, 100, 100, 1]
        ):
            result = CliRunner().invoke(main, ["--poll-time", "5"])

        self.assertEqual(result.exit_code, 0, result.exception)
        presses = [
            call.args[1].data.get("presses", 0)
            for call in client.return_value.heartbeat.call_args_list
        ]
        # The dead listener reports 0; the 1 comes from the replacement.
        self.assertEqual(presses, [0, 1, 0])
        # The watcher starts the first listener itself, then one replacement.
        self.assertEqual(replacements[0], first)
        self.assertEqual(len(replacements), 2)


if __name__ == "__main__":
    unittest.main()
