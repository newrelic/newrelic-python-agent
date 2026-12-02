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
from testing_support.validators.validate_metric_payload import validate_metric_payload

from newrelic.core.agent import agent_instance


@pytest.fixture
def application():
    application = agent_instance()._applications.get("Python Agent Test (Hybrid Agent)")
    # Harvest before the test, so counts from earlier tests in the session aren't included.
    application.harvest()
    return application


# Every call is counted, including a repeat call (which returns the cached meter)
# and a call with an empty name (which returns a NoOpMeter).
@validate_metric_payload(metrics=[("Supportability/Metrics/Python/OpenTelemetryBridge/getMeter", 3)])
def test_get_meter(meter_provider, application):
    meter_provider.get_meter("test_get_meter")
    meter_provider.get_meter("test_get_meter")
    meter_provider.get_meter("")

    application.harvest()
