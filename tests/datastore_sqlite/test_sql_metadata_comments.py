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

import sqlite3

import pytest
from testing_support.fixtures import override_application_settings

from newrelic.api.background_task import background_task
from newrelic.api.database_trace import prepend_sql_metadata_comments
from newrelic.api.time_trace import current_trace

GUID = "MTIzNHxBUE18QVBQTElDQVRJT058MQ"
COMMENT = f'/*nr_service_guid="{GUID}"*/ '
SQL = "SELECT 1"


def _run_query():
    statements = []
    connection = sqlite3.connect(":memory:")
    connection.set_trace_callback(statements.append)
    connection.cursor().execute(SQL)
    connection.close()
    return statements


def _enabled(enabled, guid=GUID):
    return override_application_settings(
        {"transaction_tracer.sql_metadata_comments.enabled": enabled, "entity_guid": guid}
    )


@pytest.mark.parametrize(
    "enabled,guid,expect_comment",
    [(True, GUID, True), (False, GUID, False), (True, None, False)],
    ids=["enabled", "disabled", "no_guid"],
)
def test_comment_sent_to_database(enabled, guid, expect_comment):
    @_enabled(enabled, guid)
    @background_task()
    def _test():
        return _run_query()

    statements = _test()
    assert statements
    assert all(s.startswith(COMMENT) == expect_comment for s in statements), statements


def test_comment_not_recorded_on_trace():
    recorded = []

    @_enabled(True)
    @background_task()
    def _test():
        from newrelic.api.database_trace import DatabaseTrace

        original_init = DatabaseTrace.__init__

        def spy(self, sql, *args, **kwargs):
            recorded.append(sql)
            original_init(self, sql, *args, **kwargs)

        DatabaseTrace.__init__ = spy
        try:
            _run_query()
        finally:
            DatabaseTrace.__init__ = original_init

    _test()
    assert recorded
    assert not any("nr_service_guid" in s for s in recorded), recorded


@_enabled(True)
@background_task()
def test_helper_types_and_sanitizing():
    assert current_trace() is not None
    assert prepend_sql_metadata_comments(SQL) == COMMENT + SQL
    assert prepend_sql_metadata_comments(b"SELECT 1") == COMMENT.encode() + b"SELECT 1"
    sentinel = object()
    assert prepend_sql_metadata_comments(sentinel) is sentinel


@_enabled(True)
@background_task()
@pytest.mark.parametrize("sql", [SQL, SQL.encode()], ids=["str", "bytes"])
def test_helper_is_idempotent(sql):
    once = prepend_sql_metadata_comments(sql)
    assert once != sql
    assert prepend_sql_metadata_comments(once) == once
