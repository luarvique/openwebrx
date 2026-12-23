from owrx.feature import FeatureDetector

import fcntl
import logging
import os
import re
import ssl
import sys
import tempfile
import threading

from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

RENEWAL_INTERVAL = 12 * 60 * 60
RETRY_INTERVAL = 10 * 60

DIRECTORY_URLS = {
    True: "https://acme-staging-v02.api.letsencrypt.org/directory",
    False: "https://acme-v02.api.letsencrypt.org/directory",
}


class TlsServerMixin(object):
    def __init__(self, server_address, RequestHandlerClass):
        logger.info(f"@@@ TlsServerMixin() constructor")
        self.ssl_context = None
        self.require_tls = False
        super().__init__(server_address, RequestHandlerClass)

    @staticmethod
    def load_ssl_context(certFile, keyFile=None):
        logger.info(f"@@@ load_ssl_context({certFile}, {keyFile})")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certFile, keyFile)
        return ctx

    def setup_ssl(self, coreConfig, keyFile="/etc/openwebrx/key.pem", certFile="/etc/openwebrx/cert.pem"):
        logger.info(f"@@@ setup_ssl({certFile}, {keyFile})")
        # Manually installed certificates always take precedence
        if os.path.isfile(keyFile) and os.path.isfile(certFile):
            logger.info("Found SSL certificate, using https:// protocol.")
            self.ssl_context = self.load_ssl_context(certFile, keyFile)
        # Will need ACME library and configured hostname
        elif FeatureDetector().is_available("letsencrypt") and coreConfig.get_letsencrypt_enabled():
            self.require_tls = True
            manager = LetsEncryptManager(coreConfig, self)
            manager.start()
            return manager
        # Regular path does not use SSL
        else:
            logger.info("No SSL certificate, using http:// protocol.")
            logger.info("To enable https://, supply SSL certificate:\n    %s\n    %s", certFile, keyFile)
        return None

    def get_request(self):
        sock, addr = super().get_request()
        ctx = self.ssl_context
        if ctx is None:
            if self.require_tls:
                sock.close()
                raise OSError("TLS certificate unavailable")
        else:
            # Handshake in the request thread; a new context affects only new connections.
            try:
                sock = ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
            except OSError:
                sock.close()
                raise
        return sock, addr

    def handle_error(self, request, client_address):
        # A failed TLS handshake or disconnected client is a normal network event.
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError)):
            logger.debug("Connection from %s failed: %s", client_address, sys.exc_info()[1])
        else:
            super().handle_error(request, client_address)


class LetsEncryptManager(object):
    """Automatically obtains and renews Let's Encrypt certificates (HTTP-01)."""

    def __init__(self, coreConfig, server):
        logger.info(f"@@@ LetsEncryptManager() constructor")
        self.server = server
        self.domains = sorted(set(d.lower().rstrip(".") for d in coreConfig.get_letsencrypt_domains()))
        for domain in self.domains:
            if len(domain) > 253 or "." not in domain or re.fullmatch(r"[0-9.]+", domain) or not all(
                re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label) for label in domain.split(".")
            ):
                raise ValueError("Invalid Let's Encrypt DNS name: %s" % domain)
        if not self.domains:
            raise ValueError("No Let's Encrypt domains configured")
        self.email = coreConfig.get_letsencrypt_email()
        self.staging = coreConfig.get_letsencrypt_staging()
        self.challengePort = coreConfig.get_letsencrypt_challenge_port()
        if not 1 <= self.challengePort <= 65535 or self.challengePort == coreConfig.get_web_port():
            raise ValueError("The ACME challenge port must be distinct from the OWRX web port and between 1 and 65535")
        self.renewDays = coreConfig.get_letsencrypt_renew_days()
        if self.renewDays <= 0:
            raise ValueError("Let's Encrypt renew_days must be positive")
        self.configDir = coreConfig.get_letsencrypt_config_dir()
        # Never load a staging certificate when using the production CA, or vice versa.
        self.certFile = os.path.join(self.configDir, "staging.pem" if self.staging else "certificate.pem")
        self.stopEvent = threading.Event()
        self.thread = None

    def start(self):
        logger.info(f"@@@ LetsEncryptManager() start")
        os.makedirs(self.configDir, mode=0o700, exist_ok=True)
        if os.stat(self.configDir).st_mode & 0o022:
            raise PermissionError("Let's Encrypt state directory must not be writable by other users")
        delay = self._load_certificate()
        if self.server.ssl_context is None:
            logger.info("Waiting for a Let's Encrypt certificate before serving HTTPS.")
        self.thread = threading.Thread(target=self._renewal_loop, args=(delay,), name="LetsEncryptManager", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopEvent.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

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
            self.server.ssl_context = self.server.load_ssl_context(self.certFile)
            return delay
        except FileNotFoundError:
            return 0
        except Exception as e:
            logger.warning("Could not load the managed certificate; requesting a new one: %s", e)
            return 0

    def _issue(self):
        try:
            from acme import challenges, client as acme_client, errors, messages, standalone
        except ImportError as e:
            raise RuntimeError("Let's Encrypt support requires python3-acme") from e

        net = acme_client.ClientNetwork(self._account_key(), user_agent="OpenWebRX+")
        # ClientV2.get_directory() is missing from acme 1.x (Bullseye and Jammy).
        directory = messages.Directory.from_json(net.get(DIRECTORY_URLS[self.staging]).json())
        client = acme_client.ClientV2(directory, net)
        try:
            client.new_account(messages.NewRegistration.from_data(email=self.email, terms_of_service_agreed=True))
        except errors.ConflictError as e:
            client.query_registration(messages.RegistrationResource(body=messages.Registration(), uri=e.location))

        logger.info("Requesting Let's Encrypt certificate for: %s", ", ".join(self.domains))
        private_key, private_key_pem = self._generate_private_key()
        order = client.new_order(self._build_csr(private_key, self.domains))
        pending = []
        resources = set()
        for authzr in order.authorizations:
            if authzr.body.status == messages.STATUS_VALID:
                continue
            challb = next((ch for ch in authzr.body.challenges if isinstance(ch.chall, challenges.HTTP01)), None)
            if challb is None:
                raise RuntimeError("CA did not offer HTTP-01 for %s" % authzr.body.identifier.value)
            response, validation = challb.response_and_validation(net.key)
            resources.add(standalone.HTTP01RequestHandler.HTTP01Resource(challb.chall, response, validation))
            pending.append((challb, response))

        challengeServer = None
        try:
            if pending:
                challengeServer = standalone.HTTP01DualNetworkedServers(("", self.challengePort), resources)
                challengeServer.serve_forever()
                for challb, response in pending:
                    client.answer_challenge(challb, response)
            final_order = client.poll_and_finalize(order)
        finally:
            if challengeServer is not None:
                challengeServer.shutdown_and_server_close()

        if self.stopEvent.is_set():
            return 0
        bundle = private_key_pem + final_order.fullchain_pem.encode()
        delay = self._renewal_delay(bundle)
        # Validate the new key and chain before replacing the old pair or TLS context.
        self.server.ssl_context = self._write_file(self.certFile, bundle, self.server.load_ssl_context)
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
    def _write_file(path, data, validate=None):
        # mkstemp creates a unique file with mode 0600, regardless of the umask.
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            result = validate(tmp) if validate else None
            os.replace(tmp, path)
            return result
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
