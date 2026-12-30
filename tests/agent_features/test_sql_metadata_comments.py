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

# Tests for the SQL metadata comment API itself. Each database driver suite has its own
# copy of the instrumentation tests in its test_sql_metadata_comments.py.

from types import SimpleNamespace

import pytest
from testing_support.fixtures import override_application_settings

from newrelic.api.background_task import background_task
from newrelic.api.database_trace import DatabaseTrace, prepend_sql_metadata_comments
from newrelic.api.time_trace import current_trace

GUID = "MTIzNHxBUE18QVBQTElDQVRJT058MQ"
COMMENT = f'/*nr_service_guid="{GUID}"*/ '
OTHER_GUID = "T1RIRVJ8QVBNfEFQUExJQ0FUSU9OfDI"
OTHER_COMMENT = f'/*nr_service_guid="{OTHER_GUID}"*/ '

SQL = "SELECT 1"


def sql_comments_enabled(enabled=True, guid=GUID):
    return override_application_settings(
        {"transaction_tracer.sql_metadata_comments.enabled": enabled, "entity_guid": guid}
    )


def stub_application(guid=OTHER_GUID, enabled=True):
    sql_metadata_comments = SimpleNamespace(enabled=enabled)
    settings = SimpleNamespace(
        entity_guid=guid, transaction_tracer=SimpleNamespace(sql_metadata_comments=sql_metadata_comments)
    )
    return SimpleNamespace(settings=settings)


@sql_comments_enabled()
@background_task()
def test_helper_types_and_sanitizing():
    assert current_trace() is not None
    assert prepend_sql_metadata_comments(SQL) == COMMENT + SQL
    assert prepend_sql_metadata_comments(b"SELECT 1") == COMMENT.encode() + b"SELECT 1"
    sentinel = object()
    assert prepend_sql_metadata_comments(sentinel) is sentinel


@sql_comments_enabled()
@background_task()
@pytest.mark.parametrize("sql", [SQL, SQL.encode()], ids=["str", "bytes"])
def test_helper_is_idempotent(sql):
    once = prepend_sql_metadata_comments(sql)
    assert once != sql
    assert prepend_sql_metadata_comments(once) == once


@sql_comments_enabled()
@background_task()
def test_helper_explicit_application():
    assert prepend_sql_metadata_comments(SQL, application=stub_application()) == OTHER_COMMENT + SQL
    assert prepend_sql_metadata_comments(SQL, application=stub_application(enabled=False)) == SQL


@sql_comments_enabled()
@background_task()
def test_database_trace_method():
    with DatabaseTrace(SQL) as trace:
        assert trace.prepend_sql_metadata_comments(SQL) == COMMENT + SQL


@sql_comments_enabled()
def test_database_trace_method_no_transaction():
    with DatabaseTrace(SQL) as trace:
        assert trace.application is None
        # Falls back to the default application.
        assert trace.prepend_sql_metadata_comments(SQL) == COMMENT + SQL
