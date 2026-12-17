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

from newrelic.api.database_trace import (
    DatabaseTrace,
    prepend_sql_metadata_comments,
    register_database_client,
    strip_sql_metadata_comments,
)
from newrelic.api.datastore_trace import DatastoreTrace
from newrelic.common.object_wrapper import ObjectProxy, wrap_function_wrapper


class PostgresApi:
    @staticmethod
    def _instance_info(addr, connected_fut, con_params, *args, **kwargs):
        if isinstance(addr, str):
            host = "localhost"
            port = addr
        else:
            host, port = addr

        return (host, str(port), getattr(con_params, "database", None))

    @classmethod
    def instance_info(cls, args, kwargs):
        return cls._instance_info(*args, **kwargs)


register_database_client(
    PostgresApi, "Postgres", quoting_style="single+dollar", instance_info=PostgresApi.instance_info
)


class ProtocolProxy(ObjectProxy):
    async def bind_execute(self, state, *args, **kwargs):
        with DatabaseTrace(
            strip_sql_metadata_comments(state.query),
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.bind_execute,
        ):
            return await self.__wrapped__.bind_execute(state, *args, **kwargs)

    async def bind_execute_many(self, state, *args, **kwargs):
        with DatabaseTrace(
            strip_sql_metadata_comments(state.query),
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.bind_execute_many,
        ):
            return await self.__wrapped__.bind_execute_many(state, *args, **kwargs)

    async def bind(self, state, *args, **kwargs):
        with DatabaseTrace(
            strip_sql_metadata_comments(state.query),
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.bind,
        ):
            return await self.__wrapped__.bind(state, *args, **kwargs)

    async def execute(self, state, *args, **kwargs):
        with DatabaseTrace(
            strip_sql_metadata_comments(state.query),
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.execute,
        ):
            return await self.__wrapped__.execute(state, *args, **kwargs)

    async def query(self, query, *args, **kwargs):
        with DatabaseTrace(
            query,
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.query,
        ) as trace:
            return await self.__wrapped__.query(
                prepend_sql_metadata_comments(query, application=getattr(trace, "application", None)), *args, **kwargs
            )

    async def prepare(self, stmt_name, query, *args, **kwargs):
        with DatabaseTrace(
            f"PREPARE {stmt_name} FROM '{query}'",
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.prepare,
        ) as trace:
            return await self.__wrapped__.prepare(
                stmt_name,
                prepend_sql_metadata_comments(query, application=getattr(trace, "application", None)),
                *args,
                **kwargs,
            )

    async def copy_in(self, copy_stmt, *args, **kwargs):
        with DatabaseTrace(
            copy_stmt,
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.copy_in,
        ):
            return await self.__wrapped__.copy_in(copy_stmt, *args, **kwargs)

    async def copy_out(self, copy_stmt, *args, **kwargs):
        with DatabaseTrace(
            copy_stmt,
            dbapi2_module=PostgresApi,
            connect_params=getattr(self, "_nr_connect_params", None),
            source=self.__wrapped__.copy_out,
        ):
            return await self.__wrapped__.copy_out(copy_stmt, *args, **kwargs)


def proxy_protocol(wrapped, instance, args, kwargs):
    proxy = ProtocolProxy(wrapped(*args, **kwargs))
    proxy._nr_connect_params = (args, kwargs)
    return proxy


def wrap_connect(wrapped, instance, args, kwargs):
    host = port = database_name = None
    if "addr" in kwargs:
        host, port, database_name = PostgresApi._instance_info(kwargs["addr"], None, kwargs.get("params"))

    with DatastoreTrace(
        PostgresApi._nr_database_product, None, "connect", host=host, port_path_or_id=port, database_name=database_name
    ):
        return wrapped(*args, **kwargs)


def instrument_asyncpg_protocol(module):
    wrap_function_wrapper(module, "Protocol", proxy_protocol)


def instrument_asyncpg_connect_utils(module):
    wrap_function_wrapper(module, "_connect_addr", wrap_connect)
