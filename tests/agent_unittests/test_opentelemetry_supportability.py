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

from newrelic.core.opentelemetry_supportability import (
    opentelemetry_supportability_data_source,
    record_opentelemetry_supportability_metric,
)
from newrelic.core.stats_engine import CountStats, TimeStats


def test_opentelemetry_supportability_data_source():
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())

    record_opentelemetry_supportability_metric("Supportability/Test/one")
    record_opentelemetry_supportability_metric("Supportability/Test/one")
    record_opentelemetry_supportability_metric("Supportability/Test/two")

    assert list(data_source()) == [
        ("Supportability/Test/one", CountStats(call_count=2)),
        ("Supportability/Test/two", CountStats(call_count=1)),
    ]

    # Each harvest takes the counts, so the same calls aren't reported twice.
    assert list(data_source()) == []


def test_opentelemetry_supportability_data_source_values():
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())

    record_opentelemetry_supportability_metric("Supportability/Test/bytes", 3)
    record_opentelemetry_supportability_metric("Supportability/Test/bytes", 5)

    assert list(data_source()) == [("Supportability/Test/bytes", TimeStats(2, 8, 8, 3, 5, 34))]
    assert list(data_source()) == []
