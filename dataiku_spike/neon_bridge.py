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
import logging
import os
import socket
import ssl
import threading
from typing import Dict, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

log = logging.getLogger("dqa.neon_bridge")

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
        return connect(f"wss://{self.host}/v2", sock=raw, ssl=ssl.create_default_context(),
                       server_hostname=self.host, open_timeout=TIMEOUT, compression=None,
                       max_size=None, ping_interval=None)

    def _serve(self, client: socket.socket) -> None:
        try:
            ws = self._open_websocket()
        except Exception as exc:
            log.warning("Neon lewat WebSocket gagal dibuka: %s", exc)
            print(f"[dqa] Riwayat: koneksi ke Neon lewat port 443 gagal: {exc}")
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
