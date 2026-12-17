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

import aiomysql
import pytest
from datastore_mysql._test_sql_metadata_comments import *  # noqa: F403
from datastore_mysql._test_sql_metadata_comments import METHODS, TEMP_TABLE, record_sql, run_statement
from testing_support.db_settings import mysql_settings

DB_SETTINGS = mysql_settings()[0]


@pytest.fixture(params=METHODS)
def exercise_db(request, loop):
    def _exercise_db():
        async def _run():
            connection = await aiomysql.connect(
                db=DB_SETTINGS["name"],
                user=DB_SETTINGS["user"],
                password=DB_SETTINGS["password"],
                host=DB_SETTINGS["host"],
                port=DB_SETTINGS["port"],
            )
            async with connection:
                async with connection.cursor() as cursor:
                    await cursor.execute(f"CREATE TEMPORARY TABLE {TEMP_TABLE} (a INT)")
                    statements = record_sql(cursor)
                    await run_statement(
                        cursor,
                        request.param,
                        param_sql="SELECT %s",
                        param=(1,),
                        insert_sql=f"INSERT INTO {TEMP_TABLE} VALUES (%s)",
                        rows=[(1,), (2,)],
                    )
            return statements

        return loop.run_until_complete(_run())

    return _exercise_db
