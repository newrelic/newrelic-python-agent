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
from opentelemetry.sdk.metrics import MeterProvider

from newrelic.hooks import hybridagent_opentelemetry as hook


def _recorder(return_value=None):
    calls = []

    def wrapped(*args, **kwargs):
        calls.append((args, kwargs))
        return return_value

    return wrapped, calls


def _clear_agent_meter_provider():
    application = hook.application_instance()
    previous = application._agent._meter_provider
    application._agent._meter_provider = None
    return application, previous


def test_get_meter_without_provider_from_user_code_warns(monkeypatch, caplog):
    import logging

    import opentelemetry.metrics as otel_metrics

    monkeypatch.setattr(otel_metrics, "set_meter_provider", lambda provider: None)
    application, previous = _clear_agent_meter_provider()
    wrapped, calls = _recorder("meter")
    try:
        with caplog.at_level(logging.WARNING, logger=hook._logger.name):
            assert hook.wrap_get_meter_api(wrapped, None, ("name",), {}) == "meter"
    finally:
        application._agent._meter_provider = previous

    assert "set_meter_provider" in caplog.text
    assert len(calls) == 1


def test_get_meter_without_provider_from_otel_instrumentation_does_not_warn(monkeypatch, caplog):
    import logging

    import opentelemetry.metrics as otel_metrics

    monkeypatch.setattr(otel_metrics, "set_meter_provider", lambda provider: None)
    application, previous = _clear_agent_meter_provider()
    wrapped, calls = _recorder("meter")
    monkeypatch.setattr(hook, "_is_called_from_otel_instrumentation", lambda: True)
    try:
        with caplog.at_level(logging.WARNING, logger=hook._logger.name):
            hook.wrap_get_meter_api(wrapped, None, ("name",), {})
    finally:
        application._agent._meter_provider = previous

    assert "set_meter_provider" not in caplog.text
    assert len(calls) == 1


def test_is_called_from_otel_instrumentation_by_module_name():
    code = "result = hook._is_called_from_otel_instrumentation()"
    namespace = {"__name__": "opentelemetry.instrumentation.flask", "hook": hook}
    exec(compile(code, "<fake>", "exec"), namespace)
    assert namespace["result"] is True

    namespace = {"__name__": "my_app.views", "hook": hook}
    exec(compile(code, "<fake>", "exec"), namespace)
    assert namespace["result"] is False
