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
import newrelic.core.application
from newrelic.core.application import Application


class FakeInstrumentor:
    instrument_calls = 0

    def instrument(self, **kwargs):
        type(self).instrument_calls += 1


class FakeEntryPoint:
    name = "fake"

    def load(self):
        return FakeInstrumentor


@pytest.fixture
def patched_otel(monkeypatch):
    FakeInstrumentor.instrument_calls = 0
    monkeypatch.setattr(newrelic.config, "opentelemetry_entrypoints", [FakeEntryPoint()])
    monkeypatch.setattr(newrelic.core.application, "_is_installed", lambda name: True)
    monkeypatch.setattr(newrelic.core.agent, "opentelemetry_tracer_provider", lambda settings: object())
    monkeypatch.setattr(newrelic.core.agent, "opentelemetry_meter_provider", lambda settings: object())


def _settings(enabled):
    return SimpleNamespace(opentelemetry=SimpleNamespace(enabled=enabled))


def test_instrumentors_run_only_once_across_reconnects(patched_otel):
    app = Application("Python Agent Test (OTel Instrumentors)")
    settings = _settings(enabled=True)

    app._process_opentelemetry_instrumentors(settings)
    app._process_opentelemetry_instrumentors(settings)  # Simulates a reconnect

    assert FakeInstrumentor.instrument_calls == 1


def test_instrumentors_skipped_when_disabled(patched_otel):
    app = Application("Python Agent Test (OTel Instrumentors)")

    app._process_opentelemetry_instrumentors(_settings(enabled=False))

    assert FakeInstrumentor.instrument_calls == 0
    # A disabled run must not consume the one-time guard.
    app._process_opentelemetry_instrumentors(_settings(enabled=True))
    assert FakeInstrumentor.instrument_calls == 1
