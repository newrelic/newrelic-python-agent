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

INI_FILE_EMPTY = b"""
[newrelic]
"""

INI_FILE_ENABLED = b"""
[newrelic]
tls_instrumentation.enabled = true
"""

INI_FILE_DISABLED = b"""
[newrelic]
tls_instrumentation.enabled = false
"""


@pytest.mark.parametrize(
    "ini,env,enabled",
    [
        (INI_FILE_EMPTY, {}, False),
        (INI_FILE_ENABLED, {}, True),
        (INI_FILE_DISABLED, {}, False),
        (INI_FILE_EMPTY, {"NEW_RELIC_TLS_INSTRUMENTATION_ENABLED": "true"}, True),
        (INI_FILE_EMPTY, {"NEW_RELIC_TLS_INSTRUMENTATION_ENABLED": "false"}, False),
        (INI_FILE_DISABLED, {"NEW_RELIC_TLS_INSTRUMENTATION_ENABLED": "true"}, False),
    ],
)
def test_tls_instrumentation_enabled(ini, env, enabled, global_settings):
    assert global_settings().tls_instrumentation.enabled is enabled
