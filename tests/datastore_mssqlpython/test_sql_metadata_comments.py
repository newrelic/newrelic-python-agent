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
from datastore_mysql._test_sql_metadata_comments import *  # noqa: F403
from datastore_mysql._test_sql_metadata_comments import METHODS, TEMP_TABLE, record_sql, run_statement


@pytest.fixture(params=METHODS)
def exercise_db(request, connection_string):
    import mssql_python

    def _exercise_db():
        connection = mssql_python.connect(connection_string)
        try:
            cursor = connection.cursor()
            # Session-scoped temp table.
            cursor.execute(f"CREATE TABLE #{TEMP_TABLE} (a INT)")
            statements = record_sql(cursor)
            run_statement(
                cursor,
                request.param,
                param_sql="SELECT %(a)s",
                param={"a": 1},
                insert_sql=f"INSERT INTO #{TEMP_TABLE} VALUES (%(a)s)",
                rows=[{"a": 1}, {"a": 2}],
            )
        finally:
            connection.close()
        return statements

    return _exercise_db
