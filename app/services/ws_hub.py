"""WebSocket broadcast hub with per-client topic subscriptions."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Iterable, Optional

from fastapi import WebSocket, WebSocketDisconnect

from app.models import WsEnvelope

log = logging.getLogger(__name__)

ALL_WS_TOPICS: frozenset[str] = frozenset(
    {
        "session",
        "capture.console",
        "capture.network",
        "capture.screenshot",
        "capture.download",
        "vpn",
        "metrics",
        "codegen",
        "qa_run",
    }
)


def parse_topic_filter(topics: Optional[Iterable[str] | str]) -> Optional[set[str]]:
    """
    Normalize topic subscriptions into a set of topic names, or None for all topics.
    Accepts None, comma-separated string, or iterable of strings.
    """
    if topics is None:
        return None
    raw_items: list[str]
    if isinstance(topics, str):
        raw_items = [part.strip() for part in topics.split(",")]
    else:
        raw_items = []
        for item in topics:
            for part in str(item).split(","):
                raw_items.append(part.strip())

    cleaned = {item for item in raw_items if item}
    if not cleaned or "*" in cleaned or "all" in cleaned:
        return None
    return cleaned


class WsHub:
    """Manages active WebSocket clients, topic filters, and safe fan-out broadcasts."""

    def __init__(self, send_timeout_sec: float = 2.0) -> None:
        self._send_timeout_sec = max(0.2, float(send_timeout_sec))
        self._clients: dict[WebSocket, Optional[set[str]]] = {}
        self._lock = asyncio.Lock()

    @property
    def connection_count(self) -> int:
        return len(self._clients)

    async def connect(
        self,
        websocket: WebSocket,
        topics: Optional[Iterable[str] | str] = None,
    ) -> None:
        await websocket.accept()
        topic_filter = parse_topic_filter(topics)
        async with self._lock:
            self._clients[websocket] = topic_filter

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.pop(websocket, None)

    async def set_topics(
        self,
        websocket: WebSocket,
        topics: Optional[Iterable[str] | str],
    ) -> Optional[set[str]]:
        topic_filter = parse_topic_filter(topics)
        async with self._lock:
            if websocket in self._clients:
                self._clients[websocket] = topic_filter
        return topic_filter

    async def update_topics_from_message(self, websocket: WebSocket, payload: dict[str, Any]) -> None:
        if "subscribe" in payload:
            sub = payload.get("subscribe")
            await self.set_topics(websocket, sub if isinstance(sub, (list, str)) else None)
            return

        if "topics" in payload:
            sub = payload.get("topics")
            await self.set_topics(websocket, sub if isinstance(sub, (list, str)) else None)
            return

        if "unsubscribe" in payload:
            unsub = parse_topic_filter(payload.get("unsubscribe"))
            if unsub:
                async with self._lock:
                    if websocket in self._clients:
                        current = self._clients[websocket]
                        base = set(ALL_WS_TOPICS) if current is None else set(current)
                        self._clients[websocket] = base - unsub

    async def handle_client(
        self,
        websocket: WebSocket,
        initial_topics: Optional[Iterable[str] | str] = None,
    ) -> None:
        """Accept and service a WebSocket client until disconnect."""
        await self.connect(websocket, topics=initial_topics)
        try:
            while True:
                raw_text = await websocket.receive_text()
                try:
                    payload = json.loads(raw_text)
                except Exception:
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("ping") is True or payload.get("type") == "ping":
                    try:
                        await websocket.send_json({"type": "pong"})
                    except Exception:
                        break
                    continue
                await self.update_topics_from_message(websocket, payload)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            log.debug("WebSocket client loop ended: %s", exc)
        finally:
            await self.disconnect(websocket)

    async def broadcast(self, envelope: WsEnvelope) -> int:
        """Broadcast a WsEnvelope to all matching connected clients and prune dead sockets."""
        async with self._lock:
            targets = [
                ws
                for ws, subscribed in self._clients.items()
                if subscribed is None or envelope.topic in subscribed
            ]

        if not targets:
            return 0

        payload = envelope.model_dump()
        delivered = 0
        dead: list[WebSocket] = []

        for ws in targets:
            try:
                await asyncio.wait_for(ws.send_json(payload), timeout=self._send_timeout_sec)
                delivered += 1
            except Exception:
                dead.append(ws)

        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.pop(ws, None)

        return delivered

    async def event_callback(self, envelope: WsEnvelope) -> None:
        """EventCallback-compatible entrypoint for backend services."""
        await self.broadcast(envelope)

    async def close_all(self) -> None:
        async with self._lock:
            sockets = list(self._clients.keys())
            self._clients.clear()

        for ws in sockets:
            try:
                await ws.close(code=1001)
            except Exception:
                pass


__all__ = [
    "ALL_WS_TOPICS",
    "WsHub",
    "parse_topic_filter",
]
