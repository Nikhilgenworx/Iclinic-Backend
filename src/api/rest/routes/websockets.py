"""
WebSocket endpoint for real-time chat with the iClinic AI Agent.

Protocol:
  Client connects to: ws://host:8000/ws/chat?token=<jwt_access_token>

  Client sends JSON:
    { "type": "message", "content": "Hello doctor..." }
    { "type": "ping" }

  Server sends JSON:
    { "type": "message", "content": "Agent response text" }
    { "type": "error", "content": "Error description" }
    { "type": "pong" }
    { "type": "typing", "content": "processing" }
"""

import asyncio
import logging
import re
import sys
import threading
import uuid
from datetime import timezone
from pathlib import Path

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

# Ensure Backend/src is on sys.path so `control.*` bare imports resolve
_src_dir = str(Path(__file__).resolve().parents[3])  # Backend/src
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

logger = logging.getLogger(__name__)

router = APIRouter()

# ─── Constants ──────────────────────────────────────────────────────────────────

MAX_MESSAGE_LENGTH = 2000  # Max characters per user message
AGENT_TIMEOUT_SECONDS = 60.0  # Max time for agent to produce a response (includes router + workflow + tool calls)
MAX_MESSAGES_PER_WINDOW = 5  # Rate limit: max messages per window
RATE_LIMIT_WINDOW_SECONDS = 10  # Rate limit window
IDLE_TIMEOUT_SECONDS = 600.0  # 10 minutes — close WebSocket if no messages received


# ─── Graph Builder ──────────────────────────────────────────────────────────────

# Thread-safe cached LLM instance (expensive to initialize, stateless)
_llm = None
_llm_lock = threading.Lock()


def _get_llm():
    """Lazy-initialize the LLM with thread-safe locking (reused across connections)."""
    global _llm
    if _llm is not None:
        return _llm

    with _llm_lock:
        # Double-check after acquiring lock
        if _llm is not None:
            return _llm

        from control.factories.llm_factory import LLMFactory

        _llm = LLMFactory.get_llm()

    return _llm


def _build_graph_for_session(db):
    """Build a graph with a per-connection DB session for proper transactions."""
    from control.factories.llm_factory import LLMFactory
    from control.factories.tool_factory import ToolFactory
    from control.graphs.frontdesk_graph import FrontDeskGraph

    registry = ToolFactory.create_registry(db)
    llm = _get_llm()
    router_llm = LLMFactory.get_router_llm()

    graph = FrontDeskGraph(
        llm=llm,
        tool_registry=registry,
        router_llm=router_llm,
    ).get_graph()

    return graph


# ─── WebSocket Endpoint ─────────────────────────────────────────────────────────


def _resolve_patient_from_token(token: str, db) -> dict:
    """
    Decode the JWT token and look up the patient record by user_id.
    Returns a dict of patient entities to pre-populate in state, or empty dict.
    Also loads the last 5 bookings for context/recommendations.
    """
    if not token:
        return {}

    from jose import JWTError, jwt
    from src.config.settings import settings
    from src.core.services.patient_service import PatientService

    try:
        # Skip expiry check for WebSocket — the connection is long-lived and
        # the frontend handles token refresh separately. The signature is still
        # validated to prevent tampering.
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            options={"verify_exp": False},
        )
    except JWTError as e:
        logger.warning(
            f"WebSocket token decode failed: {e} — continuing without patient context"
        )
        return {}
    except Exception as e:
        logger.warning(f"WebSocket token unexpected error: {type(e).__name__}: {e}")
        return {}

    user_id = payload.get("sub")
    if not user_id:
        return {}

    # Look up patient by user_id
    patient_service = PatientService(db)
    patient = patient_service.get_patient_by_user_id(user_id)

    if not patient:
        # User exists in auth but has no patient record yet — use email from token
        return {
            "user_id": user_id,
            "email": payload.get("email", ""),
        }

    # Patient found — pre-load all their info
    entities = {
        "user_id": user_id,
        "patient_id": str(patient.patient_id),
        "first_name": patient.first_name,
        "last_name": patient.last_name,
        "phone": patient.phone,
        "email": patient.email or payload.get("email", ""),
    }

    # Load last 5 bookings for recommendations and context
    from src.core.services.appointment_service import AppointmentService

    appointment_service = AppointmentService(db)
    all_appointments = appointment_service.get_patient_appointments(patient.patient_id)

    # Recent 5 (any status) for history/recommendations
    recent_5 = all_appointments[:5]
    if recent_5:
        booking_history = []
        for apt in recent_5:
            doctor_name = apt.doctor.full_name if apt.doctor else "Unknown"
            booking_history.append(
                {
                    "doctor_name": doctor_name,
                    "doctor_id": str(apt.doctor_id),
                    "specialty": apt.doctor.specialization if apt.doctor else "",
                    "date": apt.start_datetime.strftime("%A, %B %d, %Y at %I:%M %p"),
                    "status": apt.status,
                }
            )
        entities["booking_history"] = booking_history

    return entities


@router.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket, token: str = Query(default="")):
    """
    WebSocket chat endpoint.

    Each connection gets its own DB session via get_db_session().
    When the connection ends cleanly, the session commits.
    If an error occurs, it rolls back.

    The JWT token is decoded to identify the patient. If found in the DB,
    their details (patient_id, name, phone, email) are pre-loaded into
    the conversation state so the agent doesn't need to ask for them.
    """
    await websocket.accept()

    # Generate a unique session ID for this connection
    session_id = f"ws-{uuid.uuid4().hex[:12]}"
    config = {"configurable": {"thread_id": session_id}}
    first_message = True

    # Rate limiter state
    import time as _time

    _message_timestamps: list[float] = []

    logger.info(f"WebSocket connected: session={session_id}")

    # One DB session per WebSocket connection.
    # Commit happens when the connection closes cleanly (exits `with` block).
    # Rollback happens if an unhandled exception propagates.
    from src.data.clients.postgres_client import get_db_session

    with get_db_session() as db:
        graph = _build_graph_for_session(db)

        # Resolve patient from JWT token at connection time
        patient_entities = _resolve_patient_from_token(token, db)
        if patient_entities.get("patient_id"):
            logger.info(
                f"Patient identified: {patient_entities['first_name']} "
                f"{patient_entities['last_name']} (id={patient_entities['patient_id']})"
            )
        else:
            logger.info("No patient record found for this connection")

        # Initialize Redis session store
        redis_store = None
        try:
            from src.data.clients.redis_client import SessionStore

            redis_store = SessionStore(session_id)
            # Save initial state to Redis
            redis_store.save_state(
                {
                    "session_id": session_id,
                    "patient_id": patient_entities.get("patient_id"),
                    "patient_name": (
                        f"{patient_entities['first_name']} {patient_entities['last_name']}"
                        if patient_entities.get("first_name")
                        else None
                    ),
                    "current_intent": None,
                    "pending_action": None,
                }
            )
        except Exception as e:
            logger.warning(f"Redis unavailable: {e} — session state in-memory only")

        try:
            # Send welcome acknowledgment (include patient name if known)
            welcome_content = "Connected to iClinic AI Assistant"
            await websocket.send_json(
                {
                    "type": "connected",
                    "content": welcome_content,
                    "session_id": session_id,
                    "patient_name": (
                        f"{patient_entities['first_name']} {patient_entities['last_name']}"
                        if patient_entities.get("first_name")
                        else None
                    ),
                }
            )

            # Send an automatic greeting message from the bot
            if patient_entities.get("first_name"):
                greeting = (
                    f"Hey {patient_entities['first_name']}! How can I help you today?"
                )
            else:
                greeting = "Hey there! How can I help you today?"

            await websocket.send_json(
                {
                    "type": "message",
                    "content": greeting,
                }
            )

            while True:
                # Receive message from client (with idle timeout)
                try:
                    data = await asyncio.wait_for(
                        websocket.receive_json(),
                        timeout=IDLE_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    # No messages for 10 minutes — close connection to free DB slot
                    logger.info(
                        f"WebSocket idle timeout ({IDLE_TIMEOUT_SECONDS}s): session={session_id}"
                    )
                    try:
                        await websocket.send_json(
                            {
                                "type": "session_expired",
                                "content": "Session closed due to inactivity. Please refresh to reconnect.",
                            }
                        )
                    except Exception:
                        pass
                    break
                except Exception as recv_err:
                    logger.error(f"Receive error: {recv_err}")
                    break

                msg_type = data.get("type", "message")

                # Handle ping/pong for keepalive
                if msg_type == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue

                content = data.get("content", "").strip()
                if not content:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "content": "Empty message received.",
                        }
                    )
                    continue

                # ─── Message length validation ──────────────────────────────
                if len(content) > MAX_MESSAGE_LENGTH:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "content": f"Message too long. Please keep messages under {MAX_MESSAGE_LENGTH} characters.",
                        }
                    )
                    continue

                # ─── Rate limiting ──────────────────────────────────────────
                now = _time.time()
                _message_timestamps = [
                    t
                    for t in _message_timestamps
                    if now - t < RATE_LIMIT_WINDOW_SECONDS
                ]
                if len(_message_timestamps) >= MAX_MESSAGES_PER_WINDOW:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "content": "You're sending messages too fast. Please slow down.",
                        }
                    )
                    continue
                _message_timestamps.append(now)

                # Indicate the agent is processing
                await websocket.send_json(
                    {
                        "type": "typing",
                        "content": "processing",
                    }
                )

                # Build invocation payload
                from langchain_core.messages import HumanMessage

                invoke_input = {
                    "session_id": session_id,
                    "messages": [HumanMessage(content=content)],
                }

                if first_message:
                    invoke_input.update(
                        {
                            "entities": patient_entities,
                            "current_intent": None,
                            "response": None,
                            "patient_preloaded": bool(
                                patient_entities.get("patient_id")
                            ),
                            # Explicit state fields
                            "patient_id": patient_entities.get("patient_id"),
                            "patient_name": (
                                f"{patient_entities['first_name']} {patient_entities['last_name']}"
                                if patient_entities.get("first_name")
                                else None
                            ),
                            "patient_phone": patient_entities.get("phone"),
                            "patient_email": patient_entities.get("email"),
                            "selected_doctor_id": None,
                            "selected_doctor_name": None,
                            "selected_specialty": None,
                            "selected_slot": None,
                            "selected_appointment_type_id": None,
                            "selected_appointment_type": None,
                            "selected_appointment_id": None,
                            "pending_action": None,
                            "available_slots": None,
                            "available_doctors": None,
                            "active_bookings": None,
                            "booking_history": patient_entities.get("booking_history"),
                        }
                    )
                    first_message = False

                # Invoke the agent graph, then stream the response to the client
                try:
                    logger.debug(f"[WS] Invoking graph for session={session_id}...")

                    # Use a task so we can properly cancel AND check if it completed
                    agent_task = asyncio.ensure_future(
                        graph.ainvoke(invoke_input, config=config)
                    )

                    try:
                        result = await asyncio.wait_for(
                            asyncio.shield(agent_task),
                            timeout=AGENT_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        # Timeout fired — but the agent may have already booked.
                        # Wait a short grace period to see if the task finishes
                        logger.warning(
                            f"[WS] Agent exceeded {AGENT_TIMEOUT_SECONDS}s for session={session_id}, "
                            "waiting grace period..."
                        )

                        # Give 5 extra seconds — if the LLM was just slow composing
                        # text but the booking already went through, we want that response.
                        GRACE_SECONDS = 5.0
                        done, _ = await asyncio.wait(
                            {agent_task}, timeout=GRACE_SECONDS
                        )

                        if done:
                            # Task completed during grace period — use its result
                            logger.info("[WS] Agent completed during grace period")
                            result = agent_task.result()
                        else:
                            # Still not done — cancel and rollback
                            agent_task.cancel()
                            try:
                                await agent_task
                            except (asyncio.CancelledError, Exception):
                                pass

                            # Rollback any partial DB writes from tool calls
                            try:
                                db.rollback()
                            except Exception:
                                pass

                            await websocket.send_json(
                                {
                                    "type": "message",
                                    "content": "Sorry, I'm taking a bit longer than usual. Could you try that again?",
                                }
                            )
                            continue

                    response = (result.get("response") or "").strip()

                    # Strip any leaked thinking tags or tool calls from LLM output
                    # Llama 8B sometimes outputs <tag>, [tag], or tool_name>{json}
                    response = re.sub(r"<[^>]+>", "", response).strip()
                    response = re.sub(r"^\[[^\]]+\]\s*", "", response).strip()
                    response = re.sub(r"\w+_tool>\s*\{[^}]*\}", "", response).strip()

                    # Commit DB changes from this turn
                    try:
                        db.commit()
                    except Exception as commit_err:
                        logger.error(f"DB commit failed after agent turn: {commit_err}")
                        db.rollback()

                    if not response:
                        logger.debug("[WS] Empty response — skipping send")
                        continue

                    # Stream the response word-by-word for a typing effect
                    # This gives instant perceived responsiveness
                    words = response.split(" ")
                    chunk_size = 3  # Send 3 words at a time for natural flow
                    for i in range(0, len(words), chunk_size):
                        chunk = " ".join(words[i : i + chunk_size])
                        # Add space between chunks (except the first)
                        if i > 0:
                            chunk = " " + chunk
                        try:
                            await websocket.send_json(
                                {"type": "stream", "content": chunk}
                            )
                        except Exception:
                            break

                    # Send stream_end with the full final response
                    await websocket.send_json(
                        {"type": "stream_end", "content": response}
                    )

                    # Persist messages to conversation history
                    try:
                        _persist_messages(
                            db, session_id, patient_entities, content, response
                        )
                    except Exception as persist_err:
                        logger.warning(
                            f"[WS] Failed to persist messages: {persist_err}"
                        )

                except Exception as e:
                    # Rollback any partial DB changes from this failed turn
                    try:
                        db.rollback()
                    except Exception:
                        pass

                    logger.error(f"Agent error: {e}", exc_info=True)
                    try:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "content": f"Agent error: {str(e)[:200]}",
                            }
                        )
                    except Exception:
                        break

        except WebSocketDisconnect:
            logger.info(f"WebSocket disconnected: session={session_id}")
        except Exception as e:
            logger.error(f"WebSocket unexpected error: {e}", exc_info=True)

    # `with get_db_session()` exited:
    #   - Clean exit → commit (patient, appointment, unavailability all persisted)
    #   - Exception → rollback (nothing saved)

    # Clean up Redis session state (data is now in DB)
    if redis_store:
        try:
            redis_store.delete()
        except Exception:
            pass

    # Clean up conversation map entry to prevent memory leak
    _session_conversation_map.pop(session_id, None)

    logger.info(f"DB session closed for: session={session_id}")


# ─── Conversation Persistence ───────────────────────────────────────────────────

# Map session_id → conversation_id (created lazily on first message)
_session_conversation_map: dict[str, str] = {}


def _persist_messages(
    db, session_id: str, patient_entities: dict, user_msg: str, ai_response: str
):
    """
    Persist both user message and AI response to the CONVERSATION_MESSAGE table.
    Creates a Conversation record on first call for this session.
    Only persists if patient_id is known (required by DB schema).

    NOTE: Does NOT commit — the main loop handles commits after each turn.
    This avoids accidentally committing/rolling back unrelated DB state.
    """
    from datetime import datetime
    from uuid import UUID

    from src.data.models.postgres.conversation import Conversation
    from src.data.models.postgres.conversation_message import ConversationMessage

    patient_id = patient_entities.get("patient_id")
    if not patient_id:
        return

    conversation_id = _session_conversation_map.get(session_id)

    if not conversation_id:
        conversation = Conversation(
            patient_id=UUID(patient_id),
            channel="CHAT",
            status="ACTIVE",
            started_at=datetime.now(timezone.utc),
        )
        db.add(conversation)
        db.flush()
        conversation_id = str(conversation.conversation_id)
        _session_conversation_map[session_id] = conversation_id

    conv_uuid = UUID(conversation_id)
    patient_uuid = UUID(patient_id)

    patient_msg = ConversationMessage(
        conversation_id=conv_uuid,
        sender_type="PATIENT",
        sender_id=patient_uuid,
        message_type="TEXT",
        content=user_msg,
    )
    db.add(patient_msg)

    ai_msg = ConversationMessage(
        conversation_id=conv_uuid,
        sender_type="AI",
        sender_id=patient_uuid,
        message_type="TEXT",
        content=ai_response,
    )
    db.add(ai_msg)
    # Flush to assign IDs; commit handled by main loop's db.commit()
    db.flush()
