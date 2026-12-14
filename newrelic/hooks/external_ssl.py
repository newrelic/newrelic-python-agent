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

"""Inventory of the TLS that client connections negotiate, enabled with tls_instrumentation.enabled.

Records SSLConnectionDetails and SSLPeerCertificate custom events. Each distinct connection is
recorded once per hour, up to 100 events of each type per hour. keyAlgorithm, keySize and
signatureAlgorithm need the optional cryptography package. Without it only the leaf certificate
details that the standard library exposes are recorded, and a connection that does not verify the
peer (CERT_NONE) records no certificate events. The key exchange group is recorded only where the
ssl module can report it (Python 3.15 and later).
"""

import hashlib
import logging
import os
import ssl
import sys
import threading
import time
from functools import cache

from newrelic.api.application import application_instance
from newrelic.common.agent_http import AGENT_SSL_CONTEXTS
from newrelic.common.object_wrapper import wrap_function_wrapper
from newrelic.common.system_info import gethostname
from newrelic.core.config import global_settings

_logger = logging.getLogger(__name__)

CONNECTION_EVENT = "SSLConnectionDetails"
CERTIFICATE_EVENT = "SSLPeerCertificate"
DEDUP_SECONDS = 3600.0
MAX_EVENTS_PER_HOUR = 100
# Certificate names longer than the default 255 character attribute limit would be cut into wrong data.
MAX_ATTRIBUTE_LENGTH = 4095
FLUSH_DELAY_SECONDS = 1.0
MAX_RETRY_DELAY_SECONDS = 60.0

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

# IANA TLS Supported Groups names, keyed by every runtime spelling in lowercase.
_GROUP_NAMES = {
    **{name.lower(): name for name in ("secp256r1", "secp384r1", "secp521r1", "x25519", "x448")},
    **{name.lower(): name for name in ("X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024")},
    "prime256v1": "secp256r1",
    "p-256": "secp256r1",
    "p-384": "secp384r1",
    "p-521": "secp521r1",
}

_JURISDICTION_C = "1.3.6.1.4.1.311.60.2.1.3"
_JURISDICTION_ST = "1.3.6.1.4.1.311.60.2.1.2"
_JURISDICTION_L = "1.3.6.1.4.1.311.60.2.1.1"

_DN_NAMES = {
    "commonName": "CN",
    "localityName": "L",
    "stateOrProvinceName": "ST",
    "organizationName": "O",
    "organizationalUnitName": "OU",
    "countryName": "C",
    "streetAddress": "STREET",
    "domainComponent": "DC",
    "userId": "UID",
    "emailAddress": "emailAddress",
    "serialNumber": "serialNumber",
    "jurisdictionCountryName": "jurisdictionC",
    "jurisdictionStateOrProvinceName": "jurisdictionST",
    "jurisdictionLocalityName": "jurisdictionL",
    "businessCategory": "businessCategory",
    "postalCode": "postalCode",
    _JURISDICTION_C: "jurisdictionC",
    _JURISDICTION_ST: "jurisdictionST",
    _JURISDICTION_L: "jurisdictionL",
}


@cache
def _dn_overrides(x509):
    oid = x509.ObjectIdentifier
    return {
        oid("1.2.840.113549.1.9.1"): "emailAddress",
        oid("2.5.4.5"): "serialNumber",
        oid(_JURISDICTION_C): "jurisdictionC",
        oid(_JURISDICTION_ST): "jurisdictionST",
        oid(_JURISDICTION_L): "jurisdictionL",
        oid("2.5.4.15"): "businessCategory",
        oid("2.5.4.17"): "postalCode",
    }


_x509 = None
_x509_checked = False


def _cryptography_x509():
    """Import cryptography on first use. It can be installed yet fail to import, for example on an ABI mismatch."""
    global _x509, _x509_checked
    if not _x509_checked:
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa  # noqa: F401

            _x509 = x509
        except Exception:
            _logger.debug(
                "TLS instrumentation could not import cryptography, using the standard library.", exc_info=True
            )
        _x509_checked = True
    return _x509


def _escape_dn(value):
    value = "".join("\\" + c if c in ',+"\\<>;' else c for c in value).replace("\x00", "\\00")
    if value[:1] in ("#", " "):
        value = "\\" + value
    if value.endswith(" ") and not value.endswith("\\ "):
        value = value[:-1] + "\\ "
    return value


@cache
def _dn_attribute(name):
    short_name = _DN_NAMES.get(name)
    if short_name is not None:
        return short_name
    # The stdlib reports OpenSSL long names such as givenName, which cryptography writes as dotted OIDs.
    try:
        return ssl._ASN1Object.fromname(name).oid
    except Exception:
        return name


def _dn_text(rdns):
    return ",".join(
        "+".join(f"{_dn_attribute(key)}={_escape_dn(value)}" for key, value in rdn) for rdn in reversed(rdns)
    )


def _fields_from_stdlib_dict(info):
    return {
        "principalName": _dn_text(info["subject"]),
        "issuerName": _dn_text(info["issuer"]),
        "serialNumber": format(int(info["serialNumber"], 16), "x"),
        "expiresEpochMillis": int(ssl.cert_time_to_seconds(info["notAfter"]) * 1000),
    }


def _key_info(key):
    from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa

    if isinstance(key, rsa.RSAPublicKey):
        return "RSA", key.key_size
    if isinstance(key, ec.EllipticCurvePublicKey):
        return "EC", key.curve.key_size
    if isinstance(key, ed25519.Ed25519PublicKey):
        return "Ed25519", None
    if isinstance(key, ed448.Ed448PublicKey):
        return "Ed448", None
    # Naming the dsa module's class warns on cryptography 51 and later, where DSA is deprecated.
    name = type(key).__name__
    return ("DSA" if name == "DSAPublicKey" else name), None


def _fields_from_der(x509, der):
    cert = x509.load_der_x509_certificate(der)
    overrides = _dn_overrides(x509)
    signature_oid = cert.signature_algorithm_oid.dotted_string
    fields = {
        "principalName": cert.subject.rfc4514_string(attr_name_overrides=overrides),
        "issuerName": cert.issuer.rfc4514_string(attr_name_overrides=overrides),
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


def _key_exchange_group(sslobj):
    group = getattr(sslobj, "group", None)
    if group is None:
        return None
    try:
        name = group()
    except Exception:
        return None
    return _GROUP_NAMES.get(name.lower()) if isinstance(name, str) else None


def _der_chain(sslobj, leaf):
    getter = getattr(getattr(sslobj, "_sslobj", None), "get_unverified_chain", None)
    if getter is not None:
        try:
            return [cert.public_bytes(ssl._ssl.ENCODING_DER) for cert in getter() or []]
        except Exception:
            pass
    return [leaf] if leaf else []


def _compute_agent_hosts():
    # Fallback for agent connections made without a context the agent built, which happens when ca_bundle_path fails to load.
    hosts = set()
    settings = global_settings()
    for value in (settings.host, settings.otlp_host, settings.infinite_tracing.trace_observer_host):
        if value:
            hosts.add(str(value).lower())

    try:
        application = application_instance(activate=False)
        session = application._agent.application(application.name)._active_session
        for protocol in (session._protocol, session._otlp_protocol):
            host = getattr(getattr(protocol, "client", None), "_host", None)
            if host:
                hosts.add(str(host).lower())
    except Exception:
        pass
    return hosts


_AGENT_HOSTS_TTL = 60.0
_agent_hosts_cache = (0.0, frozenset())


def _agent_hosts():
    global _agent_hosts_cache
    expires, hosts = _agent_hosts_cache
    now = time.monotonic()
    if now >= expires:
        hosts = frozenset(_compute_agent_hosts())
        _agent_hosts_cache = (now + _AGENT_HOSTS_TTL, hosts)
    return hosts


class _Inventory:
    def __init__(self, cap=MAX_EVENTS_PER_HOUR, delay=FLUSH_DELAY_SECONDS):
        self.cap = cap
        self.delay = delay
        self.clock = time.monotonic
        self.reset()

    def reset(self):
        # A forked child may inherit the lock held by a thread that no longer exists, so never reuse it.
        self._lock = threading.Lock()
        self._pending = []
        self._seen = {}
        self._counts = {}
        self._hour_start = self.clock()
        self._thread = None
        self._logged = False
        # Set last, so another thread in a forked child can't see the new pid while the inherited lock is current.
        self._pid = os.getpid()

    def _check_fork(self):
        # uWSGI forks without running os.register_at_fork handlers, so detect a fork by pid like core/agent.py.
        if os.getpid() != self._pid:
            self.reset()

    def _debug_once(self, message):
        if not self._logged:
            self._logged = True
            _logger.debug("%s", message, exc_info=sys.exc_info())

    def _roll_hour(self, now):
        if now - self._hour_start >= DEDUP_SECONDS:
            self._hour_start = now
            self._counts = {}
            self._seen = {key: seen for key, seen in self._seen.items() if now - seen < DEDUP_SECONDS}

    def _admit(self, event_type, key=None):
        with self._lock:
            now = self.clock()
            self._roll_hour(now)
            if key is not None:
                seen = self._seen.get(key)
                if seen is not None and now - seen < DEDUP_SECONDS:
                    return False
            if self._counts.get(event_type, 0) >= self.cap:
                return False
            self._counts[event_type] = self._counts.get(event_type, 0) + 1
            if key is not None:
                self._seen[key] = now
            return True

    def _exhausted(self):
        with self._lock:
            self._roll_hour(self.clock())
            return all(self._counts.get(kind, 0) >= self.cap for kind in (CONNECTION_EVENT, CERTIFICATE_EVENT))

    def observe(self, sslobj):
        settings = global_settings()
        if settings.high_security or not settings.collect_custom_events or not settings.custom_insights_events.enabled:
            return

        self._check_fork()
        if self._exhausted():
            return

        if getattr(sslobj, "context", None) in AGENT_SSL_CONTEXTS:
            return

        cipher = sslobj.cipher()
        host, port = _peer(sslobj)
        if cipher is None or (host is None and port is None):
            return
        if host is not None and host.lower() in _agent_hosts():
            return

        leaf = sslobj.getpeercert(binary_form=True)
        protocol = sslobj.version()
        key = (host, port, protocol, cipher[0], hashlib.sha256(leaf).digest() if leaf else None)
        if not self._admit(CONNECTION_EVENT, key):
            return

        # Import cryptography later, on the flush thread. If it can't be imported the standard library details are used.
        entry = (
            host,
            port,
            protocol,
            cipher[0],
            _der_chain(sslobj, leaf),
            sslobj.getpeercert(),
            _key_exchange_group(sslobj),
        )
        with self._lock:
            if len(self._pending) < self.cap:
                self._pending.append(entry)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="NR-TLS-Inventory", daemon=True)
                self._thread.start()

    def _run(self):
        try:
            wait = self.delay
            while True:
                time.sleep(wait)
                handed_over = self.flush()
                with self._lock:
                    if not self._pending:
                        self._thread = None
                        return
                wait = self.delay if handed_over else min(wait * 2, MAX_RETRY_DELAY_SECONDS)
        except Exception:
            self._debug_once("TLS instrumentation flush thread stopped.")
        finally:
            # Unregister after a failure so the next handshake can start a new thread. Events stay pending.
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def flush(self):
        """Hand pending events to the agent. Returns False when the application isn't active yet and they were kept."""
        self._check_fork()
        with self._lock:
            if not self._pending:
                return True

        application = application_instance(activate=False)
        if application is None or not application.active:
            return False

        with self._lock:
            pending, self._pending = self._pending, []

        try:
            self._emit(pending, application)
        except Exception:
            self._debug_once("TLS instrumentation failed to record events.")
        return True

    def _emit(self, pending, application):
        settings = application.settings
        if (
            settings is None
            or settings.high_security
            or not settings.collect_custom_events
            or not settings.custom_insights_events.enabled
            or not application.enabled
        ):
            return

        local = {"language": "python", "host": settings.process_host.display_name or gethostname()}
        if settings.entity_guid:
            local["entityGuid"] = settings.entity_guid

        now_ms = int(time.time() * 1000)
        x509 = _cryptography_x509()

        for host, port, protocol, cipher, chain, stdlib_leaf, group in pending:
            peer = {}
            if host is not None:
                peer["peerHostName"] = host
            if port is not None:
                peer["peerPort"] = port

            parsed = []
            if x509 is not None and chain:
                try:
                    parsed = [_fields_from_der(x509, der) for der in chain]
                except Exception:
                    # Includes library warnings raised under an "error" warnings filter. The app's warning filters are left
                    # alone because changing them isn't thread-safe before Python 3.14.
                    self._debug_once("TLS instrumentation could not parse a peer certificate.")
            if not parsed and stdlib_leaf:
                try:
                    parsed = [_fields_from_stdlib_dict(stdlib_leaf)]
                except Exception:
                    self._debug_once("TLS instrumentation could not parse a peer certificate.")

            connection = {**peer, "protocolVersion": protocol, "cipherSuite": _IANA_CIPHER_NAMES.get(cipher, cipher)}
            if group is not None:
                connection["keyExchangeGroup"] = group
            if parsed:
                connection["principalName"] = parsed[0]["principalName"]
            self._record(CONNECTION_EVENT, {**connection, **local}, application)

            for sequence, fields in enumerate(parsed):
                if not self._admit(CERTIFICATE_EVENT):
                    break
                event = {**peer, **fields, "sequence": sequence, **local}
                event["expirationInMillis"] = fields["expiresEpochMillis"] - now_ms
                self._record(CERTIFICATE_EVENT, event, application)

    def _record(self, event_type, attributes, application):
        try:
            application.record_custom_event(event_type, attributes, max_value_length=MAX_ATTRIBUTE_LENGTH)
        except Exception:
            self._debug_once("TLS instrumentation could not record an event.")


_inventory = None
_shutdown_wrapped = False


def _flush_before_shutdown(wrapped, instance, args, kwargs):
    try:
        if _inventory is not None:
            _inventory.flush()
    except Exception:
        _inventory._debug_once("TLS instrumentation could not flush before shutdown.")
    return wrapped(*args, **kwargs)


def _wrap_do_handshake(wrapped, instance, args, kwargs):
    result = wrapped(*args, **kwargs)
    try:
        if not instance.server_side:
            _inventory.observe(instance)
    except Exception:
        _inventory._debug_once("TLS instrumentation skipped a handshake.")
    return result


def instrument_ssl(module):
    global _inventory, _shutdown_wrapped

    if not global_settings().tls_instrumentation.enabled:
        return

    if _inventory is None:
        _inventory = _Inventory()

    wrap_function_wrapper(module, "SSLSocket.do_handshake", _wrap_do_handshake)
    wrap_function_wrapper(module, "SSLObject.do_handshake", _wrap_do_handshake)

    if not _shutdown_wrapped:
        _shutdown_wrapped = True
        wrap_function_wrapper("newrelic.core.agent", "Agent.shutdown_agent", _flush_before_shutdown)
