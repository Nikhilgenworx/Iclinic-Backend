import re
from datetime import datetime, timedelta

from control.tools.base_tool import BaseTool
from pydantic import BaseModel, Field
from src.data.clients.redis_client import SessionStore


class AvailabilityToolInput(BaseModel):
    specialty: str = Field(
        description="Medical specialty such as cardiology or dermatology"
    )

    date: str = Field(
        description="Appointment date. Use YYYY-MM-DD format, or 'today' or 'tomorrow'"
    )

    appointment_type: str = Field(
        default="",
        description=(
            "Type of appointment if patient specified one. "
            "Options: General Consultation (15 min), Follow Up (10 min), "
            "Specialist Consultation (30 min), New Patient (45 min). "
            "Leave empty to default to General Consultation."
        ),
    )

    time_preference: str = Field(
        default="",
        description=(
            "Patient's preferred time of day or a specific time. "
            "Options: 'morning' (before 12 PM), 'afternoon' (12 PM - 4 PM), "
            "'evening' (4 PM onwards), or a specific time like '3 PM' or '10:00 AM'. "
            "If patient mentions a specific time, pass that time (e.g. '3 PM') — not a generic period. "
            "Leave empty to return a balanced sample across the day."
        ),
    )


class AvailabilityTool(BaseTool):
    name = "availability_tool"

    description = (
        "Check doctor availability by specialty and date. "
        "Returns a list of pre-computed available time slots. "
        "Only offer slots from this list — never invent times."
    )

    args_schema = AvailabilityToolInput

    def __init__(self, doctor_service, appointment_service):
        self.doctor_service = doctor_service
        self.appointment_service = appointment_service

    def _compute_free_slots(
        self,
        doctor,
        target_date: datetime,
        duration: timedelta,
        appointment_type_id: str,
    ) -> list[dict]:
        """
        Compute concrete available slots for a doctor on a given date.
        Delegates to AppointmentService.get_available_slots for the core logic.
        """
        from uuid import UUID

        raw_slots = self.appointment_service.get_available_slots(
            doctor_id=doctor.doctor_id,
            date=target_date,
            appointment_type_id=UUID(appointment_type_id),
        )

        # Format slots for the LLM
        free_slots: list[dict] = []
        for slot in raw_slots:
            start = slot["start"]
            end = slot["end"]
            free_slots.append(
                {
                    "start": start.strftime("%I:%M %p"),
                    "end": end.strftime("%I:%M %p"),
                    "start_iso": start.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )

        return free_slots

    def _exclude_redis_locked(self, doctor_id: str, slots: list[dict]) -> list[dict]:
        """
        Remove slots that are locked in Redis (pending bookings not yet committed to DB).
        This ensures other sessions don't see slots that are mid-booking.
        """
        try:
            locked_isos = SessionStore.get_locked_slots_for_doctor(doctor_id)
            if not locked_isos:
                return slots

            locked_set = set(locked_isos)
            return [s for s in slots if s.get("start_iso") not in locked_set]
        except Exception:
            # Redis unavailable — return slots as-is (graceful degradation)
            return slots

    def _filter_by_preference(self, slots: list[dict], preference: str) -> list[dict]:
        """
        Filter slots by patient's time preference.

        - 'morning': before 12 PM
        - 'afternoon': 12 PM to 3 PM
        - 'evening': 3 PM onwards
        - specific time (e.g. '10:00'): closest slots around that time
        - empty: return a balanced sample (2 morning, 2 afternoon, 1 evening)
        """
        if not slots:
            return slots

        pref = preference.strip().lower()

        if not pref:
            # No preference — return a balanced sample across the day
            morning = [s for s in slots if self._slot_hour(s) < 12]
            afternoon = [s for s in slots if 12 <= self._slot_hour(s) < 16]
            evening = [s for s in slots if self._slot_hour(s) >= 16]

            sample = []
            sample.extend(morning[:2])
            sample.extend(afternoon[:2])
            sample.extend(evening[:1])

            # If we got less than 3, fill from whatever's available
            if len(sample) < 3:
                for s in slots:
                    if s not in sample:
                        sample.append(s)
                    if len(sample) >= 5:
                        break

            return sample

        if pref == "morning":
            filtered = [s for s in slots if self._slot_hour(s) < 12]
            return self._spread_sample(filtered, 5)

        if pref == "afternoon":
            filtered = [s for s in slots if 12 <= self._slot_hour(s) < 16]
            return self._spread_sample(filtered, 5)

        if pref in ("evening", "late afternoon"):
            filtered = [s for s in slots if self._slot_hour(s) >= 16]
            return self._spread_sample(filtered, 5)

        # Try to parse as a specific time (e.g. "10:00 AM", "2 PM", "14:00")
        target_hour = self._parse_time_preference(pref)
        if target_hour is not None:
            # Return slots within ±1.5 hours of the target, sorted by closeness
            nearby = [s for s in slots if abs(self._slot_hour(s) - target_hour) <= 1.5]
            # Sort by closeness to target time
            nearby.sort(key=lambda s: abs(self._slot_hour(s) - target_hour))
            return nearby[:5]

        # Unrecognized preference — return balanced sample
        return slots[:5]

    def _spread_sample(self, slots: list[dict], count: int) -> list[dict]:
        """
        Return `count` slots evenly spread across the list.
        This ensures the patient sees the full range (e.g. 8AM, 9AM, 10AM, 11AM)
        instead of just the first 5 consecutive slots (8:00, 8:15, 8:30...).
        """
        if len(slots) <= count:
            return slots

        # Pick evenly spaced indices
        step = len(slots) / count
        indices = [int(i * step) for i in range(count)]
        return [slots[i] for i in indices]

    def _slot_hour(self, slot: dict) -> float:
        """Extract hour as a float from a slot's start_iso."""
        iso = slot.get("start_iso", "")
        try:
            dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S")
            return dt.hour + dt.minute / 60.0
        except ValueError:
            return 12.0  # Fallback to noon

    def _parse_day_name(self, date_str: str, today: datetime) -> datetime | None:
        """Parse day names like 'monday', 'this friday', 'next wednesday'."""
        days = {
            "monday": 0,
            "mon": 0,
            "tuesday": 1,
            "tue": 1,
            "tues": 1,
            "wednesday": 2,
            "wed": 2,
            "thursday": 3,
            "thu": 3,
            "thurs": 3,
            "friday": 4,
            "fri": 4,
            "saturday": 5,
            "sat": 5,
            "sunday": 6,
            "sun": 6,
        }

        # Strip "this" or "next" prefix
        cleaned = date_str.replace("this ", "").replace("next ", "").strip()

        target_day = days.get(cleaned)
        if target_day is None:
            return None

        # Calculate days ahead
        current_day = today.weekday()
        days_ahead = (target_day - current_day) % 7
        if days_ahead == 0:
            # Same day name — if "next" was in original, go to next week
            if "next" in date_str:
                days_ahead = 7
            else:
                days_ahead = 0  # Today

        return today + timedelta(days=days_ahead)

    def _parse_time_preference(self, pref: str) -> float | None:
        """Try to parse a time string into an hour float."""
        # Match patterns like "10:00 AM", "2 PM", "14:00", "10am"
        # Pattern: optional digits:digits, optional AM/PM
        match = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", pref, re.IGNORECASE)
        if not match:
            return None

        hour = int(match.group(1))
        minutes = int(match.group(2)) if match.group(2) else 0
        ampm = match.group(3)

        if ampm:
            if ampm.lower() == "pm" and hour != 12:
                hour += 12
            elif ampm.lower() == "am" and hour == 12:
                hour = 0

        return hour + minutes / 60.0

    async def execute(
        self,
        specialty: str,
        date: str,
        appointment_type: str = "",
        time_preference: str = "",
    ):
        # Handle relative date strings
        today = datetime.now()
        date_lower = date.strip().lower()

        if date_lower in ("today", "now"):
            target_date = today
        elif date_lower == "tomorrow":
            target_date = today + timedelta(days=1)
        else:
            # Try day names (e.g. "monday", "this friday", "next wednesday")
            target_date = self._parse_day_name(date_lower, today)

            # Try standard date formats if day name didn't match
            if target_date is None:
                for fmt in (
                    "%Y-%m-%d",
                    "%d-%m-%Y",
                    "%d/%m/%Y",
                    "%m/%d/%Y",
                    "%B %d, %Y",
                    "%b %d, %Y",
                ):
                    try:
                        target_date = datetime.strptime(date.strip(), fmt)
                        break
                    except ValueError:
                        continue

            if target_date is None:
                return {
                    "error": (
                        f"Could not parse date: '{date}'. "
                        "Use YYYY-MM-DD, a day name (Monday, Tuesday), or 'today'/'tomorrow'."
                    )
                }

        # Prevent booking in the past
        if target_date.date() < today.date():
            return {
                "error": f"Cannot check availability for a past date ({target_date.strftime('%Y-%m-%d')}). Please choose today or a future date."
            }

        # Run blocking DB queries in a thread to avoid blocking the event loop
        import asyncio

        result = await asyncio.to_thread(
            self._execute_sync,
            specialty,
            target_date,
            appointment_type,
            time_preference,
        )
        return result

    def _execute_sync(
        self,
        specialty: str,
        target_date: datetime,
        appointment_type: str,
        time_preference: str,
    ):
        """Synchronous core logic — runs in a thread pool."""
        # Find doctors by specialty
        doctors = self.doctor_service.get_doctors_by_specialization(specialty)

        if not doctors:
            return {
                "specialty": specialty,
                "date": target_date.strftime("%Y-%m-%d"),
                "available_slots": [],
                "message": f"No active doctors found for specialty: {specialty}",
            }

        # Find matching appointment type
        apt_type = None
        if appointment_type:
            apt_type = self.appointment_service.get_appointment_type_by_name(
                appointment_type
            )

        if not apt_type:
            apt_type = self.appointment_service.get_appointment_type_by_name(
                "General Consultation"
            )

        if not apt_type:
            active_types = self.appointment_service.get_all_active_appointment_types()
            if not active_types:
                return {"error": "No appointment types configured in the system."}
            apt_type = active_types[0]

        duration = timedelta(minutes=apt_type.default_duration_minutes)

        # Compute pre-calculated available slots per doctor
        doctors_availability = []

        for doctor in doctors:
            free_slots = self._compute_free_slots(
                doctor, target_date, duration, str(apt_type.appointment_type_id)
            )

            # Also exclude slots locked in Redis (pending bookings not yet committed)
            free_slots = self._exclude_redis_locked(str(doctor.doctor_id), free_slots)

            # Filter by time preference
            filtered_slots = self._filter_by_preference(free_slots, time_preference)

            # Limit to max 5 slots per doctor to avoid overwhelming the LLM
            limited_slots = filtered_slots[:5]

            doctors_availability.append(
                {
                    "doctor_id": str(doctor.doctor_id),
                    "doctor_name": doctor.full_name,
                    "available_slots": limited_slots,
                    "total_available": len(filtered_slots),
                }
            )

        return {
            "specialty": specialty,
            "date": target_date.strftime("%A, %B %d, %Y"),
            "date_iso": target_date.strftime("%Y-%m-%d"),
            "appointment_type": apt_type.name,
            "appointment_type_id": str(apt_type.appointment_type_id),
            "duration_minutes": apt_type.default_duration_minutes,
            "doctors": doctors_availability,
        }
