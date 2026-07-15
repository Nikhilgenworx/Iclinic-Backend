import asyncio
import logging
from datetime import datetime
from uuid import UUID

from control.tools.base_tool import BaseTool
from pydantic import BaseModel, Field
from src.data.clients.redis_client import SessionStore

logger = logging.getLogger(__name__)


class RescheduleToolInput(BaseModel):
    appointment_id: str = Field(description="UUID of the appointment to reschedule")

    new_start_datetime: str = Field(
        description="New appointment start date and time in ISO format (YYYY-MM-DDTHH:MM:SS)"
    )


class RescheduleTool(BaseTool):
    name = "reschedule_tool"

    description = (
        "Reschedule an existing appointment to a new date/time. "
        "Validates that the new slot is available."
    )

    args_schema = RescheduleToolInput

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

    async def execute(
        self,
        appointment_id: str,
        new_start_datetime: str,
    ):
        try:
            new_start_dt = datetime.fromisoformat(new_start_datetime)
        except ValueError:
            return {
                "error": f"Invalid datetime format: {new_start_datetime}. Use ISO format."
            }

        try:
            apt_uuid = UUID(appointment_id)
        except ValueError:
            return {"error": f"Invalid appointment ID: {appointment_id}"}

        result = await asyncio.to_thread(self._execute_sync, apt_uuid, new_start_dt)

        # SMS dispatch using pre-extracted primitive data (thread-safe)
        if result.get("success") and self.sms_tool:
            sms_data = result.pop("_sms_data", None)
            if sms_data:
                try:
                    coro = self.sms_tool.execute(**sms_data)
                    loop = asyncio.get_running_loop()
                    loop.create_task(coro)
                except Exception as e:
                    logger.warning(f"[RESCHEDULE] SMS send failed: {e}")
        else:
            result.pop("_sms_data", None)

        return result

    def _execute_sync(self, apt_uuid, new_start_dt):
        """Synchronous reschedule logic — runs in thread pool."""
        try:
            appointment = self.appointment_service.reschedule_appointment(
                appointment_id=apt_uuid,
                new_start_datetime=new_start_dt,
            )

            try:
                new_iso = new_start_dt.strftime("%Y-%m-%dT%H:%M:%S")
                store = SessionStore(f"reschedule-{apt_uuid}")
                store.lock_slot(str(appointment.doctor_id), new_iso)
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
                            "appointment_date": new_start_dt.strftime(
                                "%A, %B %d, %Y at %I:%M %p"
                            ),
                            "appointment_id": str(appointment.appointment_id),
                            "sms_type": "reschedule",
                        }
                except Exception:
                    pass

            return {
                "success": True,
                "appointment_id": str(appointment.appointment_id),
                "new_start_datetime": appointment.start_datetime.isoformat(),
                "new_end_datetime": appointment.end_datetime.isoformat(),
                "status": appointment.status,
                "message": "Appointment rescheduled successfully.",
                "_sms_data": sms_data,
            }

        except Exception as e:
            self.appointment_service.db.rollback()
            return {
                "success": False,
                "error": str(e.detail) if hasattr(e, "detail") else str(e),
            }
