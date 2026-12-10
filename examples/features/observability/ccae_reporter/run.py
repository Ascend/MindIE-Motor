# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Entry point of the standalone CCAE Reporter process.

The Reporter is no longer started from the Controller / Coordinator startup
scripts. It always serves both Motor components in one process: one Reporter
talks to Controller and one to Coordinator, each on its own thread. There is
no identity switch, and nothing starts unless ``user_config.json`` declares
``north_config.name == "ccae_reporter"``.
"""

import os
import threading
import time

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from ccae_reporter.common.logging import Log
from ccae_reporter.config import ConfigUtil
from ccae_reporter.reporters import select_reporter


logger = Log(__name__).getlog()

IDENTITY_CONTROLLER = "Controller"
IDENTITY_COORDINATOR = "Coordinator"
SUPPORTED_IDENTITIES = (IDENTITY_CONTROLLER, IDENTITY_COORDINATOR)

NORTH_CONFIG_NAME = "ccae_reporter"


def resolve_identities(argv: list[str] | None = None) -> list[str]:
    """Return the fixed identities; one independent Reporter serves both halves."""
    return list(SUPPORTED_IDENTITIES)


def _has_north_config():
    ConfigUtil.config = None
    return bool(ConfigUtil.get_config("north_config"))


def _north_config_name() -> str | None:
    north_config = ConfigUtil.get_config("north_config")
    if not isinstance(north_config, dict):
        return None
    name = north_config.get("name")
    return name if isinstance(name, str) else None


def reporter_enabled() -> bool:
    """Whether ``user_config.json`` asks for the CCAE Reporter to run.

    The Reporter must not start by default: only
    ``north_config.name == "ccae_reporter"`` enables it. The north TLS section
    must already exist, matching the original in-container startup gate: a
    config without it leaves the process waiting instead of registering.
    """
    if not _has_north_config():
        return False
    if ConfigUtil.get_config("motor_deploy_config.tls_config.north_tls_config") is None:
        return False
    return _north_config_name() == NORTH_CONFIG_NAME


class UserConfigWatcher(FileSystemEventHandler):
    def __init__(self, config_file_path: str, ready_event: threading.Event):
        self.config_file_path = os.path.realpath(config_file_path)
        self.ready_event = ready_event

    def on_modified(self, event):
        if event.is_directory:
            return
        if os.path.realpath(event.src_path) == self.config_file_path:
            logger.debug("Config file changed, re-checking north_config")
            self._check_and_notify()

    def on_created(self, event):
        if event.is_directory:
            return
        if os.path.realpath(event.src_path) == self.config_file_path:
            logger.debug("Config file created, re-checking north_config")
            self._check_and_notify()

    def _check_and_notify(self):
        try:
            if reporter_enabled():
                self.ready_event.set()
        except Exception as e:
            logger.debug("Check north config failed: %s", e)


class Runner:
    def __init__(self, identity: str):
        self.identity = identity
        self.reporter = select_reporter("ccae_reporter")("motor", identity)
        logger.info("CCAE reporter initialized successfully, identity: %s", identity)

    def run(self):
        self.reporter.run()
        # BaseReporter.run() starts its worker threads and returns.  Keep the
        # process alive until a stop request, otherwise a standalone container
        # exits immediately after the first heartbeat.
        while self.reporter.running:
            time.sleep(1)

    def stop(self):
        self.reporter.stop()


def _config_dir() -> str:
    config_dir = os.getenv("CONFIG_PATH")
    if not config_dir:
        raise RuntimeError("Environment variable $CONFIG_PATH is not set.")
    return os.path.realpath(config_dir)


def _watch_config_until_enabled(config_dir: str, ready_event: threading.Event):
    """Watch ``user_config.json`` until it enables the Reporter."""
    config_file_path = os.path.join(config_dir, "user_config.json")
    watcher = UserConfigWatcher(config_file_path, ready_event)
    observer = Observer()
    observer.schedule(watcher, config_dir, recursive=False)
    observer.start()
    logger.info(
        "Watching config file %s until north_config.name is `%s`",
        config_file_path,
        NORTH_CONFIG_NAME,
    )
    try:
        ready_event.wait()
    finally:
        observer.stop()
        observer.join(timeout=5)


def _wait_for_reporter_enabled():
    """Block until the Reporter is enabled by configuration, then return."""
    config_dir = _config_dir()
    try:
        if reporter_enabled():
            logger.info("CCAE reporter enabled by north_config, initial config check successful")
            return
        logger.warning(
            "north_config.name is %r, not `%s`, CCAE reporter will not start",
            _north_config_name(),
            NORTH_CONFIG_NAME,
        )
    except Exception as e:
        logger.error("North config missing, initial config check failed: %s", e)

    ready_event = threading.Event()
    _watch_config_until_enabled(config_dir, ready_event)
    logger.info("CCAE reporter enabled by updated config, starting")


def build_runners(identities: list[str]) -> list[Runner]:
    """Create one independent Reporter instance per identity (never merged)."""
    return [Runner(identity) for identity in identities]


def _run_runners(runners: list[Runner]) -> None:
    """Serve all runners; a single identity runs inline, ``Both`` uses threads."""
    if not runners:
        raise RuntimeError("No CCAE reporter identity to start.")
    if len(runners) == 1:
        runners[0].run()
        return

    errors: list[tuple[str, BaseException]] = []
    finished = threading.Event()
    lock = threading.Lock()
    remaining = len(runners)

    def _serve(runner: Runner) -> None:
        nonlocal remaining
        try:
            runner.run()
        except BaseException as exc:  # pylint: disable=broad-except
            with lock:
                errors.append((runner.identity, exc))
            logger.error("CCAE reporter identity %s exited unexpectedly: %s", runner.identity, exc)
            finished.set()
        finally:
            with lock:
                remaining -= 1
                if remaining <= 0:
                    finished.set()

    threads = [
        threading.Thread(
            target=_serve,
            args=(runner,),
            name="ccae-reporter-%s" % runner.identity,
            daemon=True,
        )
        for runner in runners
    ]
    for thread in threads:
        thread.start()
    logger.info("CCAE reporter started for identities: %s", [runner.identity for runner in runners])

    finished.wait()
    if not errors:
        return
    identity, exc = errors[0]
    for runner in runners:
        runner.stop()
    # Do not leave the sibling Reporter threads behind: the process is about to
    # exit with an error, and a late heartbeat must not race the shutdown.
    for thread in threads:
        thread.join(timeout=5)
    raise RuntimeError("CCAE reporter identity %s failed: %s" % (identity, exc)) from exc


def main(argv: list[str] | None = None):
    identities = resolve_identities(argv)
    _wait_for_reporter_enabled()
    runners = build_runners(identities)
    logger.info("Starting CCAE reporter, identities: %s", identities)
    _run_runners(runners)


if __name__ == '__main__':
    main()
