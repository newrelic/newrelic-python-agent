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

import io
import logging
import multiprocessing
import os
import re
import threading
from pathlib import Path

import pytest

from newrelic.common import audit_log as audit_log_module
from newrelic.common.audit_log import (
    _audit_logger,
    _next_audit_log_id,
    audit_log_enabled,
    audit_log_entry,
    initialize_audit_logging,
)

WRITES = 15

# Larger than the I/O buffers, so an entry written in pieces would show up as
# interleaving between writers.
SIZE = 4 * io.DEFAULT_BUFFER_SIZE

ENTRY = re.compile(r"TIME: '[^']*'\n\nPID: \d+\n\nTAG: (?P<tag>\w)\n\nDATA: (?P<data>\w+)\n\n={78}\n\n")


@pytest.fixture
def fresh_audit_logger(monkeypatch):
    """Allow initialize_audit_logging to run again, then restore the logger."""
    handlers = list(_audit_logger.handlers)
    level = _audit_logger.level
    monkeypatch.setattr(audit_log_module, "_initialized", False)

    yield

    for handler in _audit_logger.handlers:
        if handler not in handlers:
            handler.close()
    _audit_logger.handlers = handlers
    _audit_logger.setLevel(level)


def _writer(path, tag):
    # A no-op in a forked child, which inherits the parent's handler.
    initialize_audit_logging(path)
    for _ in range(WRITES):
        audit_log_entry(audit_log_id=None, tag=tag, data=tag * SIZE)


def _assert_entries_intact(path, tags):
    contents = Path(path).read_text()

    position = 0
    count = 0
    for match in ENTRY.finditer(contents):
        assert match.start() == position, "Unexpected text between audit log entries"
        data = match.group("data")
        assert len(data) == SIZE, "Audit log entries interleaved"
        assert set(data) == {match.group("tag")}, "Audit log entries interleaved"
        position = match.end()
        count += 1

    assert position == len(contents), "Unexpected text after the last audit log entry"
    assert count == len(tags) * WRITES


def test_entry_format(audit_log):
    audit_log_entry(audit_log_id=7, url="'https://example.com'", data="{'a': 1}")

    assert re.fullmatch(
        rf"TIME: '\d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d'\n\n"
        rf"ID: 7\n\n"
        rf"PID: {os.getpid()}\n\n"
        rf"URL: 'https://example.com'\n\n"
        rf"DATA: {{'a': 1}}\n\n"
        rf"={{78}}\n\n",
        audit_log.getvalue(),
    )


def test_entry_without_id(audit_log):
    audit_log_entry(audit_log_id=None, status="200")

    assert "ID: " not in audit_log.getvalue().replace("PID: ", "")


def test_entry_allocates_id_by_default(audit_log):
    first = audit_log_entry(status="200")
    second = audit_log_entry(status="200")

    assert isinstance(first, int)
    assert isinstance(second, int)
    assert first != second
    assert re.findall(r"^ID: (\d+)$", audit_log.getvalue(), flags=re.MULTILINE) == [str(first), str(second)]


def test_entry_returns_explicit_id(audit_log):
    assert audit_log_entry(audit_log_id=7, status="200") == 7
    assert audit_log_entry(audit_log_id=None, status="200") is None


def test_audit_log_ids_are_unique_across_threads():
    ids = []

    def collect():
        ids.extend(_next_audit_log_id() for _ in range(1000))

    threads = [threading.Thread(target=collect) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(ids)) == 4000


def test_disabled_without_audit_log_file(fresh_audit_logger):
    initialize_audit_logging(None)

    assert not audit_log_enabled()


def test_disabled_when_audit_log_file_cannot_be_opened(fresh_audit_logger, tmp_path):
    initialize_audit_logging(str(tmp_path / "missing" / "audit.log"))

    assert not audit_log_enabled()


def test_initializes_after_call_without_audit_log_file(fresh_audit_logger, tmp_path):
    path = tmp_path / "audit.log"

    initialize_audit_logging(None)
    initialize_audit_logging(str(path))
    audit_log_entry(status="200")

    assert "STATUS: 200" in path.read_text()


def test_initializes_after_audit_log_file_cannot_be_opened(fresh_audit_logger, tmp_path):
    path = tmp_path / "audit.log"

    initialize_audit_logging(str(tmp_path / "missing" / "audit.log"))
    initialize_audit_logging(str(path))
    audit_log_entry(status="200")

    assert "STATUS: 200" in path.read_text()


def test_appends_to_existing_file(fresh_audit_logger, tmp_path):
    path = tmp_path / "audit.log"
    path.write_text("*\n")

    initialize_audit_logging(str(path))
    assert audit_log_enabled()
    audit_log_entry(status="200")

    contents = path.read_text()
    assert contents.startswith("*\nTIME: ")
    assert "STATUS: 200" in contents


def test_initializes_only_once(fresh_audit_logger, tmp_path):
    first = tmp_path / "first.log"
    second = tmp_path / "second.log"

    initialize_audit_logging(str(first))
    initialize_audit_logging(str(second))
    audit_log_entry(status="200")

    assert "STATUS: 200" in first.read_text()
    assert not second.exists()


def test_entries_not_written_to_agent_log(fresh_audit_logger, tmp_path):
    agent_logger = logging.getLogger("newrelic")
    agent_log = io.StringIO()
    handler = logging.StreamHandler(agent_log)
    level = agent_logger.level

    agent_logger.addHandler(handler)
    agent_logger.setLevel(logging.DEBUG)
    try:
        initialize_audit_logging(str(tmp_path / "audit.log"))
        audit_log_entry(data="audit-only-payload")
    finally:
        agent_logger.removeHandler(handler)
        agent_logger.setLevel(level)

    assert "audit-only-payload" not in agent_log.getvalue()
    assert "audit-only-payload" in (tmp_path / "audit.log").read_text()


def test_entries_written_with_agent_log_level_above_info(fresh_audit_logger, tmp_path):
    agent_logger = logging.getLogger("newrelic")
    level = agent_logger.level

    agent_logger.setLevel(logging.ERROR)
    try:
        initialize_audit_logging(str(tmp_path / "audit.log"))
        audit_log_entry(data="payload")
    finally:
        agent_logger.setLevel(level)

    assert "DATA: payload" in (tmp_path / "audit.log").read_text()


def test_threads_do_not_interleave(fresh_audit_logger, tmp_path):
    path = str(tmp_path / "audit.log")
    initialize_audit_logging(path)

    tags = "abcd"
    threads = [threading.Thread(target=_writer, args=(path, tag)) for tag in tags]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    _assert_entries_intact(path, tags)


@pytest.mark.parametrize("start_method", ("fork", "spawn"))
def test_processes_do_not_interleave(fresh_audit_logger, tmp_path, start_method):
    if start_method not in multiprocessing.get_all_start_methods():
        pytest.skip(f"{start_method} start method is unavailable")

    path = str(tmp_path / "audit.log")
    # Forked children share this handler's file; spawned children open their own.
    initialize_audit_logging(path)

    tags = "xyz"
    context = multiprocessing.get_context(start_method)
    procs = [context.Process(target=_writer, args=(path, tag)) for tag in tags]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
        assert p.exitcode == 0

    _assert_entries_intact(path, tags)
