"""Postgres to Neon over WebSocket on port 443, for a server whose proxy blocks port 5432.

The BI proxy lets CONNECT through to port 443 only (tested on the Dataiku server in December
2026: Neon 443 "200 Connection established", Neon 5432 "403 Forbidden"). Neon also serves the
Postgres protocol over WebSocket at wss://<host>/v2 on port 443 (what its serverless driver uses),
so the app's own driver can still reach the Riwayat database on Neon:

    psycopg ──TCP──▶ 127.0.0.1:<port> (this bridge) ──WebSocket over TLS, through the proxy──▶ Neon

psycopg talks plain Postgres to the bridge on localhost (sslmode=disable: the hop never leaves the
process's machine), and the bridge carries the bytes to Neon inside TLS. Each database connection
gets its own WebSocket. Nothing else in the app changes: only HISTORY_DATABASE_URL is pointed at
the bridge.
"""
import base64
import os
import socket
import ssl
import threading
from typing import Dict, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

TIMEOUT = 15
_bridges: Dict[str, "Bridge"] = {}
_lock = threading.Lock()


def _bypasses_proxy(host: str) -> bool:
    for entry in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(","):
        entry = entry.strip().lstrip(".").lower()
        if entry and (host.lower() == entry or host.lower().endswith("." + entry)):
            return True
    return False


def _http_proxy(host: str):
    """The HTTPS proxy for `host` as a parsed URL, or None. Only an http(s):// proxy can CONNECT;
    the BI server's all_proxy=socks5://... is a leftover that answers nothing."""
    url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if not url or _bypasses_proxy(host):
        return None
    parsed = urlsplit(url if "://" in url else "http://" + url)
    return parsed if parsed.scheme in ("http", "https") else None


def open_tunnel(host: str, port: int = 443, timeout: float = TIMEOUT) -> socket.socket:
    """A TCP socket to host:port, through the HTTPS proxy's CONNECT when there is one."""
    proxy = _http_proxy(host)
    if proxy is None:
        return socket.create_connection((host, port), timeout=timeout)
    sock = socket.create_connection((proxy.hostname, proxy.port or 8080), timeout=timeout)
    try:
        request = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        if proxy.username:
            cred = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode()
            request += "Proxy-Authorization: Basic " + base64.b64encode(cred).decode() + "\r\n"
        sock.sendall((request + "\r\n").encode())
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = sock.recv(4096)
            if not chunk:
                break
            reply += chunk
            if len(reply) > 65536:
                break
        status = reply.split(b"\r\n", 1)[0].decode(errors="replace")
        parts = status.split()
        if len(parts) < 2 or parts[1] != "200":
            raise OSError(f"proxy menolak {host}:{port}: {status or '(tidak ada jawaban)'}")
        return sock
    except BaseException:
        sock.close()
        raise


EXTRA_CA = "DQA_EXTRA_CA"  # certificate files to trust as well, os.pathsep-separated (setup_env)


def _load_extra(ctx: ssl.SSLContext, path: str) -> None:
    """A certificate file as exported from a browser or Windows: Base-64 (PEM) or binary (DER)."""
    data = open(path, "rb").read()
    if b"-----BEGIN" in data:
        ctx.load_verify_locations(cadata=data.decode("ascii", errors="ignore"))
    else:
        ctx.load_verify_locations(cadata=data)


def ssl_context() -> ssl.SSLContext:
    """Certificates to trust: a bundle named in SSL_CERT_FILE / REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE,
    else certifi's (what httpx uses, so it is in every code env with the app), else the system's;
    plus every file in DQA_EXTRA_CA. On the BI server the system list is empty, and the proxy
    inspects HTTPS to Neon, re-signing it with Bank Indonesia's own certificate
    (December 2026): that certificate goes in DQA_EXTRA_CA."""
    ctx = None
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(name)
        if path and os.path.isfile(path):
            ctx = ssl.create_default_context(cafile=path)
            break
    if ctx is None:
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            ctx = ssl.create_default_context()
    for path in filter(None, (os.environ.get(EXTRA_CA) or "").split(os.pathsep)):
        try:
            _load_extra(ctx, path)
        except (OSError, ssl.SSLError, ValueError) as exc:
            print(f"[dqa] sertifikat {os.path.basename(path)} tidak bisa dibaca: {exc}")
    return ctx


def certificate_issuer(host: str) -> str:
    """Who signed the certificate `host` presents through the proxy, read without trusting it: Neon's
    own issuer (Let's Encrypt, Google Trust Services) or the company proxy's, when it inspects TLS."""
    try:
        raw = open_tunnel(host, 443)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
        return _issuer_of(der)
    except Exception as exc:
        return f"tidak terbaca ({type(exc).__name__})"


def _issuer_of(der: bytes) -> str:
    try:
        from cryptography import x509
        return x509.load_der_x509_certificate(der).issuer.rfc4514_string()
    except ImportError:  # no cryptography in the code env: the standard library's own decoder
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
            f.write(ssl.DER_cert_to_PEM_cert(der))
        try:
            issuer = ssl._ssl._test_decode_cert(f.name)["issuer"]
        finally:
            os.unlink(f.name)
        return ", ".join(f"{k}={v}" for rdn in issuer for k, v in rdn)


class Bridge:
    """A local listener; every connection to it becomes one WebSocket to wss://<host>/v2."""

    def __init__(self, host: str):
        self.host = host
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, name=f"neon-bridge-{self.port}", daemon=True).start()

    def _accept(self) -> None:
        while True:
            client, _ = self._listener.accept()
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _open_websocket(self):
        from websockets.sync.client import connect  # websockets comes with uvicorn[standard]

        raw = open_tunnel(self.host, 443)
        raw.settimeout(None)
        return connect(f"wss://{self.host}/v2", sock=raw, ssl=ssl_context(),
                       server_hostname=self.host, open_timeout=TIMEOUT, compression=None,
                       max_size=None, ping_interval=None)

    def _serve(self, client: socket.socket) -> None:
        try:
            ws = self._open_websocket()
        except Exception as exc:
            detail = str(exc)
            if isinstance(exc, ssl.SSLCertVerificationError):
                detail += f"; sertifikat diterbitkan oleh: {certificate_issuer(self.host)}"
            print(f"[dqa] Riwayat: koneksi ke Neon lewat port 443 gagal: {detail}")
            client.close()
            return

        def upstream() -> None:
            try:
                while True:
                    data = client.recv(65536)
                    if not data:
                        break
                    ws.send(data)
            except Exception:
                pass
            finally:
                ws.close()

        threading.Thread(target=upstream, daemon=True).start()
        try:
            for message in ws:
                client.sendall(message if isinstance(message, bytes) else message.encode())
        except Exception:
            pass
        finally:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.close()


def is_neon(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.startswith("postgres") and (parts.hostname or "").endswith(".neon.tech")


def bridged_url(url: str) -> str:
    """`url` (a Neon Postgres URL) pointed at a local bridge to the same host; any other URL as is."""
    if not is_neon(url):
        return url
    parts = urlsplit(url)
    host = parts.hostname
    with _lock:
        bridge = _bridges.get(host) or _bridges.setdefault(host, Bridge(host))
    userinfo = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
    # TLS is the WebSocket's; the Postgres hop to the bridge stays on this machine.
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("sslmode", "channel_binding")]
    query.append(("sslmode", "disable"))
    return urlunsplit((parts.scheme, f"{userinfo}127.0.0.1:{bridge.port}", parts.path,
                       urlencode(query), parts.fragment))
