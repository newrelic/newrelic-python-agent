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

"""Audit log of the requests the agent sends to New Relic and their responses.

Entries are written through a dedicated stdlib logger, one log record per
entry, so the file handler writes each entry with a single write call. The
handler lock keeps threads from interleaving entries, and the file being
opened in append mode keeps processes from interleaving them.

The logger is named under the ``newrelic`` namespace, which the agent's
logging instrumentation skips, so entries are never forwarded as log events.
"""

import itertools
import logging
import os
import threading
import time

_logger = logging.getLogger(__name__)

_audit_logger = logging.getLogger("newrelic.audit_log")
_audit_logger.addHandler(logging.NullHandler())

# Entries must not reach the agent log file through the parent logger.
_audit_logger.propagate = False

# Entries are logged at INFO. Until an audit log file is attached, the logger
# sits above that level so callers can skip building entries.
_audit_logger.setLevel(logging.WARNING)

_lock = threading.Lock()
_initialized = False

_audit_log_ids = itertools.count(1)
_audit_log_id_lock = threading.Lock()

_SEPARATOR = 78 * "="


def _initialize_file_logging(audit_log_file):
    handler = logging.FileHandler(audit_log_file)
    handler.setFormatter(logging.Formatter("%(message)s"))

    _audit_logger.addHandler(handler)
    _audit_logger.setLevel(logging.INFO)

    _logger.debug('Audit log file "%s".', audit_log_file)


def initialize_audit_logging(audit_log_file):
    global _initialized

    with _lock:
        if _initialized:
            return

        if audit_log_file:
            try:
                _initialize_file_logging(audit_log_file)
            except Exception:
                _logger.exception("Audit logging disabled as unable to create audit log file %r.", audit_log_file)

        _initialized = True


def audit_log_enabled():
    return _audit_logger.isEnabledFor(logging.INFO)


def _next_audit_log_id():
    """Return a process-wide ID pairing a request entry with its response entry."""
    with _audit_log_id_lock:
        return next(_audit_log_ids)


# Default for audit_log_entry's audit_log_id, requesting a newly allocated ID.
_AUTOMATIC = object()


def audit_log_entry(*, audit_log_id=_AUTOMATIC, **fields):
    """Write one entry: the time, ID, and PID, then each field in the order given.

    Each keyword argument is a field, labelled with its name in upper case.
    Each section is followed by a blank line, and the entry ends with a
    separator line.

    By default the entry gets a newly allocated ID. To pair a response entry
    with its request entry, pass the ID returned when writing the request. An
    ID of ``None`` omits the ID line.

    Returns the ID written, or ``None`` if the entry has no ID.
    """
    if audit_log_id is _AUTOMATIC:
        audit_log_id = _next_audit_log_id()

    sections = [f"TIME: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())!r}"]
    if audit_log_id is not None:
        sections.append(f"ID: {audit_log_id!r}")
    sections.append(f"PID: {os.getpid()!r}")
    sections.extend(f"{name.upper()}: {text}" for name, text in fields.items())
    sections.append(_SEPARATOR)

    # The handler's terminator supplies the newline ending the final blank line.
    _audit_logger.info("%s\n", "\n\n".join(sections))
    return audit_log_id
