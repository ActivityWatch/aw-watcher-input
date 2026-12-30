import logging
import math
import os
import signal
import sys
import threading
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from typing import Dict, Optional, Tuple

import aw_client
import click
from aw_core import Event
from aw_watcher_afk.listeners import EventFactory, KeyboardListener, MouseListener

from aw_watcher_input.config import load_config, parse_duration

logger = logging.getLogger(__name__)


# How much longer than its sleep a poll window may take before we conclude that
# the computer was suspended, or its clock set, in the middle of it.
MAX_WINDOW_DELAY = 5.0


def window_bounds(
    last_run: datetime, now: datetime, slept: float
) -> Tuple[datetime, datetime]:
    """Start and end of the poll window that is over now.

    Windows are contiguous, so normally it starts where the last one ended. But
    the sleep doesn't count time spent suspended while the clock does, and the
    clock can be set back. Then only the time slept was observed (#48).
    """
    elapsed = (now - last_run).total_seconds()
    observed = timedelta(seconds=slept)
    if elapsed < 0:
        return now - observed, now
    if elapsed > slept + MAX_WINDOW_DELAY:
        # Input from both sides of a suspend is in this window. Most of it is
        # probably from before: we wake up with only a rest of the sleep left.
        return last_run, last_run + observed
    return last_run, now


def build_event(
    last_run: datetime,
    now: datetime,
    keyboard_data: Dict[str, int],
    mouse_data: Dict[str, int],
    seq: int,
    poll_time: float,
) -> Tuple[Event, float]:
    """Build the event for one poll window, and the pulsetime to send it with.

    Idle windows (all-zero counts) carry identical data and are sent as
    heartbeats that merge into one long event.

    Input windows are independent measurements: two consecutive windows can
    have the same counts, and heartbeat merging would fold them into a single
    event that keeps only one window's counts (#48). Merging only happens for
    events with identical data, so every input window is tagged with its own
    sequence number, which makes its data unique.
    """
    data = dict(**keyboard_data, **mouse_data)
    if all(count == 0 for count in data.values()):
        pulsetime = poll_time + 0.1
    else:
        data["seq"] = seq
        pulsetime = 0.0
    return Event(timestamp=last_run, duration=(now - last_run), data=data), pulsetime


def _disconnect(client: aw_client.ActivityWatchClient, timeout: float = 3) -> None:
    """Tell aw-client that we are stopping.

    It holds the last window back to merge it with the next one, and can only
    save it if it is told (#48). It also waits for a request that is under way,
    which must not keep us from stopping when the server doesn't answer.
    """
    thread = threading.Thread(target=client.disconnect, daemon=True)
    thread.start()
    thread.join(timeout)


class Duration(click.ParamType):
    name = "duration"

    def convert(self, value, param, ctx):
        try:
            return parse_duration(value)
        except ValueError as e:
            self.fail(str(e), param, ctx)


# pynput opens the X connection inside the listener thread, so start() returns
# normally even while the X server is down and the thread dies a moment later.
LISTENER_STARTUP_GRACE = 0.5


def _restart_dead_listeners(
    keyboard: EventFactory, mouse: EventFactory
) -> Tuple[EventFactory, EventFactory]:
    """Start a new pynput listener for each one whose thread has died (#49).

    A pynput listener thread ends when the X server restarts, the session is
    switched, or a callback raises. Nothing tells the loop, so it would go on
    sending zero counts for good. The evdev listeners are left alone: they
    rescan for devices themselves, and their is_alive() is false while no
    device is attached, which is not a failure.
    """
    restarted = []
    for kind, listener, listener_type in (
        ("keyboard", keyboard, KeyboardListener),
        ("mouse", mouse, MouseListener),
    ):
        if isinstance(listener, listener_type) and not listener.is_alive():
            logger.warning("The %s listener died, starting a new one", kind)
            try:
                replacement = listener_type()
                replacement.start()
                # Give the thread time to fail (e.g. X is not back yet), so a
                # replacement that is already dying is not adopted.
                threading.Event().wait(LISTENER_STARTUP_GRACE)
                if not replacement.is_alive():
                    raise RuntimeError("the new listener died right after starting")
            except Exception:
                # Keep the dead one and try again at the next poll.
                logger.warning(
                    "Could not restart the %s listener, will retry", kind, exc_info=True
                )
            else:
                listener = replacement
        restarted.append(listener)
    return restarted[0], restarted[1]


def _create_listeners() -> Tuple[EventFactory, EventFactory]:
    """Return (keyboard, mouse) listeners appropriate for the current session.

    On Wayland (WAYLAND_DISPLAY is set) the pynput-based listeners cannot
    capture global input events, so evdev-based alternatives are used instead.
    They require read access to /dev/input/event* — typically via the 'input'
    group (``sudo usermod -aG input $USER``).
    """
    if os.environ.get("WAYLAND_DISPLAY"):
        try:
            # Import evdev here as well: listeners_wayland only imports it inside
            # functions, so without this guard the import below succeeds on an
            # install without evdev (pynput brings it on Linux, but a build may
            # leave it out) and start() then silently tracks nothing instead of
            # falling back to pynput.
            import evdev  # noqa: F401

            from aw_watcher_input.listeners_wayland import (
                EvdevKeyboardListener,
                EvdevMouseListener,
                has_trackable_device,
            )
        except Exception as exc:
            logger.warning(
                "Failed to load evdev listeners (%s); falling back to pynput", exc
            )
        else:
            # Only nodes this process can open count, and a readable gamepad
            # is not enough. No readable keyboard or pointer means no read
            # access yet (typically not in the 'input' group, or the group
            # change awaits a re-login), so evdev would count nothing while
            # pynput still sees XWayland input.
            if has_trackable_device():
                logger.info("Wayland display detected — using evdev-based listeners")
                return EvdevKeyboardListener(), EvdevMouseListener()
            logger.warning(
                "No readable /dev/input devices; falling back to pynput. "
                "For full Wayland tracking: sudo usermod -aG input $USER, "
                "then log in again (see 'Wayland' in the README)"
            )
    return KeyboardListener(), MouseListener()


@click.command()
@click.option("--host", default=None, help="Hostname of the aw-server to connect to.")
@click.option(
    "--port", default=None, type=int, help="Port of the aw-server to connect to."
)
@click.option("--testing", is_flag=True)
@click.option("--verbose", is_flag=True, help="Log every event.")
@click.option(
    "--poll-time",
    default=None,
    type=Duration(),
    help="Time between events, e.g. 5, 30s, 2m or 1h. Defaults to poll_time in the config file (5).",
)
def main(
    testing: bool,
    host: Optional[str],
    port: Optional[int],
    verbose: bool,
    poll_time: Optional[float],
):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO)
    if poll_time is None:
        try:
            poll_time = parse_duration(load_config(testing)["poll_time"])
        except ValueError as err:
            raise click.BadParameter(f"poll_time in the config file: {err}")
    if not math.isfinite(poll_time) or poll_time <= 0:
        raise click.BadParameter("poll_time must be a finite number greater than 0")
    # Store the parent PID for orphan detection, as aw-watcher-afk does
    initial_ppid = os.getppid()

    logger.info("Starting watcher...")
    client = aw_client.ActivityWatchClient(
        "aw-watcher-input", testing=testing, host=host, port=port
    )

    # Register before connecting: the queue creates the bucket and retries
    # delivery even if the server is still starting (e.g. during a slow boot).
    bucket_name = "{}_{}".format(client.client_name, client.client_hostname)
    eventtype = "os.hid.input"
    client.create_bucket(bucket_name, eventtype, queued=True)
    client.connect()

    # aw-qt and aw-tauri stop us with SIGTERM, which by default ends Python on the
    # spot. Exit normally instead, so that the last window can be saved.
    click.get_current_context().call_on_close(lambda: _disconnect(client))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    keyboard, mouse = _create_listeners()
    keyboard.start()
    mouse.start()

    now = datetime.now(tz=timezone.utc)
    seq = 0

    while True:
        last_run = now

        # we want to ensure that the polling happens with a predictable cadence
        time_to_sleep = poll_time - datetime.now().timestamp() % poll_time
        # ensure that the sleep time is between 0 and poll_time (if system time is changed, this might be negative)
        time_to_sleep = max(min(time_to_sleep, poll_time), 0)
        slept = time_to_sleep
        stopping: Optional[BaseException] = None
        started = monotonic()
        try:
            sleep(time_to_sleep)
        except (KeyboardInterrupt, SystemExit) as exc:
            # Send the input since the last poll before stopping: with a long
            # poll time that can be an hour of it (#56).
            stopping = exc
            slept = monotonic() - started

        # If aw-qt crashed, stop instead of running on as an orphan. An orphan
        # keeps the single-instance lock, so the aw-watcher-input that the next
        # aw-qt starts would exit at once and be reported as crashing.
        # (On Windows getppid() never changes, so this never triggers there.)
        if stopping is None and os.getppid() != initial_ppid:
            logger.info("Stopping because the parent process died")
            stopping = SystemExit(0)

        now = datetime.now(tz=timezone.utc)

        # If input:    Send a heartbeat with data, ensure the span is correctly set, and don't use pulsetime.
        # If no input: Send a heartbeat with all-zeroes in the data, use a pulsetime.
        # FIXME: Doesn't account for scrolling
        # FIXME: Counts both keyup and keydown
        keyboard_data = keyboard.next_event()
        mouse_data = mouse.next_event()
        seq += 1
        start, end = window_bounds(last_run, now, slept)
        e, pulsetime = build_event(
            start,
            end,
            keyboard_data,
            mouse_data,
            seq,
            poll_time,
        )

        if pulsetime > 0:
            logger.debug("No new input")
        else:
            logger.debug(f"New input: {e}")

        client.heartbeat(bucket_name, e, pulsetime=pulsetime, queued=True)
        if stopping is not None:
            raise stopping

        # After reading, so that what a dying listener recorded still counts, and
        # after sending, since this can wait a second and be stopped meanwhile.
        keyboard, mouse = _restart_dead_listeners(keyboard, mouse)
