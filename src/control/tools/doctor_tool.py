from control.tools.base_tool import BaseTool
from pydantic import BaseModel, Field


class DoctorToolInput(BaseModel):
    specialty: str = Field(
        default="",
        description=(
            "Medical specialty to search for (e.g. cardiology, neurology, orthopedics). "
            "Required unless doctor_name is provided."
        ),
    )

    doctor_name: str = Field(
        default="",
        description=(
            "Doctor's name (or partial name) to search for. "
            "Use when the patient asks for a specific doctor by name."
        ),
    )


class DoctorTool(BaseTool):
    name = "doctor_tool"

    description = (
        "Find doctors by specialty OR by name. Returns a list of active doctors. "
        "If the patient asks for a specific doctor (e.g. 'Dr. Patel'), pass their name in doctor_name. "
        "If the patient describes symptoms, pass the appropriate specialty."
    )

    args_schema = DoctorToolInput

    def __init__(self, doctor_service):
        self.doctor_service = doctor_service

    async def execute(self, specialty: str = "", doctor_name: str = ""):
        import asyncio

        return await asyncio.to_thread(self._execute_sync, specialty, doctor_name)

    def _execute_sync(self, specialty: str = "", doctor_name: str = ""):
        """Synchronous DB query — runs in thread pool."""

        # If doctor_name is provided, search by name first
        if doctor_name:
            all_doctors = self.doctor_service.get_all_active_doctors()
            name_lower = doctor_name.strip().lower()
            matched = [
                d for d in all_doctors if name_lower in d.full_name.lower()
            ]

            if matched:
                doctor_list = []
                for doctor in matched:
                    doctor_list.append(
                        {
                            "doctor_id": str(doctor.doctor_id),
                            "full_name": doctor.full_name,
                            "specialization": doctor.specialization,
                            "department_id": str(doctor.department_id),
                            "working_hours": f"{doctor.working_start_time.strftime('%I:%M %p')} - {doctor.working_end_time.strftime('%I:%M %p')}",
                        }
                    )
                return {
                    "specialty": matched[0].specialization,
                    "doctors": doctor_list,
                }
            else:
                # Name not found — fall through to specialty search or return error
                available_doctors = sorted(set(d.full_name for d in all_doctors))
                if not specialty:
                    return {
                        "specialty": "",
                        "doctors": [],
                        "message": f"No doctor found matching name: '{doctor_name}'",
                        "available_doctors": available_doctors[:10],
                        "hint": "Ask the patient to clarify the doctor's name, or offer the available doctors.",
                    }

        # Specialty-based search
        if not specialty:
            return {
                "specialty": "",
                "doctors": [],
                "message": "Please provide a specialty or doctor name to search.",
            }

        doctors = self.doctor_service.get_doctors_by_specialization(specialty)

        if not doctors:
            # Get available specializations so the LLM can suggest alternatives
            all_doctors = self.doctor_service.get_all_active_doctors()
            available_specializations = sorted(
                set(d.specialization for d in all_doctors)
            )

            return {
                "specialty": specialty,
                "doctors": [],
                "message": f"No active doctors found for specialty: {specialty}",
                "available_specializations": available_specializations,
                "hint": "Try 'general medicine' as a fallback, or ask the patient if one of the available specializations works.",
            }

        doctor_list = []
        for doctor in doctors:
            doctor_list.append(
                {
                    "doctor_id": str(doctor.doctor_id),
                    "full_name": doctor.full_name,
                    "specialization": doctor.specialization,
                    "department_id": str(doctor.department_id),
                    "working_hours": f"{doctor.working_start_time.strftime('%I:%M %p')} - {doctor.working_end_time.strftime('%I:%M %p')}",
                }
            )

        return {
            "specialty": specialty,
            "doctors": doctor_list,
        }
