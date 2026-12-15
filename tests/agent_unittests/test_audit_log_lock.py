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
import os
import threading
import time
from pathlib import Path

import pytest

from newrelic.common import audit_log_lock as audit_log_lock_module
from newrelic.common.audit_log_lock import audit_log_lock

LINES = 20
WRITES = 15


def _writer(path, tag):
    for _ in range(WRITES):
        with Path(path).open("a") as fp, audit_log_lock(fp):
            for n in range(LINES):
                fp.write(f"{tag}-{n}\n")
                fp.flush()
                time.sleep(0.0001)


def _assert_blocks_contiguous(path):
    lines = Path(path).open().read().splitlines()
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
    with Path.open(tmp_path / "audit.log", "a") as fp:
        with pytest.raises(RuntimeError), audit_log_lock(fp):
            raise RuntimeError
        # Re-acquiring would deadlock (from another thread) if not released
        done = []

        def _reacquire():
            # Exit the lock so it is not left held by this thread after it ends.
            with audit_log_lock(fp):
                done.append(1)

        t = threading.Thread(target=_reacquire)
        t.start()
        t.join(timeout=5)
        assert done


def test_windows_lock_and_unlock_use_same_region(tmp_path, monkeypatch):
    # msvcrt.locking() acts on the bytes at the descriptor's current position,
    # so the unlock must target the same region the lock did even though
    # writing moved the position in between.
    calls = []

    class FakeMsvcrt:
        LK_LOCK = 1
        LK_UNLCK = 0

        @staticmethod
        def locking(fd, mode, nbytes):
            calls.append((mode, os.lseek(fd, 0, os.SEEK_CUR), nbytes))

    monkeypatch.setattr(audit_log_lock_module, "fcntl", None)
    monkeypatch.setattr(audit_log_lock_module, "msvcrt", FakeMsvcrt)

    with Path.open(tmp_path / "audit.log", "a") as fp:
        with audit_log_lock(fp):
            fp.write("some entry\n")
            fp.flush()
            position_before_unlock = os.lseek(fp.fileno(), 0, os.SEEK_CUR)

    assert [c[0] for c in calls] == [FakeMsvcrt.LK_LOCK, FakeMsvcrt.LK_UNLCK]
    assert calls[0][1:] == calls[1][1:]
    # The caller's file position is left where it was.
    assert position_before_unlock > 0
