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

import pytest

from newrelic.api import application as api_application
from newrelic.core import opentelemetry_supportability
from newrelic.core.opentelemetry_supportability import (
    opentelemetry_supportability_data_source,
    record_opentelemetry_supportability_metric,
)
from newrelic.core.stats_engine import CountStats, CustomMetrics, TimeStats


class MockApplication:
    def __init__(self, active):
        self.active = active
        self.recorded = []

    def record_custom_metric(self, name, value):
        self.recorded.append((name, value))


@pytest.fixture(autouse=True)
def _reset_startup_metrics_buffer():
    opentelemetry_supportability._startup_metrics = CustomMetrics()
    yield
    opentelemetry_supportability._startup_metrics = CustomMetrics()


@pytest.fixture(autouse=True)
def _no_default_application(monkeypatch):
    # Other test modules may leave a registered, active application behind,
    # which would receive metrics that these tests expect to be buffered.
    monkeypatch.setattr(api_application, "application_instance", lambda name=None, activate=True: None)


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


def test_inactive_application_is_buffered():
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())
    application = MockApplication(active=False)

    record_opentelemetry_supportability_metric("Supportability/Test/one", application=application)
    record_opentelemetry_supportability_metric("Supportability/Test/bytes", 4, application=application)

    assert application.recorded == []
    assert list(data_source()) == [
        ("Supportability/Test/one", CountStats(call_count=1)),
        ("Supportability/Test/bytes", TimeStats(1, 4, 4, 4, 4, 16)),
    ]


def test_active_application_is_recorded_directly():
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())
    application = MockApplication(active=True)

    record_opentelemetry_supportability_metric("Supportability/Test/one", application=application)
    record_opentelemetry_supportability_metric("Supportability/Test/bytes", 4, application=application)

    assert application.recorded == [("Supportability/Test/one", {"count": 1}), ("Supportability/Test/bytes", 4)]
    assert list(data_source()) == []


def test_metrics_buffered_before_activation_are_not_duplicated():
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())
    application = MockApplication(active=False)

    record_opentelemetry_supportability_metric("Supportability/Test/early", application=application)
    application.active = True
    record_opentelemetry_supportability_metric("Supportability/Test/late", application=application)

    assert application.recorded == [("Supportability/Test/late", {"count": 1})]
    assert list(data_source()) == [("Supportability/Test/early", CountStats(call_count=1))]
    assert list(data_source()) == []


def test_default_application_is_used_when_not_supplied(monkeypatch):
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())
    application = MockApplication(active=True)
    monkeypatch.setattr(api_application, "application_instance", lambda name=None, activate=True: application)

    record_opentelemetry_supportability_metric("Supportability/Test/one")

    assert application.recorded == [("Supportability/Test/one", {"count": 1})]
    assert list(data_source()) == []


def test_no_default_application_is_buffered(monkeypatch):
    data_source = opentelemetry_supportability_data_source(settings=())["factory"](environ=())
    calls = []

    def application_instance(name=None, activate=True):
        calls.append(activate)

    monkeypatch.setattr(api_application, "application_instance", application_instance)

    record_opentelemetry_supportability_metric("Supportability/Test/one")

    assert calls == [False]  # Must never create or activate an application.
    assert list(data_source()) == [("Supportability/Test/one", CountStats(call_count=1))]
