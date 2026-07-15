import asyncio
import logging
from uuid import UUID

from control.tools.base_tool import BaseTool
from pydantic import BaseModel, Field
from src.data.clients.redis_client import SessionStore

logger = logging.getLogger(__name__)


class CancellationToolInput(BaseModel):
    appointment_id: str = Field(description="UUID of the appointment to cancel")


class CancellationTool(BaseTool):
    name = "cancellation_tool"

    description = "Cancel an existing appointment by appointment ID."

    args_schema = CancellationToolInput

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

    async def execute(self, appointment_id: str):
        try:
            apt_uuid = UUID(appointment_id)
        except ValueError:
            return {"error": f"Invalid appointment ID: {appointment_id}"}

        result = await asyncio.to_thread(self._execute_sync, apt_uuid)

        # SMS dispatch using pre-extracted primitive data (thread-safe)
        if result.get("success") and self.sms_tool:
            sms_data = result.pop("_sms_data", None)
            if sms_data:
                try:
                    coro = self.sms_tool.execute(**sms_data)
                    loop = asyncio.get_running_loop()
                    loop.create_task(coro)
                except Exception as e:
                    logger.warning(f"[CANCELLATION] SMS send failed: {e}")
        else:
            result.pop("_sms_data", None)

        return result

    def _execute_sync(self, apt_uuid):
        """Synchronous cancellation logic — runs in thread pool."""
        try:
            appointment = self.appointment_service.cancel_appointment(
                appointment_id=apt_uuid,
            )

            try:
                start_iso = appointment.start_datetime.strftime("%Y-%m-%dT%H:%M:%S")
                store = SessionStore(f"cancel-{apt_uuid}")
                store.release_slot(str(appointment.doctor_id), start_iso)
            except Exception:
                pass

            self.appointment_service.db.flush()

            # Extract SMS data as primitives (avoid ORM objects crossing threads)
            sms_data = None
            if self.patient_service and self.doctor_service:
                try:
                    patient = self.patient_service.get_patient(appointment.patient_id)
                    doctor = self.doctor_service.get_doctor(appointment.doctor_id)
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
                            "appointment_date": appointment.start_datetime.strftime(
                                "%A, %B %d, %Y at %I:%M %p"
                            ),
                            "appointment_id": str(appointment.appointment_id),
                            "sms_type": "cancellation",
                        }
                except Exception:
                    pass

            return {
                "success": True,
                "appointment_id": str(appointment.appointment_id),
                "status": appointment.status,
                "message": "Appointment cancelled successfully.",
                "_sms_data": sms_data,
            }

        except Exception as e:
            self.appointment_service.db.rollback()
            return {
                "success": False,
                "error": str(e.detail) if hasattr(e, "detail") else str(e),
            }
