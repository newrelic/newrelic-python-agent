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

"""Supportability metrics for the OpenTelemetry bridge."""

import threading

from newrelic.core.stats_engine import CustomMetrics
from newrelic.samplers.decorators import data_source_generator

_lock = threading.RLock()
_startup_metrics = CustomMetrics()


def record_opentelemetry_supportability_metric(name, value=None, application=None):
    """Record a count (no value) or a value for the metric."""
    value = {"count": 1} if value is None else value

    if application is None:
        # Imported here to avoid a circular import.
        from newrelic.api.application import application_instance

        application = application_instance(activate=False)

    if application is not None and application.active:
        application.record_custom_metric(name, value)
        return

    with _lock:
        _startup_metrics.record_custom_metric(name, value)


@data_source_generator(name="OpenTelemetry Supportability")
def opentelemetry_supportability_data_source():
    """Report only startup metrics recorded while no application was active."""
    global _startup_metrics
    with _lock:
        metrics = _startup_metrics
        _startup_metrics = CustomMetrics()

    yield from metrics.metrics()
