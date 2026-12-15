from owrx.config.core import CoreConfig

import contextlib
import logging
import os
import re
import threading
import time
from datetime import timezone

logger = logging.getLogger(__name__)

# Let's Encrypt always fetches HTTP-01 challenges on port 80
CHALLENGE_PORT = 80

# how often the renewal thread checks certificate expiry
RENEWAL_INTERVAL = 12 * 60 * 60

DIRECTORY_URLS = {
    True: "https://acme-staging-v02.api.letsencrypt.org/directory",
    False: "https://acme-v02.api.letsencrypt.org/directory",
}


def send_challenge_response(handler, validation):
    """Write an HTTP-01 key authorization to a BaseHTTPRequestHandler."""
    body = validation.encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class ChallengeResponder(object):
    """Holds pending HTTP-01 challenges so the built-in web server can answer them."""

    sharedInstance = None
    creationLock = threading.Lock()

    @classmethod
    def getSharedInstance(cls):
        with cls.creationLock:
            if cls.sharedInstance is None:
                cls.sharedInstance = cls()
            return cls.sharedInstance

    def __init__(self):
        self.tokens = {}
        self.lock = threading.Lock()

    def add(self, token, validation):
        with self.lock:
            self.tokens[token] = validation

    def remove(self, token):
        with self.lock:
            self.tokens.pop(token, None)

    def get(self, token):
        with self.lock:
            return self.tokens.get(token)

    def answer(self, path):
        """Return the key authorization for an ACME challenge request path, or None."""
        m = re.match(r"^/\.well-known/acme-challenge/([A-Za-z0-9_-]+)$", path.split("?", 1)[0])
        if not m:
            return None
        return self.get(m.group(1))


class LetsEncryptManager(object):
    """Automatically obtains and renews Let's Encrypt certificates via ACME (HTTP-01)."""

    sharedInstance = None

    @staticmethod
    def start(keyFile, certFile):
        coreConfig = CoreConfig()
        if not coreConfig.get_letsencrypt_enabled():
            return
        LetsEncryptManager.sharedInstance = LetsEncryptManager(keyFile, certFile)
        LetsEncryptManager.sharedInstance.run()

    @staticmethod
    def stop():
        if LetsEncryptManager.sharedInstance is not None:
            LetsEncryptManager.sharedInstance.stopRenewals()
            LetsEncryptManager.sharedInstance = None

    def __init__(self, keyFile, certFile):
        self.keyFile = keyFile
        self.certFile = certFile
        self.coreConfig = CoreConfig()
        self.stopEvent = threading.Event()
        self.thread = None

    def run(self):
        # initial attempt runs before the web server binds its socket,
        # so it must serve challenges itself on the ACME port
        if self._needs_certificate():
            logger.info("Requesting initial SSL certificate from Let's Encrypt...")
            try:
                self._issue_with_temporary_server()
            except Exception:
                logger.exception("Could not obtain Let's Encrypt certificate, starting without SSL")
        # background renewals are answered by the running web server
        self.thread = threading.Thread(target=self._renewal_loop, name="LetsEncryptManager", daemon=True)
        self.thread.start()

    def stopRenewals(self):
        self.stopEvent.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None

    def _renewal_loop(self):
        while not self.stopEvent.wait(RENEWAL_INTERVAL):
            if not self._needs_certificate():
                continue
            logger.info("Renewing Let's Encrypt certificate...")
            try:
                self._issue_with_optional_temporary_server()
                logger.info("Certificate renewed; restart OpenWebRX to activate the new certificate.")
            except Exception:
                logger.exception("Automatic certificate renewal failed, will retry later")

    def _needs_certificate(self):
        if not (os.path.isfile(self.keyFile) and os.path.isfile(self.certFile)):
            return True
        try:
            from cryptography import x509
            with open(self.certFile, "rb") as f:
                cert = x509.load_pem_x509_certificate(f.read())
            not_after = getattr(cert, "not_valid_after_utc", None)
            if not_after is None:
                not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
            if not_after.timestamp() - time.time() < self.coreConfig.get_letsencrypt_renew_days() * 86400:
                logger.info("SSL certificate expires on %s, renewal required", not_after)
                return True
        except Exception:
            logger.exception("Could not parse existing SSL certificate, renewal required")
            return True
        return False

    def _load_acme(self):
        try:
            from acme import challenges, client as acme_client, messages
        except ImportError:
            raise RuntimeError(
                "Let's Encrypt support requires the 'acme' python package. "
                "Install it with 'apt install python3-acme' or 'pip install acme'."
            )
        return challenges, acme_client, messages

    def _issue(self):
        challenges, acme_client, messages = self._load_acme()

        domains = self.coreConfig.get_letsencrypt_domains()
        if not domains:
            raise RuntimeError(
                "no domains configured for Let's Encrypt; set them in openwebrx.conf ([letsencrypt] domains=...)"
            )

        net = acme_client.ClientNetwork(self._account_key(), user_agent="OpenWebRX+")
        directory = acme_client.ClientV2.get_directory(
            DIRECTORY_URLS[self.coreConfig.get_letsencrypt_staging()], net
        )
        client = acme_client.ClientV2(directory, net)
        client.new_account(
            messages.NewRegistration.from_data(
                email=self.coreConfig.get_letsencrypt_email(),
                terms_of_service_agreed=True,
            )
        )

        logger.info("Requesting certificate for: %s", ", ".join(domains))
        private_key, private_key_pem = self._generate_private_key()
        csr_pem = self._build_csr(private_key, domains)

        order = client.new_order(csr_pem)
        responder = ChallengeResponder.getSharedInstance()
        try:
            for authzr in order.authorizations:
                self._answer_challenge(client, challenges, authzr, responder)
            final_order = client.poll_and_finalize(order)
        finally:
            for authzr in order.authorizations:
                for challb in authzr.body.challenges:
                    responder.remove(challb.chall.encode("token"))

        self._write_file(self.keyFile, private_key_pem)
        self._write_file(self.certFile, final_order.fullchain_pem.encode())
        logger.info("Let's Encrypt certificate installed:\n  %s\n  %s", self.certFile, self.keyFile)

    def _answer_challenge(self, client, challenges, authzr, responder):
        challb = authzr.body.find_chall(challenges.HTTP01)
        if challb is None:
            raise RuntimeError("CA did not offer an HTTP-01 challenge for %s" % authzr.body.identifier.value)
        response, validation = challb.response_and_validation(client.net.key)
        token = challb.chall.encode("token")
        logger.debug("Answering HTTP-01 challenge for token %s", token)
        responder.add(token, validation)
        try:
            client.answer_challenge(challb, response)
        except Exception:
            responder.remove(token)
            raise

    def _account_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from josepy import JWKRSA

        path = os.path.join(self.coreConfig.get_letsencrypt_config_dir(), "account.key")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                return JWKRSA.load(f.read())
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        self._write_file(path, pem)
        logger.info("Created new Let's Encrypt account key: %s", path)
        return JWKRSA.load(pem)

    def _generate_private_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        return key, pem

    def _build_csr(self, key, domains):
        from OpenSSL import crypto

        csr = crypto.X509Req()
        csr.get_subject().CN = domains[0]
        san = ", ".join("DNS:%s" % d for d in domains).encode()
        csr.add_extensions([crypto.X509Extension(b"subjectAltName", False, san)])
        csr.set_pubkey(key)
        csr.sign(key, "sha256")
        return crypto.dump_certificate_request(crypto.FILETYPE_PEM, csr)

    @contextlib.contextmanager
    def _temporary_challenge_server(self, required):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class ChallengeHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                validation = ChallengeResponder.getSharedInstance().answer(self.path)
                if validation is None:
                    self.send_error(404)
                    return
                send_challenge_response(self, validation)

            def log_message(self, *args):
                pass

        try:
            server = HTTPServer(("", CHALLENGE_PORT), ChallengeHandler)
        except OSError as e:
            if required:
                raise RuntimeError(
                    "cannot listen on port %d for the ACME challenge: %s" % (CHALLENGE_PORT, e)
                )
            logger.warning(
                "Port %d is busy; relying on the running web server to answer ACME challenges", CHALLENGE_PORT
            )
            yield
            return
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            server.server_close()

    def _issue_with_temporary_server(self):
        with self._temporary_challenge_server(required=True):
            self._issue()

    def _issue_with_optional_temporary_server(self):
        with self._temporary_challenge_server(required=False):
            self._issue()

    def _write_file(self, path, data):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
