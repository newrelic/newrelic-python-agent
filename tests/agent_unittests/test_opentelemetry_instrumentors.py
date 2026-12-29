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

from types import SimpleNamespace

import pytest

import newrelic.config
import newrelic.core.agent
from newrelic.core.application import Application


class FakeInstrumentor:
    calls = []

    def instrument(self, **kwargs):
        type(self).calls.append(kwargs)


class FailingInstrumentor:
    def instrument(self, **kwargs):
        raise RuntimeError("instrumentor failure")


class FakeEntryPoint:
    def __init__(self, name="fake", instrumentor=FakeInstrumentor):
        self.name = name
        self._instrumentor = instrumentor

    def load(self):
        return self._instrumentor


TRACER_PROVIDER = object()
METER_PROVIDER = object()


@pytest.fixture
def patched_otel(monkeypatch):
    FakeInstrumentor.calls = []
    monkeypatch.setattr(newrelic.config, "opentelemetry_entrypoints", [FakeEntryPoint()])
    monkeypatch.setattr(newrelic.config, "_is_installed", lambda name: True)
    monkeypatch.setattr(newrelic.core.agent, "opentelemetry_tracer_provider", lambda settings: TRACER_PROVIDER)
    monkeypatch.setattr(newrelic.core.agent, "opentelemetry_meter_provider", lambda settings: METER_PROVIDER)


def _set_enabled(monkeypatch, enabled):
    monkeypatch.setattr(newrelic.config, "_settings", SimpleNamespace(opentelemetry=SimpleNamespace(enabled=enabled)))


def test_instrumentors_run_synchronously_with_both_providers(patched_otel, monkeypatch):
    _set_enabled(monkeypatch, True)

    newrelic.config._process_opentelemetry_instrumentors()

    assert FakeInstrumentor.calls == [{"tracer_provider": TRACER_PROVIDER, "meter_provider": METER_PROVIDER}]


def test_instrumentors_skipped_when_disabled(patched_otel, monkeypatch):
    _set_enabled(monkeypatch, False)

    newrelic.config._process_opentelemetry_instrumentors()

    assert FakeInstrumentor.calls == []


def test_failing_instrumentor_does_not_stop_others(patched_otel, monkeypatch):
    _set_enabled(monkeypatch, True)
    monkeypatch.setattr(
        newrelic.config,
        "opentelemetry_entrypoints",
        [FakeEntryPoint("failing", FailingInstrumentor), FakeEntryPoint("fake")],
    )

    newrelic.config._process_opentelemetry_instrumentors()

    assert len(FakeInstrumentor.calls) == 1


def test_provider_creation_failure_is_not_raised(patched_otel, monkeypatch):
    _set_enabled(monkeypatch, True)

    def boom(settings):
        raise RuntimeError("provider failure")

    monkeypatch.setattr(newrelic.core.agent, "opentelemetry_tracer_provider", boom)

    newrelic.config._process_opentelemetry_instrumentors()

    assert FakeInstrumentor.calls == []


def test_application_does_not_instrument_on_connect():
    # Instrumentors are set up once at initialize() and must not re-run on (re)connect.
    assert not hasattr(Application, "_process_opentelemetry_instrumentors")
