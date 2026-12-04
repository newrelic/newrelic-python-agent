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

import hashlib
import logging
import os
import ssl
import sys
import threading
import time
from functools import cache

from newrelic.api.application import application_instance
from newrelic.api.transaction import record_custom_event
from newrelic.common.object_wrapper import wrap_function_wrapper
from newrelic.common.system_info import gethostname
from newrelic.core.config import global_settings

_logger = logging.getLogger(__name__)

CONNECTION_EVENT = "SSLConnectionDetails"
CERTIFICATE_EVENT = "SSLPeerCertificate"
WINDOW_SECONDS = 5.0
MAX_EVENTS_PER_WINDOW = 1000
MAX_STRING_LENGTH = 4096

_SIGNATURE_NAMES = {
    "1.2.840.113549.1.1.5": "sha1WithRSAEncryption",
    "1.2.840.113549.1.1.11": "sha256WithRSAEncryption",
    "1.2.840.113549.1.1.12": "sha384WithRSAEncryption",
    "1.2.840.113549.1.1.13": "sha512WithRSAEncryption",
    "1.2.840.113549.1.1.10": "rsassaPss",
    "1.2.840.10045.4.3.2": "ecdsa-with-SHA256",
    "1.2.840.10045.4.3.3": "ecdsa-with-SHA384",
    "1.2.840.10045.4.3.4": "ecdsa-with-SHA512",
    "1.3.101.112": "ED25519",
    "1.3.101.113": "ED448",
}

# OpenSSL names TLS 1.2 suites differently from IANA. TLS 1.3 names already match.
_IANA_CIPHER_NAMES = {
    "ECDHE-ECDSA-AES128-GCM-SHA256": "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",
    "ECDHE-ECDSA-AES256-GCM-SHA384": "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384",
    "ECDHE-RSA-AES128-GCM-SHA256": "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",
    "ECDHE-RSA-AES256-GCM-SHA384": "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384",
    "ECDHE-ECDSA-CHACHA20-POLY1305": "TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256",
    "ECDHE-RSA-CHACHA20-POLY1305": "TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256",
    "DHE-RSA-AES128-GCM-SHA256": "TLS_DHE_RSA_WITH_AES_128_GCM_SHA256",
    "DHE-RSA-AES256-GCM-SHA384": "TLS_DHE_RSA_WITH_AES_256_GCM_SHA384",
    "DHE-RSA-CHACHA20-POLY1305": "TLS_DHE_RSA_WITH_CHACHA20_POLY1305_SHA256",
    "AES128-GCM-SHA256": "TLS_RSA_WITH_AES_128_GCM_SHA256",
    "AES256-GCM-SHA384": "TLS_RSA_WITH_AES_256_GCM_SHA384",
    "ECDHE-ECDSA-AES128-SHA256": "TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA256",
    "ECDHE-ECDSA-AES256-SHA384": "TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA384",
    "ECDHE-RSA-AES128-SHA256": "TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA256",
    "ECDHE-RSA-AES256-SHA384": "TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA384",
    "DHE-RSA-AES128-SHA256": "TLS_DHE_RSA_WITH_AES_128_CBC_SHA256",
    "DHE-RSA-AES256-SHA256": "TLS_DHE_RSA_WITH_AES_256_CBC_SHA256",
    "AES128-SHA256": "TLS_RSA_WITH_AES_128_CBC_SHA256",
    "AES256-SHA256": "TLS_RSA_WITH_AES_256_CBC_SHA256",
    "ECDHE-ECDSA-AES128-SHA": "TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA",
    "ECDHE-ECDSA-AES256-SHA": "TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA",
    "ECDHE-RSA-AES128-SHA": "TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA",
    "ECDHE-RSA-AES256-SHA": "TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA",
    "DHE-RSA-AES128-SHA": "TLS_DHE_RSA_WITH_AES_128_CBC_SHA",
    "DHE-RSA-AES256-SHA": "TLS_DHE_RSA_WITH_AES_256_CBC_SHA",
    "AES128-SHA": "TLS_RSA_WITH_AES_128_CBC_SHA",
    "AES256-SHA": "TLS_RSA_WITH_AES_256_CBC_SHA",
    "ECDHE-RSA-DES-CBC3-SHA": "TLS_ECDHE_RSA_WITH_3DES_EDE_CBC_SHA",
    "DES-CBC3-SHA": "TLS_RSA_WITH_3DES_EDE_CBC_SHA",
}

_DN_SHORT_NAMES = {
    "commonName": "CN",
    "organizationName": "O",
    "organizationalUnitName": "OU",
    "countryName": "C",
    "stateOrProvinceName": "ST",
    "localityName": "L",
    "domainComponent": "DC",
    "emailAddress": "emailAddress",
}


@cache
def _cryptography_x509():
    try:
        from cryptography import x509
    except ImportError:
        return None
    return x509


def _escape_dn(value):
    value = "".join("\\" + c if c in ',+"\\<>;' else c for c in value)
    if value[:1] in ("#", " "):
        value = "\\" + value
    if value.endswith(" ") and not value.endswith("\\ "):
        value = value[:-1] + "\\ "
    return value


def _dn_text(rdns):
    return ",".join(
        "+".join(f"{_DN_SHORT_NAMES.get(key, key)}={_escape_dn(value)}" for key, value in rdn) for rdn in reversed(rdns)
    )


def _fields_from_stdlib_dict(info):
    return {
        "principalName": _dn_text(info["subject"]),
        "issuerName": _dn_text(info["issuer"]),
        "serialNumber": format(int(info["serialNumber"], 16), "x"),
        "expiresEpochMillis": int(ssl.cert_time_to_seconds(info["notAfter"]) * 1000),
    }


def _key_info(key):
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa

    if isinstance(key, rsa.RSAPublicKey):
        return "RSA", key.key_size
    if isinstance(key, ec.EllipticCurvePublicKey):
        return "EC", key.curve.key_size
    if isinstance(key, dsa.DSAPublicKey):
        return "DSA", key.key_size
    if isinstance(key, ed25519.Ed25519PublicKey):
        return "Ed25519", None
    if isinstance(key, ed448.Ed448PublicKey):
        return "Ed448", None
    return type(key).__name__, None


def _fields_from_der(x509, der):
    cert = x509.load_der_x509_certificate(der)
    signature_oid = cert.signature_algorithm_oid.dotted_string
    fields = {
        "principalName": cert.subject.rfc4514_string(),
        "issuerName": cert.issuer.rfc4514_string(),
        "serialNumber": format(cert.serial_number, "x"),
        "expiresEpochMillis": int(cert.not_valid_after_utc.timestamp() * 1000),
        "signatureAlgorithm": _SIGNATURE_NAMES.get(signature_oid, signature_oid),
    }
    key_algorithm, key_size = _key_info(cert.public_key())
    if key_algorithm is not None:
        fields["keyAlgorithm"] = key_algorithm
    if key_size is not None:
        fields["keySize"] = key_size
    return fields


def _peer(sslobj):
    host = getattr(sslobj, "server_hostname", None)
    try:
        address = sslobj.getpeername()
    except (AttributeError, OSError):
        return host, None
    if isinstance(address, tuple) and len(address) >= 2:
        return host or address[0], address[1]
    return host, None


def _der_chain(sslobj):
    if hasattr(sslobj, "get_unverified_chain"):
        return list(sslobj.get_unverified_chain() or [])
    der = sslobj.getpeercert(binary_form=True)
    return [der] if der else []


class _Inventory:
    def __init__(self, window=WINDOW_SECONDS, cap=MAX_EVENTS_PER_WINDOW):
        self.window = window
        self.cap = cap
        self.reset()

    def reset(self):
        self._lock = threading.Lock()
        self._pending = []
        self._seen = set()
        self._thread = None
        self._logged = False

    def _debug_once(self, message):
        if not self._logged:
            self._logged = True
            _logger.debug("%s", message, exc_info=sys.exc_info())

    def observe(self, sslobj):
        settings = global_settings()
        if settings.high_security or not settings.collect_custom_events or not settings.custom_insights_events.enabled:
            return

        cipher = sslobj.cipher()
        host, port = _peer(sslobj)
        if cipher is None or (host is None and port is None):
            return

        leaf = sslobj.getpeercert(binary_form=True)
        protocol = sslobj.version()
        key = (host, port, protocol, cipher[0], hashlib.sha256(leaf).digest() if leaf else None)

        with self._lock:
            if key in self._seen or len(self._pending) >= self.cap:
                return
            self._seen.add(key)

        x509 = _cryptography_x509()
        if x509 is not None:
            chain, stdlib_leaf = _der_chain(sslobj), None
        else:
            chain, stdlib_leaf = None, sslobj.getpeercert()

        entry = (host, port, protocol, cipher[0], chain, stdlib_leaf)
        with self._lock:
            self._pending.append(entry)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="NR-TLS-Inventory", daemon=True)
                self._thread.start()

    def _run(self):
        while True:
            time.sleep(self.window)
            with self._lock:
                if not self._pending:
                    self._thread = None
                    return
            self.flush()

    def flush(self):
        with self._lock:
            pending, self._pending = self._pending, []
            self._seen = set()
        if not pending:
            return

        try:
            self._emit(pending)
        except Exception:
            self._debug_once("TLS instrumentation failed to record events.")

    def _emit(self, pending):
        application = application_instance(activate=False)
        settings = application.settings if application is not None else None
        if (
            settings is None
            or settings.high_security
            or not settings.collect_custom_events
            or not settings.custom_insights_events.enabled
        ):
            return

        local = {"language": "python", "host": settings.process_host.display_name or gethostname()}
        if settings.entity_guid:
            local["entityGuid"] = settings.entity_guid

        now_ms = int(time.time() * 1000)
        x509 = _cryptography_x509()
        connections = certificates = 0

        for host, port, protocol, cipher, chain, stdlib_leaf in pending:
            peer = {}
            if host is not None:
                peer["peerHostName"] = host
            if port is not None:
                peer["peerPort"] = port

            try:
                if chain is not None:
                    parsed = [_fields_from_der(x509, der) for der in chain]
                else:
                    parsed = [_fields_from_stdlib_dict(stdlib_leaf)] if stdlib_leaf else []
            except Exception:
                self._debug_once("TLS instrumentation could not parse a peer certificate.")
                parsed = []

            connection = {**peer, "protocolVersion": protocol, "cipherSuite": _IANA_CIPHER_NAMES.get(cipher, cipher)}
            if parsed:
                connection["principalName"] = parsed[0]["principalName"]
            if connections < self.cap:
                connections += 1
                self._record(CONNECTION_EVENT, {**connection, **local}, application)

            for sequence, fields in enumerate(parsed):
                if certificates >= self.cap:
                    break
                certificates += 1
                event = {**peer, **fields, "sequence": sequence, **local}
                event["expirationInMillis"] = fields["expiresEpochMillis"] - now_ms
                self._record(CERTIFICATE_EVENT, event, application)

    def _record(self, event_type, attributes, application):
        attributes = {k: v[:MAX_STRING_LENGTH] if isinstance(v, str) else v for k, v in attributes.items()}
        try:
            record_custom_event(event_type, attributes, application=application)
        except Exception:
            self._debug_once("TLS instrumentation could not record an event.")


_inventory = None
_fork_handler_registered = False


def _reset_after_fork():
    if _inventory is not None:
        _inventory.reset()


def _wrap_do_handshake(wrapped, instance, args, kwargs):
    result = wrapped(*args, **kwargs)
    try:
        if not instance.server_side:
            _inventory.observe(instance)
    except Exception:
        _inventory._debug_once("TLS instrumentation skipped a handshake.")
    return result


def instrument_ssl(module):
    global _inventory, _fork_handler_registered

    if not global_settings().tls_instrumentation.enabled:
        return

    if _inventory is None:
        _inventory = _Inventory()
    if not _fork_handler_registered and hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=_reset_after_fork)
        _fork_handler_registered = True

    wrap_function_wrapper(module, "SSLSocket.do_handshake", _wrap_do_handshake)
    wrap_function_wrapper(module, "SSLObject.do_handshake", _wrap_do_handshake)
