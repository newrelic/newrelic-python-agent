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

"""This module sets up use of the Python logging module by the agent. As
we don't want to rely exclusively on the user having configured the
logging module themselves to capture any logged output we attach our own
log file when enabled from agent configuration. We also provide ability
to fallback to using stdout or stderr.

"""

import logging
import os
import sys
import threading
import warnings

_lock = threading.Lock()


class _NullHandler(logging.Handler):
    def emit(self, record):
        pass


_agent_logger = logging.getLogger("newrelic")
_agent_logger.addHandler(_NullHandler())
_agent_logger.propagate = False

_LOG_FORMAT = "%(asctime)s (%(process)d/%(threadName)s) %(name)s %(levelname)s - %(message)s"

_initialized = False


def _initialize_stdout_logging(log_level):
    handler = logging.StreamHandler(sys.stdout)

    formatter = logging.Formatter(_LOG_FORMAT)
    handler.setFormatter(formatter)

    _agent_logger.addHandler(handler)
    _agent_logger.setLevel(log_level)

    _agent_logger.debug("Initializing Python agent stdout logging.")


def _initialize_stderr_logging(log_level):
    handler = logging.StreamHandler(sys.stderr)

    formatter = logging.Formatter(_LOG_FORMAT)
    handler.setFormatter(formatter)

    _agent_logger.addHandler(handler)
    _agent_logger.setLevel(log_level)

    _agent_logger.debug("Initializing Python agent stderr logging.")


def _initialize_file_logging(log_file, log_level):
    handler = _NewRelicLogFileHandler(log_file)

    formatter = logging.Formatter(_LOG_FORMAT)
    handler.setFormatter(formatter)

    _agent_logger.addHandler(handler)
    _agent_logger.setLevel(log_level)

    _agent_logger.debug("Initializing Python agent logging.")
    _agent_logger.debug('Log file "%s".', log_file)


def initialize_logging(log_file, log_level):
    global _initialized

    if _initialized:
        return

    _lock.acquire()

    try:
        if log_file == "stdout":
            _initialize_stdout_logging(log_level)

        elif log_file == "stderr":
            _initialize_stderr_logging(log_level)

        elif log_file:
            try:
                _initialize_file_logging(log_file, log_level)

            except Exception:
                _initialize_stderr_logging(log_level)

                _agent_logger.exception("Falling back to stderr logging as unable to create log file %r.", log_file)

        _initialized = True

    finally:
        _lock.release()


# This is to filter out the overly verbose log messages at INFO level
# made by the urllib3 module.


class Urllib3ConnectionFilter(logging.Filter):
    def filter(self, record):
        return False


_urllib3_logger = logging.getLogger("newrelic.packages.urllib3.connectionpool")
_urllib3_logger.addFilter(Urllib3ConnectionFilter())

# Also ignore any urllib3 warning messages
warnings.filterwarnings("ignore", module=r"newrelic\.packages\.urllib3")


_NewRelicLogFileHandler = logging.FileHandler

if sys.platform == "win32":
    # Configure atomic file appending on Windows
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        # The CRT emulates O_APPEND as seek-then-write, which races across processes.
        # A handle with FILE_APPEND_DATA but not FILE_WRITE_DATA makes the OS append
        # each write atomically.
        _FILE_APPEND_DATA = 0x0004
        _FILE_SHARE_ALL = 0x0001 | 0x0002 | 0x0004  # READ | WRITE | DELETE
        _OPEN_ALWAYS = 4
        _FILE_ATTRIBUTE_NORMAL = 0x80
        _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

        # Private instance, so setting argtypes doesn't affect ctypes.windll.kernel32.
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _kernel32.CreateFileW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        _kernel32.CreateFileW.restype = wintypes.HANDLE
        _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        _kernel32.CloseHandle.restype = wintypes.BOOL

        def _append_opener(path, flags):
            handle = _kernel32.CreateFileW(
                path, _FILE_APPEND_DATA, _FILE_SHARE_ALL, None, _OPEN_ALWAYS, _FILE_ATTRIBUTE_NORMAL, None
            )
            if handle == _INVALID_HANDLE_VALUE:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                # Binary mode stops the CRT from expanding "\n" to "\r\n" a second time.
                return msvcrt.open_osfhandle(handle, os.O_BINARY)
            except Exception:
                _kernel32.CloseHandle(handle)
                raise

        class _WindowsAppendFileHandler(logging.FileHandler):
            def _open(self):
                return open(
                    self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, opener=_append_opener
                )

        _NewRelicLogFileHandler = _WindowsAppendFileHandler
    except Exception:
        pass
