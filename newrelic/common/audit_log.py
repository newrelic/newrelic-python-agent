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

"""Audit log of agent requests to New Relic and their responses.

Each entry is one log record, so one write: the handler lock prevents
interleaving across threads, and an atomic append across processes (``O_APPEND``
on POSIX, an append-only handle on Windows). The logger is under ``newrelic``,
which agent log forwarding instrumentation skips.
"""

import itertools
import logging
import os
import threading
import time

from newrelic.common.log_file import _NewRelicLogFileHandler

_logger = logging.getLogger(__name__)

_audit_logger = logging.getLogger("newrelic.audit_log")
_audit_logger.addHandler(logging.NullHandler())

# Keep entries out of the agent log.
_audit_logger.propagate = False

# Entries log at INFO, so audit_log_enabled() is False until a file is attached.
_audit_logger.setLevel(logging.WARNING)

_lock = threading.Lock()
_initialized = False

_audit_log_ids = itertools.count(1)
_audit_log_id_lock = threading.Lock()

_SEPARATOR = 78 * "="


def _initialize_file_logging(audit_log_file):
    handler = _NewRelicLogFileHandler(audit_log_file)
    handler.setFormatter(logging.Formatter("%(message)s"))

    _audit_logger.addHandler(handler)
    _audit_logger.setLevel(logging.INFO)

    _logger.debug('Audit log file "%s".', audit_log_file)


def initialize_audit_logging(audit_log_file):
    global _initialized

    with _lock:
        if _initialized or not audit_log_file:
            return

        try:
            _initialize_file_logging(audit_log_file)
        except Exception:
            _logger.exception("Audit logging disabled as unable to create audit log file %r.", audit_log_file)
            return

        _initialized = True


def audit_log_enabled():
    return _audit_logger.isEnabledFor(logging.INFO)


def _next_audit_log_id():
    """Return a process-wide ID pairing a request entry with its response entry."""
    with _audit_log_id_lock:
        return next(_audit_log_ids)


# Default audit_log_id: allocate a new one.
_AUTOMATIC = object()


def audit_log_entry(*, audit_log_id=_AUTOMATIC, **fields):
    """Write an entry: TIME, ID, PID, then each field as ``NAME: text`` in call order.

    ``audit_log_id`` defaults to a new ID; ``None`` omits the line. Returns the ID
    used, for pairing a response with its request.
    """
    if audit_log_id is _AUTOMATIC:
        audit_log_id = _next_audit_log_id()

    sections = [f"TIME: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())!r}"]
    if audit_log_id is not None:
        sections.append(f"ID: {audit_log_id!r}")
    sections.append(f"PID: {os.getpid()!r}")
    sections.extend(f"{name.upper()}: {text}" for name, text in fields.items())
    sections.append(_SEPARATOR)

    # The handler's terminator ends the final blank line.
    _audit_logger.info("%s\n", "\n\n".join(sections))
    return audit_log_id
