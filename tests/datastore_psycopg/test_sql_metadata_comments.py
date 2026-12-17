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
from conftest import maybe_await
from datastore_mysql._test_sql_metadata_comments import *  # noqa: F403
from datastore_mysql._test_sql_metadata_comments import METHODS, TEMP_TABLE, record_sql, run_statement

# Cursor methods go through the dbapi2 hooks; connection-level execute has its own call sites.
# psycopg connections have no executemany.
CASES = [("cursor", method) for method in METHODS] + [("connection", "execute"), ("connection", "execute_params")]


@pytest.fixture(params=CASES, ids=["-".join(case) for case in CASES])
def exercise_db(request, connection, loop):
    target, method = request.param

    def _exercise_db():
        async def _run():
            cursor = connection.cursor()
            await maybe_await(cursor.execute(f"CREATE TEMP TABLE {TEMP_TABLE} (a integer)"))
            executor = cursor if target == "cursor" else connection
            statements = record_sql(executor)
            await maybe_await(
                run_statement(
                    executor,
                    method,
                    param_sql="SELECT %s",
                    param=(1,),
                    insert_sql=f"INSERT INTO {TEMP_TABLE} VALUES (%s)",
                    rows=[(1,), (2,)],
                )
            )
            return statements

        return loop.run_until_complete(_run())

    return _exercise_db
