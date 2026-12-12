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

"""Serializes writes to the audit log across threads and processes."""

import contextlib
import logging
import os
import threading

try:
    # Linux/Mac OS
    import fcntl
except ImportError:
    fcntl = None

try:
    # Windows
    import msvcrt
except ImportError:
    msvcrt = None

_logger = logging.getLogger(__name__)

# Flock locks are per open file description, so they do not serialize threads
# that share a single file object.  This lock covers the in-process case.
_thread_lock = threading.RLock()


def _msvcrt_locking(file_descriptor, mode):
    # msvcrt.locking() acts on the bytes starting at the descriptor's current
    # position.  The position moves as the entry is written, so lock and unlock
    # must both be pinned to the same region (the first byte) or the unlock
    # would target a different region and leave the lock held.
    position = os.lseek(file_descriptor, 0, os.SEEK_CUR)
    os.lseek(file_descriptor, 0, os.SEEK_SET)
    try:
        msvcrt.locking(file_descriptor, mode, 1)
    finally:
        os.lseek(file_descriptor, position, os.SEEK_SET)


def _os_lock(file_descriptor):
    if fcntl:
        fcntl.flock(file_descriptor, fcntl.LOCK_EX)
    elif msvcrt:
        _msvcrt_locking(file_descriptor, msvcrt.LK_LOCK)


def _os_unlock(file_descriptor):
    if fcntl:
        fcntl.flock(file_descriptor, fcntl.LOCK_UN)
    elif msvcrt:
        _msvcrt_locking(file_descriptor, msvcrt.LK_UNLCK)


@contextlib.contextmanager
def audit_log_lock(file_object):
    """Hold an exclusive lock on the audit log file for the duration of a write.

    The file is flushed before the lock is released so a complete entry is
    written while still exclusive. If the OS lock is unavailable, only
    in-process locking is applied.
    """
    with _thread_lock:
        file_descriptor = None
        try:
            file_descriptor = file_object.fileno()
            _os_lock(file_descriptor)
        except (OSError, ValueError, AttributeError):
            _logger.debug("Unable to acquire OS lock on audit log file.", exc_info=True)
            file_descriptor = None

        try:
            yield
        finally:
            try:
                file_object.flush()
            finally:
                if file_descriptor is not None:
                    try:
                        _os_unlock(file_descriptor)
                    except OSError:
                        _logger.debug("Unable to release OS lock on audit log file.", exc_info=True)
