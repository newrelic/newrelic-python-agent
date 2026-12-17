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

from newrelic.core.config import global_settings
from newrelic.core.custom_event import create_custom_event

VALUE = "x" * 5000


def _value(event):
    return event[1]["value"]


def test_attribute_values_use_the_configured_limit_by_default():
    settings = global_settings()
    assert len(_value(create_custom_event("FooEvent", {"value": VALUE}, settings=settings))) == 255


@pytest.mark.parametrize("event_type", ["FooEvent", "SSLPeerCertificate", "SSLConnectionDetails"])
def test_max_value_length_replaces_the_configured_limit(event_type):
    settings = global_settings()
    event = create_custom_event(event_type, {"value": VALUE}, settings=settings, max_value_length=4095)
    assert len(_value(event)) == 4095


def test_max_value_length_applies_only_to_the_event_it_is_passed_for():
    settings = global_settings()
    create_custom_event("FooEvent", {"value": VALUE}, settings=settings, max_value_length=4095)
    assert len(_value(create_custom_event("FooEvent", {"value": VALUE}, settings=settings))) == 255


def test_llm_attributes_stay_unlimited_with_max_value_length():
    settings = global_settings()
    event = create_custom_event(
        "LlmChatCompletionMessage", {"content": VALUE, "other": VALUE}, settings=settings, max_value_length=4095
    )
    assert event[1]["content"] == VALUE
    assert len(event[1]["other"]) == 4095
