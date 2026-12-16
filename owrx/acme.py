"""
Automatic SSL certificate management using the ACME protocol (RFC 8555), e.g. Let's Encrypt.

Overview
--------
* AcmeClient        - minimal ACME client (account, order, http-01 challenge, finalize, download).
* ChallengeServer   - tiny HTTP server answering "/.well-known/acme-challenge/<token>" requests
                      (and optionally redirecting everything else to https://).
* AcmeManager       - background thread that obtains the certificate when there is none,
                      renews it before it expires, and notifies OpenWebRX so that the new
                      certificate is used right away, without restarting the receiver.

Only the "cryptography" Python package is required, in addition to the standard library.
Only the http-01 challenge is supported, so the certificate can only be issued for plain
(non-wildcard) DNS names that resolve to this machine, and TCP port 80 of this machine
(or the configured challenge port) must be reachable from the Internet.
"""

import base64
import errno
import hashlib
import json
import logging
import os
import random
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

LETSENCRYPT_DIRECTORIES = {
    "production": "https://acme-v02.api.letsencrypt.org/directory",
    "staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
}

CHALLENGE_PREFIX = "/.well-known/acme-challenge/"

_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,256}$")


class AcmeError(Exception):
    """Error reported by the ACME server or found while talking to it."""

    def __init__(self, message, problem_type=None, status=None):
        super().__init__(message)
        self.problem_type = problem_type
        self.status = status


class AcmeUnavailable(Exception):
    """The "cryptography" package is not installed."""


def _crypto():
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        from cryptography.x509.oid import NameOID
    except ImportError as e:
        raise AcmeUnavailable(
            "Automatic certificates need the Python 'cryptography' package "
            "(Debian/Ubuntu: apt install python3-cryptography; otherwise: pip install cryptography)"
        ) from e

    class _Namespace:
        pass

    ns = _Namespace()
    ns.x509, ns.hashes, ns.serialization, ns.ec = x509, hashes, serialization, ec
    ns.decode_dss_signature, ns.NameOID = decode_dss_signature, NameOID
    return ns


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


_EMAIL = re.compile(r"[^\s<>\"'(),;:]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_UNUSABLE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "invalid", "test", "localhost", "local")


def extract_email(text) -> Optional[str]:
    """
    Find a usable contact address in free text such as "John <john@mydomain.org>".
    Returns None for empty text and for placeholder addresses (the default receiver_admin is
    example@example.com), which Let's Encrypt would reject.
    """
    if not isinstance(text, str):
        return None
    for m in _EMAIL.finditer(text):
        domain = m.group(1).lower()
        if not any(domain == d or domain.endswith("." + d) for d in _UNUSABLE_EMAIL_DOMAINS):
            return m.group(0)
    return None


def normalize_domains(domains: List[str]) -> List[str]:
    """Validate and normalize a list of domain names. Raises ValueError on a bad name."""
    result = []
    for d in domains:
        d = d.strip().lower().rstrip(".")
        if not d:
            continue
        if "*" in d:
            raise ValueError("wildcard names like '{}' are not supported (http-01 challenge)".format(d))
        if re.match(r"^[0-9.]+$", d) or ":" in d:
            raise ValueError("'{}' is an IP address, a DNS name is required".format(d))
        labels = d.split(".")
        if len(labels) < 2 or len(d) > 253 or not all(_DOMAIN_LABEL.match(l) for l in labels):
            raise ValueError("'{}' is not a valid public DNS name (use punycode for non-ASCII names)".format(d))
        if d not in result:
            result.append(d)
    if not result:
        raise ValueError("no domain names given")
    return result


def _write_atomic(path: str, data: bytes, mode: int = 0o600):
    tmp = "{}.tmp{}".format(path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_file(path: str, data: bytes, mode: int = 0o600):
    """
    Write a file atomically. If the directory is not writable for us but the file itself is
    (e.g. an empty cert.pem/key.pem pre-created for the OpenWebRX user in a root-owned
    /etc/openwebrx), overwrite it in place instead.
    """
    try:
        _write_atomic(path, data, mode)
    except OSError:
        if not (os.path.isfile(path) and os.access(path, os.W_OK)):
            raise
        with open(path, "r+b") as f:
            f.truncate(0)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())


def _sha256_file(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


# ---------------------------------------------------------------------------------------------
# http-01 challenge responder
# ---------------------------------------------------------------------------------------------


class _ChallengeHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, ipv6, owner):
        if ipv6:
            self.address_family = socket.AF_INET6
        self.owner = owner
        super().__init__(address, handler)

    def handle_error(self, request, client_address):
        logger.debug("ACME challenge server connection error from %s", client_address, exc_info=True)


class _ChallengeHandler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "OpenWebRX"
    sys_version = ""

    def log_message(self, format, *args):
        logger.debug("ACME challenge server: %s - %s", self.address_string(), format % args)

    def do_HEAD(self):
        self._handle(head=True)

    def do_GET(self):
        self._handle(head=False)

    def _reply(self, code, body=b"", ctype="text/plain", head=False, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _handle(self, head):
        owner = self.server.owner
        path = self.path.split("?", 1)[0]
        if path.startswith(CHALLENGE_PREFIX):
            token = path[len(CHALLENGE_PREFIX):]
            answer = owner.get_answer(token) if _TOKEN.match(token) else None
            if answer is not None:
                logger.info("Answering ACME http-01 challenge request from %s", self.address_string())
                self._reply(200, answer.encode("ascii"), "application/octet-stream", head)
            else:
                self._reply(404, b"Not found\n", head=head)
            return
        target = owner.redirect_target(self.headers.get("Host"), self.path)
        if target is not None:
            self._reply(301, b"", head=head, extra={"Location": target})
        else:
            self._reply(404, b"Not found\n", head=head)


class ChallengeServer(object):
    """
    Serves http-01 challenge answers on a (normally port 80) TCP port.
    If redirect_to_https is set, all other requests are redirected to the https:// site
    (only while HTTPS is actually active, and only to one of our own domain names).
    """

    def __init__(
        self,
        port: int,
        domains: List[str],
        https_port: int,
        bind_address: Optional[str] = None,
        ipv6: bool = True,
        redirect_to_https: bool = True,
        https_active: Callable[[], bool] = lambda: False,
    ):
        self.port = port
        self.domains = domains
        self.https_port = https_port
        self.bind_address = bind_address
        self.ipv6 = ipv6
        self.redirect_to_https = redirect_to_https
        self.https_active = https_active
        self._answers: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._server = None
        self._thread = None

    def set_answer(self, token: str, key_authorization: str):
        with self._lock:
            self._answers[token] = key_authorization

    def remove_answer(self, token: str):
        with self._lock:
            self._answers.pop(token, None)

    def get_answer(self, token: str) -> Optional[str]:
        with self._lock:
            return self._answers.get(token)

    def redirect_target(self, host_header: Optional[str], path: str) -> Optional[str]:
        if not self.redirect_to_https or not self.https_active():
            return None
        host = (host_header or "").split(":")[0].strip().lower().rstrip(".")
        # never redirect to a name that is not ours (open redirect protection)
        if host not in self.domains:
            host = self.domains[0]
        if not path.startswith("/"):
            path = "/"
        port = "" if self.https_port == 443 else ":{}".format(self.https_port)
        return "https://{}{}{}".format(host, port, path)

    def start(self):
        address = self.bind_address or ("::" if self.ipv6 else "0.0.0.0")
        try:
            self._server = _ChallengeHTTPServer((address, self.port), _ChallengeHandler, ":" in address, self)
        except OSError as e:
            if self.bind_address or address != "::" or e.errno != errno.EAFNOSUPPORT:
                raise
            # no IPv6 on this machine
            self._server = _ChallengeHTTPServer(("0.0.0.0", self.port), _ChallengeHandler, False, self)
        self._thread = threading.Thread(target=self._server.serve_forever, name="acme-challenge", daemon=True)
        self._thread.start()
        logger.info("ACME challenge server listening on port %d", self.port)

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# ---------------------------------------------------------------------------------------------
# ACME client
# ---------------------------------------------------------------------------------------------


class AcmeClient(object):
    def __init__(
        self,
        directory_url: str,
        account_key_file: str,
        email: Optional[str],
        challenges: ChallengeServer,
        timeout: float = 30,
        poll_interval: float = 2,
        poll_timeout: float = 120,
    ):
        self.directory_url = directory_url
        self.account_key_file = account_key_file
        self.email = email
        self.challenges = challenges
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self.c = _crypto()
        self._directory = None
        self._nonce = None
        self._kid = None
        self._account_key = None

    # -- low level HTTP / JWS ----------------------------------------------------------------

    def _request(self, url, data=None, headers=None, method=None):
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        req.add_header("User-Agent", "OpenWebRX+ ACME client")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise AcmeError("Cannot reach ACME server at {}: {}".format(url, e))

    def _get_directory(self):
        if self._directory is None:
            status, _, body = self._request(self.directory_url)
            if status != 200:
                raise AcmeError("ACME directory request failed with HTTP status {}".format(status))
            self._directory = json.loads(body.decode("utf-8"))
        return self._directory

    def _new_nonce(self):
        status, headers, _ = self._request(self._get_directory()["newNonce"], method="HEAD")
        nonce = headers.get("Replay-Nonce")
        if not nonce:
            raise AcmeError("ACME server did not provide a nonce")
        return nonce

    def _load_account_key(self):
        if self._account_key is not None:
            return self._account_key
        c = self.c
        if os.path.isfile(self.account_key_file):
            with open(self.account_key_file, "rb") as f:
                self._account_key = c.serialization.load_pem_private_key(f.read(), password=None)
        else:
            key = c.ec.generate_private_key(c.ec.SECP256R1())
            pem = key.private_bytes(
                c.serialization.Encoding.PEM,
                c.serialization.PrivateFormat.PKCS8,
                c.serialization.NoEncryption(),
            )
            _write_atomic(self.account_key_file, pem)
            self._account_key = key
            logger.info("Generated new ACME account key")
        return self._account_key

    def _jwk(self):
        nums = self._load_account_key().public_key().public_numbers()
        return {
            "crv": "P-256",
            "kty": "EC",
            "x": _b64(nums.x.to_bytes(32, "big")),
            "y": _b64(nums.y.to_bytes(32, "big")),
        }

    def _thumbprint(self):
        canonical = json.dumps(self._jwk(), sort_keys=True, separators=(",", ":"))
        return _b64(hashlib.sha256(canonical.encode("ascii")).digest())

    def _sign(self, url, payload, nonce, use_kid):
        c = self.c
        protected = {"alg": "ES256", "nonce": nonce, "url": url}
        if use_kid:
            protected["kid"] = self._kid
        else:
            protected["jwk"] = self._jwk()
        protected_b64 = _b64(json.dumps(protected).encode("utf-8"))
        payload_b64 = "" if payload is None else _b64(json.dumps(payload).encode("utf-8"))
        signing_input = "{}.{}".format(protected_b64, payload_b64).encode("ascii")
        der = self._load_account_key().sign(signing_input, c.ec.ECDSA(c.hashes.SHA256()))
        r, s = c.decode_dss_signature(der)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return json.dumps({"protected": protected_b64, "payload": payload_b64, "signature": _b64(signature)})

    def _post(self, url, payload, use_kid=True, accept=None) -> Tuple[int, dict, bytes]:
        """POST a JWS. payload=None is a "POST-as-GET". Retries on badNonce."""
        for attempt in range(5):
            nonce = self._nonce or self._new_nonce()
            self._nonce = None
            headers = {"Content-Type": "application/jose+json"}
            if accept:
                headers["Accept"] = accept
            status, rheaders, body = self._request(
                url, data=self._sign(url, payload, nonce, use_kid).encode("utf-8"), headers=headers, method="POST"
            )
            self._nonce = rheaders.get("Replay-Nonce")
            if status < 400:
                return status, rheaders, body
            try:
                problem = json.loads(body.decode("utf-8"))
            except ValueError:
                problem = {}
            ptype = problem.get("type", "")
            if ptype.endswith(":badNonce") and attempt < 4:
                continue
            raise AcmeError(
                "ACME server returned HTTP {}: {} ({})".format(
                    status, problem.get("detail", body[:200].decode("utf-8", "replace")), ptype or "no type"
                ),
                problem_type=ptype,
                status=status,
            )
        raise AcmeError("Too many badNonce errors")  # pragma: no cover

    def _post_json(self, url, payload, use_kid=True):
        status, headers, body = self._post(url, payload, use_kid)
        return headers, json.loads(body.decode("utf-8")) if body else {}

    # -- ACME operations ---------------------------------------------------------------------

    def ensure_account(self):
        if self._kid is not None:
            return
        payload = {"termsOfServiceAgreed": True}
        contact = ["mailto:" + self.email] if self.email else None
        if contact:
            payload["contact"] = contact
        status, headers, body = self._post(self._get_directory()["newAccount"], payload, use_kid=False)
        self._kid = headers.get("Location")
        if not self._kid:
            raise AcmeError("ACME server did not return an account URL")
        if status == 200 and contact:
            # account already existed: keep its contact address in sync with the settings
            current = (json.loads(body.decode("utf-8")) if body else {}).get("contact")
            if current != contact:
                logger.info("Updating ACME account contact address")
                self._post_json(self._kid, {"contact": contact})

    def _poll(self, url, done_states, label):
        deadline = time.time() + self.poll_timeout
        while True:
            _, obj = self._post_json(url, None)
            status = obj.get("status")
            if status in done_states:
                return obj
            if status == "invalid":
                error = obj.get("error") or {}
                if not error:
                    for ch in obj.get("challenges", []):
                        if ch.get("error"):
                            error = ch["error"]
                            break
                raise AcmeError(
                    "{} failed: {}".format(label, error.get("detail", "status is 'invalid'")),
                    problem_type=error.get("type"),
                )
            if time.time() > deadline:
                raise AcmeError("Timed out waiting for {} (status '{}')".format(label, status))
            time.sleep(self.poll_interval)

    def obtain_certificate(self, domains: List[str]) -> Tuple[bytes, bytes]:
        """Run the whole ACME flow. Returns (certificate chain PEM, private key PEM)."""
        c = self.c
        self.ensure_account()
        directory = self._get_directory()

        order_headers, order = self._post_json(
            directory["newOrder"], {"identifiers": [{"type": "dns", "value": d} for d in domains]}
        )
        order_url = order_headers.get("Location")
        if not order_url:
            raise AcmeError("ACME server did not return an order URL")

        thumbprint = self._thumbprint()
        tokens = []
        try:
            for authz_url in order.get("authorizations", []):
                _, authz = self._post_json(authz_url, None)
                name = authz.get("identifier", {}).get("value", "?")
                if authz.get("status") == "valid":
                    continue
                challenge = next((ch for ch in authz.get("challenges", []) if ch.get("type") == "http-01"), None)
                if challenge is None:
                    raise AcmeError("ACME server offers no http-01 challenge for {}".format(name))
                token = challenge["token"]
                if not _TOKEN.match(token):
                    raise AcmeError("ACME server sent an invalid challenge token")
                self.challenges.set_answer(token, "{}.{}".format(token, thumbprint))
                tokens.append(token)
                logger.info("Asking ACME server to validate %s", name)
                self._post_json(challenge["url"], {})
                self._poll(authz_url, ("valid",), "validation of {}".format(name))

            # new key for every certificate
            key = c.ec.generate_private_key(c.ec.SECP256R1())
            csr = (
                c.x509.CertificateSigningRequestBuilder()
                .subject_name(c.x509.Name([]))
                .add_extension(c.x509.SubjectAlternativeName([c.x509.DNSName(d) for d in domains]), critical=False)
                .sign(key, c.hashes.SHA256())
            )
            csr_der = csr.public_bytes(c.serialization.Encoding.DER)
            self._post_json(order["finalize"], {"csr": _b64(csr_der)})
            order = self._poll(order_url, ("valid",), "certificate issuance")
        finally:
            for token in tokens:
                self.challenges.remove_answer(token)

        cert_url = order.get("certificate")
        if not cert_url:
            raise AcmeError("ACME order is valid but has no certificate URL")
        _, _, chain = self._post(cert_url, None, accept="application/pem-certificate-chain")
        key_pem = key.private_bytes(
            c.serialization.Encoding.PEM,
            c.serialization.PrivateFormat.PKCS8,
            c.serialization.NoEncryption(),
        )
        return chain, key_pem


# ---------------------------------------------------------------------------------------------
# Certificate inspection helpers
# ---------------------------------------------------------------------------------------------


class CertInfo(object):
    def __init__(self, not_before: datetime, not_after: datetime, names: List[str]):
        self.not_before = not_before
        self.not_after = not_after
        self.names = names

    @property
    def lifetime(self) -> timedelta:
        return self.not_after - self.not_before

    def remaining(self, now: Optional[datetime] = None) -> timedelta:
        return self.not_after - (now or datetime.now(timezone.utc))


def read_cert_info(cert_file: str) -> Optional[CertInfo]:
    """Return information about the first certificate of a PEM file, or None if unreadable."""
    try:
        c = _crypto()
        with open(cert_file, "rb") as f:
            cert = c.x509.load_pem_x509_certificate(f.read())
        try:
            nb, na = cert.not_valid_before_utc, cert.not_valid_after_utc
        except AttributeError:  # cryptography < 42
            nb = cert.not_valid_before.replace(tzinfo=timezone.utc)
            na = cert.not_valid_after.replace(tzinfo=timezone.utc)
        try:
            san = cert.extensions.get_extension_for_class(c.x509.SubjectAlternativeName)
            names = [n.lower() for n in san.value.get_values_for_type(c.x509.DNSName)]
        except c.x509.ExtensionNotFound:
            names = []
        return CertInfo(nb, na, names)
    except AcmeUnavailable:
        raise
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------------------------


class AcmeManager(object):
    """
    Obtains and renews a certificate for the given domains, writing it to cert_file / key_file
    (the files OpenWebRX looks for by default, /etc/openwebrx/cert.pem and key.pem).

    * If both files are missing (or empty), a certificate is requested and stored there.
    * If they were created by this manager earlier, they are renewed before they expire.
    * If they are there but were put there by somebody else, they are left alone.

    email is a function returning the contact address (or None), called whenever a request is made.

    Only the ACME account key and a small record of what we wrote are kept in state_dir.

    on_certificate(cert_file, key_file) is called (from the manager thread, or from start())
    whenever a managed certificate becomes available or is renewed.
    """

    CHECK_INTERVAL = 12 * 3600
    RETRY_MIN = 10 * 60
    RETRY_MAX = 6 * 3600

    def __init__(
        self,
        state_dir: str,
        cert_file: str,
        key_file: str,
        domains: List[str],
        email: Callable[[], Optional[str]],
        directory_url: str,
        challenge_port: int,
        https_port: int,
        renew_days: int = 30,
        redirect_to_https: bool = True,
        bind_address: Optional[str] = None,
        ipv6: bool = True,
        on_certificate: Optional[Callable[[str, str], None]] = None,
    ):
        self.state_dir = state_dir
        self.domains = normalize_domains(domains)
        self.email_provider = email
        self.directory_url = directory_url
        self.renew_days = renew_days
        self.on_certificate = on_certificate
        self.cert_file = cert_file
        self.key_file = key_file
        self.account_key_file = os.path.join(state_dir, "account.key")
        self.record_file = os.path.join(state_dir, "managed.json")
        self.active = False
        self._failures = 0
        self._stop = threading.Event()
        self._thread = None
        self.challenges = ChallengeServer(
            challenge_port, self.domains, https_port, bind_address, ipv6, redirect_to_https, lambda: self.active
        )

    # -- decisions ---------------------------------------------------------------------------

    @staticmethod
    def _nonempty(path: str) -> bool:
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    def _owned(self) -> bool:
        """True if the certificate file is exactly the one this manager wrote last."""
        try:
            with open(self.record_file, "r") as f:
                recorded = json.load(f).get("sha256")
        except (OSError, ValueError, AttributeError):
            return False
        return recorded is not None and recorded == _sha256_file(self.cert_file)

    def _state(self) -> Tuple[str, Optional[CertInfo]]:
        """("missing" | "owned" | "foreign", certificate info if readable)"""
        have_cert, have_key = self._nonempty(self.cert_file), self._nonempty(self.key_file)
        if not have_cert and not have_key:
            return "missing", None
        info = read_cert_info(self.cert_file) if have_cert else None
        if have_cert and have_key and self._owned():
            return "owned", info
        return "foreign", info

    def _renew_after(self, info: CertInfo) -> timedelta:
        """How long from now until the certificate should be renewed."""
        # renew when renew_days are left, but never later than at 1/3 of the lifetime
        # (matters for the short-lived certificates Let's Encrypt is moving to)
        margin = min(timedelta(days=self.renew_days), info.lifetime / 3)
        return info.remaining() - margin

    def _matches_config(self, info: CertInfo) -> bool:
        return set(info.names) == set(self.domains)

    # -- lifecycle ---------------------------------------------------------------------------

    def start(self):
        state, info = self._state()
        if state == "foreign":
            logger.info(
                "Certificate files %s and %s already exist and were not created by the automatic "
                "certificate manager, leaving them alone. Delete them to get a Let's Encrypt certificate.",
                self.cert_file,
                self.key_file,
            )
            return
        try:
            os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        except OSError as e:
            logger.error("Cannot create %s: %s. Automatic certificates are disabled.", self.state_dir, e)
            return
        try:
            self.challenges.start()
        except OSError as e:
            logger.error(
                "Cannot listen on port %d for ACME challenges: %s. "
                "Certificates cannot be issued or renewed until this is fixed "
                "(see the [ssl] section of openwebrx.conf).",
                self.challenges.port,
                e,
            )
            self.challenges = None
        if state == "owned" and info is not None and info.remaining() > timedelta(0) and self._matches_config(info):
            logger.info(
                "Using existing certificate for %s, valid until %s",
                ", ".join(info.names),
                info.not_after.strftime("%Y-%m-%d %H:%M UTC"),
            )
            self._publish()
        self._thread = threading.Thread(target=self._run, name="acme-manager", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self.challenges is not None:
            self.challenges.stop()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    def _publish(self):
        try:
            if self.on_certificate:
                self.on_certificate(self.cert_file, self.key_file)
            self.active = True
        except Exception:
            logger.exception("Could not load the certificate")

    def _run(self):
        while not self._stop.is_set():
            try:
                delay = self.check_and_renew()
            except Exception:
                logger.exception("Unexpected error in the certificate manager")
                delay = self.RETRY_MAX
            self._stop.wait(delay)

    def check_and_renew(self, force: bool = False) -> float:
        """Obtain or renew the certificate if needed. Returns seconds until the next check."""
        state, info = self._state()
        if state == "foreign":
            # somebody replaced our files: hands off
            logger.info("%s is not managed automatically (anymore), not touching it", self.cert_file)
            return self.CHECK_INTERVAL
        if not force and state == "owned" and info is not None and self._matches_config(info):
            wait = self._renew_after(info)
            if wait > timedelta(0):
                return min(wait.total_seconds(), self.CHECK_INTERVAL) + random.uniform(0, 600)
            logger.info("Certificate expires %s, renewing", info.not_after.strftime("%Y-%m-%d %H:%M UTC"))
        elif state == "missing":
            logger.info("No certificate found, requesting one for %s", ", ".join(self.domains))
        elif force:
            logger.info("Requesting a new certificate for %s", ", ".join(self.domains))
        else:
            logger.info("Certificate unreadable or does not match configured domains, requesting a new one")

        if self.challenges is None:
            return self.RETRY_MAX
        try:
            try:
                email = self.email_provider() if callable(self.email_provider) else self.email_provider
            except Exception:
                logger.exception("Cannot read the receiver admin address")
                email = None
            client = AcmeClient(self.directory_url, self.account_key_file, email, self.challenges)
            chain, key = client.obtain_certificate(self.domains)
            _write_file(self.key_file, key, 0o600)
            _write_file(self.cert_file, chain, 0o644)
            _write_atomic(self.record_file, json.dumps({"sha256": hashlib.sha256(chain).hexdigest()}).encode(), 0o600)
        except (AcmeError, AcmeUnavailable) as e:
            self._failures += 1
            delay = min(self.RETRY_MIN * 2 ** (self._failures - 1), self.RETRY_MAX)
            logger.error(
                "Certificate request failed: %s. Will retry in %d minutes. "
                "Check that %s resolves to this machine and that port 80 reaches port %d here.",
                e,
                delay // 60,
                self.domains[0],
                self.challenges.port,
            )
            return delay
        except OSError as e:
            self._failures += 1
            logger.error(
                "Could not save the certificate to %s and %s: %s. The OpenWebRX user needs write access to them "
                "(or to their directory), e.g. create empty files owned by that user.",
                self.cert_file,
                self.key_file,
                e,
            )
            return self.RETRY_MAX
        self._failures = 0
        logger.info("Certificate obtained for %s", ", ".join(self.domains))
        self._publish()
        _, info = self._state()
        if info is None:
            return self.RETRY_MIN
        return max(60.0, min(self._renew_after(info).total_seconds(), self.CHECK_INTERVAL))


# ---------------------------------------------------------------------------------------------
# Integration with the OpenWebRX+ web server
# ---------------------------------------------------------------------------------------------

CERT_FILE = "/etc/openwebrx/cert.pem"
KEY_FILE = "/etc/openwebrx/key.pem"


class TlsServerMixin(object):
    """
    Mixin for the HTTP server (listed before the other base classes) that serves https:// when
    ssl_context is set, and plain http:// otherwise. The context can be replaced at any time,
    e.g. when a certificate is obtained or renewed. It affects new connections only.
    """

    ssl_context = None

    def get_request(self):
        sock, addr = super().get_request()
        ctx = self.ssl_context
        if ctx is not None:
            # The handshake is done lazily, in the request handler thread, so that a slow
            # or broken client cannot block the accept loop.
            sock = ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def handle_error(self, request, client_address):
        # Failed TLS handshakes (e.g. plain http:// to an https:// port) and dropped
        # connections are routine, do not spam the log with tracebacks
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, socket.timeout)):
            logger.debug("Connection from %s failed: %s", client_address, exc)
        else:
            super().handle_error(request, client_address)


def load_ssl_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


def setup_ssl(core_config, server, cert_file: str = CERT_FILE, key_file: str = KEY_FILE) -> Optional[AcmeManager]:
    """
    Enable https:// on the server if there is a certificate in cert_file / key_file (empty files
    count as missing). If acme_domains is set in the [ssl] section of openwebrx.conf, also start
    the automatic certificate manager, which obtains the certificate when the files are missing
    and keeps it renewed. Returns the manager (call stop() on shutdown) or None.
    """
    acme_enabled = core_config.get_acme_enabled()

    have_cert = all(os.path.isfile(f) and os.path.getsize(f) > 0 for f in (key_file, cert_file))
    if have_cert:
        try:
            server.ssl_context = load_ssl_context(cert_file, key_file)
            logger.info("Found SSL certificate, using https:// protocol.")
        except (ssl.SSLError, OSError):
            if not acme_enabled:
                raise
            logger.exception("Cannot use the existing SSL certificate")
    elif not acme_enabled:
        logger.info("No SSL certificate, using http:// protocol.")
        logger.info("To enable https://, supply SSL certificate:")
        logger.info("    " + cert_file)
        logger.info("    " + key_file)
        logger.info("or enable automatic certificates in the [ssl] section of openwebrx.conf.")
        return None

    if not acme_enabled:
        return None

    try:
        _crypto()
    except AcmeUnavailable as e:
        logger.error(str(e))
        return None

    def on_certificate(cert, key):
        server.ssl_context = load_ssl_context(cert, key)
        logger.info("Now serving https:// with the automatically managed certificate.")

    try:
        from owrx.config import Config

        manager = AcmeManager(
            state_dir=os.path.join(core_config.get_data_directory(), "acme"),
            cert_file=cert_file,
            key_file=key_file,
            domains=core_config.get_acme_domains(),
            # contact address: the regular "Receiver admin" setting
            email=lambda: extract_email(Config.get()["receiver_admin"]),
            directory_url=LETSENCRYPT_DIRECTORIES["production"],
            challenge_port=core_config.get_acme_challenge_port(),
            https_port=core_config.get_web_port(),
            renew_days=core_config.get_acme_renew_days(),
            redirect_to_https=core_config.get_acme_redirect(),
            bind_address=core_config.get_web_bind_address(),
            ipv6=core_config.get_web_ipv6(),
            on_certificate=on_certificate,
        )
    except ValueError as e:
        logger.error("Bad acme_domains setting in the [ssl] section of openwebrx.conf: %s", e)
        return None

    manager.start()
    if server.ssl_context is None:
        logger.info("Using http:// until the certificate is obtained.")
    return manager
