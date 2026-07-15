"""
Redis client for session state management with in-memory fallback.

Provides:
- Connection pool (singleton) with graceful degradation
- get_redis() for direct access (returns None if Redis unavailable)
- SessionStore class for structured session operations
- InMemoryStore fallback when Redis is down

Architecture:
- On startup, tries to connect to Redis
- If Redis is unavailable, falls back to a thread-safe in-memory dict
- All operations are wrapped to handle Redis failures gracefully
"""

import json
import logging
import threading
import time
from typing import Any

import redis
from src.config.settings import settings

logger = logging.getLogger(__name__)

# ─── Connection Pool (singleton) ────────────────────────────────────────────────

_pool: redis.ConnectionPool | None = None
_redis_available: bool = True
_redis_check_lock = threading.Lock()
_last_redis_check: float = 0.0
_REDIS_RETRY_INTERVAL = 30.0  # Retry connecting every 30 seconds


def _get_pool() -> redis.ConnectionPool:
    global _pool
    if _pool is None:
        _pool = redis.ConnectionPool(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            password=settings.REDIS_PASSWORD or None,
            decode_responses=True,
            max_connections=20,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
    return _pool


def _check_redis_available() -> bool:
    """Check if Redis is reachable. Caches result for _REDIS_RETRY_INTERVAL seconds."""
    global _redis_available, _last_redis_check

    now = time.time()
    if now - _last_redis_check < _REDIS_RETRY_INTERVAL:
        return _redis_available

    with _redis_check_lock:
        # Double-check after acquiring lock
        if time.time() - _last_redis_check < _REDIS_RETRY_INTERVAL:
            return _redis_available

        try:
            r = redis.Redis(connection_pool=_get_pool())
            r.ping()
            if not _redis_available:
                logger.info("[REDIS] Connection restored — switching back to Redis")
            _redis_available = True
        except (redis.ConnectionError, redis.TimeoutError, OSError):
            if _redis_available:
                logger.warning(
                    "[REDIS] Connection failed — falling back to in-memory store"
                )
            _redis_available = False

        _last_redis_check = time.time()

    return _redis_available


def get_redis() -> redis.Redis | None:
    """Get a Redis client from the connection pool. Returns None if unavailable."""
    if not _check_redis_available():
        return None
    return redis.Redis(connection_pool=_get_pool())


def is_redis_available() -> bool:
    """Public check for Redis availability."""
    return _check_redis_available()


# ─── In-Memory Fallback Store ───────────────────────────────────────────────────


class _InMemoryBackend:
    """Thread-safe in-memory key-value store that mimics Redis operations."""

    def __init__(self):
        self._data: dict[
            str, tuple[str, float | None]
        ] = {}  # key → (value, expiry_timestamp)
        self._lock = threading.Lock()

    def get(self, key: str) -> str | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, expiry = entry
            if expiry and time.time() > expiry:
                del self._data[key]
                return None
            return value

    def set(
        self, key: str, value: str, ex: int | None = None, nx: bool = False
    ) -> bool:
        with self._lock:
            if nx and key in self._data:
                existing_val, existing_exp = self._data[key]
                if existing_exp is None or time.time() <= existing_exp:
                    return False
                # Key expired, allow overwrite

            expiry = time.time() + ex if ex else None
            self._data[key] = (value, expiry)
            return True

    def setex(self, key: str, ttl: int, value: str) -> None:
        with self._lock:
            self._data[key] = (value, time.time() + ttl)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def exists(self, key: str) -> int:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return 0
            _, expiry = entry
            if expiry and time.time() > expiry:
                del self._data[key]
                return 0
            return 1

    def keys(self, pattern: str) -> list[str]:
        """Simple glob pattern matching (only supports prefix:* patterns)."""
        import fnmatch

        with self._lock:
            now = time.time()
            results = []
            expired_keys = []
            for k, (_, expiry) in self._data.items():
                if expiry and now > expiry:
                    expired_keys.append(k)
                    continue
                if fnmatch.fnmatch(k, pattern):
                    results.append(k)
            # Cleanup expired
            for k in expired_keys:
                del self._data[k]
            return results

    def cleanup_expired(self) -> None:
        """Remove all expired keys."""
        with self._lock:
            now = time.time()
            expired = [k for k, (_, exp) in self._data.items() if exp and now > exp]
            for k in expired:
                del self._data[k]


# Singleton in-memory backend
_memory_backend = _InMemoryBackend()


# ─── Session Store ──────────────────────────────────────────────────────────────

SESSION_TTL = 3600  # 1 hour sliding TTL
PENDING_BOOKING_TTL = 1800  # 30 minutes for pending booking locks


def _ns(key: str) -> str:
    """Prefix a key with the configured Redis namespace."""
    return f"{settings.REDIS_NAMESPACE}:{key}"


class SessionStore:
    """
    Session store with Redis + in-memory fallback.

    Key schema (all prefixed with namespace):
        {ns}:session:{session_id}           → JSON hash of conversation state
        {ns}:pending_booking:{doctor_id}:{iso_datetime} → session_id (slot lock)

    When Redis is unavailable, all operations transparently use the in-memory backend.
    When Redis comes back, new operations use Redis (existing in-memory state remains
    until it expires or the session ends).
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.key = _ns(f"session:{session_id}")

    def _get_backend(self):
        """Get Redis client or fallback to in-memory backend."""
        r = get_redis()
        if r:
            try:
                r.ping()
                return r
            except (redis.ConnectionError, redis.TimeoutError, OSError):
                pass
        return _memory_backend

    def get_state(self) -> dict[str, Any]:
        """Load full session state."""
        backend = self._get_backend()
        try:
            if isinstance(backend, _InMemoryBackend):
                raw = backend.get(self.key)
            else:
                raw = backend.get(self.key)

            if raw:
                return json.loads(raw)
        except (redis.RedisError, json.JSONDecodeError) as e:
            logger.warning(f"[SESSION] Failed to load state: {e}")
            # Try in-memory fallback
            raw = _memory_backend.get(self.key)
            if raw:
                return json.loads(raw)
        return {}

    def save_state(self, state: dict[str, Any]) -> None:
        """Save session state with sliding TTL."""
        # Filter out non-serializable values (LangChain messages stay in checkpointer)
        serializable = {}
        for k, v in state.items():
            if k == "messages":
                continue  # Messages handled by LangGraph checkpointer
            try:
                json.dumps(v)
                serializable[k] = v
            except (TypeError, ValueError):
                continue

        payload = json.dumps(serializable)
        backend = self._get_backend()

        try:
            if isinstance(backend, _InMemoryBackend):
                backend.setex(self.key, SESSION_TTL, payload)
            else:
                backend.setex(self.key, SESSION_TTL, payload)
        except (redis.RedisError, OSError) as e:
            logger.warning(f"[SESSION] Redis save failed, using memory: {e}")
            _memory_backend.setex(self.key, SESSION_TTL, payload)

    def update_field(self, field: str, value: Any) -> None:
        """Update a single field in session state."""
        state = self.get_state()
        state[field] = value
        self.save_state(state)

    def delete(self) -> None:
        """Delete session state (on session end)."""
        backend = self._get_backend()
        try:
            if isinstance(backend, _InMemoryBackend):
                backend.delete(self.key)
            else:
                backend.delete(self.key)
        except (redis.RedisError, OSError):
            pass
        # Also clean from memory fallback
        _memory_backend.delete(self.key)

    # ─── Pending Booking Locks ──────────────────────────────────────────────────

    def lock_slot(self, doctor_id: str, start_iso: str) -> bool:
        """
        Lock a time slot when a booking is confirmed (before DB commit).
        Returns True if lock acquired, False if slot already locked by another session.
        """
        lock_key = _ns(f"pending_booking:{doctor_id}:{start_iso}")
        backend = self._get_backend()

        try:
            if isinstance(backend, _InMemoryBackend):
                return backend.set(
                    lock_key, self.session_id, ex=PENDING_BOOKING_TTL, nx=True
                )
            else:
                acquired = backend.set(
                    lock_key, self.session_id, nx=True, ex=PENDING_BOOKING_TTL
                )
                return bool(acquired)
        except (redis.RedisError, OSError) as e:
            logger.warning(f"[SESSION] Redis lock failed, using memory: {e}")
            return _memory_backend.set(
                lock_key, self.session_id, ex=PENDING_BOOKING_TTL, nx=True
            )

    def release_slot(self, doctor_id: str, start_iso: str) -> None:
        """Release a slot lock (e.g., on cancellation before commit)."""
        lock_key = _ns(f"pending_booking:{doctor_id}:{start_iso}")
        backend = self._get_backend()

        try:
            if isinstance(backend, _InMemoryBackend):
                if backend.get(lock_key) == self.session_id:
                    backend.delete(lock_key)
            else:
                if backend.get(lock_key) == self.session_id:
                    backend.delete(lock_key)
        except (redis.RedisError, OSError):
            # Try memory fallback
            if _memory_backend.get(lock_key) == self.session_id:
                _memory_backend.delete(lock_key)

    @staticmethod
    def is_slot_locked(doctor_id: str, start_iso: str) -> bool:
        """Check if a slot is locked by any session (pending booking)."""
        lock_key = _ns(f"pending_booking:{doctor_id}:{start_iso}")

        r = get_redis()
        if r:
            try:
                return r.exists(lock_key) > 0
            except (redis.RedisError, OSError):
                pass

        return _memory_backend.exists(lock_key) > 0

    @staticmethod
    def get_locked_slots_for_doctor(doctor_id: str) -> list[str]:
        """Get all pending (locked) slot times for a doctor."""
        pattern = _ns(f"pending_booking:{doctor_id}:*")
        prefix = _ns(f"pending_booking:{doctor_id}:")

        r = get_redis()
        if r:
            try:
                keys = r.keys(pattern)
                return [k.replace(prefix, "") for k in keys]
            except (redis.RedisError, OSError):
                pass

        # Fallback to memory
        keys = _memory_backend.keys(pattern)
        return [k.replace(prefix, "") for k in keys]
