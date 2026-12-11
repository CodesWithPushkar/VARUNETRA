"""Redis + In-Memory Queue and Pub/Sub Broker for VARUNETRA."""
from __future__ import annotations

import logging
import os
import queue
import socket
import threading
import time
from typing import Dict, Iterator, List, Optional
from urllib.parse import urlparse

from .contracts import CHANNEL_EVENTS, EVENT_PIPELINE_FAILED, QUEUE_DLQ, EventMessage, JobMessage

log = logging.getLogger("varunetra.broker")


class BaseBroker:
    """Common interface for Queue (RPUSH/BLPOP) + Pub/Sub (PUBLISH/SUBSCRIBE)."""

    def enqueue(self, queue_name: str, job: JobMessage) -> None:
        raise NotImplementedError

    def dequeue(self, queue_name: str, timeout_s: int = 5) -> Optional[JobMessage]:
        raise NotImplementedError

    def queue_length(self, queue_name: str) -> int:
        raise NotImplementedError

    def publish(self, channel: str, event: EventMessage) -> int:
        raise NotImplementedError

    def subscribe(self, channel: str) -> Iterator[EventMessage]:
        raise NotImplementedError

    def mark_if_new(self, key: str, ttl_seconds: int = 86400) -> bool:
        """Return True if this idempotency key has not been seen yet."""
        raise NotImplementedError

    def handle_failure(self, queue_name: str, job: JobMessage, exc: Exception) -> str:
        """Retry with attempt increment up to max_attempts, then move to DLQ."""
        job.attempt += 1
        job.error = f"{type(exc).__name__}: {exc}"
        job.source_queue = queue_name
        if job.attempt < job.max_attempts:
            self.enqueue(queue_name, job)
            log.warning(
                "Job %s (%s) failed on %s (attempt %d/%d) -> re-queued: %s",
                job.job_id,
                job.job_type,
                queue_name,
                job.attempt,
                job.max_attempts,
                job.error,
            )
            return "retried"

        self.enqueue(QUEUE_DLQ, job)
        self.publish(
            CHANNEL_EVENTS,
            EventMessage(
                event_type=EVENT_PIPELINE_FAILED,
                payload={
                    "job_id": job.job_id,
                    "job_type": job.job_type,
                    "source_queue": queue_name,
                    "attempts": job.attempt,
                    "error": job.error,
                },
            ),
        )
        log.error(
            "Job %s (%s) exhausted %d attempts on %s -> moved to DLQ: %s",
            job.job_id,
            job.job_type,
            job.max_attempts,
            queue_name,
            job.error,
        )
        return "dlq"


# ---------------------------------------------------------------------------
# In-Memory Broker (instant local testing without Redis/Docker)
# ---------------------------------------------------------------------------
class InMemoryBroker(BaseBroker):
    """Thread-safe in-process queues + Pub/Sub fan-out for tests and dry runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: Dict[str, queue.Queue[str]] = {}
        self._subscribers: Dict[str, List[queue.Queue[Optional[str]]]] = {}
        self._seen: Dict[str, float] = {}

    def _q(self, name: str) -> queue.Queue[str]:
        with self._lock:
            if name not in self._queues:
                self._queues[name] = queue.Queue()
            return self._queues[name]

    def enqueue(self, queue_name: str, job: JobMessage) -> None:
        self._q(queue_name).put(job.to_json())

    def dequeue(self, queue_name: str, timeout_s: int = 1) -> Optional[JobMessage]:
        try:
            raw = self._q(queue_name).get(timeout=timeout_s)
            return JobMessage.from_json(raw)
        except queue.Empty:
            return None

    def queue_length(self, queue_name: str) -> int:
        return self._q(queue_name).qsize()

    def publish(self, channel: str, event: EventMessage) -> int:
        raw = event.to_json()
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
        for sub_q in subs:
            sub_q.put(raw)
        return len(subs)

    def subscribe(self, channel: str) -> Iterator[EventMessage]:
        sub_q: queue.Queue[Optional[str]] = queue.Queue()
        with self._lock:
            self._subscribers.setdefault(channel, []).append(sub_q)
        try:
            while True:
                raw = sub_q.get()
                if raw is None:
                    break
                yield EventMessage.from_json(raw)
        finally:
            with self._lock:
                if channel in self._subscribers and sub_q in self._subscribers[channel]:
                    self._subscribers[channel].remove(sub_q)

    def close_subscribers(self, channel: str) -> None:
        with self._lock:
            for sub_q in self._subscribers.get(channel, []):
                sub_q.put(None)

    def mark_if_new(self, key: str, ttl_seconds: int = 86400) -> bool:
        now = time.monotonic()
        with self._lock:
            exp = self._seen.get(key)
            if exp is not None and exp > now:
                return False
            self._seen[key] = now + ttl_seconds
            return True


# ---------------------------------------------------------------------------
# Minimal Zero-Dependency RESP2 Socket Client (fallback if redis-py not installed)
# ---------------------------------------------------------------------------
class _RespClient:
    """Tiny thread-safe RESP2 TCP client supporting RPUSH, BLPOP, LLEN, PUBLISH, SUBSCRIBE, SET NX EX."""

    def __init__(self, host: str, port: int, password: Optional[str] = None, db: int = 0) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.db = db
        self._lock = threading.Lock()

    def _connect(self, timeout: Optional[float] = 10.0) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        if self.password:
            self._send_cmd(sock, "AUTH", self.password)
            self._read_reply(sock.makefile("rb"))
        if self.db:
            self._send_cmd(sock, "SELECT", str(self.db))
            self._read_reply(sock.makefile("rb"))
        return sock

    @staticmethod
    def _send_cmd(sock: socket.socket, *args: object) -> None:
        parts = [f"*{len(args)}\r\n".encode("utf-8")]
        for a in args:
            b = a if isinstance(a, bytes) else str(a).encode("utf-8")
            parts.append(f"${len(b)}\r\n".encode("utf-8"))
            parts.append(b + b"\r\n")
        sock.sendall(b"".join(parts))

    @classmethod
    def _read_reply(cls, rfile) -> object:
        line = rfile.readline()
        if not line:
            raise ConnectionError("Redis closed connection")
        prefix = line[:1]
        body = line[1:-2]
        if prefix == b"+":
            return body.decode("utf-8")
        if prefix == b"-":
            raise RuntimeError(body.decode("utf-8"))
        if prefix == b":":
            return int(body)
        if prefix == b"$":
            n = int(body)
            if n == -1:
                return None
            data = rfile.read(n)
            rfile.read(2)  # CRLF
            return data.decode("utf-8")
        if prefix == b"*":
            count = int(body)
            if count == -1:
                return None
            return [cls._read_reply(rfile) for _ in range(count)]
        raise RuntimeError(f"Unexpected RESP prefix: {prefix!r}")

    def execute(self, *args: object, timeout: Optional[float] = 15.0) -> object:
        with self._lock:
            with self._connect(timeout=timeout) as sock:
                self._send_cmd(sock, *args)
                return self._read_reply(sock.makefile("rb"))

    def subscribe_stream(self, channel: str) -> Iterator[str]:
        sock = self._connect(timeout=None)
        try:
            self._send_cmd(sock, "SUBSCRIBE", channel)
            rfile = sock.makefile("rb")
            while True:
                msg = self._read_reply(rfile)
                if isinstance(msg, list) and len(msg) == 3 and msg[0] == "message":
                    yield str(msg[2])
        finally:
            sock.close()


class RedisBroker(BaseBroker):
    """Redis-backed broker using redis-py when installed, or built-in RESP2 socket fallback."""

    def __init__(self, redis_url: str = "redis://localhost:6379/0") -> None:
        self.redis_url = redis_url
        self._client = None
        try:
            import redis  # type: ignore

            self._client = redis.Redis.from_url(redis_url, decode_responses=True)
            log.debug("Using redis-py client for %s", redis_url)
        except ImportError:
            parsed = urlparse(redis_url)
            host = parsed.hostname or "localhost"
            port = parsed.port or 6379
            db = int(parsed.path.lstrip("/") or "0")
            self._resp = _RespClient(host=host, port=port, password=parsed.password, db=db)
            log.debug("redis-py not installed; using built-in RESP2 client for %s:%d/%d", host, port, db)

    def enqueue(self, queue_name: str, job: JobMessage) -> None:
        raw = job.to_json()
        if self._client is not None:
            self._client.rpush(queue_name, raw)
        else:
            self._resp.execute("RPUSH", queue_name, raw)

    def dequeue(self, queue_name: str, timeout_s: int = 5) -> Optional[JobMessage]:
        if self._client is not None:
            item = self._client.blpop(queue_name, timeout=timeout_s)
            if not item:
                return None
            return JobMessage.from_json(item[1])
        res = self._resp.execute("BLPOP", queue_name, timeout_s, timeout=max(timeout_s + 5, 10))
        if not res or not isinstance(res, list) or len(res) < 2:
            return None
        return JobMessage.from_json(str(res[1]))

    def queue_length(self, queue_name: str) -> int:
        if self._client is not None:
            return int(self._client.llen(queue_name))
        return int(self._resp.execute("LLEN", queue_name))  # type: ignore[arg-type]

    def publish(self, channel: str, event: EventMessage) -> int:
        raw = event.to_json()
        if self._client is not None:
            return int(self._client.publish(channel, raw))
        return int(self._resp.execute("PUBLISH", channel, raw))  # type: ignore[arg-type]

    def subscribe(self, channel: str) -> Iterator[EventMessage]:
        if self._client is not None:
            pubsub = self._client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(channel)
            try:
                for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        yield EventMessage.from_json(str(msg["data"]))
            finally:
                pubsub.close()
            return
        for raw in self._resp.subscribe_stream(channel):
            yield EventMessage.from_json(raw)

    def mark_if_new(self, key: str, ttl_seconds: int = 86400) -> bool:
        redis_key = f"varunetra:seen:{key}"
        if self._client is not None:
            return bool(self._client.set(redis_key, "1", nx=True, ex=ttl_seconds))
        res = self._resp.execute("SET", redis_key, "1", "NX", "EX", ttl_seconds)
        return res == "OK"


def create_broker(redis_url: Optional[str] = None) -> BaseBroker:
    """Factory: returns InMemoryBroker if REDIS_URL='memory://', else RedisBroker."""
    url = (redis_url or os.getenv("REDIS_URL", "redis://localhost:6379/0")).strip()
    if url.startswith("memory://"):
        return InMemoryBroker()
    return RedisBroker(url)
