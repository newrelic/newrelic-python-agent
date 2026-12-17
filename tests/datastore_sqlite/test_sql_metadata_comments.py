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
import sqlite3
from types import SimpleNamespace

import pytest
from testing_support.fixtures import override_application_settings

from newrelic.api.background_task import background_task
from newrelic.api.database_trace import DatabaseTrace, prepend_sql_metadata_comments
from newrelic.api.external_trace import ExternalTrace
from newrelic.api.time_trace import current_trace
from newrelic.api.transaction import current_transaction

GUID = "MTIzNHxBUE18QVBQTElDQVRJT058MQ"
COMMENT = f'/*nr_service_guid="{GUID}"*/ '
SQL = "SELECT 1"
TABLE_NAME = f"t_{os.getpid()}"

@pytest.fixture(params=["cursor", "connection"])
def target(request):
    return request.param


@pytest.fixture(params=["execute", "execute_params", "executemany"])
def exercise_db(request, target):
    # Each method hits a separate instrumented call site in the hook.
    method = request.param

    def _exercise_db():
        statements = []
        # Autocommit, so sqlite3 doesn't emit an implicit BEGIN (which bypasses the hook) before executemany's DML.
        connection = sqlite3.connect(":memory:", isolation_level=None)
        try:
            connection.execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
            connection.execute(f"CREATE TABLE {TABLE_NAME} (a INTEGER)")
            # Only record the statement under test, not the setup above.
            connection.set_trace_callback(statements.append)
            executor = connection if target == "connection" else connection.cursor()
            if method == "execute":
                executor.execute(SQL)
            elif method == "execute_params":
                executor.execute("SELECT ?", (1,))
            else:
                executor.executemany(f"INSERT INTO {TABLE_NAME} VALUES (?)", [(1,), (2,)])
        finally:
            connection.close()
        return statements

    return _exercise_db


def sql_comments_enabled(enabled=True, guid=GUID):
    return override_application_settings(
        {"transaction_tracer.sql_metadata_comments.enabled": enabled, "entity_guid": guid}
    )


@pytest.mark.parametrize(
    "enabled,guid,expect_comment",
    [(True, GUID, True), (False, GUID, False), (True, None, False)],
    ids=["enabled", "disabled", "no_guid"],
)
def test_comment_sent_to_database(enabled, guid, expect_comment, exercise_db):
    @sql_comments_enabled(enabled, guid)
    @background_task()
    def _test():
        return exercise_db()

    statements = _test()
    assert statements
    assert all(s.startswith(COMMENT) == expect_comment for s in statements), statements


def test_comment_not_recorded_on_trace(exercise_db):
    recorded = []

    @sql_comments_enabled()
    @background_task()
    def _test():
        from newrelic.api.database_trace import DatabaseTrace

        original_init = DatabaseTrace.__init__

        def spy(self, sql, *args, **kwargs):
            recorded.append(sql)
            original_init(self, sql, *args, **kwargs)

        DatabaseTrace.__init__ = spy
        try:
            exercise_db()
        finally:
            DatabaseTrace.__init__ = original_init

    _test()
    assert recorded
    assert not any("nr_service_guid" in s for s in recorded), recorded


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


OTHER_GUID = "T1RIRVJ8QVBNfEFQUExJQ0FUSU9OfDI"
OTHER_COMMENT = f'/*nr_service_guid="{OTHER_GUID}"*/ '


def _stub_application(guid=OTHER_GUID, enabled=True):
    sql_metadata_comments = SimpleNamespace(enabled=enabled)
    settings = SimpleNamespace(
        entity_guid=guid, transaction_tracer=SimpleNamespace(sql_metadata_comments=sql_metadata_comments)
    )
    return SimpleNamespace(settings=settings)


@sql_comments_enabled()
@background_task()
def test_helper_explicit_application():
    assert prepend_sql_metadata_comments(SQL, application=_stub_application()) == OTHER_COMMENT + SQL
    assert prepend_sql_metadata_comments(SQL, application=_stub_application(enabled=False)) == SQL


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


@sql_comments_enabled()
@background_task()
def test_hook_uses_transaction_application(exercise_db):
    # Swap the transaction's application to simulate a multi-application process.
    transaction = current_transaction()
    original_application = transaction._application
    transaction._application = _stub_application()
    try:
        statements = exercise_db()
    finally:
        transaction._application = original_application

    assert statements
    assert all(s.startswith(OTHER_COMMENT) for s in statements), statements


@sql_comments_enabled()
@background_task()
def test_hook_under_terminal_parent(exercise_db):
    # Entering a DatabaseTrace under a terminal trace returns the parent trace instead.
    with ExternalTrace("library", "http://example.com"):
        statements = exercise_db()

    assert statements
    assert all(s.startswith(COMMENT) for s in statements), statements
