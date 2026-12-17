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

import asyncpg
import pytest
from datastore_mysql._test_sql_metadata_comments import *  # noqa: F403
from datastore_mysql._test_sql_metadata_comments import TEMP_TABLE, record_sql
from testing_support.db_settings import postgresql_settings

DB_SETTINGS = postgresql_settings()[0]

# execute() without arguments goes through Protocol.query; the others go through Protocol.prepare.
CASES = {
    "execute": lambda conn: conn.execute("SELECT 1"),
    "execute_args": lambda conn: conn.execute("SELECT $1::int", 1),
    "fetch": lambda conn: conn.fetch("SELECT $1::int", 1),
    "executemany": lambda conn: conn.executemany(f"INSERT INTO {TEMP_TABLE} VALUES ($1)", [(1,), (2,)]),
}


@pytest.fixture(params=list(CASES))
def exercise_db(request, event_loop):
    run_case = CASES[request.param]

    def _exercise_db():
        async def _run():
            # A new connection for every case: asyncpg caches prepared statements by their
            # uncommented SQL, so a reused connection would keep an earlier case's comment.
            conn = await asyncpg.connect(
                user=DB_SETTINGS["user"],
                password=DB_SETTINGS["password"],
                database=DB_SETTINGS["name"],
                host=DB_SETTINGS["host"],
                port=DB_SETTINGS["port"],
            )
            try:
                await conn.execute(f"CREATE TEMP TABLE {TEMP_TABLE} (a integer)")
                statements = record_sql(conn._protocol, {"query": 0, "prepare": 1})
                await run_case(conn)
            finally:
                await conn.close()
            return statements

        return event_loop.run_until_complete(_run())

    return _exercise_db
