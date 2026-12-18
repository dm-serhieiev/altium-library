"""Native TLS for one Requests session and allowlisted transport diagnostics."""

import socket
import ssl

import requests
import truststore
from urllib3 import exceptions as http


class SystemTrustAdapter(requests.adapters.HTTPAdapter):
    """Keep the OS trust policy local to this client's HTTPS connection pools."""

    def init_poolmanager(self, *args, **kwargs):
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = True
        super().init_poolmanager(*args, ssl_context=context, **kwargs)

    def cert_verify(self, conn, url, verify, cert):
        # Requests otherwise adds its own CA bundle as extra roots. The pool
        # already has the native context. There is no user CA or mTLS option.
        if verify is not True or cert:
            raise requests.exceptions.SSLError("Unexpected TLS settings")
        conn.cert_reqs = "CERT_REQUIRED"


def _causes(error: BaseException):
    """Requests and urllib3 wrap socket errors in args, reason and causes."""
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        nested = (current.__cause__, getattr(current, "reason", None), *current.args)
        if not current.__suppress_context__:
            nested += (current.__context__,)
        pending.extend(item for item in nested if isinstance(item, BaseException))


def _certificate_reason(exc: BaseException) -> str:
    # OpenSSL verification codes and Windows CERT_E_* HRESULTs (also signed).
    code = (getattr(exc, "verify_code", 0) or 0) & 0xFFFFFFFF
    message = str(getattr(exc, "verify_message", "") or exc).casefold()
    if code in (62, 64, 0x800B010F) or any(
        s in message for s in ("hostname mismatch", "ip address mismatch", "doesn't match")
    ):
        return "Certificate hostname mismatch. Check the configured server name."
    if code == 10 or "certificate has expired" in message:
        return "Certificate has expired. Check the certificate and system clock."
    if code in (9, 0x800B0101):
        # CERT_E_EXPIRED can also mean that the certificate is not yet valid.
        return "Certificate has expired or is not yet valid. Check the system clock."
    if code in (2, 18, 19, 20, 21, 27, 0x800B0109, 0x800B010A) or any(
        s in message for s in ("unable to get local issuer", "self-signed certificate", "untrusted root")
    ):
        return ("Untrusted issuer or incomplete certificate chain. "
                "Check the server chain and the operating system trust store (Windows Certificate Store on Windows).")
    return "Check the server certificate and the operating system trust store."


def network_error(error: BaseException) -> str:
    """Never interpolate arbitrary exception text, request URLs or headers."""
    causes = tuple(_causes(error))

    def has(*types) -> bool:
        return any(isinstance(item, types) for item in causes)

    # The outer Requests message may contain only CERTIFICATE_VERIFY_FAILED,
    # while the native exception still carries a precise verification code.
    for item in causes:
        if isinstance(item, ssl.SSLCertVerificationError):
            return "TLS certificate verification failed.\nReason: " + _certificate_reason(item)
    for item in causes:
        if (
            isinstance(item, (ssl.SSLError, http.SSLError, requests.exceptions.SSLError))
            and "certificate verify failed" in str(item).casefold().replace("_", " ")
        ):
            return "TLS certificate verification failed.\nReason: " + _certificate_reason(item)
    if has(socket.gaierror, http.NameResolutionError):
        return "DNS resolution failed. Check the server name and DNS settings."
    if has(ssl.SSLError, http.SSLError, requests.exceptions.SSLError):
        return "TLS handshake or secure connection failed. Check HTTPS and server TLS settings."
    if has(requests.ReadTimeout, http.ReadTimeoutError):
        return "Read timed out. Check server responsiveness and read_timeout."
    if has(http.NewConnectionError, ConnectionRefusedError):
        return "TCP connection failed. Check the host, port and network access."
    if has(requests.ConnectTimeout, http.ConnectTimeoutError):
        return "Connection timed out. Check reachability and connect_timeout."
    if has(requests.Timeout, TimeoutError):
        return "Request timed out. Check the network and timeout settings."
    if has(requests.ConnectionError, ConnectionError):
        return "Connection failed. Check the server address and network access."
    return "HTTP transport failure. Check the server address and network settings."
