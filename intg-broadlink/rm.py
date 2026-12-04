"""
This module implements the broadlink communication of the Remote Two/3 integration driver.

"""

import asyncio
import errno
import logging
import math
import time
from asyncio import AbstractEventLoop
from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import broadlink
from broadlink.const import DEFAULT_RETRY_INTVL
from broadlink.exceptions import (
    BroadlinkException,
    NetworkTimeoutError,
    ReadError,
    StorageError,
)
from ucapi import StatusCodes
from ucapi.media_player import States as PowerState
from ucapi_framework import (
    BaseIntegrationDriver,
)
from ucapi_framework.device import ExternalClientDevice

from config_manager import BroadlinkConfig, BroadlinkConfigManager
from measurements import (
    GLITCH_TEMPERATURE,
    MEASUREMENT_LIMITS,
    read_quickly,
    valid_measurements,
)

_LOG = logging.getLogger(__name__)

LEARNING_TIMEOUT = timedelta(seconds=30)
# BL-12: how often a learning session asks the device for the code (as before).
LEARNING_POLL_IR = 1.0
LEARNING_POLL_RF = 2.0
# BL-12: how long an RF session waits for the sweep to be cancelled when it ends.
RF_CANCEL_TIMEOUT = 2.0
# The pauses around the RF sweep (as before: 2 s).
RF_SETTLE_DELAY = 2.0
# BL-12: sensor readings (the RM4's temperature/humidity cable). Every 5 minutes while
# the remote is awake (upstream's interval; Home Assistant polls RM devices every
# minute), 30 s after a skipped or failed read, and the first one once the wake window
# has ended (or this long after a connect outside one): never while a press may be
# waiting for the remote's Wi-Fi.
SENSOR_POLL_INTERVAL = 300.0
SENSOR_RETRY_INTERVAL = 30.0
SENSOR_FIRST_DELAY = 5.0
# A read gets one try of this long (no resend), so a press queued behind it waits at
# most about this long.
SENSOR_READ_TIMEOUT = 1.0
# No read within this long of a press, so a burst of presses isn't interrupted.
SENSOR_PRESS_QUIET = 10.0
# Unanswered reads in a row after which reading stops (and the sensors show
# unavailable) until the Broadlink reconnects: one lost reply changes nothing.
SENSOR_TIMEOUTS_TO_STOP = 2
# BL-2: python-broadlink waits up to 10 s per request by default, resending every 1 s.
# A shorter timeout keeps an unreachable device from stalling commands for that long.
# BL-7 keeps 4 s (Home Assistant uses 5). An unanswered send is resent after a
# reconnect, so if a device only answers once a long code has gone out, a timeout
# shorter than that code would send it twice.
DEVICE_TIMEOUT = 4
# Directed hello, then broadcast discovery: a device on the LAN answers in milliseconds,
# so an unreachable one costs ~6 s per connect attempt instead of ~10 s (was 5 + 5).
DISCOVERY_TIMEOUT = 3
# BL-2: a press that waits for the connection retries this often. BL-9: how long it may
# wait is set by the wake window below.
COMMAND_RECONNECT_INTERVAL = 0.5
# BL-9: a press may wait for the remote's Wi-Fi only inside the wake window, which
# starts at the first wake event of a wake (exit_standby or the core's connect; see
# broadlink_driver.py) or when the device is created, ends at enter_standby, and is
# counted from that moment, never from when a press is handled (see
# command_deadline()). ucapi handles requests one at a time and says nothing about when
# a request was made, so a wait per press made presses queue during an outage and fire
# together, late, when it ended; every press handled inside the wake window shares its
# end. Outside it, a press whose Wi-Fi is down fails at once and is never sent later
# (UC's IR emitter spec: don't queue, send new IR commands within 1 s). The wake wait is
# a user setting (BroadlinkConfig, setup page): default 4 s, because the remote's Wi-Fi
# took 3.08 s to come back after a wake on 2026-11-14. At most 6 s: the core answers 408
# after 10 s without telling the driver, and a press still needs time to connect,
# convert and send its code after the wait. A press's last attempt can connect up to
# PRESS_HELLO_TIMEOUT after the window ends. BL-8's code conversion by the Remote uses
# the same window.
WAKE_WAIT_DEFAULT = 4.0
WAKE_WAIT_MAX = 6.0
# BL-9: a press retries every COMMAND_RECONNECT_INTERVAL, and its last attempt starts
# when the window ends, so it waits as long as the setting says. No attempt closer than
# this to the one before.
RETRY_MIN_GAP = 0.05
# BL-9: the directed hello of a press's own attempt when the device is not known to be
# silent (in the wake window, and the one attempt outside it), without discovery (the
# driver's retries have it), so an attempt started near the end of the window can't run
# ~6 s past it. Long enough to hear python-broadlink's resend after 1 s: 7 of the 39
# first hellos after a wake on 2026-11-11..14 were answered only after 0.94-1.05 s.
PRESS_HELLO_TIMEOUT = 1.4
# BL-7: once the device has failed to answer (unplugged, off Wi-Fi), a command gets one
# short directed hello, without discovery, instead of the window above. ucapi handles
# requests one at a time, so every second a press waits also delays the presses queued
# behind it.
QUICK_PROBE_TIMEOUT = 1.0
# Presses within this long of an unanswered attempt fail at once. They are the presses
# that queued up behind it, and sending them late, once the device is back, is worse.
PROBE_HOLDOFF = 2.0
# How long a press waits for a connect attempt that is already running (the driver's
# background retry) before giving up.
PROBE_LOCK_WAIT = 1.0
# BL-8, BL-9: errors that mean the remote's own network is not usable yet, as right after
# a wake. python-broadlink raises them as plain OSErrors.
NETWORK_DOWN_ERRNOS = frozenset(
    {errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL}
)


def wait_setting(value: Any, default: float, maximum: float) -> float:
    """Return a BL-9 wait setting in seconds: a number, clamped to 0..maximum.

    A value that isn't a finite number (text, NaN, infinity, or a number too large for
    a float: a hand-edited config.json) gives ``default``, as setup.py's _wait_seconds
    does.
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(seconds):
        return default
    return min(max(seconds, 0.0), maximum)


@dataclass
class BroadlinkDeviceState:
    """Shared device state for all entities associated with a Broadlink device."""

    state: PowerState = PowerState.OFF
    media_title: str = ""
    media_artist: str = ""
    source_list: list[str] = field(default_factory=list)
    # BL-12: the last good sensor readings, kept across standby and reconnects.
    measurements: dict[str, float] = field(default_factory=dict)


class Broadlink(ExternalClientDevice):
    """Representing a Broadlink Device."""

    def __init__(
        self,
        device_config: BroadlinkConfig,
        loop: AbstractEventLoop | None = None,
        config_manager: BroadlinkConfigManager | None = None,
        driver: BaseIntegrationDriver | None = None,
    ) -> None:
        """Create instance."""
        super().__init__(
            device_config,
            loop,
            enable_watchdog=False,  # Broadlink doesn't need watchdog
            config_manager=config_manager,
            driver=driver,
        )
        self._device_config: BroadlinkConfig
        self._config_manager: BroadlinkConfigManager  # Type narrowing from base class
        self._state = BroadlinkDeviceState()
        # BL-2: one connect at a time (ucapi_framework's connect() has no lock), and one
        # python-broadlink call at a time (the library's own device lock never engages).
        self._connect_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()
        # BL-7: loop time of the last attempt the device did not answer (None: it
        # answered, or hasn't been tried since the remote woke), and the directed hello's
        # time limit when create_client() makes a hello-only attempt (BL-7's quick probe,
        # BL-9's attempts in the wake window) instead of a full connect (None).
        self._unanswered_at: float | None = None
        self._hello_only: float | None = None
        # BL-9: loop time the wake window started: the remote woke up or connected, or
        # the driver started. Presses inside the window may wait for the remote's Wi-Fi.
        self._woke_at = self._loop.time()
        # BL-9: False from enter_standby until the next wake event: a press handled in
        # standby is outside every window, even within the wake wait of the last wake.
        self._window_open = True
        # BL-9: when the last send started (loop time, stamped in the worker thread).
        self._send_started: float | None = None
        # BL-12: the learning session (its own task, so presses aren't held behind it),
        # True while a LEARN command is starting one, the sensor poll, and when the
        # last press was handled (loop time).
        self._learning: asyncio.Task | None = None
        self._learning_starting = False
        self._learning_label: tuple[str, str] = ("", "")  # (device, command)
        self._sensor_task: asyncio.Task | None = None
        self._last_press_at: float | None = None
        self._sensor_timeouts = 0  # unanswered sensor reads in a row
        self._sensor_failures = 0  # failed sensor reads in a row, of any kind
        _LOG.info(
            "[%s] Wait for the remote's Wi-Fi: up to %.1fs after a wake",
            self.log_id,
            self._wake_wait(),
        )

    @property
    def identifier(self) -> str:
        """Return the device identifier."""
        if not self._device_config.identifier:
            raise ValueError("Instance not initialized, no identifier available")
        return self._device_config.identifier

    @property
    def log_id(self) -> str:
        """Return a log identifier."""
        return (
            self._device_config.name
            if self._device_config.name
            else self._device_config.identifier
        )

    @property
    def name(self) -> str:
        """Return the device name."""
        return self._device_config.name

    @property
    def address(self) -> str:
        """Return the device IP address."""
        return self._device_config.address

    def get_state(self) -> BroadlinkDeviceState:
        """Return the shared device state for all entities to read from."""
        return self._state

    async def connect(self) -> bool:
        """Connect to the device, one attempt at a time (BL-2).

        The wake reconnect, a button press and the subscribe handler can all ask for a
        connection at once. Without the lock their create_client()/connect_client()
        calls interleave; with it, later callers wait for the attempt in progress.
        """
        async with self._connect_lock:
            if self.is_connected:
                return True
            return await super().connect()

    async def _reconnect_for_command(self, deadline: float) -> bool:
        """Reconnect for a command, retrying until ``deadline`` (BL-2, BL-9).

        ``deadline`` is the end of the wake window. If a connect attempt is
        already running (the driver's wake retry), its result is awaited instead of
        queueing another attempt behind it, until the window ends: right after a wake
        the driver's retry runs in step with the press, and its attempt often connects
        just after the press would otherwise have given up. Against a Broadlink that
        doesn't answer that attempt takes ~6 s, so the press then gets its error when
        the window ends (BL-7 gave up after 3 s). Once an attempt has found the device
        silent, the press switches to BL-7's quick probe. The press's own attempts are
        directed hellos without discovery (the driver's retry has it) that listen until
        the window ends, at least PRESS_HELLO_TIMEOUT and at most DISCOVERY_TIMEOUT, so
        one started near the end can't run ~6 s past it, and one lost reply
        (python-broadlink resends after 1 s) can't end the wait. The last attempt starts
        at the window's end (RETRY_MIN_GAP).
        """
        loop = asyncio.get_running_loop()
        while True:
            if self._unanswered_at is not None:
                return await self._probe_for_command()
            if self._connect_lock.locked():
                if not await self._wait_for_attempt(deadline - loop.time()):
                    _LOG.info(
                        "[%s] Gave up waiting for a connect attempt (%s)",
                        self.log_id,
                        self._since_wake(),
                    )
                    return False
                if self.is_connected and self._client:
                    return True
            elif (
                await self._quick_attempt(
                    max(
                        PRESS_HELLO_TIMEOUT,
                        min(DISCOVERY_TIMEOUT, deadline - loop.time()),
                    )
                )
                and self._client
            ):
                return True
            remaining = deadline - loop.time()
            if remaining < RETRY_MIN_GAP:
                return False
            await asyncio.sleep(min(COMMAND_RECONNECT_INTERVAL, remaining))

    async def _wait_for_attempt(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the connect attempt in progress (BL-7)."""
        try:
            await asyncio.wait_for(self._connect_lock.acquire(), max(timeout, 0.0))
        except asyncio.TimeoutError:
            return False
        self._connect_lock.release()
        return True

    def forget_unanswered(self) -> None:
        """Forget that the device did not answer (BL-7).

        The driver calls this on standby and on wake. Right after a wake the remote's
        own Wi-Fi may still be down, and a press must wait for it (BL-2) rather than
        fail fast.
        """
        self._unanswered_at = None

    def note_wake(self) -> None:
        """Start the wake window (BL-9).

        The driver calls this when the remote wakes up or connects; creating the device
        (the driver starting) starts one too. For the wake wait after it, a press that
        finds the device disconnected waits for the remote's Wi-Fi. ucapi runs the
        driver's listeners only between requests, so the window can't move while a
        press is handled.
        """
        self._woke_at = self._loop.time()
        self._window_open = True

    def note_standby(self) -> None:
        """End the wake window: the remote went to standby (BL-9).

        The driver calls this as ucapi handles enter_standby. A press handled before
        the next wake event (one that reached the driver before exit_standby, or a
        command sent while the remote sleeps) is outside every window, even within the
        wake wait of the last wake: a wake forced back to sleep at once must not lend
        its window to the next one, whose exit_standby would then start a second.

        BL-12: also ends a learning session (the remote can't show its prompts asleep)
        and the sensor poll; called inline by ucapi's router, so it only cancels.
        """
        self._window_open = False
        self.stop_background_tasks()

    def _wake_wait(self) -> float:
        """Return the wake wait setting in seconds (BL-9)."""
        return wait_setting(
            getattr(self._device_config, "wake_wait_sec", WAKE_WAIT_DEFAULT),
            WAKE_WAIT_DEFAULT,
            WAKE_WAIT_MAX,
        )

    def _since_wake(self) -> str:
        """Return how long ago the remote woke, for the log (BL-9)."""
        return (
            f"{asyncio.get_running_loop().time() - self._woke_at:.1f}s after the wake"
        )

    def command_deadline(self) -> float | None:
        """Return the end of the wake window, or None once it has passed (BL-9).

        Right after a wake a press arrives before the remote's Wi-Fi is back, so it may
        wait for the network until the wake window ends. At other times a press makes
        one quick attempt: while the network is down every press would otherwise wait
        in turn (ucapi handles them one at a time), and those still queued would all be
        sent once it came back. ucapi doesn't say when a press was made, so a press
        that queued during a slow wake and is handled after the window fails at once.
        The setting is read here, so a change on the setup page applies at once.
        Standby ends the window (note_standby).
        """
        if not self._window_open:
            return None
        deadline = self._woke_at + self._wake_wait()
        if asyncio.get_running_loop().time() < deadline:
            return deadline
        return None

    def _note_unanswered(self) -> None:
        """Record that the device did not answer while the network was usable (BL-7)."""
        self._unanswered_at = asyncio.get_running_loop().time()
        if self._state.measurements:
            self.push_update()  # BL-12: its sensors show unavailable

    def _keep_reconnecting(self) -> None:
        """Ask the driver to keep reconnecting in the background (BL-7).

        Only a command notices a Broadlink lost while the remote is awake: the protocol
        is UDP, and nothing else talks to the device in between.
        """
        reconnect = getattr(self.driver, "reconnect_in_background", None)
        if reconnect is not None:
            reconnect(self.identifier)

    async def _probe_for_command(self) -> bool:
        """Reconnect for a command when the device did not answer recently (BL-7).

        One quick probe at most, and none within PROBE_HOLDOFF of the last unanswered
        attempt. A connect attempt that is already running (the driver's background
        retry, ~6 s against a silent device) is waited for only briefly. BL-9: also a
        press outside the wake window that finds the device disconnected.
        """
        loop = asyncio.get_running_loop()
        since = self._unanswered_at
        if since is not None and loop.time() - since < PROBE_HOLDOFF:
            _LOG.debug(
                "[%s] Device did not answer %.1fs ago, not retrying yet",
                self.log_id,
                loop.time() - since,
            )
            return False
        try:
            await asyncio.wait_for(self._connect_lock.acquire(), PROBE_LOCK_WAIT)
        except asyncio.TimeoutError:
            _LOG.debug("[%s] A connect attempt is still running", self.log_id)
            return False
        try:
            if self.is_connected and self._client:
                return True
            since = self._unanswered_at
            if since is not None and loop.time() - since < PROBE_HOLDOFF:
                return False  # the attempt we waited for has just failed
            if since is None:
                # BL-9: a press outside the wake window (its caller has logged why); the
                # device is not known to be silent, so a hello that hears the resend.
                hello_timeout = PRESS_HELLO_TIMEOUT
            else:
                hello_timeout = QUICK_PROBE_TIMEOUT
                _LOG.info(
                    "[%s] Device did not answer recently, probing once before sending",
                    self.log_id,
                )
            return await self._quick_connect(hello_timeout) and self._client is not None
        finally:
            self._connect_lock.release()

    async def _reconnect_after_failed_send(
        self, err: Exception, started: float
    ) -> bool:
        """Reconnect once after a send went unanswered (BL-7).

        A quick probe instead of a full connect. If the device has stopped answering
        this fails within a second, and the driver keeps retrying in the background.
        BL-9: a send that failed because the remote's own network is down, on its first
        packet (``started``: when python-broadlink began the send; it resends only after
        a 1 s receive timeout), waits for the network inside the wake window, like a
        press that found the device disconnected. Nothing went out, so the resend can't
        send the code twice. A failure after that second may follow a packet that went
        out, so it gets the quick probe and is never resent late.
        """
        loop = asyncio.get_running_loop()
        if (
            isinstance(err, OSError)
            and err.errno in NETWORK_DOWN_ERRNOS
            and loop.time() - started < DEFAULT_RETRY_INTVL
        ):
            deadline = self.command_deadline()
            if deadline is not None:
                return await self._reconnect_for_command(deadline)
        return await self._quick_attempt()

    async def _quick_attempt(self, hello_timeout: float = QUICK_PROBE_TIMEOUT) -> bool:
        """Make one hello-only connect attempt, unless the device is connected (BL-7)."""
        async with self._connect_lock:
            if self.is_connected:
                return True
            return await self._quick_connect(hello_timeout)

    async def _quick_connect(self, hello_timeout: float = QUICK_PROBE_TIMEOUT) -> bool:
        """Connect with one directed hello and no discovery (BL-7, BL-9).

        The caller holds ``_connect_lock``.
        """
        self._hello_only = hello_timeout
        try:
            return await super().connect()
        finally:
            self._hello_only = None

    async def _run_io(self, func, *args, **kwargs):
        """Run a blocking python-broadlink call off the event loop (BL-2).

        Calls are serialized per device: python-broadlink's own lock never engages
        (``with self.lock and socket...`` only enters the socket).

        BL-12: the lock is held until the worker thread returns, also when the caller is
        cancelled (a learning session at standby, say): a thread can't be stopped, and
        releasing the lock at the cancel let the next call run on the same client while
        the first one was still in progress. The caller sees the cancellation at once.
        """
        await self._io_lock.acquire()
        try:
            call = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
        except BaseException:
            self._io_lock.release()
            raise
        call.add_done_callback(self._io_done)
        return await asyncio.shield(call)

    async def _run_io_detached(self, func, *args, **kwargs):
        """Run a blocking call that makes its own socket (hello, discovery) (BL-12).

        These don't touch the device's client, so a cancelled caller frees the lock at
        once, as before BL-12: a connect attempt cut short by standby must not hold the
        press after the next wake behind its stale thread (up to DISCOVERY_TIMEOUT).
        """
        async with self._io_lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    def _io_done(self, call: asyncio.Future) -> None:
        """Release the I/O lock once the worker thread has returned (BL-12)."""
        self._io_lock.release()
        if not call.cancelled():
            call.exception()  # retrieved, so a cancelled caller's error isn't reported

    def _discover_by_mac(self) -> broadlink.Device | None:
        """Find this device on the network by MAC (blocking; run via _run_io)."""
        for device in broadlink.xdiscover(timeout=DISCOVERY_TIMEOUT):
            if hasattr(device, "mac") and device.mac.hex() == self.identifier:
                return device
        return None

    async def create_client(self) -> broadlink.Device:
        """Create and discover the Broadlink client."""
        _LOG.debug(
            "[%s] Creating Broadlink client at IP: %s",
            self.log_id,
            self.address,
        )

        hello_timeout = self._hello_only or DISCOVERY_TIMEOUT
        # Try connecting to stored IP address first
        try:
            device = await self._run_io_detached(
                broadlink.hello,
                ip_address=self._device_config.address,
                timeout=hello_timeout,
            )
            if device:
                device.timeout = DEVICE_TIMEOUT
                return device
        except Exception as ip_err:
            if self._hello_only is not None:
                # BL-7: no discovery fallback; the driver's background retry has one.
                if isinstance(ip_err, NetworkTimeoutError):
                    self._note_unanswered()
                raise
            _LOG.warning(
                "[%s] Failed to connect to stored IP %s: %s. Trying discovery...",
                self.log_id,
                self._device_config.address,
                ip_err,
            )

        # Fallback: try to discover device by MAC using xdiscover to exit early
        device = await self._run_io_detached(self._discover_by_mac)
        if device is not None:
            _LOG.debug(
                "[%s] Found device with matching MAC: %s",
                self.log_id,
                device,
            )
            # Update IP address if it changed
            if hasattr(device, "host") and device.host:
                new_ip = device.host[0]
                if new_ip != self._device_config.address:
                    _LOG.info(
                        "[%s] Device discovered at new IP address %s (was %s), updating config",
                        self.log_id,
                        new_ip,
                        self._device_config.address,
                    )
                    self.update_config(address=new_ip)
            device.timeout = DEVICE_TIMEOUT
            return device

        # BL-7: the hello and the broadcast went out, and nothing answered.
        self._note_unanswered()
        raise Exception(f"Device with MAC {self.identifier} not found on network")

    async def connect_client(self) -> None:
        """Authenticate with the Broadlink device."""
        if not self._client:
            raise Exception("Client not created")

        _LOG.debug("[%s] Authenticating with Broadlink device", self.log_id)
        try:
            await self._run_io(self._client.auth)  # type: ignore[attr-defined]
        except NetworkTimeoutError:
            self._note_unanswered()  # BL-7
            raise

        # Verify we connected to the correct device by checking MAC address
        if hasattr(self._client, "mac") and self._client.mac:
            connected_mac = self._client.mac.hex()
            if connected_mac != self.identifier:
                _LOG.error(
                    "[%s] MAC address mismatch! Expected %s, got %s",
                    self.log_id,
                    self.identifier,
                    connected_mac,
                )
                raise ValueError(
                    f"MAC address mismatch: expected {self.identifier}, got {connected_mac}"
                )

            # Check if IP address has changed
            if hasattr(self._client, "host") and self._client.host:
                current_ip = self._client.host[0]
                if current_ip != self._device_config.address:
                    _LOG.warning(
                        "[%s] Device IP address changed from %s to %s, updating config",
                        self.log_id,
                        self._device_config.address,
                        current_ip,
                    )
                    self.update_config(address=current_ip)

        self._state.state = PowerState.ON
        self._unanswered_at = None  # BL-7
        self._sensor_timeouts = self._sensor_failures = 0  # BL-12
        _LOG.debug("[%s] Device authenticated and ready", self.log_id)
        self.reload_sources()
        self.push_update()
        self._start_sensor_poll()  # BL-12: only scheduled; no read inside the connect

    async def disconnect_client(self) -> None:
        """Disconnect from the Broadlink device."""
        _LOG.debug("[%s] Disconnecting from Broadlink device", self.log_id)
        self.stop_background_tasks()  # BL-12
        self._state.state = PowerState.OFF
        self.push_update()
        # Broadlink doesn't have an explicit disconnect method
        # The client object will be cleaned up by the parent class

    # -- BL-12: sensor readings (the temperature/humidity cable) --------------------

    @property
    def supported_measurements(self) -> list[str]:
        """Return the measurements setup found on this device (BL-12)."""
        saved = getattr(self._device_config, "supported_measurements", None) or []
        return sorted(name for name in saved if name in MEASUREMENT_LIMITS)

    def sensor_value(self, name: str) -> float | None:
        """Return the last reading of ``name``, or None to show it unavailable (BL-12).

        Readings are kept across standby, reconnects and a failed read; the sensor shows
        unavailable only before its first reading and while the device does not answer
        (BL-7's record, cleared at standby and wake).
        """
        if (
            self._unanswered_at is not None
            or self._sensor_failures >= SENSOR_TIMEOUTS_TO_STOP
        ):
            return None
        return self._state.measurements.get(name)

    def _start_sensor_poll(self) -> None:
        """Start reading the sensors in the background, unless already running."""
        if not self.supported_measurements:
            return
        if self._sensor_task is not None and not self._sensor_task.done():
            return
        self._sensor_task = self._loop.create_task(
            self._poll_sensors(), name=f"broadlink-sensors[{self.log_id}]"
        )

    def stop_background_tasks(self) -> None:
        """Stop the sensor poll and a learning session (BL-12).

        Called on disconnect (standby, a failed send, removal) and by the driver when it
        removes the device. A learning session's I/O call finishes in its thread first
        (see _run_io).
        """
        if self._sensor_task is not None:
            self._sensor_task.cancel()
            self._sensor_task = None
        learning = self._learning
        if learning is not None and not learning.done() and not learning.cancelling():
            learning.cancel()  # once: a second cancel could cut an RF session's cleanup
            # Said here as well: a session cancelled before its task first ran never
            # reaches its own handler.
            self.emit(*self._learning_label, "Cancelled")

    def _first_read_delay(self) -> float:
        """Return how long to wait before the first read: after the wake window."""
        deadline = self.command_deadline()
        if deadline is not None:
            return deadline - self._loop.time() + COMMAND_RECONNECT_INTERVAL
        return SENSOR_FIRST_DELAY

    def _may_read_sensors(self) -> bool:
        """Return whether a sensor read may run now, without delaying a press."""
        if not (self.is_connected and self._client):
            return False
        if not self._window_open:  # the remote is in standby
            return False
        if self._unanswered_at is not None:  # not answering: leave it to the retries
            return False
        if self._sensor_timeouts >= SENSOR_TIMEOUTS_TO_STOP:
            return False
        if self.command_deadline() is not None:  # a press may wait for the Wi-Fi
            return False
        if self.learning_active:
            return False
        last = self._last_press_at
        return last is None or self._loop.time() - last >= SENSOR_PRESS_QUIET

    def _note_sensor_failure(self) -> None:
        """Count a failed read; from the second in a row the sensors show unavailable."""
        self._sensor_failures += 1
        if self._sensor_failures == SENSOR_TIMEOUTS_TO_STOP:
            self.push_update()

    async def _poll_sensors(self) -> None:
        """Read the sensors now and then while connected; never reconnect."""
        delay = self._first_read_delay()
        while True:
            await asyncio.sleep(delay)
            read = self._may_read_sensors() and await self.read_sensors()
            delay = SENSOR_POLL_INTERVAL if read else SENSOR_RETRY_INTERVAL

    async def read_sensors(self) -> bool:
        """Read the sensors once (one try of SENSOR_READ_TIMEOUT); True if it worked."""
        client = self._client
        supported = self.supported_measurements
        if client is None or not supported or not callable(
            getattr(client, "check_sensors", None)
        ):
            return False
        try:
            readings = await self._run_io(read_quickly, client, SENSOR_READ_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except NetworkTimeoutError as err:
            # One lost reply changes nothing; after a second unanswered read in a row the
            # Broadlink is taken as gone (unplugged, say): no read holds a press behind it
            # again until it reconnects or a press reaches it (send_command).
            self._sensor_timeouts += 1
            _LOG.info(
                "[%s] Sensor read unanswered (%d in a row): %s",
                self.log_id,
                self._sensor_timeouts,
                err,
            )
            self._note_sensor_failure()
            return False
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.info("[%s] Sensor read failed: %s", self.log_id, err)
            self._note_sensor_failure()
            return False
        values = valid_measurements(readings)
        kept = {}
        for name in supported:
            value = values.get(name)
            if value is None:
                continue
            if name == "temperature" and value == GLITCH_TEMPERATURE:
                _LOG.debug("[%s] Ignored a %.1f °C reading", self.log_id, value)
                continue
            kept[name] = value
        self._sensor_timeouts = self._sensor_failures = 0
        if not kept:
            return False
        self._state.measurements.update(kept)
        self.push_update()
        return True

    def check_client_connected(self) -> bool:
        """Check if the Broadlink client is connected."""
        # Check if client exists
        if self._client is None:
            return False

        # Check if state is ON
        if self._state.state != PowerState.ON:
            return False

        # Verify client has been authenticated by checking for MAC address
        # (auth() populates the MAC address)
        if not hasattr(self._client, "mac") or self._client.mac is None:
            _LOG.debug("[%s] Client exists but not authenticated (no MAC)", self.log_id)
            return False

        return True

    async def ensure_connected_for_command(self) -> bool:
        """Make sure the device is connected before a command (BL-2, BL-7, BL-9).

        Inside the wake window, reconnects until it ends; otherwise, or if the device
        has not been answering, probes once. BL-8: the IR emitter also calls this
        before it asks the Remote to convert a code: a connected Broadlink shows that
        the Remote's own Wi-Fi is back.
        """
        if self.is_connected and self._client:
            return True
        deadline = self.command_deadline()
        if self._unanswered_at is not None:
            # BL-7: the device has not been answering; don't make the press wait.
            connected = await self._probe_for_command()
        elif deadline is not None:
            # BL-2: reconnect on demand instead of dropping the press.
            _LOG.info(
                "[%s] Device not connected, reconnecting before sending (%s)",
                self.log_id,
                self._since_wake(),
            )
            connected = await self._reconnect_for_command(deadline)
        else:
            # BL-9: outside the wake window, don't wait for the network: presses made
            # during an outage fail at once instead of being sent late.
            _LOG.info(
                "[%s] Device not connected, trying once before sending (%s)",
                self.log_id,
                self._since_wake(),
            )
            connected = await self._probe_for_command()
        if not connected:
            _LOG.warning(
                "[%s] Cannot send command: device not connected (%s)",
                self.log_id,
                self._since_wake(),
            )
            self._keep_reconnecting()  # BL-7
        return connected

    async def _send_data(self, data: bytes) -> None:
        """Send data with python-broadlink, noting when the call began (BL-9).

        The start is stamped in the worker thread, so the wait for _io_lock and for the
        thread doesn't count: _reconnect_after_failed_send uses it to tell that the
        first packet failed and nothing went out.
        """
        send_data = self._client.send_data  # type: ignore[union-attr]
        self._send_started = None

        def call() -> None:
            self._send_started = time.monotonic()  # the loop's clock (asyncio)
            send_data(data)

        await self._run_io(call)

    def _send_start(self) -> float:
        """Return when the last send began, or now if it never started (BL-9)."""
        started = self._send_started
        return started if started is not None else asyncio.get_running_loop().time()

    @property
    def learning_active(self) -> bool:
        """Return whether a learning session is starting or running (BL-12)."""
        return self._learning_starting or (
            self._learning is not None and not self._learning.done()
        )

    async def send_command(
        self, predefined_code: str | None = None, code: str | bytes | None = None
    ) -> StatusCodes:
        """Send a command to the Broadlink.

        BL-12: refused at once (409) while a learning session runs: any send ends an
        open learning session on the device, and a press must not wait behind it.
        BL-10: a stored command is ``<device>:<command>``; anything else is refused (400)
        instead of raising. The time of the press is noted for the sensor poll.
        """
        if self.learning_active:
            _LOG.info("[%s] Command refused: a learning session is running", self.log_id)
            return StatusCodes.CONFLICT
        try:
            result = await self._send_command(predefined_code, code)
        finally:
            self._last_press_at = self._loop.time()
        if result == StatusCodes.OK and self._sensor_timeouts:
            # The Broadlink answers again: sensor reads may resume (BL-12).
            self._sensor_timeouts = 0
        return result

    async def _send_command(
        self, predefined_code: str | None, code: str | bytes | None
    ) -> StatusCodes:
        """Send a command to the Broadlink (see send_command)."""
        if predefined_code:
            parts = predefined_code.split(":")
            if len(parts) != 2:
                _LOG.warning(
                    "[%s] Not a <device>:<command> code: %r", self.log_id, predefined_code
                )
                return StatusCodes.BAD_REQUEST

        if not await self.ensure_connected_for_command():
            return StatusCodes.SERVICE_UNAVAILABLE

        # Clear media title/artist
        self._state.media_title = ""
        self._state.media_artist = ""
        self.push_update()

        if predefined_code:
            device, command = predefined_code.split(":")
            code_data = self._config_manager.get_code(
                self.identifier, device.lower(), command.lower()
            )
            if not code_data:
                self.emit(device, command, "Not Found")
                return StatusCodes.NOT_FOUND

            try:
                decode = b64decode(code_data)
                if self._client:
                    await self._send_data(decode)  # BL-9: notes when the send began
                    self.emit(device, command, "Sent")
                    return StatusCodes.OK
                return StatusCodes.SERVER_ERROR
            except (BroadlinkException, OSError) as err:
                started = self._send_start()  # BL-9
                _LOG.warning(
                    "[%s] Command failed, attempting reconnect: %s",
                    self.log_id,
                    err,
                )
                # Force reconnection
                await self.disconnect()
                # BL-7: a quick probe; BL-9: a first-packet network-down failure inside
                # the wake window waits for the network. Resend only if that connected:
                # a failed attempt can leave a client that never authenticated.
                reconnected = await self._reconnect_after_failed_send(err, started)

                # Retry once
                try:
                    if reconnected and self._client:
                        decode = b64decode(code_data)
                        await self._run_io(self._client.send_data, decode)  # type: ignore[attr-defined]
                        self.emit(device, command, "Sent (after reconnect)")
                        return StatusCodes.OK
                except Exception as retry_err:
                    _LOG.error(
                        "[%s] Command failed after reconnect: %s",
                        self.log_id,
                        retry_err,
                    )
                    self.emit(device, command, "Error")
                    return StatusCodes.SERVER_ERROR
                # BL-4: the reconnect failed, so nothing was sent.
                self.emit(device, command, "Error")
                self._keep_reconnecting()  # BL-7
                return StatusCodes.SERVICE_UNAVAILABLE
            except Exception as err:  # pylint: disable=broad-exception-caught
                _LOG.error(
                    "[%s] Error sending command %s: %s",
                    self.log_id,
                    command,
                    err,
                )
                self.emit(device, command, "Error")
                return StatusCodes.BAD_REQUEST
        elif code:
            if not self._client:
                _LOG.warning(
                    "[%s] Cannot send custom command: device not connected", self.log_id
                )
                return StatusCodes.SERVICE_UNAVAILABLE

            try:
                await self._send_data(code)  # BL-9: notes when the send began
                return StatusCodes.OK
            except (BroadlinkException, OSError) as err:
                started = self._send_start()  # BL-9
                _LOG.warning(
                    "[%s] Custom command failed, attempting reconnect: %s",
                    self.log_id,
                    err,
                )
                # Force reconnection and retry
                await self.disconnect()
                # BL-7: a quick probe; BL-9: a first-packet network-down failure inside
                # the wake window waits for the network. Resend only if that connected:
                # a failed attempt can leave a client that never authenticated.
                reconnected = await self._reconnect_after_failed_send(err, started)

                try:
                    if reconnected and self._client:
                        await self._run_io(self._client.send_data, code)  # type: ignore[attr-defined]
                        return StatusCodes.OK
                except Exception as retry_err:
                    _LOG.error(
                        "[%s] Custom command failed after reconnect: %s",
                        self.log_id,
                        retry_err,
                    )
                    return StatusCodes.SERVER_ERROR
                # BL-4: the reconnect failed, so nothing was sent.
                self._keep_reconnecting()  # BL-7
                return StatusCodes.SERVICE_UNAVAILABLE
            except Exception as err:  # pylint: disable=broad-exception-caught
                _LOG.error(
                    "[%s] Error sending custom command: %s",
                    self.log_id,
                    err,
                )
                return StatusCodes.BAD_REQUEST

        return StatusCodes.BAD_REQUEST

    async def learn_ir_command(self, input: str) -> StatusCodes:
        """Start learning an IR code: ``LEARN:IR:<device>:<command>`` (BL-12).

        Answers at once: OK when the session has started, 400 for a malformed input,
        409 while a session runs, 503 when the device is not connected (no reconnect,
        as before). The session runs as its own task (ucapi handles one request at a
        time, so a 30 s session inside this command held every press behind it, and
        those went out late); its result shows on the media player.
        """
        parts = input.split(":")
        if len(parts) != 4 or not all(part.strip() for part in parts):
            _LOG.warning("[%s] Not a LEARN:IR:<device>:<command>: %r", self.log_id, input)
            return StatusCodes.BAD_REQUEST
        _, _, device, command = parts
        if self.learning_active:
            return StatusCodes.CONFLICT
        client = self._client
        if not (self.is_connected and client):
            return StatusCodes.SERVICE_UNAVAILABLE
        self.emit(device, command, "Press the button on the remote...")
        self._learning_starting = True
        try:
            await self._run_io(client.enter_learning)  # type: ignore[attr-defined]
        except (BroadlinkException, OSError) as err:
            _LOG.error("[%s] Error learning command %s: %s", self.log_id, input, err)
            self.emit(device, command, "Error")
            return StatusCodes.SERVER_ERROR
        finally:
            self._learning_starting = False
        self._learning_label = (device, command)
        self._learning = self._loop.create_task(
            self._learning_session(client, device, command, LEARNING_POLL_IR),
            name=f"broadlink-learn-ir[{self.log_id}]",
        )
        return StatusCodes.OK

    async def learn_rf_command(self, input: str) -> StatusCodes:
        """Start learning an RF code: ``LEARN:RF:<device>:<command>[:<MHz>]`` (BL-12).

        Answers at once, like learn_ir_command; the frequency sweep (when no frequency
        is given) and the capture run in the session task. 400 also when the device has
        no RF (an RM4 mini).
        """
        parts = input.split(":")
        if len(parts) not in (4, 5) or not all(part.strip() for part in parts):
            _LOG.warning(
                "[%s] Not a LEARN:RF:<device>:<command>[:<MHz>]: %r", self.log_id, input
            )
            return StatusCodes.BAD_REQUEST
        _, _, device, command = parts[:4]
        frequency = None
        if len(parts) == 5:
            try:
                frequency = float(parts[4])
            except ValueError:
                return StatusCodes.BAD_REQUEST
            if not (math.isfinite(frequency) and frequency > 0):
                return StatusCodes.BAD_REQUEST
        if self.learning_active:
            return StatusCodes.CONFLICT
        client = self._client
        if not (self.is_connected and client):
            return StatusCodes.SERVICE_UNAVAILABLE
        if not callable(getattr(client, "find_rf_packet", None)):
            _LOG.warning("[%s] This device has no RF", self.log_id)
            return StatusCodes.BAD_REQUEST
        self._learning_label = (device, command)
        self._learning = self._loop.create_task(
            self._rf_session(client, device, command, frequency),
            name=f"broadlink-learn-rf[{self.log_id}]",
        )
        return StatusCodes.OK

    async def _rf_session(
        self, client: Any, device: str, command: str, frequency: float | None
    ) -> None:
        """Find the RF frequency if needed, then capture one RF code (BL-12)."""
        sweeping = False
        try:
            if frequency is None:
                self.emit(device, command, "Hold the button on the remote...")
                await asyncio.sleep(RF_SETTLE_DELAY)
                await self._run_io(client.sweep_frequency)
                sweeping = True
                async with asyncio.timeout(LEARNING_TIMEOUT.total_seconds()):
                    while True:
                        await asyncio.sleep(LEARNING_POLL_RF)
                        if not self._session_alive(client):
                            self.emit(device, command, "Cancelled")
                            return
                        found, frequency = await self._run_io(client.check_frequency)
                        if found:
                            _LOG.debug("Radio frequency detected: %s MHz", frequency)
                            self.emit(device, command, f"Found frequency: {frequency} MHz")
                            await self._run_io(client.cancel_sweep_frequency)
                            sweeping = False
                            break
                        self.emit(device, command, f"Detecting frequency: {frequency} MHz")
                await asyncio.sleep(RF_SETTLE_DELAY)
            self.emit(device, command, f"Single press the button: ({frequency} MHz)")
            await self._run_io(client.find_rf_packet, frequency=float(frequency))
            await self._capture_code(client, device, command, LEARNING_POLL_RF)
        except TimeoutError:
            self.emit(device, command, "Timeout", include_source_list=True)
        except asyncio.CancelledError:
            self.emit(device, command, "Cancelled")
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error learning RF %s:%s: %s", self.log_id, device, command, err)
            self.emit(device, command, "Error")
        finally:
            if sweeping:
                try:
                    await asyncio.wait_for(
                        self._run_io(client.cancel_sweep_frequency), RF_CANCEL_TIMEOUT
                    )
                except Exception as err:  # pylint: disable=broad-exception-caught
                    _LOG.debug("[%s] Could not cancel the RF sweep: %s", self.log_id, err)

    async def _learning_session(
        self, client: Any, device: str, command: str, interval: float
    ) -> None:
        """Wait for the learned IR code and save it (BL-12).

        IR learning is not cancelled on the device: python-broadlink 0.19.0 has no
        cancel for it on an RM4 mini, and the device leaves learning mode by itself.
        """
        try:
            await self._capture_code(client, device, command, interval)
        except TimeoutError:
            self.emit(device, command, "Timeout", include_source_list=True)
        except asyncio.CancelledError:
            self.emit(device, command, "Cancelled")
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error learning IR %s:%s: %s", self.log_id, device, command, err)
            self.emit(device, command, "Error")

    def _session_alive(self, client: Any) -> bool:
        """Return whether a learning session's client is still the device's (BL-12)."""
        return self.is_connected and self._client is client

    async def _capture_code(
        self, client: Any, device: str, command: str, interval: float
    ) -> None:
        """Poll for the code until LEARNING_TIMEOUT; save it (raises TimeoutError)."""
        async with asyncio.timeout(LEARNING_TIMEOUT.total_seconds()):
            while True:
                await asyncio.sleep(interval)
                if not self._session_alive(client):
                    self.emit(device, command, "Cancelled")
                    return
                try:
                    code = await self._run_io(client.check_data)
                except (ReadError, StorageError):
                    continue
                if not code:
                    continue
                status = self._config_manager.append_code(
                    self.identifier,
                    device.lower(),
                    command.lower(),
                    b64encode(code).decode("utf8"),
                )
                self.reload_sources()
                self.emit(device, command, status, include_source_list=True)
                return

    async def remove_command(self, input: str) -> StatusCodes:
        """Remove a command."""
        command = ""
        device = input
        if ":" in input:
            parts = input.split(":")
            if len(parts) != 2:  # BL-10: refused instead of raising
                return StatusCodes.BAD_REQUEST
            device, command = parts
        status = self._config_manager.remove_code(
            self.identifier, device.lower(), command.lower()
        )

        self._state.media_title = f"{device}:{command}"
        self._state.media_artist = status

        self.reload_sources()
        self.push_update()
        return StatusCodes.OK

    def reload_sources(self) -> None:
        """Reload the sources for the device."""
        _LOG.debug("[%s] Reloading sources for device", self.log_id)
        source_list = []
        for name, command in self._device_config.data.items():
            for cmd_name, _ in command.items():
                source_list.append(f"{name}:{cmd_name}")
        self._state.source_list = source_list

    def emit(self, device, command, message, include_source_list=False) -> None:
        """Emit an event."""
        self._state.media_title = f"{device}:{command}"
        self._state.media_artist = message
        self.push_update()
