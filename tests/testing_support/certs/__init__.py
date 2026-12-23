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

import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from newrelic.common.object_wrapper import function_wrapper

_CERT_PATH = Path(__file__).parent / "cert.pem"


def where():
    """Return the path to the testing cert, generating it first if needed (like certifi.where())."""
    _generate_testing_cert()
    return _CERT_PATH


@pytest.fixture(scope="session", autouse=True)
def patch_default_https_context():
    # Patch default SSL contexts to include the testing certificate
    @function_wrapper
    def wrap_create_default_https_context(wrapped, instance, args, kwargs):
        context = wrapped(*args, **kwargs)
        context.load_verify_locations(cafile=where())
        return context

    original = ssl._create_default_https_context
    wrapped = wrap_create_default_https_context(original)
    ssl._create_default_https_context = wrapped
    yield
    ssl._create_default_https_context = original


def _generate_testing_cert():
    openssl = shutil.which("openssl")

    if not openssl:
        raise RuntimeError("openssl is required to generate the testing certificate.")

    if _CERT_PATH.exists():
        # Reuse the existing cert if it's still valid.
        checked = subprocess.run(
            [openssl, "x509", "-checkend", "3600", "-noout", "-in", str(_CERT_PATH)], capture_output=True, check=False
        )
        if checked.returncode == 0:
            return

    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(_CERT_PATH), "-out", str(_CERT_PATH),
            "-subj", "/CN=localhost", "-days", "7",
            "-addext", "subjectAltName = DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
