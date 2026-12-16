"""Local TCP proxy router supporting HTTP CONNECT/forward, SOCKS5, and Direct upstreams."""

from __future__ import annotations

import asyncio
import base64
import inspect
import ipaddress
import logging
import struct
import urllib.parse
from typing import Any, Callable, Optional

from app.config import validate_bind_host
from app.models import ProxyCounters, UpstreamTarget

log = logging.getLogger(__name__)

_HEADER_MAX_BYTES = 65536
_BUFFER_SIZE = 65536
_CONNECT_TIMEOUT_SEC = 15.0


class ProxyRouter:
    """Loopback TCP forwarder with hot-swappable upstreams and exact byte counters."""

    def __init__(
        self,
        upstream: Optional[UpstreamTarget] = None,
        bind_host: str = "127.0.0.1",
        on_error_callback: Optional[Callable[[UpstreamTarget, Exception], Any]] = None,
        on_bytes_callback: Optional[Callable[[int, int, ProxyCounters], Any]] = None,
    ) -> None:
        self._bind_host = validate_bind_host(bind_host)
        if self._bind_host != "127.0.0.1":
            # ProxyRouter is internal-only and must bind strictly to loopback 127.0.0.1.
            raise ValueError(f"ProxyRouter bind_host must be '127.0.0.1', got {bind_host!r}")

        self._upstream: UpstreamTarget = (
            upstream.model_copy(deep=True)
            if upstream is not None
            else UpstreamTarget(kind="direct", label="direct")
        )
        self._on_error_callback = on_error_callback
        self._on_bytes_callback = on_bytes_callback

        self._server: Optional[asyncio.AbstractServer] = None
        self._port: Optional[int] = None
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._active_writers: set[asyncio.StreamWriter] = set()

        self._bytes_tx: int = 0
        self._bytes_rx: int = 0
        self._connect_count: int = 0
        self._connect_errors: int = 0
        self._stopped: bool = False

    @property
    def port(self) -> Optional[int]:
        return self._port

    @property
    def bind_host(self) -> str:
        return self._bind_host

    @property
    def local_url(self) -> Optional[str]:
        if self._port is None:
            return None
        return f"http://{self._bind_host}:{self._port}"

    @property
    def current_upstream(self) -> UpstreamTarget:
        return self._upstream.model_copy(deep=True)

    async def start(self) -> int:
        """Start listening on 127.0.0.1:<ephemeral_port> and return the bound port."""
        if self._server is not None and self._port is not None:
            return self._port
        self._stopped = False
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._bind_host,
            port=0,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("ProxyRouter failed to bind a listening socket.")
        self._port = int(sockets[0].getsockname()[1])
        log.debug("ProxyRouter listening on %s:%d", self._bind_host, self._port)
        return self._port

    async def stop(self) -> None:
        """Stop accepting new connections and close all active tunnels."""
        self._stopped = True
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        await self._close_active_tunnels()
        self._port = None

    async def set_upstream(self, upstream: UpstreamTarget) -> None:
        """Switch upstream target for all new connections and optionally close active tunnels."""
        self._upstream = upstream.model_copy(deep=True)
        if upstream.close_active_tunnels:
            await self._close_active_tunnels()

    def get_counters(self) -> ProxyCounters:
        """Return exact socket-level byte and connection counters."""
        return ProxyCounters(
            bytes_tx=self._bytes_tx,
            bytes_rx=self._bytes_rx,
            connect_count=self._connect_count,
            connect_errors=self._connect_errors,
        )

    async def _close_active_tunnels(self) -> None:
        writers = list(self._active_writers)
        for writer in writers:
            try:
                writer.close()
            except Exception:
                pass

        tasks = [t for t in self._active_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _emit_error(self, target: UpstreamTarget, exc: Exception) -> None:
        if self._on_error_callback is None:
            return
        try:
            res = self._on_error_callback(target, exc)
            if inspect.isawaitable(res):
                asyncio.create_task(res)
        except Exception:
            log.debug("ProxyRouter on_error_callback failed", exc_info=True)

    def _record_bytes(self, delta_tx: int, delta_rx: int) -> None:
        if delta_tx <= 0 and delta_rx <= 0:
            return
        self._bytes_tx += max(0, delta_tx)
        self._bytes_rx += max(0, delta_rx)
        if self._on_bytes_callback is not None:
            try:
                res = self._on_bytes_callback(delta_tx, delta_rx, self.get_counters())
                if inspect.isawaitable(res):
                    asyncio.create_task(res)
            except Exception:
                log.debug("ProxyRouter on_bytes_callback failed", exc_info=True)

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        self._active_writers.add(client_writer)

        upstream_writer: Optional[asyncio.StreamWriter] = None
        target = self._upstream.model_copy(deep=True)

        try:
            header_bytes, leftover = await self._read_http_head(client_reader)
            if not header_bytes:
                return

            first_line, headers = self._parse_http_head(header_bytes)
            parts = first_line.split(" ", 2)
            if len(parts) < 2:
                await self._send_error(client_writer, 400, "Bad Request")
                return

            method = parts[0].upper()
            request_target = parts[1]
            http_version = parts[2] if len(parts) == 3 else "HTTP/1.1"

            self._connect_count += 1

            if method == "CONNECT":
                dest_host, dest_port = self._parse_host_port(request_target, default_port=443)
                upstream_reader, upstream_writer, pre_rx = await self._open_tunnel(
                    target=target,
                    dest_host=dest_host,
                    dest_port=dest_port,
                )
                self._active_writers.add(upstream_writer)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()

                if leftover:
                    upstream_writer.write(leftover)
                    await upstream_writer.drain()
                    self._record_bytes(len(leftover), 0)
                if pre_rx:
                    client_writer.write(pre_rx)
                    await client_writer.drain()
                    self._record_bytes(0, len(pre_rx))

                await self._relay_bidirectional(
                    client_reader=client_reader,
                    client_writer=client_writer,
                    upstream_reader=upstream_reader,
                    upstream_writer=upstream_writer,
                )
            else:
                dest_host, dest_port, path_with_query = self._parse_http_request_target(
                    request_target, headers
                )
                if target.kind == "http":
                    upstream_reader, upstream_writer = await self._connect_upstream_tcp(
                        target.host, target.port
                    )
                    self._active_writers.add(upstream_writer)
                    outbound_head = self._build_http_proxy_request(
                        method=method,
                        request_target=request_target,
                        http_version=http_version,
                        headers=headers,
                        target=target,
                    )
                elif target.kind == "socks5":
                    upstream_reader, upstream_writer = await self._open_socks5_tunnel(
                        target=target,
                        dest_host=dest_host,
                        dest_port=dest_port,
                    )
                    self._active_writers.add(upstream_writer)
                    outbound_head = self._build_origin_http_request(
                        method=method,
                        path_with_query=path_with_query,
                        http_version=http_version,
                        headers=headers,
                        dest_host=dest_host,
                        dest_port=dest_port,
                    )
                else:
                    upstream_reader, upstream_writer = await self._connect_upstream_tcp(
                        dest_host, dest_port
                    )
                    self._active_writers.add(upstream_writer)
                    outbound_head = self._build_origin_http_request(
                        method=method,
                        path_with_query=path_with_query,
                        http_version=http_version,
                        headers=headers,
                        dest_host=dest_host,
                        dest_port=dest_port,
                    )

                payload = outbound_head + leftover
                upstream_writer.write(payload)
                await upstream_writer.drain()
                self._record_bytes(len(payload), 0)

                await self._relay_bidirectional(
                    client_reader=client_reader,
                    client_writer=client_writer,
                    upstream_reader=upstream_reader,
                    upstream_writer=upstream_writer,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._connect_errors += 1
            self._emit_error(target, exc)
            log.debug("ProxyRouter tunnel error (%s): %s", target.label or target.kind, exc)
            try:
                await self._send_error(client_writer, 502, "Bad Gateway")
            except Exception:
                pass
        finally:
            self._active_writers.discard(client_writer)
            try:
                client_writer.close()
            except Exception:
                pass
            if upstream_writer is not None:
                self._active_writers.discard(upstream_writer)
                try:
                    upstream_writer.close()
                except Exception:
                    pass
            if task is not None:
                self._active_tasks.discard(task)

    async def _read_http_head(self, reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        buf = bytearray()
        while len(buf) < _HEADER_MAX_BYTES:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=_CONNECT_TIMEOUT_SEC)
            if not chunk:
                return b"", b""
            buf.extend(chunk)
            sep_idx = buf.find(b"\r\n\r\n")
            if sep_idx != -1:
                head = bytes(buf[: sep_idx + 4])
                rest = bytes(buf[sep_idx + 4 :])
                return head, rest
            lf_idx = buf.find(b"\n\n")
            if lf_idx != -1:
                head = bytes(buf[: lf_idx + 2])
                rest = bytes(buf[lf_idx + 2 :])
                return head, rest
        raise ValueError("HTTP request header exceeded maximum size")

    def _parse_http_head(self, head_bytes: bytes) -> tuple[str, list[tuple[str, str]]]:
        text = head_bytes.decode("latin-1", errors="replace")
        lines = text.splitlines()
        if not lines:
            raise ValueError("Empty HTTP request")
        first_line = lines[0].strip()
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if not line.strip():
                continue
            if ":" in line:
                name, val = line.split(":", 1)
                headers.append((name.strip(), val.strip()))
        return first_line, headers

    def _parse_host_port(self, authority: str, default_port: int) -> tuple[str, int]:
        cleaned = authority.strip()
        if cleaned.startswith("["):
            end_bracket = cleaned.find("]")
            if end_bracket == -1:
                raise ValueError(f"Invalid IPv6 host: {authority!r}")
            host = cleaned[1:end_bracket]
            rest = cleaned[end_bracket + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, default_port
        if ":" in cleaned:
            host, port_str = cleaned.rsplit(":", 1)
            if port_str.isdigit():
                return host, int(port_str)
        return cleaned, default_port

    def _parse_http_request_target(
        self,
        request_target: str,
        headers: list[tuple[str, str]],
    ) -> tuple[str, int, str]:
        if request_target.startswith("http://") or request_target.startswith("https://"):
            parsed = urllib.parse.urlsplit(request_target)
            if not parsed.hostname:
                raise ValueError(f"Missing hostname in URL: {request_target!r}")
            default_port = 443 if parsed.scheme.lower() == "https" else 80
            port = parsed.port or default_port
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            return parsed.hostname, port, path

        host_hdr = next((v for k, v in headers if k.lower() == "host"), "")
        if not host_hdr:
            raise ValueError(f"Cannot determine destination host for {request_target!r}")
        host, port = self._parse_host_port(host_hdr, default_port=80)
        return host, port, request_target or "/"

    def _build_proxy_auth_header(self, target: UpstreamTarget) -> Optional[str]:
        if target.username is None and target.password is None:
            return None
        user = target.username or ""
        pw = target.password or ""
        if not user and not pw:
            return None
        token = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def _build_http_proxy_request(
        self,
        method: str,
        request_target: str,
        http_version: str,
        headers: list[tuple[str, str]],
        target: UpstreamTarget,
    ) -> bytes:
        auth_value = self._build_proxy_auth_header(target)
        out_lines = [f"{method} {request_target} {http_version}"]
        for name, val in headers:
            if name.lower() == "proxy-authorization" and auth_value is not None:
                continue
            out_lines.append(f"{name}: {val}")
        if auth_value is not None:
            out_lines.append(f"Proxy-Authorization: {auth_value}")
        return ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")

    def _build_origin_http_request(
        self,
        method: str,
        path_with_query: str,
        http_version: str,
        headers: list[tuple[str, str]],
        dest_host: str,
        dest_port: int,
    ) -> bytes:
        out_lines = [f"{method} {path_with_query} {http_version}"]
        has_host = False
        for name, val in headers:
            low = name.lower()
            if low in {"proxy-connection", "proxy-authorization"}:
                continue
            if low == "host":
                has_host = True
            out_lines.append(f"{name}: {val}")
        if not has_host:
            host_val = dest_host if dest_port in (80, 443) else f"{dest_host}:{dest_port}"
            out_lines.append(f"Host: {host_val}")
        return ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")

    async def _connect_upstream_tcp(
        self,
        host: Optional[str],
        port: Optional[int],
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not host or not port:
            raise ValueError("Upstream host and port are required")
        return await asyncio.wait_for(
            asyncio.open_connection(host, int(port)),
            timeout=_CONNECT_TIMEOUT_SEC,
        )

    async def _open_tunnel(
        self,
        target: UpstreamTarget,
        dest_host: str,
        dest_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes]:
        if target.kind == "direct":
            reader, writer = await self._connect_upstream_tcp(dest_host, dest_port)
            return reader, writer, b""
        if target.kind == "socks5":
            reader, writer = await self._open_socks5_tunnel(target, dest_host, dest_port)
            return reader, writer, b""
        if target.kind == "http":
            return await self._open_http_connect_tunnel(target, dest_host, dest_port)
        raise ValueError(f"Unsupported upstream kind: {target.kind!r}")

    async def _open_http_connect_tunnel(
        self,
        target: UpstreamTarget,
        dest_host: str,
        dest_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes]:
        reader, writer = await self._connect_upstream_tcp(target.host, target.port)
        try:
            authority = f"[{dest_host}]:{dest_port}" if ":" in dest_host else f"{dest_host}:{dest_port}"
            lines = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
            ]
            auth_val = self._build_proxy_auth_header(target)
            if auth_val:
                lines.append(f"Proxy-Authorization: {auth_val}")
            req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
            writer.write(req)
            await writer.drain()

            resp_head, rest = await self._read_http_head(reader)
            if not resp_head:
                raise ConnectionError("Upstream HTTP proxy closed connection during CONNECT")
            status_line = resp_head.decode("latin-1", errors="replace").splitlines()[0]
            parts = status_line.split(" ", 2)
            code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if not (200 <= code < 300):
                raise ConnectionError(f"Upstream HTTP proxy rejected CONNECT: {status_line}")
            return reader, writer, rest
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            raise

    async def _open_socks5_tunnel(
        self,
        target: UpstreamTarget,
        dest_host: str,
        dest_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await self._connect_upstream_tcp(target.host, target.port)
        try:
            has_auth = bool(target.username or target.password)
            if has_auth:
                writer.write(b"\x05\x02\x00\x02")
            else:
                writer.write(b"\x05\x01\x00")
            await writer.drain()

            greeting_resp = await asyncio.wait_for(
                reader.readexactly(2), timeout=_CONNECT_TIMEOUT_SEC
            )
            ver, method = greeting_resp[0], greeting_resp[1]
            if ver != 5:
                raise ConnectionError(f"Unexpected SOCKS version {ver}")
            if method == 0xFF:
                raise ConnectionError("SOCKS5 server rejected all authentication methods")

            if method == 0x02:
                user_b = (target.username or "").encode("utf-8")
                pw_b = (target.password or "").encode("utf-8")
                if len(user_b) > 255 or len(pw_b) > 255:
                    raise ValueError("SOCKS5 username/password exceeds 255 bytes")
                auth_pkt = (
                    bytes([0x01, len(user_b)]) + user_b + bytes([len(pw_b)]) + pw_b
                )
                writer.write(auth_pkt)
                await writer.drain()
                auth_resp = await asyncio.wait_for(
                    reader.readexactly(2), timeout=_CONNECT_TIMEOUT_SEC
                )
                if auth_resp[0] != 0x01 or auth_resp[1] != 0x00:
                    raise ConnectionError("SOCKS5 username/password authentication failed")
            elif method != 0x00:
                raise ConnectionError(f"Unsupported SOCKS5 auth method: {method}")

            addr_payload = self._encode_socks5_addr(dest_host, dest_port)
            writer.write(b"\x05\x01\x00" + addr_payload)
            await writer.drain()

            reply_head = await asyncio.wait_for(
                reader.readexactly(4), timeout=_CONNECT_TIMEOUT_SEC
            )
            if reply_head[0] != 0x05 or reply_head[1] != 0x00:
                raise ConnectionError(f"SOCKS5 CONNECT failed with reply code {reply_head[1]}")

            atyp = reply_head[3]
            if atyp == 0x01:
                await asyncio.wait_for(reader.readexactly(4 + 2), timeout=_CONNECT_TIMEOUT_SEC)
            elif atyp == 0x03:
                ln = (await asyncio.wait_for(reader.readexactly(1), timeout=_CONNECT_TIMEOUT_SEC))[0]
                await asyncio.wait_for(reader.readexactly(ln + 2), timeout=_CONNECT_TIMEOUT_SEC)
            elif atyp == 0x04:
                await asyncio.wait_for(reader.readexactly(16 + 2), timeout=_CONNECT_TIMEOUT_SEC)
            else:
                raise ConnectionError(f"Unknown SOCKS5 ATYP {atyp}")

            return reader, writer
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            raise

    def _encode_socks5_addr(self, host: str, port: int) -> bytes:
        try:
            ip_obj = ipaddress.ip_address(host)
            if isinstance(ip_obj, ipaddress.IPv4Address):
                return b"\x01" + ip_obj.packed + struct.pack("!H", port)
            return b"\x04" + ip_obj.packed + struct.pack("!H", port)
        except ValueError:
            host_b = host.encode("idna")
            if len(host_b) > 255:
                raise ValueError("Destination hostname exceeds 255 bytes")
            return b"\x03" + bytes([len(host_b)]) + host_b + struct.pack("!H", port)

    async def _relay_bidirectional(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def _pipe(
            src: asyncio.StreamReader,
            dst: asyncio.StreamWriter,
            is_tx: bool,
        ) -> None:
            try:
                while True:
                    data = await src.read(_BUFFER_SIZE)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
                    if is_tx:
                        self._record_bytes(len(data), 0)
                    else:
                        self._record_bytes(0, len(data))
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        t_tx = asyncio.create_task(_pipe(client_reader, upstream_writer, True))
        t_rx = asyncio.create_task(_pipe(upstream_reader, client_writer, False))
        try:
            await asyncio.gather(t_tx, t_rx)
        except asyncio.CancelledError:
            t_tx.cancel()
            t_rx.cancel()
            await asyncio.gather(t_tx, t_rx, return_exceptions=True)
            raise

    async def _send_error(self, writer: asyncio.StreamWriter, code: int, reason: str) -> None:
        body = f"{code} {reason}\r\n".encode("ascii")
        resp = (
            f"HTTP/1.1 {code} {reason}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()


__all__ = ["ProxyRouter"]
