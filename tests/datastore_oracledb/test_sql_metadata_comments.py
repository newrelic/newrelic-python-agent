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
from types import SimpleNamespace

import oracledb
import pytest
from testing_support.db_settings import oracledb_settings
from testing_support.fixtures import override_application_settings

from newrelic.api.background_task import background_task
from newrelic.api.database_trace import DatabaseTrace
from newrelic.api.external_trace import ExternalTrace
from newrelic.api.transaction import current_transaction
from newrelic.common.object_wrapper import ObjectProxy
from newrelic.common.package_version_utils import get_package_version_tuple

GUID = "MTIzNHxBUE18QVBQTElDQVRJT058MQ"
COMMENT = f'/*nr_service_guid="{GUID}"*/ '
OTHER_GUID = "T1RIRVJ8QVBNfEFQUExJQ0FUSU9OfDI"
OTHER_COMMENT = f'/*nr_service_guid="{OTHER_GUID}"*/ '

# Each method reaches a separate instrumented call site in the dbapi2 hooks.
METHODS = ["execute", "execute_params", "executemany"]
TEMP_TABLE = "nr_sql_comments_" + str(os.getpid())


def run_statement(executor, method, param_sql, param, insert_sql, rows, select_sql="SELECT 1"):
    """Run the statement under test for `method`. Returns the driver's result, which async drivers await."""
    if method == "execute":
        return executor.execute(select_sql)
    if method == "execute_params":
        return executor.execute(param_sql, param)
    return executor.executemany(insert_sql, rows)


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


class _SqlRecorder(ObjectProxy):
    def __init__(self, wrapped, statements, methods):
        super().__init__(wrapped)
        self._self_statements = statements
        self._self_methods = methods

    def __getattr__(self, name):
        attr = getattr(self.__wrapped__, name)
        if name not in self._self_methods:
            return attr

        index = self._self_methods[name]

        def _record(*args, **kwargs):
            sql = args[index]
            self._self_statements.append(sql.decode("utf-8") if isinstance(sql, bytes) else sql)
            return attr(*args, **kwargs)

        return _record


def record_sql(nr_proxy, methods=None):
    """Record the SQL our instrumentation passes to the real driver object behind `nr_proxy`.

    `methods` maps each method name to the position of its SQL argument. The real
    driver still runs every call, so a database that rejects the comment fails the test.
    """
    statements = []
    methods = methods if methods is not None else {"execute": 0, "executemany": 0}
    nr_proxy.__wrapped__ = _SqlRecorder(nr_proxy.__wrapped__, statements, methods)
    return statements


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


def test_comment_recorded_on_trace(exercise_db):
    recorded = []

    @sql_comments_enabled()
    @background_task()
    def _test():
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
    assert all(s.startswith(COMMENT) for s in recorded), recorded


@sql_comments_enabled()
@background_task()
def test_hook_uses_transaction_application(exercise_db):
    # Swap the transaction's application to simulate a multi-application process.
    transaction = current_transaction()
    original_application = transaction._application
    transaction._application = stub_application()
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


DB_SETTINGS = oracledb_settings()[0]
CONNECT_KWARGS = {
    "user": DB_SETTINGS["user"],
    "password": DB_SETTINGS["password"],
    "host": DB_SETTINGS["host"],
    "port": DB_SETTINGS["port"],
    "service_name": DB_SETTINGS["service_name"],
}
# Oracle has no session temp tables without extra setup, so use a per-process table.
TABLE_NAME = f"nr_sql_comments_{os.getpid()}"
STATEMENT_KWARGS = {
    "select_sql": "SELECT 1 FROM dual",
    "param_sql": "SELECT :1 FROM dual",
    "param": (1,),
    "insert_sql": f"INSERT INTO {TABLE_NAME} VALUES (:1)",
    "rows": [(1,), (2,)],
}


@pytest.fixture(params=["sync", "async"])
def mode(request):
    if request.param == "async" and get_package_version_tuple("oracledb") < (2,):
        pytest.skip("OracleDB version does not contain async APIs.")
    return request.param


@pytest.fixture(params=METHODS)
def exercise_db(request, mode, loop):
    method = request.param

    def _sync():
        connection = oracledb.connect(**CONNECT_KWARGS)
        try:
            cursor = connection.cursor()
            cursor.execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
            cursor.execute(f"CREATE TABLE {TABLE_NAME} (a INT)")
            try:
                statements = record_sql(cursor)
                run_statement(cursor, method, **STATEMENT_KWARGS)
            finally:
                connection.cursor().execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
        finally:
            connection.close()
        return statements

    async def _async():
        connection = await oracledb.connect_async(**CONNECT_KWARGS)
        try:
            async with connection.cursor() as cursor:
                await cursor.execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
                await cursor.execute(f"CREATE TABLE {TABLE_NAME} (a INT)")
            try:
                async with connection.cursor() as cursor:
                    statements = record_sql(cursor)
                    await run_statement(cursor, method, **STATEMENT_KWARGS)
            finally:
                async with connection.cursor() as cursor:
                    await cursor.execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
        finally:
            await connection.close()
        return statements

    def _exercise_db():
        return _sync() if mode == "sync" else loop.run_until_complete(_async())

    return _exercise_db
