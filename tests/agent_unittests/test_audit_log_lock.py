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

import multiprocessing
import threading
import time

import pytest

from newrelic.common.audit_log_lock import audit_log_lock

LINES = 20
WRITES = 15


def _writer(path, tag):
    for _ in range(WRITES):
        with open(path, "a") as fp, audit_log_lock(fp):
            for n in range(LINES):
                fp.write(f"{tag}-{n}\n")
                fp.flush()
                time.sleep(0.0001)


def _assert_blocks_contiguous(path):
    lines = open(path).read().splitlines()
    assert len(lines) % LINES == 0
    for i in range(0, len(lines), LINES):
        block = lines[i : i + LINES]
        tag = block[0].rsplit("-", 1)[0]
        assert block == [f"{tag}-{n}" for n in range(LINES)]


def test_threads_do_not_interleave(tmp_path):
    path = str(tmp_path / "audit.log")
    threads = [threading.Thread(target=_writer, args=(path, f"t{i}")) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _assert_blocks_contiguous(path)


def test_processes_do_not_interleave(tmp_path):
    path = str(tmp_path / "audit.log")
    procs = [multiprocessing.Process(target=_writer, args=(path, f"p{i}")) for i in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    _assert_blocks_contiguous(path)


def test_lock_released_on_exception(tmp_path):
    with open(tmp_path / "audit.log", "a") as fp:
        with pytest.raises(RuntimeError), audit_log_lock(fp):
            raise RuntimeError
        # Re-acquiring would deadlock (from another thread) if not released
        done = []
        t = threading.Thread(target=lambda: [audit_log_lock(fp).__enter__(), done.append(1)])
        t.start()
        t.join(timeout=5)
        assert done
