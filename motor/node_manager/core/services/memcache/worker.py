# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Memcache LocalService worker entry point.

Launched by MemcacheService.pull() as a subprocess via
``sys.executable -m motor.node_manager.core.services.memcache.worker``.
"""

import argparse
import os
import sys
import threading
from pathlib import Path

from motor.common.logger import get_logger
from motor.common.utils.process_utils import set_process_title

logger = get_logger(__name__)


def main(identity_path: Path | None = None, *, check_init: bool = False) -> None:
    """Run the memcache distributed object store and block forever."""
    set_process_title("LocalService")
    logger.info("LocalService process starting (PID: %s)", os.getpid())

    from memcache_hybrid import DistributedObjectStore

    store = DistributedObjectStore()
    status = store.init(0)
    # A3 historically checks the native status only when publishing a migration identity.
    if (check_init or identity_path is not None) and status != 0:
        raise RuntimeError(f"Memcache init(0) failed with status {status}")
    if identity_path is not None:
        rank = store.get_local_service_id()
        if not 0 <= rank < 2**32 - 1:
            raise RuntimeError(f"Memcache returned invalid LocalService rank {rank}")
        pending = identity_path.with_suffix(".tmp")
        pending.write_text(f"{os.getpid()} {rank}\n", encoding="ascii")
        pending.replace(identity_path)
    threading.Event().wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-init", action="store_true", help="Exit on native initialization failure")
    parser.add_argument("identity_path", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        main(args.identity_path, check_init=args.check_init)
    except Exception:
        logger.exception("LocalService worker failed (pid=%d)", os.getpid())
        sys.exit(1)
