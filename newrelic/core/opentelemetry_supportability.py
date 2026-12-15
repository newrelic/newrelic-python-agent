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

from newrelic.samplers.decorators import data_source_generator

_lock = threading.RLock()
_counts = {}
_values = {}


def record_opentelemetry_supportability_metric(name, value=None):
    """Record a count (no value) or a value (e.g. a byte count) for the metric."""
    with _lock:
        if value is None:
            _counts[name] = _counts.get(name, 0) + 1
            return

        stats = _values.get(name)
        if stats is None:
            _values[name] = {"count": 1, "total": value, "min": value, "max": value, "sum_of_squares": value**2}
        else:
            stats["count"] += 1
            stats["total"] += value
            stats["min"] = min(stats["min"], value)
            stats["max"] = max(stats["max"], value)
            stats["sum_of_squares"] += value**2


@data_source_generator(name="OpenTelemetry Supportability")
def opentelemetry_supportability_data_source():
    with _lock:
        counts = dict(_counts)
        values = dict(_values)
        _counts.clear()
        _values.clear()

    for name, count in counts.items():
        yield (name, {"count": count})

    yield from values.items()
