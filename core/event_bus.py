"""Thread-safe in-process event bus for decoupled module communication."""

from __future__ import annotations

import logging
from collections import defaultdict
from threading import RLock
from typing import Callable

logger = logging.getLogger(__name__)
Handler = Callable[[str, dict], None]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: dict[str, list[Handler]] = defaultdict(list)
        self._lock = RLock()

    def subscribe(self, event_name: str, handler: Handler) -> None:
        with self._lock:
            if handler not in self._subscribers[event_name]:
                self._subscribers[event_name].append(handler)

    def unsubscribe(self, event_name: str, handler: Handler) -> None:
        with self._lock:
            handlers = self._subscribers.get(event_name)
            if handlers and handler in handlers:
                handlers.remove(handler)

    def publish(self, event_name: str, payload: dict | None = None) -> None:
        data = payload or {}
        with self._lock:
            handlers = list(self._subscribers.get(event_name, ()))
            wildcard_handlers = list(self._subscribers.get("*", ()))

        for handler in handlers + wildcard_handlers:
            try:
                handler(event_name, data)
            except Exception:
                logger.exception("Event handler failed for '%s'", event_name)
