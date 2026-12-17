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

import os

import pytest
from conftest import async_handler_support, skip_if_not_async_handler_support
from testing_support.fixtures import dt_enabled
from testing_support.validators.validate_error_event_attributes import validate_error_event_attributes
from testing_support.validators.validate_otel_dimensional_metrics import validate_otel_dimensional_metrics
from testing_support.validators.validate_span_events import validate_span_events
from testing_support.validators.validate_transaction_errors import validate_transaction_errors
from testing_support.validators.validate_transaction_event_attributes import validate_transaction_event_attributes
from testing_support.validators.validate_transaction_metrics import validate_transaction_metrics

try:
    # The __version__ attribute was only added in 0.7.0.
    # Flask team does not use semantic versioning during development.
    from flask import __version__ as flask_version

    flask_version = tuple([int(v) for v in flask_version.split(".")])
    is_gt_flask060 = True
    is_dev_version = False
except ValueError:
    is_gt_flask060 = True
    is_dev_version = True
except ImportError:
    is_gt_flask060 = False
    is_dev_version = False

requires_endpoint_decorator = pytest.mark.skipif(not is_gt_flask060, reason="The endpoint decorator is not supported.")


def target_application():
    # We need to delay Flask application creation because of ordering
    # issues whereby the agent needs to be initialised before Flask is
    # imported and the routes configured. Normally pytest only runs the
    # global fixture which will initialise the agent after each test
    # file is imported, which is too late.

    if not async_handler_support:
        from _test_application import _test_application
    else:
        from _test_application_async import _test_application
    return _test_application


_exact_intrinsics = {"type": "Span"}
_exact_root_intrinsics = _exact_intrinsics.copy()
_exact_root_intrinsics.update({"nr.entryPoint": True})
_expected_intrinsics = [
    "traceId",
    "transactionId",
    "sampled",
    "priority",
    "timestamp",
    "duration",
    "name",
    "category",
    "guid",
]
_expected_root_intrinsics = [*_expected_intrinsics.copy(), "transaction.name"]
_expected_child_intrinsics = [*_expected_intrinsics.copy(), "parentId"]
_unexpected_root_intrinsics = ["parentId"]
_unexpected_child_intrinsics = ["nr.entryPoint", "transaction.name"]

_test_application_rollup_metrics = [
    # Only generated when the newrelic header is emitted (exclude_newrelic_header=False).
    ("Supportability/DistributedTrace/CreatePayload/Success", None),
    ("Supportability/TraceContext/Create/Success", 1),
    ("Python/WSGI/Input/Bytes", 1),
    ("Python/WSGI/Input/Time", 1),
    ("Python/WSGI/Input/Calls/read", 1),
    ("Python/WSGI/Input/Calls/readline", 1),
    ("Python/WSGI/Input/Calls/readlines", 1),
    ("Python/WSGI/Output/Bytes", 1),
    ("Python/WSGI/Output/Time", 1),
    ("Python/WSGI/Output/Calls/yield", 1),
    ("Python/WSGI/Output/Calls/write", 1),
    ("HttpDispatcher", 1),
    ("WebTransaction", 1),
    ("WebTransactionTotalTime", 1),
]


@dt_enabled
@validate_otel_dimensional_metrics(
    counter_expected=[
        (
            "http.server.active_requests",
            0.0,
            {
                "http.method": "GET",
                "http.server_name": "localhost",
                "http.scheme": "http",
                "http.host": "localhost:80",
                "http.flavor": "1.0",
            },
        )
    ]
)
@validate_transaction_errors(errors=[])
@validate_transaction_event_attributes(
    required_params={"agent": ["request.headers.host", "response.headers.contentType"], "intrinsic": [], "user": []},
    exact_attrs={
        "agent": {
            "request.method": "GET",
            "request.uri": "/index",
            "response.headers.contentLength": 14,
            "response.status": "200",
            "http.statusCode": 200,
        },
        "intrinsic": {"name": "WebTransaction/Uri/index"},
        "user": {},
    },
)
@validate_transaction_metrics("index", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_agents={"otel.scope.name": "flask", "otel.library.name": "flask"},
    expected_agents=["otel.scope.version", "otel.library.version"],
    exact_users={
        "library_name": "flask",
        "schema_url": "https://opentelemetry.io/schemas/1.11.0",
        "span.kind": "server",
    },
    expected_users=["library_version"],
)
def test_opentelemetry_application_index():
    application = target_application()
    response = application.get("/index")
    response.mustcontain("INDEX RESPONSE")


@skip_if_not_async_handler_support
@dt_enabled
@validate_transaction_errors(errors=[])
@validate_transaction_metrics("async", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_opentelemetry_application_async():
    application = target_application()
    response = application.get("/async")
    response.mustcontain("ASYNC RESPONSE")


@dt_enabled
@validate_transaction_errors(errors=[])
@validate_transaction_metrics("endpoint", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_opentelemetry_application_endpoint():
    application = target_application()
    response = application.get("/endpoint")
    response.mustcontain("ENDPOINT RESPONSE")


@dt_enabled
@validate_transaction_errors(errors=["builtins:RuntimeError"])
@validate_error_event_attributes(
    exact_attrs={
        "agent": {},
        "intrinsic": {
            "error.message": "RUNTIME ERROR",
            "error.class": "builtins:RuntimeError",
            "error.expected": False,
        },
        "user": {"exception.escaped": False},
    }
)
@validate_transaction_metrics("error", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_opentelemetry_application_error():
    application = target_application()
    application.get("/error", status=500, expect_errors=True)


@dt_enabled
@validate_transaction_errors(errors=[])
@validate_transaction_metrics("abort_404", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_opentelemetry_application_abort_404():
    application = target_application()
    application.get("/abort_404", status=404)


@dt_enabled
@validate_transaction_errors(errors=[])
@validate_transaction_metrics("exception_404", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_application_exception_404():
    application = target_application()
    application.get("/exception_404", status=404)


@dt_enabled
@validate_transaction_errors(errors=[])
@validate_transaction_metrics("missing", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_application_not_found():
    application = target_application()
    application.get("/missing", status=404)


_test_application_render_template_string_scoped_metrics = [
    ("Template/Compile/<template>", 1),
    ("Template/Render/<template>", 1),
]


@dt_enabled
@validate_otel_dimensional_metrics(
    counter_expected=[
        (
            "http.server.active_requests",
            0.0,
            {
                "http.method": "GET",
                "http.server_name": "localhost",
                "http.scheme": "http",
                "http.host": "localhost:80",
                "http.flavor": "1.0",
            },
        )
    ]
)
@validate_transaction_errors(errors=[])
@validate_transaction_metrics(
    "template_string",
    group="Uri",
    scoped_metrics=_test_application_render_template_string_scoped_metrics,
    rollup_metrics=_test_application_rollup_metrics + _test_application_render_template_string_scoped_metrics,
)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
@validate_span_events(  # These spans are generated from NR's WSGI instrumentation, not from OTel
    count=2,
    exact_intrinsics=_exact_intrinsics,
    expected_intrinsics=_expected_child_intrinsics,
    unexpected_intrinsics=_unexpected_child_intrinsics,
)
def test_application_render_template_string():
    application = target_application()
    application.get("/template_string")


@dt_enabled
@validate_transaction_errors(errors=["jinja2.exceptions:TemplateNotFound"])
@validate_error_event_attributes(
    exact_attrs={
        "agent": {},
        "intrinsic": {
            "error.message": "not_found",
            "error.class": "jinja2.exceptions:TemplateNotFound",
            "error.expected": False,
        },
        "user": {"exception.escaped": False},
    }
)
@validate_transaction_metrics("template_not_found", group="Uri", rollup_metrics=_test_application_rollup_metrics)
@validate_span_events(
    exact_intrinsics=_exact_root_intrinsics,
    expected_intrinsics=_expected_root_intrinsics,
    unexpected_intrinsics=_unexpected_root_intrinsics,
    exact_users={"span.kind": "server"},
)
def test_application_render_template_not_found():
    application = target_application()
    application.get("/template_not_found", status=500, expect_errors=True)
