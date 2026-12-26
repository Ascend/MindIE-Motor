# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import os
import socket
from multiprocessing import connection
from multiprocessing.process import BaseProcess
from typing import Any

import uvicorn
from starlette.types import ASGIApp

try:
    import uvloop
except ImportError:
    uvloop = None

from motor.common.http.cert_util import CertUtil
from motor.common.http.error_normalization import HTTPErrorNormalizationMiddleware
from motor.common.utils.config_watcher import ConfigWatcher
from motor.common.http.http_client import HTTPClientPool
from motor.common.utils.env import Env
from motor.common.utils.net import detect_family, format_address
from motor.common.logger import get_logger, reconfigure_logging
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.api_server.inference_server import InferenceServer
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.process.base import BaseProcessManager
from motor.coordinator.process.utils import set_process_title
from motor.coordinator.scheduler.policy.kv_cache_affinity import TokenizerManager

logger = get_logger(__name__)

# Shared-fd accept() is unfair; each worker bind()s its own socket into this group.
_LISTEN_BACKLOG = 2048


def _socket_host(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def metaserver_bind_host(config: CoordinatorConfig) -> str:
    """Listen address for the per-worker metaserver.

    Prefer POD_IP so the socket is not bound on every interface when the infer
    API listens on 0.0.0.0. Fall back to coordinator_api_host (not loopback)
    so cross-node Decode callbacks still work without POD_IP.
    """
    return Env.pod_ip or config.api_config.coordinator_api_host


def _disable_worker_metaserver(config: CoordinatorConfig) -> None:
    """Drop this process's metaserver port so Trigger requests fail closed with 503."""
    config.worker_metaserver_port = None


async def serve_worker_metaserver(
    server: Any,
    config: CoordinatorConfig,
    worker_index: int,
    host: str,
    port: int,
) -> None:
    """Run the per-worker metaserver without taking down the infer socket.

    Bind/serve failures are logged and disable Trigger on this Worker. Handoff
    traffic on the infer port must keep running (default base port 12000 can
    collide with unrelated services).
    """
    try:
        await server.serve()
    except Exception as e:
        logger.error(
            "Worker %s: metaserver failed on %s:%s: %s; infer port continues, trigger PD will return 503",
            worker_index,
            host,
            port,
            e,
            exc_info=True,
        )
        _disable_worker_metaserver(config)


async def run_inference_and_metaserver(
    infer_server: Any,
    infer_sockets: list[socket.socket] | None,
    metaserver_server: Any | None,
    config: CoordinatorConfig,
    worker_index: int,
    metaserver_host: str,
) -> None:
    """Serve infer as the primary task; metaserver is a best-effort sidecar."""
    infer_task = asyncio.create_task(
        infer_server.serve(sockets=infer_sockets),
        name=f"infer-{worker_index}",
    )
    meta_task: asyncio.Task | None = None
    if metaserver_server is not None:
        meta_port = config.worker_metaserver_port or 0
        meta_task = asyncio.create_task(
            serve_worker_metaserver(
                metaserver_server,
                config,
                worker_index,
                metaserver_host,
                meta_port,
            ),
            name=f"metaserver-{worker_index}",
        )
    try:
        await infer_task
    finally:
        if meta_task is not None and not meta_task.done() and metaserver_server is not None:
            metaserver_server.should_exit = True
            meta_task.cancel()
            try:
                await meta_task
            except asyncio.CancelledError:
                pass


def run_inference_worker_proc(
    listen_address: tuple[str, int],
    sock: socket.socket | None,
    config: CoordinatorConfig,
    worker_index: int,
    **uvicorn_kwargs: Any,
) -> None:
    """Entrypoint for individual Inference worker processes.

    Args:
        listen_address: Address to listen for client connections
        sock: Legacy inherited listen fd; unused when this worker can bind its
            own SO_REUSEPORT socket. Closed after the per-process bind succeeds.
        config: Coordinator configuration
        worker_index: Index of this worker process
        **uvicorn_kwargs: Additional uvicorn configuration
    """
    inference_server = None  # Set before use so finally can safely disconnect

    # Reconfigure logging so this child process writes to the same log_file as daemon and Scheduler processes
    reconfigure_logging(config.logging_config)

    # Set process title
    set_process_title(name=str(worker_index))
    config.worker_index = worker_index
    base_metaserver_port = config.inference_workers_config.worker_metaserver_base_port
    if base_metaserver_port > 0:
        config.worker_metaserver_port = base_metaserver_port + worker_index

    logger.info("Inference worker process %s starting (PID: %s)", worker_index, os.getpid())
    worker_sock = create_shared_socket(listen_address[0], listen_address[1])
    if worker_sock is None:
        if sock is None:
            raise RuntimeError(
                f"Inference worker {worker_index} failed to bind SO_REUSEPORT socket on "
                f"{format_address(listen_address[0], listen_address[1])}"
            )
        logger.warning(
            "Worker %s: per-process SO_REUSEPORT bind failed; falling back to inherited listen fd",
            worker_index,
        )
        worker_sock = sock
    else:
        logger.info(
            "Worker %s: listening on per-process SO_REUSEPORT socket %s",
            worker_index,
            format_address(listen_address[0], listen_address[1]),
        )
        if sock is not None:
            try:
                sock.close()
            except Exception as e:
                logger.warning("Worker %s: ignored error closing inherited listen fd: %s", worker_index, e)
            sock = None

    # Create RequestManager first, then InferenceServer (business plane only)
    request_manager = RequestManager(config)
    inference_server = InferenceServer(config, request_manager=request_manager)
    inference_server.setup_rate_limiting(config.rate_limit_config)

    worker_config_watcher = None

    # In multi-process: Worker watches config file so hot-reload reaches this process
    if config.config_path and os.path.exists(config.config_path):
        try:

            def _worker_config_updated() -> None:
                inference_server.update_config(config)
                request_manager.update_config(config)

            worker_config_watcher = ConfigWatcher(
                config_path=config.config_path,
                reload_callback=config.reload,
                config_update_callback=_worker_config_updated,
            )
            worker_config_watcher.start()
            logger.info(
                "Worker %s: config watcher started for hot-reload: %s",
                worker_index,
                config.config_path,
            )
        except Exception as e:
            logger.warning(
                "Worker %s: failed to start config watcher (hot-reload disabled): %s",
                worker_index,
                e,
            )

    # init TokenizerManager
    TokenizerManager(config)

    # Get the inference app and configure uvicorn
    app: ASGIApp = inference_server.app
    if inference_server.normalize_http_errors:
        app = HTTPErrorNormalizationMiddleware(
            app, endpoint="inference", max_error_body_bytes=inference_server.get_error_body_max_bytes
        )
    config_kwargs = InferenceServer.create_base_uvicorn_config(
        app,
        config.api_config.coordinator_api_host,
        config.api_config.coordinator_api_infer_port,
    )
    inference_server.apply_timeout_to_config(config_kwargs)

    # Create uvicorn config
    uvicorn_config = uvicorn.Config(**config_kwargs)
    uvicorn_config.load()

    # Add SSL configuration if needed (must be set after Config creation)
    if config.infer_tls_config.enable_tls:
        ssl_context = CertUtil.create_ssl_context(tls_config=config.infer_tls_config)
        if ssl_context:
            uvicorn_config.ssl = ssl_context

    # Create and run server(s)
    server = uvicorn.Server(uvicorn_config)
    metaserver_server = None
    metaserver_host = ""
    if config.worker_metaserver_port:
        metaserver_host = metaserver_bind_host(config)
        metaserver_port = config.worker_metaserver_port
        try:
            metaserver_app = inference_server.create_metaserver_app()
            metaserver_kwargs = InferenceServer.create_base_uvicorn_config(
                metaserver_app,
                metaserver_host,
                metaserver_port,
            )
            metaserver_kwargs["lifespan"] = "off"
            metaserver_config = uvicorn.Config(**metaserver_kwargs)
            metaserver_config.load()
            metaserver_server = uvicorn.Server(metaserver_config)
            logger.info(
                "Worker %s: metaserver port enabled: %s (base=%s bind_host=%s)",
                worker_index,
                metaserver_port,
                base_metaserver_port,
                metaserver_host,
            )
        except Exception as e:
            logger.error(
                "Worker %s: metaserver failed to initialize on %s:%s: %s; infer port continues, trigger PD will return 503",
                worker_index,
                metaserver_host,
                metaserver_port,
                e,
                exc_info=True,
            )
            _disable_worker_metaserver(config)
            metaserver_server = None

    async def _run_servers():
        from motor.coordinator.process.connection_drain import drain_directory, watch_connection_drain

        directory = drain_directory()
        drain_task = (
            asyncio.create_task(watch_connection_drain(server, directory, worker_index))
            if directory is not None
            else None
        )
        try:
            await run_inference_and_metaserver(
                server,
                [worker_sock] if worker_sock else None,
                metaserver_server,
                config,
                worker_index,
                metaserver_host,
            )
        finally:
            if drain_task is not None:
                drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)

    try:
        # Each worker bind()s its own SO_REUSEPORT socket. Sharing one listen
        # fd makes accept() unfair: a worker whose loop is idle keeps winning.
        if uvloop is not None:
            uvloop.run(_run_servers())
        else:
            asyncio.run(_run_servers())
    except KeyboardInterrupt:
        logger.info(f"Inference worker process {worker_index} received interrupt signal")
    except Exception as e:
        logger.error(f"Inference worker process {worker_index} error: {e}", exc_info=True)
        raise
    finally:
        # Stop config watcher if started
        if worker_config_watcher is not None:
            try:
                worker_config_watcher.stop()
            except Exception as e:
                logger.warning(
                    "Ignored error stopping config watcher in worker %s: %s",
                    worker_index,
                    e,
                )
        # Disconnect SchedulerClient so ZMQ connections are closed cleanly
        if inference_server is not None:
            conn = getattr(inference_server, "_scheduler_connection", None)
            if conn is not None:
                try:
                    asyncio.run(conn.disconnect())
                except Exception as e:
                    logger.warning(
                        "Ignored error disconnecting scheduler client in worker %s: %s",
                        worker_index,
                        e,
                    )

        # Close HTTP client pool connections
        try:
            client_pool = HTTPClientPool()
            try:
                asyncio.run(client_pool.close_all())
                logger.info(f"HTTP client pool closed in worker process {worker_index}")
            except Exception as loop_error:
                logger.warning(
                    "Failed to close HTTP client pool in worker %s: %s",
                    worker_index,
                    loop_error,
                    exc_info=True,
                )
        except Exception as e:
            logger.warning(
                f"Failed to close HTTP client pool in worker {worker_index}: {e}",
                exc_info=True,
            )

        if worker_sock:
            try:
                worker_sock.close()
            except Exception as e:
                logger.warning("Ignored error closing socket in worker %s: %s", worker_index, e)
        logger.info(f"Inference worker process {worker_index} stopped")


class InferenceProcessManager(BaseProcessManager):
    """
    Manages a group of Inference API server worker processes.

    Similar to vllm's APIServerProcessManager, handles creation,
    monitoring, and termination of API server worker processes.
    Uses start()/stop() so it can be registered in main.processes and
    started/stopped by start_all_processes()/stop_all_processes().
    """

    def __init__(
        self,
        config: CoordinatorConfig,
        listen_address: tuple[str, int],
        sock: socket.socket | None,
        num_workers: int,
    ):
        super().__init__(config, process_name="InferenceWorkers")
        host, port = listen_address
        if sock is not None and port == 0:
            port = int(sock.getsockname()[1])
        self.listen_address = (host, port)
        self.sock = sock
        self.num_workers = num_workers

    def start(self) -> bool:
        started = super().start()
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception as e:
                logger.warning("Ignored error closing parent infer listen socket: %s", e)
            self.sock = None
        return started

    def wait_for_completion(self) -> None:
        """Wait for all processes to complete or detect if any fail"""
        try:
            logger.info("Waiting for Inference API server processes to complete...")
            sentinel_to_proc: dict[Any, BaseProcess] = {proc.sentinel: proc for proc in self._processes}
            # Wait for any process to terminate (loop until all sentinels are consumed)
            while sentinel_to_proc:
                # Wait for any process to terminate
                ready_sentinels: list[Any] = connection.wait(sentinel_to_proc, timeout=5)

                # Process any terminated processes
                for sentinel in ready_sentinels:
                    proc = sentinel_to_proc.pop(sentinel)
                    # Check if process exited with error
                    if proc.exitcode != 0:
                        raise RuntimeError(f"Process {proc.name} (PID: {proc.pid}) died with exit code {proc.exitcode}")
                    else:
                        logger.info(f"Process {proc.name} (PID: {proc.pid}) exited normally")

        except KeyboardInterrupt:
            logger.info("Received KeyboardInterrupt, shutting down Inference API servers...")
        except Exception as e:
            logger.exception("Exception occurred while running Inference API servers: %s", e)
            raise
        finally:
            logger.info("Terminating remaining processes...")
            self.stop()

    def close(self) -> None:
        """Alias for stop(); kept for backward compatibility."""
        self.stop()

    def is_running(self) -> bool:
        """True only if all worker processes are alive. Any single exit triggers restart."""
        if not self._processes:
            return False
        return all(p.is_alive() for p in self._processes)

    def restart_dead_workers(self) -> bool:
        """Replace and start only dead worker process(es). Leaves alive workers running."""
        dead_indices = [i for i, p in enumerate(self._processes) if not p.is_alive()]
        if not dead_indices:
            return True
        logger.warning(
            "Restarting %s dead worker(s) at index(es) %s",
            self.process_name,
            dead_indices,
        )
        for i in dead_indices:
            try:
                proc = self._create_process(i)
                proc.start()
                self._processes[i] = proc
                logger.info(
                    "Started %s process %s (PID: %s) replacing dead worker",
                    self.process_name,
                    i,
                    proc.pid,
                )
            except Exception as e:
                logger.error(
                    "Failed to restart %s worker %s: %s",
                    self.process_name,
                    i,
                    e,
                    exc_info=True,
                )
        return self.is_running()

    def _create_process(self, index: int) -> BaseProcess:
        return self._spawn_context.Process(
            target=run_inference_worker_proc,
            name=f"InferenceWorker-{index}",
            args=(self.listen_address, self.sock, self.config, index),
        )

    def _get_process_count(self) -> int:
        return self.num_workers


def create_shared_socket(host: str, port: int) -> socket.socket | None:
    """Create a socket that can be shared between multiple processes

    Args:
        host: Host address
        port: Port number

    Returns:
        Socket that can be shared between processes, or None if not supported
    """
    bind_host = _socket_host(host)
    sock = socket.socket(detect_family(bind_host), socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    # SO_REUSEPORT allows multiple processes to bind to the same port (coordinator is Linux-only).
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        logger.warning("SO_REUSEPORT not available on this platform")
        sock.close()
        return None

    try:
        sock.bind((bind_host, port))
        sock.listen(_LISTEN_BACKLOG)
        logger.info("Created SO_REUSEPORT listen socket on %s", format_address(host, port))
        return sock
    except Exception as e:
        logger.error(f"Failed to bind socket on {format_address(host, port)}: {e}")
        sock.close()
        return None
