# Copyright 2010 New Relic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""This module implements a data source for the OpenTelemetry supportability
metrics.

Customer code often uses the OpenTelemetry metrics API before the agent has
connected, so the counts are kept here until the next harvest asks for them.

"""

import threading

from newrelic.core.stats_engine import CustomMetrics
from newrelic.samplers.decorators import data_source_generator

_lock = threading.RLock()
_metrics = CustomMetrics()


def record_opentelemetry_supportability_metric(name, value=None):
    """Record a count (no value) or a value (e.g. a byte count) for the metric."""
    with _lock:
        _metrics.record_custom_metric(name, {"count": 1} if value is None else value)


@data_source_generator(name="OpenTelemetry Supportability")
def opentelemetry_supportability_data_source():
    global _metrics
    with _lock:
        metrics = _metrics
        _metrics = CustomMetrics()

    yield from metrics.metrics()
