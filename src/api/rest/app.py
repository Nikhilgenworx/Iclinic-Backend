import asyncio
import logging
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from src.api.middleware.error_handler import ErrorHandlerMiddleware
from src.api.rest.routes.appointment_types import router as appointment_types_router
from src.api.rest.routes.appointments import router as appointments_router
from src.api.rest.routes.audit_logs import router as audit_logs_router
from src.api.rest.routes.conversations import router as conversations_router
from src.api.rest.routes.departments import router as departments_router
from src.api.rest.routes.doctor_unavailability import (
    router as doctor_unavailability_router,
)
from src.api.rest.routes.doctors import router as doctors_router
from src.api.rest.routes.health import router as health_router
from src.api.rest.routes.notifications import router as notifications_router
from src.api.rest.routes.patients import router as patients_router
from src.api.rest.routes.staff import router as staff_router
from src.api.rest.routes.voice import router as voice_router
from src.api.rest.routes.websockets import router as websocket_router

logger = logging.getLogger(__name__)

app = FastAPI(title="iClinic Backend")

# Global error handler — catches all unhandled exceptions, returns JSON instead of crashing
app.add_middleware(ErrorHandlerMiddleware)

# CORS — allow frontend origins with credentials (cookies)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",  # Vite dev server
        "http://localhost:3000",  # Docker/production
        "https://nikhil-iclinic-frontend-jzanqg6pua-ue.a.run.app",  # Cloud Run (old)
        "https://nikhil-iclinic-frontend-488541434866.us-east1.run.app",  # Cloud Run
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Health (public)
app.include_router(health_router)

# Protected routes (all require valid JWT cookie)
app.include_router(departments_router)
app.include_router(staff_router)
app.include_router(doctors_router)
app.include_router(patients_router)
app.include_router(appointment_types_router)
app.include_router(appointments_router)
app.include_router(doctor_unavailability_router)
app.include_router(notifications_router)
app.include_router(conversations_router)
app.include_router(audit_logs_router)

# WebSocket (chat with AI agent)
app.include_router(websocket_router)

# Voice (Twilio phone calls with AI agent)
app.include_router(voice_router)


# ─── Background task: auto-complete past appointments ───────────────────────────

APPOINTMENT_COMPLETION_INTERVAL_SECONDS = 60 * 60  # Run every hour
VOICE_SESSION_CLEANUP_INTERVAL_SECONDS = 5 * 60  # Run every 5 minutes


async def _auto_complete_past_appointments():
    """
    Periodically marks BOOKED appointments as COMPLETED when the current
    datetime has passed the appointment's end_datetime.
    Runs in an infinite loop; intended to be spawned as a background task.
    """
    while True:
        try:
            from src.data.clients.postgres_client import get_db_session
            from src.data.models.postgres.appointment import Appointment

            with get_db_session() as db:
                now = datetime.now(timezone.utc)
                past_booked = (
                    db.query(Appointment)
                    .filter(
                        Appointment.status == "BOOKED",
                        Appointment.end_datetime < now,
                    )
                    .all()
                )

                if past_booked:
                    for appt in past_booked:
                        appt.status = "COMPLETED"
                    logger.info(
                        f"[AUTO-COMPLETE] Marked {len(past_booked)} past appointment(s) as COMPLETED."
                    )
                else:
                    logger.debug(
                        "[AUTO-COMPLETE] No past BOOKED appointments to complete."
                    )
        except Exception as e:
            logger.error(f"[AUTO-COMPLETE] Error completing past appointments: {e}")

        await asyncio.sleep(APPOINTMENT_COMPLETION_INTERVAL_SECONDS)


async def _cleanup_stale_voice_sessions():
    """
    Periodically cleans up voice sessions that have exceeded max age.
    Prevents DB connection leaks when Twilio status callbacks are missed.
    """
    while True:
        try:
            from src.core.services.voice_service import cleanup_stale_sessions

            cleanup_stale_sessions()
        except Exception as e:
            logger.error(f"[VOICE-CLEANUP] Error cleaning stale sessions: {e}")

        await asyncio.sleep(VOICE_SESSION_CLEANUP_INTERVAL_SECONDS)


# ─── Startup: Pre-warm the AI agent (LLM + config) ─────────────────────────────


@app.on_event("startup")
async def warmup_agent():
    """
    Pre-initialize the LLM client at server startup so the first WebSocket
    connection doesn't pay the cold-start cost. This makes chats fast from
    the very first message.
    """
    logger.info("[WARMUP] Pre-initializing LLM for AI agent...")
    try:
        # Initialize and cache the LLM instance (same one websockets.py uses)
        from src.api.rest.routes.websockets import _get_llm

        _get_llm()
        logger.info("[WARMUP] LLM initialized successfully — agent is ready.")
    except Exception as e:
        logger.error(f"[WARMUP] Failed to pre-initialize LLM: {e}")
        # Non-fatal — will retry on first WebSocket connection


@app.on_event("startup")
async def start_appointment_completion_task():
    """Spawn the background loop that auto-completes past appointments."""
    asyncio.create_task(_auto_complete_past_appointments())
    logger.info("[STARTUP] Appointment auto-completion background task started.")


@app.on_event("startup")
async def start_voice_session_cleanup_task():
    """Spawn the background loop that cleans up stale voice sessions."""
    asyncio.create_task(_cleanup_stale_voice_sessions())
    logger.info("[STARTUP] Voice session cleanup background task started.")
