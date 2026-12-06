"""
This module implements a Remote Two/3 integration driver for Broadlink devices.

:copyright: (c) 2025 Jack Powell.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import logging
import os
import platform

import log_redact
from broadlink_driver import BroadlinkDriver
from discover import BroadlinkDiscovery
from ir_emitter import BroadlinkIREmitter
from media_player import BroadlinkMediaPlayer
from remote import BroadlinkRemote
from rm import Broadlink
from sensor import create_sensor_entities
from setup import BroadlinkSetupFlow
from ucapi_framework import get_config_path

from config_manager import BroadlinkConfig, BroadlinkConfigManager


async def main():
    """Start the Remote Two integration driver."""
    logging.basicConfig()
    # BL-9: mask the Remote API key and the PIN in every log line (log_redact.py).
    log_redact.install()

    level = os.getenv("UC_LOG_LEVEL", "DEBUG").upper()
    logging.getLogger("rm").setLevel(level)
    logging.getLogger("driver").setLevel(level)
    logging.getLogger("config").setLevel(level)
    logging.getLogger("discover").setLevel(level)
    logging.getLogger("setup").setLevel(level)
    logging.getLogger("broadlink_driver").setLevel(level)
    # BL-8: the IR emitter's conversion retries (INFO) would otherwise stay below the
    # root logger's WARNING and never reach the Remote's log.
    logging.getLogger("ir_emitter").setLevel(level)
    logging.getLogger("sensor").setLevel(level)

    # BL-13: the interpreter and the Remote's C library, so a build's
    # toolchain shows in the log (the Remote's glibc version is documented nowhere; the
    # build checks every binary against 2.38).
    try:
        libc = os.confstr("CS_GNU_LIBC_VERSION")
    except (ValueError, OSError):
        libc = "unknown C library"
    logging.getLogger("driver").info(
        "Python %s on %s, %s", platform.python_version(), platform.machine(), libc
    )

    driver = BroadlinkDriver(
        device_class=Broadlink,
        entity_classes=[
            BroadlinkMediaPlayer,
            BroadlinkRemote,
            BroadlinkIREmitter,
            create_sensor_entities,  # BL-12: one per measurement setup found
        ],
        driver_id="broadlink_driver",
        require_connection_before_registry=True,
    )
    driver.config_manager = BroadlinkConfigManager(
        get_config_path(driver.api.config_dir_path),
        driver.on_device_added,
        driver.on_device_removed,
        config_class=BroadlinkConfig,
    )

    await driver.register_all_device_instances()
    # BL-1: a device whose first connect failed (e.g. the driver started before the
    # remote's Wi-Fi was up) keeps retrying instead of waiting for the next wake.
    driver.connect_all_with_retry()

    discovery = BroadlinkDiscovery(timeout=1)
    setup_handler = BroadlinkSetupFlow.create_handler(driver, discovery=discovery)
    await driver.api.init("driver.json", setup_handler)

    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
