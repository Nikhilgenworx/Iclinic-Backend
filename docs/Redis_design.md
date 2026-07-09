# Redis Design

## Purpose

Redis serves three roles in the iClinic Backend:

1. **LangGraph Checkpointer** — Persists conversation message history across server restarts via `langgraph-checkpoint-redis` (RedisSaver). This is the primary persistence layer for chat conversations.
2. **Session State Store** — Stores lightweight session metadata (current intent, pending action, patient info) via the `SessionStore` class.
3. **Slot Locking** — Prevents double-booking during concurrent sessions. Locks a time slot in Redis when a patient confirms a booking (before DB commit).

---

## Key Schema

### 1. LangGraph Checkpointer (managed by RedisSaver)

Keys are managed internally by `langgraph-checkpoint-redis`. They store serialized graph state (messages, entities, intent, pending_action) per thread_id.

- Pattern: `langgraph:checkpoint:{thread_id}:*`
- TTL: Managed by RedisSaver (default: no expiry, but sessions are lightweight)

### 2. Session Metadata

```
session:{session_id}
```

JSON payload of conversation state (excluding messages, which live in the checkpointer):

```json
{
  "session_id": "ws-abc123",
  "patient_id": "uuid-...",
  "patient_name": "Nikhil Varma",
  "current_intent": "book_appointment",
  "pending_action": "choose_slot"
}
```

- TTL: 1 hour (sliding — refreshed on each save)

### 3. Pending Booking Locks

```
pending_booking:{doctor_id}:{iso_datetime}
```

Value: `session_id` that owns the lock.

```
pending_booking:doc-001:2026-06-10T10:00:00 → "ws-abc123"
```

- TTL: 30 minutes (auto-releases if session disconnects without completing booking)
- SET NX (atomic) — only one session can hold a slot lock

---

## Fallback Behavior

If Redis is unavailable:

- **Checkpointer** falls back to in-memory `MemorySaver` (volatile — lost on restart)
- **Session Store** falls back to a thread-safe in-memory dict with TTL support
- **Slot Locking** falls back to in-memory locks (still prevents double-booking within a single process)

Redis availability is checked every 30 seconds. When Redis comes back, new operations use it. Existing in-memory sessions continue until they end.

---

## Configuration

Environment variables (in `.env`):

```
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0
REDIS_PASSWORD=
```

---

## Dependencies

- `redis` — Python Redis client (for SessionStore and slot locking)
- `langgraph-checkpoint-redis` — LangGraph Redis checkpointer (for chat persistence)

Install:
```bash
pip install redis langgraph-checkpoint-redis
```
