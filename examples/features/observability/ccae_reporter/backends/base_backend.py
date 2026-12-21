# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
from abc import ABC, abstractmethod

from ccae_reporter.backends.log_collect.log_collector import Collector
from ccae_reporter.backends.log_collect.data_class import LogRequestMessage
from ccae_reporter.common.logging import Log
from ccae_reporter.common.util import LOG_UPLOAD_ENV, get_local_ip, log_upload_enabled


class BaseBackend(ABC):
    def __init__(self, identity):
        self.identity = identity
        self.logger = Log(__name__).getlog()
        # Reading Motor logs requires sharing the log volume with Controller /
        # Coordinator. A standalone Reporter cannot do that, so the collector
        # (watchdog observers + Kafka rotation state) is skipped when the
        # pipeline is disabled; the code below stays for the follow-up work.
        if log_upload_enabled():
            self.log_collector = Collector(identity=identity)
        else:
            self.log_collector = None
            self.logger.info("Local log collection disabled by %s, skip log collector", LOG_UPLOAD_ENV)

    @abstractmethod
    def fetch_alarm_info(self) -> list:
        pass

    @abstractmethod
    def fetch_inventory_info(self, model_id: str) -> str:
        pass

    @abstractmethod
    def is_alive(self) -> bool:
        pass

    def fetch_log_messages(self):
        if self.log_collector is None:
            self.logger.debug("Local log collection is disabled, no log data to read")
            return None
        log_data = self.log_collector.collect_handler.log_processor.get_log_data(self.identity)
        if log_data is None:
            self.logger.debug("No log data read from backend!")
            return None
        log_request_message = json.dumps(LogRequestMessage(log_data_list=[log_data], server_ip=get_local_ip()).format())
        self.logger.debug("Log data read from backend is: %s", log_request_message)
        return log_request_message
