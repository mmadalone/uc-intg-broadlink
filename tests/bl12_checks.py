r"""
Checks for BL-12 (sensor entities, learning as its own task) and BL-10 (bad commands).

Runs the tree's real driver (``broadlink_driver.BroadlinkDriver`` with the media player,
remote, IR emitter and sensor entities, ``rm.Broadlink``) behind ucapi's real message
handling: every request goes through ``IntegrationAPI._process_ws_message`` and is
awaited before the next one is sent, as ucapi's router does (one request at a time per
connection). So a command handler that holds the router shows up as the next request
being handled late. Only python-broadlink is fake: a Broadlink RM4 mini with the sensor
cable (or without it, or silent), its learning calls, and an RF-capable RM4 pro.

Times are scaled down by setting rm's constants (the poll interval, the learning
limit ...); the sensor read's own 1 s limit is kept.

Usage (Python 3.11 with requirements.txt installed, NO network):
    docker run --rm --network none -v "$PWD":/w:ro -w /w <image> \\
        python tests/bl12_checks.py intg-broadlink [label]

:copyright: (c) 2026 by madalone.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

# pylint: disable=import-error,wrong-import-position,protected-access,too-many-lines
import asyncio
import itertools
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import timedelta

SRC = sys.argv[1] if len(sys.argv) > 1 else "intg-broadlink"
LABEL = sys.argv[2] if len(sys.argv) > 2 else SRC
sys.path.insert(0, SRC)

import broadlink  # noqa: E402
import broadlink_driver  # noqa: E402
import ir_emitter  # noqa: E402
import measurements  # noqa: E402
import media_player  # noqa: E402
import remote  # noqa: E402
import rm  # noqa: E402
import sensor  # noqa: E402
import ucapi.api as ucapi_api  # noqa: E402
from broadlink.exceptions import NetworkTimeoutError, ReadError  # noqa: E402
from config_manager import BroadlinkConfig, BroadlinkConfigManager  # noqa: E402
from ucapi import EntityTypes  # noqa: E402
from ucapi_framework import create_entity_id  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

MAC = "a043b0112233"
IP = "192.0.2.124"
CODE = b"\x26\x00\x04\x00\x01\x02\x03\x04"
PRONTO = "0000 006D 0002 0000 0157 00AC 0015 0689"
REMOTE = create_entity_id(EntityTypes.REMOTE, MAC)
PLAYER = create_entity_id(EntityTypes.MEDIA_PLAYER, MAC)
EMITTER = create_entity_id(EntityTypes.IR_EMITTER, MAC)
TEMPERATURE = create_entity_id(EntityTypes.SENSOR, MAC, "temperature")
HUMIDITY = create_entity_id(EntityTypes.SENSOR, MAC, "humidity")
REQUEST_IDS = itertools.count(1)

# Scaled-down times (the read limit, SENSOR_READ_TIMEOUT = 1 s, is kept).
rm.SENSOR_POLL_INTERVAL = 1.0
rm.SENSOR_RETRY_INTERVAL = 0.5
rm.SENSOR_FIRST_DELAY = 0.3
rm.SENSOR_PRESS_QUIET = 0.6
rm.LEARNING_TIMEOUT = timedelta(seconds=2)
rm.LEARNING_POLL_IR = 0.1
rm.LEARNING_POLL_RF = 0.1
rm.RF_SETTLE_DELAY = 0.1


class Behaviour:
    """What the fake Broadlink does; each check sets what it needs."""

    def __init__(self):
        """Start as a reachable RM4 mini with the sensor cable."""
        self.up = True
        self.rf = False
        self.sensors: dict | None = {"temperature": 21.5, "humidity": 40.0}
        self.sensor_silent = False
        self.sensor_raise: Exception | None = None
        self.learn_after = 3  # check_data calls before the code arrives
        self.learn_raise: Exception | None = None
        self.sent: list[tuple[float, bytes]] = []
        self.reads: list[tuple[float, float]] = []  # (start, end), loop-clock seconds
        self.learning_entered = 0
        self.checks = 0
        self.sweep_cancelled = 0
        self.freq_raise: Exception | None = None
        self.io_threads: list[tuple[float, float]] = []
        self.lock = threading.Lock()


B = Behaviour()


def now() -> float:
    """Return the event loop's clock (time.monotonic) from any thread."""
    return time.monotonic()


class FakeRM4Mini:
    """python-broadlink's rm4mini, as far as the driver uses it (blocking calls)."""

    def __init__(self):
        """Create a device with the configured MAC and address."""
        self.mac = bytes.fromhex(MAC)
        self.host = (IP, 80)
        self.timeout = 10
        self.type = "RM4MINI"

    def _network(self):
        if not B.up:
            raise OSError(101, "Network is unreachable")

    def auth(self):
        """Authenticate."""
        self._network()
        return True

    def send_data(self, data):
        """Send an IR code (ends a learning session on a real device)."""
        self._network()
        B.sent.append((now(), data))

    def check_sensors(self):
        """Read the cable: values, zeros, an error, or silence until the timeout."""
        start = now()
        try:
            self._network()
            if B.sensor_silent:
                time.sleep(self.timeout)
                raise NetworkTimeoutError(-4000, "Network timeout", "No response")
            if B.sensor_raise is not None:
                raise B.sensor_raise
            return dict(B.sensors or {"temperature": 0.0, "humidity": 0.0})
        finally:
            B.reads.append((start, now()))

    def enter_learning(self):
        """Enter IR learning mode."""
        self._network()
        B.learning_entered += 1
        B.checks = 0

    def check_data(self):
        """Return the learned code once enough polls have happened."""
        self._network()
        if B.learn_raise is not None:
            raise B.learn_raise
        B.checks += 1
        if B.checks < B.learn_after:
            raise ReadError(-5, "The device storage is empty")
        return CODE


class FakeRM4Pro(FakeRM4Mini):
    """python-broadlink's rmpro family: RF learning as well."""

    def sweep_frequency(self):
        """Start the RF frequency sweep."""
        self._network()

    def check_frequency(self):
        """Report the frequency at the second check."""
        self._network()
        if B.freq_raise is not None:
            raise B.freq_raise
        B.checks += 1
        return (B.checks >= 2, 433.92)

    def cancel_sweep_frequency(self):
        """Stop the sweep."""
        B.sweep_cancelled += 1

    def find_rf_packet(self, frequency=None):
        """Start capturing an RF packet."""
        self._network()
        B.checks = 0


def fake_hello(ip_address, timeout=10, **_kwargs):
    """Answer a directed hello."""
    if not B.up:
        raise OSError(101, "Network is unreachable")
    return FakeRM4Pro() if B.rf else FakeRM4Mini()


def fake_xdiscover(timeout=10, **_kwargs):
    """Discover: the device if it answers."""
    if not B.up:
        raise OSError(101, "Network is unreachable")
    yield FakeRM4Pro() if B.rf else FakeRM4Mini()


broadlink.hello = fake_hello
broadlink.xdiscover = fake_xdiscover


class Connection:
    """The Remote's websocket connection, as far as ucapi uses it here."""

    remote_address = ("127.0.0.1", 50000)


class Core:
    """The Remote's core: one request at a time, each awaited, as ucapi's router does."""

    def __init__(self, driver):
        """Attach a connection to the driver's IntegrationAPI."""
        self.driver = driver
        self.api = driver.api
        self.ws = Connection()
        self.api._clients.add(self.ws)
        self.api._ws_contexts[self.ws] = ucapi_api._WsContext(
            incoming=asyncio.Queue(), outgoing=asyncio.Queue(), pending={}
        )

    def _drain(self) -> list[dict]:
        queue = self.api._ws_contexts[self.ws].outgoing
        sent = []
        while not queue.empty():
            item = queue.get_nowait()
            if item is not None:
                sent.append(json.loads(item))
        return sent

    async def request(self, msg: str, data=None) -> tuple[dict | None, float]:
        """Send a request; return ucapi's answer and how long handling it took."""
        rid = next(REQUEST_IDS)
        start = now()
        await self.api._process_ws_message(
            self.ws, {"kind": "req", "id": rid, "msg": msg, "msg_data": data}
        )
        took = now() - start
        answer = next(
            (m for m in self._drain() if m.get("kind") == "resp" and m.get("req_id") == rid),
            None,
        )
        return answer, took

    async def event(self, msg: str) -> float:
        """Send the event msg (enter_standby ...); return how long it took."""
        start = now()
        await self.api._process_ws_message(
            self.ws, {"kind": "event", "msg": msg, "cat": "REMOTE"}
        )
        self._drain()
        return now() - start

    async def subscribe(self, entity_ids: list[str], msg: str = "subscribe_events"):
        """Subscribe (or unsubscribe) entities; wait for the framework's handler task."""
        before = asyncio.all_tasks()
        await self.request(msg, {"entity_ids": entity_ids})
        handlers = [
            task
            for task in asyncio.all_tasks() - before
            if getattr(task.get_coro(), "__name__", "") in ("subscribe", "unsubscribe")
        ]
        if handlers:
            await asyncio.wait(handlers, timeout=10)

    async def command(self, entity_id: str, cmd_id: str, params=None) -> tuple:
        """Send an entity command; return (status code, seconds to handle it)."""
        answer, took = await self.request(
            "entity_command",
            {"entity_id": entity_id, "cmd_id": cmd_id, "params": params or {}},
        )
        return (answer or {}).get("code"), took


FOLDERS: list[str] = []


def config(**changes) -> dict:
    """Return the saved Broadlink."""
    entry = {
        "identifier": MAC,
        "name": "RM4 mini",
        "address": IP,
        "data": {"test": {"one": "JgAEAAECAwQ="}},
        "wake_wait_sec": 0.0,
        "supported_measurements": ["humidity", "temperature"],
    }
    entry.update(changes)
    return entry


async def start(entry: dict, subscribe: list[str] | None = None):
    """Start the real driver from ``entry``; return (driver, core, device)."""
    folder = tempfile.mkdtemp(prefix="bl12-")
    FOLDERS.append(folder)
    with open(os.path.join(folder, "config.json"), "w", encoding="utf-8") as file:
        json.dump([entry], file)
    driver = broadlink_driver.BroadlinkDriver(
        device_class=rm.Broadlink,
        entity_classes=[
            media_player.BroadlinkMediaPlayer,
            remote.BroadlinkRemote,
            ir_emitter.BroadlinkIREmitter,
            sensor.create_sensor_entities,
        ],
        driver_id="broadlink_driver",
        require_connection_before_registry=True,
        loop=asyncio.get_running_loop(),
    )
    driver.config_manager = BroadlinkConfigManager(
        folder, driver.on_device_added, driver.on_device_removed, config_class=BroadlinkConfig
    )
    await driver.register_all_device_instances()
    driver._awake = True
    core = Core(driver)
    await core.subscribe(subscribe or [REMOTE, PLAYER, EMITTER])
    return driver, core, driver._device_instances.get(MAC)


async def stop(driver, before: set):
    """Stop every task the check started."""
    for device in list(driver._device_instances.values()):
        device.stop_background_tasks()
    driver._cancel_connect_tasks()
    pending = [t for t in asyncio.all_tasks() - before if t is not asyncio.current_task()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=5)


async def until(condition, limit: float) -> bool:
    """Wait until ``condition()`` holds (at most ``limit`` s)."""
    end = now() + limit
    while now() < end:
        if condition():
            return True
        await asyncio.sleep(0.02)
    return condition()


RESULTS: list[tuple[str, str, bool]] = []


def report(name: str, got: str, ok: bool):
    """Print and record a result."""
    RESULTS.append((name, got, ok))
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}")


def sensor_tasks() -> list[asyncio.Task]:
    """Return the running sensor polls."""
    return [
        t for t in asyncio.all_tasks() if t.get_name().startswith("broadlink-sensors[")
    ]


def player_artist(device) -> str:
    """Return the media player's status line."""
    return device.get_state().media_artist


def entity_value(driver, entity_id: str):
    """Return a configured or available entity's (state, value)."""
    entity = driver.api.configured_entities.get(entity_id) or driver.api.available_entities.get(
        entity_id
    )
    if entity is None:
        return None
    attrs = entity.attributes
    return attrs.get("state"), attrs.get("value")


# --------------------------------------------------------------------------- checks


def check_units():
    """U: the measurement rules (no device)."""
    cases = [
        ({"temperature": 21.5, "humidity": 40.0}, ["humidity", "temperature"]),
        ({"temperature": 0.0, "humidity": 0.0}, []),
        ({"temperature": 0.0, "humidity": 45.0}, ["humidity"]),
        ({"temperature": 22.0, "humidity": 0}, ["temperature"]),
        ({"temperature": float("nan"), "humidity": 140.0}, []),
        ({"temperature": True, "humidity": "40"}, []),
        ("not a dict", []),
    ]
    got = [(r, measurements.detect_measurements(r)) for r, _ in cases]
    report(
        "U1 detection keeps a value only if it is a finite number within its limits and "
        "not exactly 0 (no cable: none)",
        "; ".join(f"{r!r} -> {d}" for r, d in got),
        all(d == want for (_, d), (_, want) in zip(got, cases)),
    )


async def check_sensors_entities():
    """S1-S3: sensor entities, the first read after the window, values kept."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    driver, core, device = await start(config(wake_wait_sec=1.0))
    try:
        offered = sorted(
            eid
            for eid in [TEMPERATURE, HUMIDITY]
            if driver.api.available_entities.get(eid) is not None
        )
        reads_at_connect = len(B.reads)
        await core.subscribe([TEMPERATURE, HUMIDITY])
        window_end = device._woke_at + 1.0
        await until(lambda: B.reads, 3.0)
        first = B.reads[0][0] if B.reads else None
        await asyncio.sleep(0.2)
        value = entity_value(driver, TEMPERATURE)
        report(
            "S1 a Broadlink with both measurements: two sensor entities offered; no read "
            "while connecting; the first read only after the wake window (1 s here); "
            "the temperature entity shows the reading",
            f"offered {offered}; reads at connect {reads_at_connect}; first read "
            f"{None if first is None else round(first - window_end, 2)} s after the "
            f"window's end; entity {value}",
            offered == [HUMIDITY, TEMPERATURE]
            and reads_at_connect == 0
            and first is not None
            and first >= window_end
            and value == ("ON", 21.5),
        )

        B.sensors = {"temperature": -7.0, "humidity": 41.0}
        count = len(B.reads)
        await until(lambda: len(B.reads) > count, 2.5)
        await asyncio.sleep(0.1)
        report(
            "S2 a reading of exactly -7 °C (a firmware glitch) keeps the previous "
            "temperature; the humidity updates",
            f"temperature {entity_value(driver, TEMPERATURE)}, humidity "
            f"{entity_value(driver, HUMIDITY)}",
            entity_value(driver, TEMPERATURE) == ("ON", 21.5)
            and entity_value(driver, HUMIDITY) == ("ON", 41.0),
        )

        took = await core.event("enter_standby")
        await asyncio.sleep(0.2)
        asleep = entity_value(driver, TEMPERATURE)
        polls = len(sensor_tasks())
        reads = len(B.reads)
        await core.event("exit_standby")
        await until(lambda: device.is_connected, 3.0)
        await asyncio.sleep(0.1)
        back = entity_value(driver, TEMPERATURE)
        reads_back = len(B.reads) - reads
        device._note_unanswered()
        await asyncio.sleep(0.05)
        gone = entity_value(driver, TEMPERATURE)
        report(
            "S3 standby: the event handled at once and the poll stopped; the framework "
            "shows every entity of the disconnected device unavailable meanwhile; after "
            "the wake the kept reading is back as soon as the Broadlink reconnects, "
            "before any new read; while the device does not answer it shows unavailable",
            f"standby handled in {took:.2f} s; polls running {polls}; asleep {asleep}; "
            f"reconnected {back} with {reads_back} new reads; not answering {gone}",
            took < 0.5
            and polls == 0
            and asleep is not None
            and asleep[0] == "UNAVAILABLE"
            and back == ("ON", 21.5)
            and reads_back == 0
            and gone is not None
            and gone[0] == "UNAVAILABLE",
        )
    finally:
        await stop(driver, before)


async def check_sensor_reads():
    """S4-S7, S9: the read's limit, a press queued behind it, retry, skips."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    driver, core, device = await start(
        config(), [REMOTE, PLAYER, EMITTER, TEMPERATURE, HUMIDITY]
    )
    try:
        await until(lambda: B.reads, 2.0)
        B.sensor_silent = True
        count = len(B.reads)
        await until(lambda: len(B.reads) > count or device._io_lock.locked(), 3.0)
        await asyncio.sleep(0.1)  # the silent read has begun
        status, took = await core.command(REMOTE, "send_cmd", {"command": "SEND:test:one"})
        await until(lambda: len(B.reads) > count, 2.0)
        read = B.reads[-1]
        restored = device._client.timeout if device._client else None
        report(
            "S4 a silent Broadlink: a read gives up after 1 s (one try, no resend); a "
            "press made during it is sent once it ends (well inside the core's 10 s); "
            "the device's timeout is restored",
            f"read {read[1] - read[0]:.2f} s; press {status} after {took:.2f} s; "
            f"timeout {restored}",
            0.9 <= read[1] - read[0] <= 1.5
            and status == 200
            and 0.5 <= took <= 1.5
            and restored == rm.DEVICE_TIMEOUT,
        )

        B.sensor_silent = False
        B.sensor_raise = OSError(5, "Input/output error")
        count = len(B.reads)
        await until(lambda: len(B.reads) >= count + 2, 4.0)
        gaps = [round(b[0] - a[0], 2) for a, b in zip(B.reads[count:], B.reads[count + 1:])]
        B.sensor_raise = None
        report(
            "S5 a read that fails is retried after the short interval (0.5 s here), not "
            "the long one (1 s here); the device's timeout is restored after it",
            f"gaps between failed reads {gaps}; timeout {device._client.timeout}",
            bool(gaps) and all(0.4 <= g <= 0.9 for g in gaps)
            and device._client.timeout == rm.DEVICE_TIMEOUT,
        )

        await until(lambda: not device._io_lock.locked(), 2.0)
        count = len(B.reads)
        presses = []
        for _ in range(6):
            presses.append(await core.command(REMOTE, "send_cmd", {"command": "SEND:test:one"}))
            await asyncio.sleep(0.25)
        during = len(B.reads) - count
        report(
            "S6 no read while presses keep coming (within 0.6 s of the last one here)",
            f"reads during 1.5 s of presses {during}; presses {[p[0] for p in presses]}",
            during == 0 and all(p[0] == 200 for p in presses),
        )

        B.sensors = {"temperature": 23.0, "humidity": 50.0}
        await until(lambda: entity_value(driver, TEMPERATURE) == ("ON", 23.0), 4.0)
        B.sensor_silent = True
        count = len(B.reads)
        await until(lambda: len(B.reads) >= count + 1 and not device._io_lock.locked(), 4.0)
        after_one = entity_value(driver, TEMPERATURE)
        await until(lambda: len(B.reads) >= count + 2 and not device._io_lock.locked(), 4.0)
        await asyncio.sleep(0.1)
        after_two = entity_value(driver, TEMPERATURE)
        settled = len(B.reads)
        await asyncio.sleep(2.0)
        more = len(B.reads) - settled
        B.sensor_silent = False
        B.sensors = {"temperature": 24.0, "humidity": 50.0}
        await device.disconnect()
        await device.connect()
        read_again = await until(lambda: len(B.reads) > settled, 3.0)
        await until(lambda: entity_value(driver, TEMPERATURE) == ("ON", 24.0), 1.0)
        report(
            "S9 the Broadlink stops answering reads: after one unanswered read the value "
            "stays; after two in a row reading stops and the sensors show unavailable; a "
            "reconnect starts reading again",
            f"after one {after_one}; after two {after_two}; reads in the next 2 s {more}; "
            f"after the reconnect {entity_value(driver, TEMPERATURE)}",
            after_one == ("ON", 23.0)
            and after_two is not None
            and after_two[0] == "UNAVAILABLE"
            and more == 0
            and read_again
            and entity_value(driver, TEMPERATURE) == ("ON", 24.0),
        )

        await until(lambda: not device._io_lock.locked(), 3.0)
        B.sensor_silent = True
        count = len(B.reads)
        await until(lambda: len(B.reads) >= count + 2 and not device._io_lock.locked(), 5.0)
        stopped = len(B.reads)
        B.sensor_silent = False
        B.sensors = {"temperature": 25.0, "humidity": 50.0}
        press, _ = await core.command(REMOTE, "send_cmd", {"command": "SEND:test:one"})
        resumed = await until(lambda: entity_value(driver, TEMPERATURE) == ("ON", 25.0), 3.0)
        report(
            "S9b the Broadlink answers reads again while the remote stays awake: after "
            "two unanswered reads, a press that reaches it lets reading resume (no wait "
            "for the next wake)",
            f"reads stopped after {stopped - count}; press {press}; reading back "
            f"{resumed} {entity_value(driver, TEMPERATURE)}",
            stopped - count == 2 and press == 200 and resumed,
        )

        B.sensor_raise = OSError(13, "Permission denied")
        await until(lambda: entity_value(driver, TEMPERATURE)[0] == "UNAVAILABLE", 3.0)
        failing = entity_value(driver, TEMPERATURE)
        B.sensor_raise = None
        B.sensors = {"temperature": 26.0, "humidity": 50.0}
        recovered = await until(
            lambda: entity_value(driver, TEMPERATURE) == ("ON", 26.0), 3.0
        )
        report(
            "S10 reads that fail with another error: from the second in a row the "
            "sensors show unavailable (not an old reading as if current); the poll keeps "
            "trying and the reading comes back",
            f"while failing {failing}; recovered {recovered}",
            failing[0] == "UNAVAILABLE" and recovered,
        )

        device.note_standby()
        device._start_sensor_poll()  # as for a Broadlink created while the remote sleeps
        count = len(B.reads)
        await asyncio.sleep(1.5)
        report(
            "S11 no read while the remote is in standby (a poll started then waits)",
            f"reads in 1.5 s of standby {len(B.reads) - count}",
            len(B.reads) == count,
        )
    finally:
        await stop(driver, before)

    B = Behaviour()
    driver, core, device = await start(config(supported_measurements=[]))
    try:
        await asyncio.sleep(1.5)
        report(
            "S7 a Broadlink without measurements: no sensor entity, no poll, no read",
            f"entities {[e for e in (TEMPERATURE, HUMIDITY) if driver.api.available_entities.get(e)]}; "
            f"polls {len(sensor_tasks())}; reads {len(B.reads)}",
            not driver.api.available_entities.get(TEMPERATURE)
            and not sensor_tasks()
            and not B.reads,
        )
    finally:
        await stop(driver, before)


async def check_resubscribe():
    """S8: a re-created device runs one poll; entities created once per wake."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    created = []
    real_init = sensor.BroadlinkSensor.__init__

    def counting_init(self, *args, **kwargs):
        created.append(args[-1] if args else kwargs.get("measurement"))
        real_init(self, *args, **kwargs)

    sensor.BroadlinkSensor.__init__ = counting_init
    try:
        driver, core, device = await start(config(), [REMOTE, PLAYER, EMITTER, TEMPERATURE, HUMIDITY])
        try:
            await core.subscribe([REMOTE, PLAYER, EMITTER, TEMPERATURE, HUMIDITY], "unsubscribe_events")
            await core.subscribe([REMOTE, PLAYER, EMITTER, TEMPERATURE, HUMIDITY])
            again = driver._device_instances.get(MAC)
            await asyncio.sleep(0.2)
            polls = len(sensor_tasks())
            count = len(created)
            await core.event("enter_standby")
            await asyncio.sleep(0.2)
            await core.event("exit_standby")
            await until(lambda: driver._device_instances.get(MAC) and driver._device_instances[MAC].is_connected, 3.0)
            await core.subscribe([REMOTE, PLAYER, EMITTER, TEMPERATURE, HUMIDITY])
            await asyncio.sleep(0.3)
            report(
                "S8 the Remote unsubscribes and subscribes again (the framework re-creates "
                "the device): one sensor poll, not two; a wake re-creates no sensor entity",
                f"a new device {again is not device}; polls {polls}; sensor entities made "
                f"during the wake {len(created) - count}",
                again is not device and polls == 1 and len(created) == count,
            )
        finally:
            await stop(driver, before)
    finally:
        sensor.BroadlinkSensor.__init__ = real_init


async def check_run_io():
    """R: _run_io keeps its lock until a cancelled caller's thread has returned."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    driver, core, device = await start(config(supported_measurements=[]))
    try:
        spans = []

        def slow(tag):
            start_t = now()
            time.sleep(0.5)
            spans.append((tag, start_t, now()))

        first = asyncio.ensure_future(device._run_io(slow, "first"))
        await asyncio.sleep(0.1)
        first.cancel()
        cancelled_at = now()
        try:
            await first
        except asyncio.CancelledError:
            pass
        seen = now() - cancelled_at
        await device._run_io(slow, "second")
        order = {tag: (s, e) for tag, s, e in spans}
        spans.clear()
        first = asyncio.ensure_future(device._run_io_detached(slow, "hello"))
        await asyncio.sleep(0.1)
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        await device._run_io(slow, "after")
        await asyncio.sleep(0.5)
        detached = {tag: (s, e) for tag, s, e in spans}
        report(
            "R2 a connect attempt's own-socket call (hello, discovery) cut short by "
            "standby frees the lock at once: the next call (the press after the wake) "
            "doesn't wait for its stale thread",
            f"next call started {detached['after'][0] - detached['hello'][1]:+.2f} s "
            "after the cancelled one ended",
            detached["after"][0] < detached["hello"][1],
        )
        report(
            "R1 a call cancelled while its thread runs: the caller sees the cancel at "
            "once, and the next call starts only after that thread has returned",
            f"cancel seen after {seen:.2f} s; second started "
            f"{order['second'][0] - order['first'][1]:+.2f} s after the first ended",
            seen < 0.1 and order["second"][0] >= order["first"][1],
        )
    finally:
        await stop(driver, before)


async def check_learning():
    """L: learning runs as its own task; presses during it get 409 at once."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    B.learn_after = 10  # 1 s of polls
    # A Remote API key: the IR emitter's send_ir then asks the Remote to convert its
    # code (which fails here, no network) before it would reach send_command, so its 409
    # must come first.
    driver, core, device = await start(
        config(
            supported_measurements=[],
            remote_address="http://192.0.2.204:80/api/",
            remote_api_key="key",
        )
    )
    try:
        sent = len(B.sent)
        learn, learn_took = await core.command(REMOTE, "send_cmd", {"command": "LEARN:IR:tv:power"})
        await asyncio.sleep(0.1)
        prompt = player_artist(device)
        answers = {}
        for name, (entity, cmd, params) in {
            "remote send": (REMOTE, "send_cmd", {"command": "SEND:test:one"}),
            "remote sequence": (REMOTE, "send_cmd_sequence", {"sequence": ["test:one"]}),
            "media player source": (PLAYER, "select_source", {"source": "test:one"}),
            "IR emitter send_ir": (EMITTER, "send_ir", {"code": PRONTO, "format": "PRONTO"}),
            "second LEARN": (REMOTE, "send_cmd", {"command": "LEARN:IR:tv:mute"}),
        }.items():
            answers[name] = await core.command(entity, cmd, params)
        still = player_artist(device)
        await until(lambda: not device.learning_active, 3.0)
        learned = driver.config_manager.get_code(MAC, "tv", "power")
        report(
            "L1 LEARN:IR answers at once; meanwhile every send (remote, sequence, media "
            "player, IR emitter) and a second LEARN get 409 at once, nothing is sent and "
            "the prompt stays; the code is then learned and saved",
            f"LEARN {learn} in {learn_took:.2f} s, prompt {prompt!r}; "
            + "; ".join(f"{n} {c} in {t:.2f} s" for n, (c, t) in answers.items())
            + f"; prompt then {still!r}; sent {len(B.sent) - sent}; saved {learned is not None}; "
            f"player {player_artist(device)!r}",
            learn == 200
            and learn_took < 0.3
            and prompt == "Press the button on the remote..."
            and all(c == 409 and t < 0.1 for c, t in answers.values())
            and still == prompt
            and len(B.sent) == sent
            and learned is not None
            and player_artist(device) in ("Learned", "Updated"),
        )

        code, _ = await core.command(REMOTE, "send_cmd", {"command": "SEND:tv:power"})
        report(
            "L2 the learned code is sent afterwards",
            f"SEND:tv:power {code}; sent {len(B.sent) - sent}",
            code == 200 and len(B.sent) == sent + 1,
        )

        B.learn_after = 1000
        learn, _ = await core.command(REMOTE, "send_cmd", {"command": "LEARN:IR:tv:mute"})
        await until(lambda: not device.learning_active, 4.0)
        report(
            "L3 no code within the limit (2 s here): the session ends with Timeout",
            f"LEARN {learn}; player {player_artist(device)!r}; active {device.learning_active}",
            learn == 200 and player_artist(device) == "Timeout" and not device.learning_active,
        )

        learn, _ = await core.command(REMOTE, "send_cmd", {"command": "LEARN:IR:tv:mute"})
        took = await core.event("enter_standby")
        await until(lambda: not device.learning_active, 2.0)
        report(
            "L4 the Remote goes to standby during a session: the event is handled at "
            "once and the session ends with Cancelled",
            f"LEARN {learn}; standby handled in {took:.2f} s; player "
            f"{player_artist(device)!r}; active {device.learning_active}",
            learn == 200
            and took < 0.5
            and player_artist(device) == "Cancelled"
            and not device.learning_active,
        )
        code, took = await core.command(REMOTE, "send_cmd", {"command": "LEARN:IR:tv:mute"})
        report(
            "L5 LEARN while the device is disconnected: 503 at once (no reconnect)",
            f"{code} in {took:.2f} s",
            code == 503 and took < 0.3,
        )
    finally:
        await stop(driver, before)


async def check_learning_inputs():
    """L6-L8: malformed commands (BL-10), RF on an RM4 mini, RF on an RM4 pro."""
    global B  # pylint: disable=global-statement
    before = asyncio.all_tasks()
    B = Behaviour()
    driver, core, device = await start(config(supported_measurements=[]))
    try:
        bad = {}
        for text in (
            "LEARN",
            "LEARN:IR",
            "LEARN:IR:tv",
            "LEARN:IR:tv:",
            "LEARN:IR:a:b:c",
            "LEARN:RF:a:b:x",
            "LEARN:RF:a:b:-1",
            "LEARN:RF:a:b:inf",
            "REMOVE",
            "REMOVE:a:b:c",
            "SEND",
            "TV",
            "A:B:C",
            "SEND:A:B:C",
        ):
            bad[text] = (await core.command(REMOTE, "send_cmd", {"command": text}))[0]
        good, _ = await core.command(REMOTE, "send_cmd", {"command": "SEND:test:one"})
        rf_mini, _ = await core.command(REMOTE, "send_cmd", {"command": "LEARN:RF:fan:on"})
        report(
            "L6 malformed LEARN/REMOVE/SEND and codes that aren't <device>:<command> get "
            "400 (no exception); a good code is sent; RF on an RM4 mini (no RF) gets 400",
            f"{bad}; SEND:test:one {good}; LEARN:RF on an RM4 mini {rf_mini}",
            all(code == 400 for code in bad.values()) and good == 200 and rf_mini == 400,
        )
    finally:
        await stop(driver, before)

    B = Behaviour()
    B.rf = True
    B.learn_after = 2
    driver, core, device = await start(config(supported_measurements=[]))
    try:
        learn, took = await core.command(REMOTE, "send_cmd", {"command": "LEARN:RF:fan:on"})
        await until(lambda: not device.learning_active, 4.0)
        learned = driver.config_manager.get_code(MAC, "fan", "on")
        report(
            "L7 LEARN:RF on an RM4 pro: answered at once; the sweep finds the frequency, "
            "is cancelled, and the code is saved",
            f"LEARN {learn} in {took:.2f} s; sweep cancelled {B.sweep_cancelled}; saved "
            f"{learned is not None}; player {player_artist(device)!r}",
            learn == 200
            and took < 0.3
            and B.sweep_cancelled >= 1
            and learned is not None,
        )

        B.sweep_cancelled = 0
        B.freq_raise = OSError(5, "Input/output error")  # fails during the sweep
        learn, _ = await core.command(REMOTE, "send_cmd", {"command": "LEARN:RF:fan:off"})
        await until(lambda: not device.learning_active, 4.0)
        B.freq_raise = None
        report(
            "L8 an error during the RF sweep: the session ends with Error and the sweep "
            "is cancelled",
            f"LEARN {learn}; player {player_artist(device)!r}; sweep cancelled "
            f"{B.sweep_cancelled}",
            learn == 200
            and player_artist(device) == "Error"
            and B.sweep_cancelled >= 1,
        )
    finally:
        await stop(driver, before)


async def main():
    """Run every check."""
    print(f"== BL-12 checks on {LABEL} (Python {sys.version.split()[0]})")
    check_units()
    for run in (
        check_sensors_entities,
        check_sensor_reads,
        check_resubscribe,
        check_run_io,
        check_learning,
        check_learning_inputs,
    ):
        try:
            await run()
        except Exception as err:  # pylint: disable=broad-except
            import traceback  # pylint: disable=import-outside-toplevel

            traceback.print_exc()
            report(run.__name__, f"raised {type(err).__name__}: {err}", False)
    for folder in FOLDERS:
        shutil.rmtree(folder, ignore_errors=True)
    failed = [name.split()[0] for name, _, ok in RESULTS if not ok]
    print(
        f"== {LABEL}: {len(RESULTS) - len(failed)}/{len(RESULTS)} as expected"
        + (f"; not as expected: {', '.join(failed)}" if failed else "")
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
