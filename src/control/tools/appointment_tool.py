import asyncio
import logging
from datetime import datetime
from uuid import UUID

from control.tools.base_tool import BaseTool
from pydantic import BaseModel, Field
from src.data.clients.redis_client import SessionStore

logger = logging.getLogger(__name__)


class AppointmentToolInput(BaseModel):
    patient_id: str = Field(description="UUID of the patient booking the appointment")

    doctor_id: str = Field(description="UUID of the doctor for the appointment")

    appointment_type_id: str = Field(description="UUID of the appointment type")

    start_datetime: str = Field(
        description="Appointment start date and time in ISO format (YYYY-MM-DDTHH:MM:SS)"
    )

    booking_source: str = Field(
        default="AI_CHAT",
        description="Source of booking: AI_CHAT, AI_CALL, or FRONT_DESK",
    )


class AppointmentTool(BaseTool):
    name = "appointment_tool"

    description = (
        "Create and book an appointment for a patient with a doctor. "
        "Requires patient_id, doctor_id, appointment_type_id, and start_datetime. "
        "All IDs must be UUIDs."
    )

    args_schema = AppointmentToolInput

    def __init__(
        self,
        appointment_service,
        sms_tool=None,
        doctor_service=None,
        patient_service=None,
    ):
        self.appointment_service = appointment_service
        self.doctor_service = doctor_service
        self.patient_service = patient_service
        self.sms_tool = sms_tool

    def _resolve_doctor_id(self, doctor_id: str) -> UUID | None:
        """Try to resolve a doctor_id that might be a name instead of UUID."""
        if not self.doctor_service:
            return None
        # Search by name match across all active doctors
        all_doctors = self.doctor_service.get_all_active_doctors()
        for d in all_doctors:
            if doctor_id.lower() in d.full_name.lower():
                return d.doctor_id
        return None

    async def execute(
        self,
        patient_id: str,
        doctor_id: str,
        appointment_type_id: str,
        start_datetime: str,
        booking_source: str = "AI_CHAT",
    ):
        # Parse start datetime
        try:
            start_dt = datetime.fromisoformat(start_datetime)
        except ValueError:
            return {
                "error": f"Invalid datetime format: {start_datetime}. "
                "Use ISO format (YYYY-MM-DDTHH:MM:SS)."
            }

        # Parse patient UUID
        try:
            patient_uuid = UUID(patient_id)
        except ValueError:
            return {"error": f"Invalid patient UUID: {patient_id}"}

        # Parse doctor UUID (with fallback to name resolution)
        try:
            doctor_uuid = UUID(doctor_id)
        except ValueError:
            # LLM sometimes passes doctor name instead of UUID
            resolved = self._resolve_doctor_id(doctor_id)
            if resolved:
                doctor_uuid = resolved
            else:
                return {
                    "error": f"Invalid doctor_id: '{doctor_id}'. "
                    "Pass the doctor_id UUID, not the name."
                }

        # Parse appointment type UUID
        try:
            apt_type_uuid = UUID(appointment_type_id)
        except ValueError:
            return {"error": f"Invalid appointment_type UUID: {appointment_type_id}"}

        # Run blocking DB booking in a thread to avoid blocking the event loop
        result = await asyncio.to_thread(
            self._book_sync,
            patient_uuid,
            doctor_uuid,
            apt_type_uuid,
            start_dt,
            booking_source,
        )

        # SMS dispatch happens on the event loop (after thread returns)
        # Note: _book_sync extracts primitive SMS data to avoid ORM objects crossing threads
        if result.get("success") and self.sms_tool:
            sms_data = result.pop("_sms_data", None)
            if sms_data:
                try:
                    self._send_confirmation_sms_from_data(sms_data)
                except Exception as e:
                    logger.warning(
                        f"[APPOINTMENT] SMS send failed (booking still succeeded): {e}"
                    )
            else:
                logger.warning(
                    "[APPOINTMENT] Booking succeeded but no SMS data extracted (patient_service or doctor_service may be None)"
                )
        else:
            if result.get("success") and not self.sms_tool:
                logger.warning(
                    "[APPOINTMENT] Booking succeeded but sms_tool is None — no SMS sent"
                )
            result.pop("_sms_data", None)

        return result

    def _book_sync(
        self, patient_uuid, doctor_uuid, apt_type_uuid, start_dt, booking_source
    ):
        """Synchronous booking logic — runs in a thread pool."""
        try:
            appointment = self.appointment_service.book_appointment(
                patient_id=patient_uuid,
                doctor_id=doctor_uuid,
                appointment_type_id=apt_type_uuid,
                start_datetime=start_dt,
                booking_source=booking_source,
                created_by_actor_type="AI",
                created_by_actor_id=patient_uuid,
            )

            # Lock slot in Redis so other sessions see it as taken immediately
            try:
                start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
                store = SessionStore(f"booking-{appointment.appointment_id}")
                store.lock_slot(str(doctor_uuid), start_iso)
            except Exception:
                pass

            self.appointment_service.db.flush()

            # Extract SMS data as primitives (avoid ORM objects crossing threads)
            sms_data = None
            if self.sms_tool and self.patient_service and self.doctor_service:
                try:
                    patient = self.patient_service.get_patient(patient_uuid)
                    doctor = self.doctor_service.get_doctor(doctor_uuid)
                    if patient and patient.phone:
                        phone = patient.phone.strip()
                        if not phone.startswith("+"):
                            phone = f"+91{phone}" if len(phone) == 10 else f"+{phone}"
                        sms_data = {
                            "to_phone": phone,
                            "patient_name": f"{patient.first_name} {patient.last_name}",
                            "doctor_name": doctor.full_name
                            if doctor
                            else "Your Doctor",
                            "appointment_date": start_dt.strftime(
                                "%A, %B %d, %Y at %I:%M %p"
                            ),
                            "appointment_id": str(appointment.appointment_id),
                        }
                except Exception:
                    pass

            return {
                "success": True,
                "appointment_id": str(appointment.appointment_id),
                "patient_id": str(appointment.patient_id),
                "doctor_id": str(appointment.doctor_id),
                "start_datetime": appointment.start_datetime.isoformat(),
                "end_datetime": appointment.end_datetime.isoformat(),
                "status": appointment.status,
                "booking_source": appointment.booking_source,
                "_sms_data": sms_data,
            }

        except Exception as e:
            self.appointment_service.db.rollback()
            return {
                "success": False,
                "error": str(e.detail) if hasattr(e, "detail") else str(e),
            }

    def _send_confirmation_sms_from_data(self, sms_data: dict):
        """Send SMS using pre-extracted primitive data (thread-safe).
        This is called from an async context — we await the SMS directly
        to ensure it completes before the session closes."""
        import asyncio

        async def _send():
            try:
                result = await self.sms_tool.execute(
                    to_phone=sms_data["to_phone"],
                    patient_name=sms_data["patient_name"],
                    doctor_name=sms_data["doctor_name"],
                    appointment_date=sms_data["appointment_date"],
                    appointment_id=sms_data["appointment_id"],
                    sms_type="confirmation",
                )
                if isinstance(result, dict) and result.get("sms_sent"):
                    logger.info(f"[SMS] Confirmation sent to {sms_data['to_phone']}")
                else:
                    logger.warning(f"[SMS] Failed: {result}")
            except Exception as e:
                logger.error(f"[SMS] Exception: {e}")

        # Schedule and don't block — but keep a reference so it doesn't get GC'd
        loop = asyncio.get_running_loop()
        task = loop.create_task(_send())
        # Store reference to prevent garbage collection
        if not hasattr(self, "_pending_sms_tasks"):
            self._pending_sms_tasks = set()
        self._pending_sms_tasks.add(task)
        task.add_done_callback(self._pending_sms_tasks.discard)
