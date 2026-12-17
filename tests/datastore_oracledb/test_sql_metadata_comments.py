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

import oracledb
import pytest
from datastore_mysql._test_sql_metadata_comments import *  # noqa: F403
from datastore_mysql._test_sql_metadata_comments import METHODS, record_sql, run_statement
from testing_support.db_settings import oracledb_settings

from newrelic.common.package_version_utils import get_package_version_tuple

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
