from owrx.feature import FeatureDetector
from owrx.config.core import CoreConfig

import fcntl
import logging
import os
import re
import socket
import ssl
import sys
import tempfile
import threading

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

logger = logging.getLogger(__name__)

RENEWAL_INTERVAL = 12 * 60 * 60
RETRY_INTERVAL = 10 * 60

DIRECTORY_URLS = {
    True: "https://acme-staging-v02.api.letsencrypt.org/directory",
    False: "https://acme-v02.api.letsencrypt.org/directory",
}


class HttpsRedirectHandler(BaseHTTPRequestHandler):
    # Public HTTPS port, None to keep the port from the Host header
    httpsPort = None
    timeout = 10

    # Answer ACME challenges, redirect everything else to the
    # https:// URL once SSL becomes ready
    def redirect(self):
        match = re.fullmatch(r"([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?", self.headers.get("Host", ""))
        if not match:
            self.send_error(400)
            return
        host, port = match.group(1), match.group(2) or ""
        if self.httpsPort is not None:
            port = "" if self.httpsPort == 443 else ":%d" % self.httpsPort
        path = self.path if self.path.startswith("/") else "/"
        # Temporary redirect, so that browsers do not remember it if SSL gets disabled
        self.send_response(307)
        self.send_header("Location", "https://" + host + port + path)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, format, *args):
        logger.debug("%s - %s", self.address_string(), format % args)

    # Everything goes through redirection
    do_GET = do_HEAD = do_POST = do_DELETE = redirect


class ChallengeHandler(HttpsRedirectHandler):
    # Answer ACME challenges, redirect everything else to the
    # https:// URL once SSL becomes ready
    def challenge(self):
        validation = self.server.challenges.get(self.path)
        if validation is not None:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(validation)))
            self.end_headers()
            self.wfile.write(validation)
        elif self.path.startswith("/.well-known/acme-challenge/") or not self.server.mainServer.sslReady():
            self.send_error(404)
        else:
            self.httpsPort = self.server.httpsPort
            self.redirect()

    # Everything goes through redirection
    do_GET = do_HEAD = do_POST = do_DELETE = challenge


#
# This server runs on port :80, answers Let's Encrypt challenge
# requests, redirects everything else to the main server.
#
class ChallengeServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def __init__(self, mainServer, port, httpsPort):
        self.mainServer = mainServer
        self.httpsPort = httpsPort
        self.challenges = {}
        # Listen on the same address family as the main server
        self.address_family = mainServer.address_family
        super().__init__(("::" if self.address_family == socket.AF_INET6 else "0.0.0.0", port), ChallengeHandler)

    def start(self):
        threading.Thread(target=self.serve_forever, name="ChallengeServer", daemon=True).start()

    def stop(self):
        self.shutdown()
        self.server_close()


#
# This mixin works with the main web server, adding SSL capabilities.
#
class TlsServerMixin(object):
    def __init__(self, server_address, RequestHandlerClass):
        self.sslContext = None
        self.manager = None
        super().__init__(server_address, RequestHandlerClass)

    def sslReady(self):
        return self.sslContext is not None

    def setSslContext(self, certFile, keyFile=None):
        sslContext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sslContext.load_cert_chain(certFile, keyFile)
        self.sslContext = sslContext

    def startSsl(self, managerEnabled: bool, certFile: str = "/etc/openwebrx/cert.pem", keyFile: str = "/etc/openwebrx/key.pem"):
        # Stop Let's Encrypt if requested
        if not managerEnabled:
            self.stopSsl()
        # Manually installed certificates always take precedence
        if keyFile and certFile and os.path.isfile(keyFile) and os.path.isfile(certFile):
            logger.info("Found SSL certificate, using https:// protocol.")
            self.setSslContext(certFile, keyFile)
        # Let's Encrypt needs python3-acme package
        elif managerEnabled and not FeatureDetector().is_available("letsencrypt"):
            logger.info("Using http:// since Let's Encrypt needs python3-acme package.")
        # If Let's Encrypt has been configured and python3-acme present...
        elif managerEnabled:
            try:
                if self.manager is None:
                    manager = LetsEncryptManager(self)
                    manager.start()
                    self.manager = manager
                logger.info("Using https:// once Let's Encrypt certificate is available.")
            except Exception as e:
                logger.error("Using http:// since Let's Encrypt failed: %s", e)
        # Regular path does not use SSL
        else:
            logger.info("No SSL certificate, using http:// protocol.")
            logger.info("To enable https://, supply SSL certificate:\n    %s\n    %s", certFile, keyFile)

    def stopSsl(self):
        manager = self.manager
        if manager is not None:
            self.manager = None
            manager.stop()

    def finish_request(self, request, client_address):
        # This runs in the request thread, so slow clients do not block others
        ctx = self.sslContext
        if ctx is None:
            super().finish_request(request, client_address)
            return
        request.settimeout(30)
        # TLS connections always start with a handshake record (0x16)
        first = request.recv(1, socket.MSG_PEEK)
        if first == b"\x16":
            sock = ctx.wrap_socket(request, server_side=True)
            try:
                super().finish_request(sock, client_address)
            finally:
                # wrap_socket() took over the original socket
                self.shutdown_request(sock)
        elif first:
            HttpsRedirectHandler(request, client_address, self)

    def handle_error(self, request, client_address):
        # A failed TLS handshake or disconnected client is a normal network event.
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, socket.timeout)):
            logger.debug("Connection from %s failed: %s", client_address, sys.exc_info()[1])
        else:
            super().handle_error(request, client_address)


class LetsEncryptManager(object):
    """Automatically obtains and renews Let's Encrypt certificates (HTTP-01)."""

    def __init__(self, server):
        self.server = server
        self.thread = None
        self.stopEvent = threading.Event()
        self.challengeServer = None

        coreConfig = CoreConfig()
        self.domains = sorted(set(d.lower().rstrip(".") for d in coreConfig.get_le_domains()))
        self.configDir = os.path.join(coreConfig.get_data_directory(), "letsencrypt")
        self.staging = coreConfig.get_le_staging()
        self.challengePort = coreConfig.get_le_challenge_port()
        self.httpsPort = coreConfig.get_le_https_port()
        self.renewDays = coreConfig.get_le_renew_days()
        # Never load a staging certificate when using the production CA, or vice versa
        self.certFile = os.path.join(self.configDir, "staging.pem" if self.staging else "certificate.pem")
        # Must have at least one domain
        if not self.domains:
            raise ValueError("No Let's Encrypt domains configured")
        # All domains must be valid
        for domain in self.domains:
            if len(domain) > 253 or "." not in domain or re.fullmatch(r"[0-9.]+", domain) or not all(
                re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label) for label in domain.split(".")
            ):
                raise ValueError("Invalid Let's Encrypt DNS name: %s" % domain)
        # Must have valid ACME challenge port
        if not 1 <= self.challengePort <= 65535:
            raise ValueError("ACME challenge port %d is outside 1..65535 range" % self.challengePort)
        if self.challengePort == coreConfig.get_web_port():
            raise ValueError("ACME challenge port %d is same as OpenWebRX port" % self.challengePort)
        if self.challengePort == self.httpsPort:
            raise ValueError("ACME challenge port %d is same as https:// redirect port" % self.httpsPort)
        # Must have valid renew period
        if self.renewDays <= 0:
            raise ValueError("Let's Encrypt renew_days must be positive")

    def start(self):
        os.makedirs(self.configDir, mode=0o700, exist_ok=True)
        if os.stat(self.configDir).st_mode & 0o022:
            raise PermissionError("Let's Encrypt state directory must not be writable by other users")
        delay = self._load_certificate()
        try:
            self._start_challenge_server()
        except Exception as e:
            # Will try again when requesting a certificate
            logger.error("Cannot listen on port %d for Let's Encrypt and redirects: %s", self.challengePort, e)
        if not self.server.sslReady():
            logger.info("Waiting for a Let's Encrypt certificate before serving https://")
        self.thread = threading.Thread(target=self._renewal_loop, args=(delay,), name="LetsEncryptManager", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopEvent.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        if self.challengeServer is not None:
            self.challengeServer.stop()
            self.challengeServer = None

    def _start_challenge_server(self):
        if self.challengeServer is None:
            server = ChallengeServer(self.server, self.challengePort, self.httpsPort)
            server.start()
            self.challengeServer = server
        return self.challengeServer

    def _renewal_loop(self, delay):
        retry = RETRY_INTERVAL
        while not self.stopEvent.wait(min(max(0, delay), RENEWAL_INTERVAL)):
            try:
                # Serialize issuance if two processes use the same ACME state directory.
                with open(os.path.join(self.configDir, "lock"), "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    delay = self._load_certificate()
                    if delay <= 0:
                        delay = max(RETRY_INTERVAL, self._issue())
                retry = RETRY_INTERVAL
            except Exception:
                logger.exception("Let's Encrypt certificate request failed; retrying in %d seconds", retry)
                delay = retry
                retry = min(retry * 2, RENEWAL_INTERVAL)

    def _renewal_delay(self, data):
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(data[data.index(b"-----BEGIN CERTIFICATE-----"):])
        try:
            not_before, not_after = cert.not_valid_before_utc, cert.not_valid_after_utc
        except AttributeError:  # cryptography < 42
            not_before = cert.not_valid_before.replace(tzinfo=timezone.utc)
            not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        if {name.lower() for name in names} != set(self.domains):
            raise ValueError("Certificate domains do not match the configuration")
        now = datetime.now(timezone.utc)
        if not not_before <= now < not_after:
            raise ValueError("Certificate is not currently valid")
        lifetime = not_after - not_before
        margin = min(timedelta(days=self.renewDays), lifetime / (2 if lifetime < timedelta(days=10) else 3))
        return (not_after - margin - now).total_seconds()

    def _load_certificate(self):
        try:
            os.chmod(self.certFile, 0o600)
            with open(self.certFile, "rb") as f:
                delay = self._renewal_delay(f.read())
            self.server.setSslContext(self.certFile)
            return delay
        except FileNotFoundError:
            return 0
        except Exception as e:
            logger.warning("Could not load the managed certificate; requesting a new one: %s", e)
            return 0

    def _issue(self):
        try:
            from acme import challenges, client as acme_client, errors, messages
        except ImportError as e:
            raise RuntimeError("Let's Encrypt support requires python3-acme") from e

        net = acme_client.ClientNetwork(self._account_key(), user_agent="OpenWebRX+")
        # ClientV2.get_directory() is missing from acme 1.x (Bullseye and Jammy).
        directory = messages.Directory.from_json(net.get(DIRECTORY_URLS[self.staging]).json())
        client = acme_client.ClientV2(directory, net)
        try:
            client.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
        except errors.ConflictError as e:
            client.query_registration(messages.RegistrationResource(body=messages.Registration(), uri=e.location))

        logger.info("Requesting Let's Encrypt certificate for: %s", ", ".join(self.domains))
        private_key, private_key_pem = self._generate_private_key()
        order = client.new_order(self._build_csr(private_key, self.domains))
        pending = []
        validations = {}
        for authzr in order.authorizations:
            if authzr.body.status == messages.STATUS_VALID:
                continue
            challb = next((ch for ch in authzr.body.challenges if isinstance(ch.chall, challenges.HTTP01)), None)
            if challb is None:
                raise RuntimeError("CA did not offer HTTP-01 for %s" % authzr.body.identifier.value)
            response, validation = challb.response_and_validation(net.key)
            validations[challb.chall.path] = validation.encode()
            pending.append((challb, response))

        challengeServer = None
        try:
            if pending:
                challengeServer = self._start_challenge_server()
                challengeServer.challenges = validations
                for challb, response in pending:
                    client.answer_challenge(challb, response)
            final_order = client.poll_and_finalize(order)
        except errors.ValidationError as e:
            for authzr in e.failed_authzrs:
                for ch in authzr.body.challenges:
                    if ch.error is not None:
                        logger.error("Validation failed for %s: %s", authzr.body.identifier.value, ch.error)
            raise
        finally:
            if challengeServer is not None:
                challengeServer.challenges = {}

        if self.stopEvent.is_set():
            return 0
        bundle = private_key_pem + final_order.fullchain_pem.encode()
        delay = self._renewal_delay(bundle)
        self._write_file(self.certFile, bundle)
        self.server.setSslContext(self.certFile)
        logger.info("Let's Encrypt certificate installed, serving HTTPS with the new certificate.")
        return delay

    def _account_key(self):
        from josepy import JWKRSA

        path = os.path.join(self.configDir, "account.key")
        try:
            os.chmod(path, 0o600)
            with open(path, "rb") as f:
                return JWKRSA.load(f.read())
        except FileNotFoundError:
            _, pem = self._generate_private_key()
            self._write_file(path, pem)
            return JWKRSA.load(pem)

    @staticmethod
    def _generate_private_key():
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        return key, pem

    @staticmethod
    def _build_csr(key, domains):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization

        csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).add_extension(
            x509.SubjectAlternativeName([x509.DNSName(d) for d in domains]), critical=False
        ).sign(key, hashes.SHA256())
        return csr.public_bytes(serialization.Encoding.PEM)

    @staticmethod
    def _write_file(path, data):
        # mkstemp creates a unique file with mode 0600, regardless of the umask.
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
