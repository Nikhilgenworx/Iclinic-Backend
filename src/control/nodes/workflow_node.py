"""
WorkflowNode — Executes a workflow step with tools and LLM.

Responsibilities:
- Build context from state for the LLM
- Execute tool calls with validation
- Update state deterministically after tool results
- Let the LLM handle all conversational output

Keeps: state transitions, input validation, context building
Removes: hardcoded fallback messages, confirmation detection, token trimming heuristics
"""

import json
import logging
import re
from datetime import datetime as _dt
from uuid import UUID

from control.adapters.tool_adapter import ToolAdapter
from control.tools.base_tool import BaseTool
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

logger = logging.getLogger(__name__)


def _extract_text_tool_calls(content: str) -> list[dict] | None:
    """Detect tool calls embedded as text (e.g. Groq's Llama format)."""
    pattern = r"<function=(\w+)>\s*(\{.*?\})\s*</function>"
    matches = re.findall(pattern, content, re.DOTALL)
    if not matches:
        return None
    calls = []
    for name, args_str in matches:
        try:
            calls.append(
                {"name": name, "args": json.loads(args_str), "id": f"text_call_{name}"}
            )
        except json.JSONDecodeError:
            continue
    return calls or None


class WorkflowNode:
    def __init__(self, name: str, llm, system_prompt: str, tools: list[BaseTool]):
        self.name = name
        self.llm = llm
        self.system_prompt = system_prompt
        self.tools = tools
        self.tool_map = {tool.name: tool for tool in tools}

    # ─── Context Builder ────────────────────────────────────────────────────────

    def _build_state_context(self, state: dict) -> str:
        """Compact state summary for the LLM. Only includes non-None fields."""
        lines = []

        # Patient (top priority — prevents name hallucination)
        name = state.get("patient_name")
        pid = state.get("patient_id")
        if name:
            lines.append(f"PATIENT: {name} (id: {pid})" if pid else f"PATIENT: {name}")
            if state.get("patient_phone"):
                lines.append(f"  phone: {state['patient_phone']}")
        elif pid:
            lines.append(f"PATIENT ID: {pid}")

        if state.get("patient_preloaded"):
            lines.append("  [PRE-IDENTIFIED — do NOT ask for name/phone/email]")

        # Current selections
        for key, label in [
            ("selected_specialty", "Specialty"),
            ("selected_doctor_name", "Doctor"),
            ("selected_appointment_type", "Appointment type"),
            ("selected_slot", "Selected slot"),
            ("selected_appointment_id", "Appointment ID"),
        ]:
            val = state.get(key)
            if val:
                # Add related ID if available
                id_key = key.replace("_name", "_id").replace("_type", "_type_id")
                related_id = state.get(id_key, "")
                suffix = (
                    f" (id: {related_id})" if related_id and related_id != val else ""
                )
                lines.append(f"  {label}: {val}{suffix}")

        # Pending action
        pending = state.get("pending_action")
        if pending:
            lines.append(f"\n  WAITING FOR: {pending}")

        # Available options (numbered for disambiguation)
        for key, label in [
            ("available_doctors", "DOCTORS"),
            ("available_slots", "SLOTS"),
            ("active_bookings", "ACTIVE BOOKINGS"),
        ]:
            items = state.get(key)
            if items and isinstance(items, list):
                lines.append(f"\n{label}:")
                for i, item in enumerate(items[:8], 1):
                    if key == "available_slots":
                        doc = (
                            f" with {item.get('doctor_name', '')}"
                            if item.get("doctor_name")
                            else ""
                        )
                        lines.append(
                            f"  {i}. {item.get('start', '?')}{doc} (start_iso: {item.get('start_iso')}, doctor_id: {item.get('doctor_id')})"
                        )
                    elif key == "available_doctors":
                        lines.append(
                            f"  {i}. {item.get('full_name', item.get('doctor_name', '?'))} (doctor_id: {item.get('doctor_id')})"
                        )
                    elif key == "active_bookings":
                        lines.append(
                            f"  {i}. {item.get('start_datetime', '?')} with {item.get('doctor_name', '?')} (appointment_id: {item.get('appointment_id')})"
                        )

        # Booking history — simple flat list, no instructions
        history = state.get("booking_history")
        if history:
            lines.append("\nBOOKING HISTORY:")
            for h in history[:5]:
                lines.append(
                    f"  - {h.get('doctor_name', '?')} ({h.get('specialty', '?')}) — {h.get('status', '?')} — {h.get('date', '?')}"
                )

        return "\n".join(lines) if lines else ""

    # ─── State Transitions (deterministic) ──────────────────────────────────────

    def _extract_state_updates(
        self, tool_name: str, result: dict, state: dict = None
    ) -> dict:
        """Deterministic state updates after tool execution."""
        u = {}
        state = state or {}

        if tool_name == "patient_tool" and result.get("patient_id"):
            u["patient_id"] = result["patient_id"]
            first, last = result.get("first_name", ""), result.get("last_name", "")
            if first:
                u["patient_name"] = f"{first} {last}".strip()
            u["patient_phone"] = result.get("phone")
            u["patient_email"] = result.get("email")

        elif tool_name == "doctor_tool":
            doctors = result.get("doctors", [])
            if doctors:
                u["available_doctors"] = doctors
                u["selected_specialty"] = result.get("specialty")
                if len(doctors) == 1:
                    u["selected_doctor_id"] = doctors[0].get("doctor_id")
                    u["selected_doctor_name"] = doctors[0].get("full_name")
                    u["pending_action"] = None  # Doctor auto-selected, no ambiguity
                else:
                    u["pending_action"] = "choose_doctor"

        elif tool_name == "availability_tool":
            flat_slots = []
            selected_doc_id = state.get("selected_doctor_id")
            for doc in result.get("doctors", []):
                # If a doctor is already selected, only include their slots
                if selected_doc_id and doc.get("doctor_id") != selected_doc_id:
                    continue
                for slot in doc.get("available_slots", []):
                    flat_slots.append(
                        {
                            **slot,
                            "doctor_id": doc.get("doctor_id"),
                            "doctor_name": doc.get("doctor_name"),
                        }
                    )
            if flat_slots:
                u["available_slots"] = flat_slots
                u["pending_action"] = "choose_slot"
                # Only update doctor selection if not already set
                if not selected_doc_id:
                    unique = {
                        s["doctor_id"]: s["doctor_name"]
                        for s in flat_slots
                        if s.get("doctor_id")
                    }
                    if len(unique) == 1:
                        did, dname = next(iter(unique.items()))
                        u["selected_doctor_id"] = did
                        u["selected_doctor_name"] = dname
            else:
                # No slots found — don't clear doctor selection
                u["available_slots"] = None
                u["pending_action"] = None
            u["selected_appointment_type_id"] = result.get("appointment_type_id")
            u["selected_appointment_type"] = result.get("appointment_type")
            u["selected_specialty"] = result.get("specialty")

        elif tool_name == "appointment_tool" and result.get("success"):
            u.update(
                {
                    "selected_appointment_id": result.get("appointment_id"),
                    "pending_action": None,
                    "available_slots": None,
                    "available_doctors": None,
                    "selected_slot": None,
                    "selected_doctor_id": None,
                    "selected_doctor_name": None,
                    "selected_specialty": None,
                    "selected_appointment_type_id": None,
                    "selected_appointment_type": None,
                    "active_bookings": None,
                }
            )

        elif tool_name == "active_bookings_tool":
            bookings = result.get("active_bookings", [])
            u["active_bookings"] = bookings
            if len(bookings) == 1:
                u["selected_appointment_id"] = bookings[0].get("appointment_id")
                # Auto-select the doctor from the single booking (for reschedule/cancel)
                u["selected_doctor_id"] = bookings[0].get("doctor_id")
                u["selected_doctor_name"] = bookings[0].get("doctor_name")
                # Set pending action based on current intent context
                current_intent = state.get("current_intent", "")
                if "reschedule" in (current_intent or ""):
                    u["pending_action"] = "confirm_reschedule"
                else:
                    u["pending_action"] = "confirm_cancel"
            elif bookings:
                # Multiple bookings — try to auto-select if patient mentioned a doctor name
                # by checking the last few messages for a doctor name match
                mentioned_doctor = self._extract_doctor_mention_from_messages(
                    state.get("messages", [])
                )
                if mentioned_doctor:
                    matching = [
                        b for b in bookings
                        if mentioned_doctor.lower() in b.get("doctor_name", "").lower()
                    ]
                    if len(matching) == 1:
                        u["selected_appointment_id"] = matching[0].get("appointment_id")
                        u["selected_doctor_id"] = matching[0].get("doctor_id")
                        u["selected_doctor_name"] = matching[0].get("doctor_name")
                        current_intent = state.get("current_intent", "")
                        if "reschedule" in (current_intent or ""):
                            u["pending_action"] = "confirm_reschedule"
                        else:
                            u["pending_action"] = "confirm_cancel"
                    else:
                        u["pending_action"] = "choose_appointment"
                else:
                    u["pending_action"] = "choose_appointment"
            else:
                u["pending_action"] = None

        elif tool_name == "reschedule_tool" and result.get("success"):
            u.update(
                {
                    "pending_action": None,
                    "selected_slot": None,
                    "active_bookings": None,
                    "available_slots": None,
                    "selected_doctor_id": None,
                    "selected_doctor_name": None,
                    "selected_specialty": None,
                    "selected_appointment_id": None,
                }
            )

        elif tool_name == "cancellation_tool" and result.get("success"):
            u.update(
                {
                    "pending_action": None,
                    "selected_appointment_id": None,
                    "active_bookings": None,
                    "selected_doctor_id": None,
                    "selected_doctor_name": None,
                    "selected_specialty": None,
                    "available_slots": None,
                }
            )

        elif tool_name == "escalation_tool":
            u["pending_action"] = None

        return u

    # ─── Input Validation ───────────────────────────────────────────────────────

    def _infer_specialty_from_messages(self, messages) -> str | None:
        """Infer medical specialty from conversation messages using keyword matching."""
        # Combine last few messages into text
        text = ""
        for msg in messages[-5:]:
            if hasattr(msg, "content") and msg.content:
                text += " " + msg.content.lower()

        # Symptom → specialty mapping
        mappings = [
            (["headache", "migraine", "dizziness", "dizzy", "vertigo", "seizure", "epilep",
              "schizophren", "anxiety", "depression", "mental", "insomnia", "panic", "bipolar",
              "memory", "numbness", "tremor", "parkinson"], "neurology"),
            (["chest", "heart", "blood pressure", "palpitation", "cardiac"], "cardiology"),
            (["skin", "rash", "acne", "eczema", "derma", "itch", "psoriasis"], "dermatology"),
            (["bone", "joint", "back", "knee", "fracture", "ortho", "spine", "shoulder", "hip"], "orthopedics"),
            (["stomach", "fever", "cold", "cough", "flu", "nausea", "vomit", "general",
              "diarr", "throat", "infection", "fatigue", "weakness", "allergy",
              "chicken pox", "chickenpox", "pox", "measles", "mumps", "typhoid",
              "malaria", "dengue", "viral", "bacterial"], "general medicine"),
        ]

        for keywords, specialty in mappings:
            if any(kw in text for kw in keywords):
                return specialty

        return "general medicine"  # Default fallback

    def _extract_doctor_mention_from_messages(self, messages) -> str | None:
        """Extract a doctor name mentioned by the patient in recent messages."""
        for msg in messages[-3:]:
            if hasattr(msg, "content") and msg.content:
                # Look for "Dr. X" or "dr X" pattern in user messages
                # Only check HumanMessages (not AI messages)
                from langchain_core.messages import HumanMessage
                if not isinstance(msg, HumanMessage):
                    continue
                match = re.search(r"(?i)\bdr\.?\s+(\w+)", msg.content)
                if match:
                    return match.group(1)
        return None

    def _correct_specialty_from_context(self, args: dict, state: dict) -> None:
        """
        Specialty classification — marks for async LLM classification.
        Uses Llama 3.3 70B which is accurate enough for medical triage.
        """
        messages = state.get("messages", [])
        if not messages:
            return

        from langchain_core.messages import HumanMessage
        text = ""
        for msg in messages[-5:]:
            if isinstance(msg, HumanMessage) and msg.content:
                text += " " + msg.content.strip()

        if not text.strip():
            return

        # Don't override if user explicitly named a specialty
        text_lower = text.lower()
        explicit = ["cardiology", "neurology", "dermatology", "orthopedics", "general medicine"]
        for spec in explicit:
            if spec in text_lower:
                return

        # Mark for async classification before tool execution
        args["_needs_specialty_verification"] = text.strip()

    async def _verify_specialty_with_llm(self, args: dict) -> None:
        """
        Async specialty classification via Llama 3.3 70B.
        This is the PRIMARY classifier — handles any disease/symptom without
        needing a hardcoded keyword list.
        Falls back to keywords only if the LLM call fails.
        """
        patient_text = args.pop("_needs_specialty_verification", None)
        if not patient_text:
            return

        try:
            from control.factories.llm_factory import LLMFactory
            classifier = LLMFactory.get_specialty_classifier()

            prompt = (
                "You are a medical triage system. A patient described their symptoms below. "
                "Classify them into exactly ONE department from this list:\n\n"
                "neurology - for brain, nerves, seizures, memory loss, mental health\n"
                "cardiology - for heart problems, chest pain, high blood pressure\n"
                "dermatology - for chronic skin conditions like eczema, psoriasis, acne\n"
                "orthopedics - for bones, joints, fractures, back pain, spine\n"
                "general medicine - for EVERYTHING ELSE including: fever, infections, "
                "eye problems, red eyes, stomach issues, flu, cold, cough, diabetes, "
                "chickenpox, viral infections, allergies, fatigue, general pain, or anything uncertain\n\n"
                "If unsure, choose general medicine.\n\n"
                f"Patient says: \"{patient_text}\"\n\n"
                "Department (one word or two words only):"
            )

            response = await classifier.ainvoke(prompt)
            result = response.content.strip().lower().replace('"', '').replace("'", "")

            # Validate it's one of our known specialties
            valid = {"neurology", "cardiology", "dermatology", "orthopedics", "general medicine"}
            classified = None
            if result in valid:
                classified = result
            else:
                for v in valid:
                    if result in v or v in result:
                        classified = v
                        break

            if classified:
                current = args.get("specialty", "").lower()
                if current != classified:
                    logger.info(
                        f"[{self.name}] Llama 4 Scout classified: '{classified}' "
                        f"(LLM originally passed: '{current}')"
                    )
                    args["specialty"] = classified
            else:
                logger.warning(
                    f"[{self.name}] Llama 4 Scout returned invalid: '{result}', using LLM's original"
                )

        except Exception as e:
            logger.warning(f"[{self.name}] Specialty classifier failed: {e}, using keyword fallback")
            # Fall back to keywords
            fallback = self._keyword_specialty_fallback(patient_text.lower())
            if fallback:
                current = args.get("specialty", "").lower()
                if current != fallback:
                    args["specialty"] = fallback

    def _keyword_specialty_fallback(self, text: str) -> str | None:
        """Fast keyword fallback — only used when Llama 4 Scout is unavailable."""
        mappings = [
            (["headache", "migraine", "dizziness", "dizzy", "vertigo", "seizure", "epilep",
              "schizophren", "anxiety", "depression", "mental", "insomnia", "panic", "bipolar",
              "memory", "numbness", "tremor", "parkinson"], "neurology"),
            (["chest", "heart", "blood pressure", "palpitation", "cardiac"], "cardiology"),
            (["skin", "rash", "acne", "eczema", "derma", "itch", "psoriasis"], "dermatology"),
            (["bone", "joint", "back", "knee", "fracture", "ortho", "spine", "shoulder", "hip"], "orthopedics"),
            (["stomach", "fever", "cold", "cough", "flu", "nausea", "vomit", "general",
              "diarr", "throat", "infection", "fatigue", "weakness", "allergy",
              "chicken pox", "chickenpox", "pox", "measles", "mumps", "typhoid",
              "malaria", "dengue", "viral", "bacterial"], "general medicine"),
        ]
        for keywords, specialty in mappings:
            if any(kw in text for kw in keywords):
                return specialty
        return None

    def _verify_slot_times(self, text: str, slots: list[dict]) -> str:
        """
        Verify that times mentioned in the response actually exist in available slots.
        If the LLM hallucinates a time like "3:00 PM" but slots only have "2:30 PM",
        this won't rewrite — but it logs a warning. For now, we trust the tool results
        in state and let the patient confirm from what the LLM presents.
        """
        if not slots:
            return text

        # Extract real slot times for logging/validation
        real_times = {s.get("start", "") for s in slots}

        # Check for time patterns in response that don't match any slot
        time_pattern = r"\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)"
        mentioned_times = re.findall(time_pattern, text)

        for mentioned in mentioned_times:
            normalized = mentioned.strip().upper()
            # Check if this time exists in any slot
            found = any(
                normalized in s.get("start", "").upper()
                for s in slots
            )
            if not found and real_times:
                logger.warning(
                    f"[{self.name}] LLM mentioned time '{mentioned}' not in "
                    f"available slots: {list(real_times)[:5]}"
                )

        return text

    def _sanitize_response(self, text: str) -> str:
        """
        Final response cleanup — removes any leaked internal language
        that small models sometimes include in their output.
        """
        if not text:
            return text

        # Remove any remaining thinking/tool tags
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        text = re.sub(r"</?tool_call>", "", text).strip()
        text = re.sub(r"<function=\w+>.*?</function>", "", text, flags=re.DOTALL).strip()

        # Remove markdown formatting (headers, bold, bullets, numbered lists)
        text = re.sub(r"^#{1,6}\s+.*$", "", text, flags=re.MULTILINE).strip()
        text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)  # **bold** → bold
        text = re.sub(r"^\s*[-*]\s+", "", text, flags=re.MULTILINE)  # bullet points
        text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)  # numbered lists

        # Remove internal language leaks
        internal_phrases = [
            r"\b(tool|function)\s*(call|result|output|response)\b",
            r"\bbased on (the )?(tool|system|data|results)\b",
            r"\baccording to (the )?(system|database|records)\b",
            r"\b(patient_id|doctor_id|appointment_id)\s*[:=]\s*[\w-]+",
            r"\{[^}]*\"(doctor_id|patient_id|specialty)\"[^}]*\}",
            r"\(I'll need to call \w+.*?\)",  # "(I'll need to call doctor_tool again...)"
            r"\bI('ll| will| need to) (call|use|invoke) \w+_tool\b[^.]*\.?",
            r"\bcall(ing)? \w+_tool\b",
        ]
        for pattern in internal_phrases:
            text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()

        # Remove double spaces and leading/trailing whitespace
        text = re.sub(r"\s{2,}", " ", text).strip()

        # If after all sanitization the text is empty, provide a fallback
        if not text or len(text) < 3:
            text = "How can I help you with your appointment?"

        return text

    def _validate_tool_args(
        self, tool_name: str, args: dict, state: dict
    ) -> str | None:
        """Returns error string if invalid, None if OK."""
        if tool_name == "patient_tool":
            # If patient is already pre-identified, skip this tool entirely
            if state.get("patient_id") and state.get("patient_preloaded"):
                return (
                    f"Patient already identified: {state.get('patient_name', '')} "
                    f"(id: {state['patient_id']}). No need to look up again."
                )
            if not args.get("phone"):
                phone = state.get("patient_phone")
                if phone:
                    args["phone"] = phone
                else:
                    return "phone_number is required to look up a patient"
        elif tool_name == "appointment_tool":
            if not (args.get("patient_id") or state.get("patient_id")):
                return "patient_id missing"
            if not args.get("doctor_id"):
                return "doctor_id missing — call doctor_tool first"
            if not args.get("start_datetime"):
                return "start_datetime missing — check availability first"
            if not args.get("appointment_type_id"):
                return "appointment_type_id missing"
            # GUARD: Force the REAL appointment_type_id from state.
            # The LLM often hallucinates random UUIDs for this field.
            real_apt_type_id = state.get("selected_appointment_type_id")
            if real_apt_type_id and args.get("appointment_type_id") != real_apt_type_id:
                logger.warning(
                    f"[{self.name}] appointment_type_id CORRECTED: "
                    f"LLM passed '{args.get('appointment_type_id')}', "
                    f"using real value '{real_apt_type_id}' from state"
                )
                args["appointment_type_id"] = real_apt_type_id
        elif tool_name in ("reschedule_tool", "cancellation_tool"):
            aid = args.get("appointment_id")
            if not aid:
                return "appointment_id missing — fetch active bookings first"
            try:
                UUID(aid)
            except (ValueError, TypeError):
                return f"Invalid appointment_id: {aid}"
        elif tool_name == "availability_tool":
            if not args.get("specialty"):
                return "specialty is required"
            if not args.get("date"):
                return "date is required"
            # GUARD: Override specialty if it doesn't match conversation symptoms
            self._correct_specialty_from_context(args, state)
        elif tool_name == "doctor_tool":
            # GUARD: Override specialty if it doesn't match conversation symptoms
            # (only when searching by specialty, not by name)
            if args.get("specialty") and not args.get("doctor_name"):
                self._correct_specialty_from_context(args, state)
        return None

    # ─── Main Execution ─────────────────────────────────────────────────────────

    async def __call__(self, state):
        messages = state["messages"]
        entities = state.get("entities", {})

        # ─── PRE-CLASSIFY SPECIALTY ─────────────────────────────────────────
        # Before the LLM even runs, classify the patient's symptoms into a
        # specialty using the 70B classifier. Inject into context so the LLM
        # knows which specialty to use AND the hallucination guard has it.
        pre_classified_specialty = None
        if self.name in ("book_appointment", "check_availability") and not state.get("selected_specialty"):
            from langchain_core.messages import HumanMessage as _HM
            patient_text = ""
            for msg in messages[-3:]:
                if isinstance(msg, _HM) and msg.content:
                    patient_text += " " + msg.content.strip()
            if patient_text.strip():
                try:
                    from control.factories.llm_factory import LLMFactory
                    _clf = LLMFactory.get_specialty_classifier()
                    _prompt = (
                        "Classify into ONE department: neurology, cardiology, dermatology, orthopedics, general medicine.\n"
                        "Eye problems, infections, viral, fever, general issues → general medicine.\n"
                        "Skin irritation, rash, eczema → dermatology.\n"
                        "Only pick specialist if clearly that organ system. If unsure → general medicine.\n"
                        f"Patient: \"{patient_text.strip()}\"\nDepartment:"
                    )
                    _resp = await _clf.ainvoke(_prompt)
                    _result = _resp.content.strip().lower().replace('"', '').replace("'", "")
                    valid = {"neurology", "cardiology", "dermatology", "orthopedics", "general medicine"}
                    if _result in valid:
                        pre_classified_specialty = _result
                    else:
                        for v in valid:
                            if _result in v or v in _result:
                                pre_classified_specialty = v
                                break
                    if pre_classified_specialty:
                        logger.info(f"[{self.name}] PRE-CLASSIFIED specialty: {pre_classified_specialty}")
                except Exception as e:
                    logger.warning(f"[{self.name}] Pre-classification failed: {e}")

        # Prepare LLM with tools
        llm_tools = [ToolAdapter.adapt(tool) for tool in self.tools]
        llm = self.llm.bind_tools(llm_tools) if llm_tools else self.llm

        # Build prompt with context
        context = self._build_state_context(state)
        today = _dt.now().strftime("%A, %B %d, %Y")
        prompt = f"{self.system_prompt}\n\nTODAY: {today}"
        if context:
            prompt += f"\n\nCONTEXT:\n{context}"
        if pre_classified_specialty:
            prompt += f"\n\nCLASSIFIED SPECIALTY: {pre_classified_specialty} — use this when calling doctor_tool."

        # Assemble messages (system + conversation history)
        # Llama 3.1 8B has 128K context — use full history for chat, more for voice
        session_id = state.get("session_id", "")
        if session_id.startswith("voice-"):
            recent = list(messages[-20:])  # Last 20 messages for voice (10 turns)
        else:
            recent = list(messages)  # Full context window for chat
        llm_messages = [SystemMessage(content=prompt)] + recent

        # First LLM call
        try:
            response = await llm.ainvoke(llm_messages)
        except Exception as e:
            logger.error(f"[{self.name}] LLM error: {type(e).__name__}: {e}")
            # Retry once without tools (simpler call, less likely to fail)
            try:
                response = await self.llm.ainvoke(llm_messages)
            except Exception as retry_err:
                logger.error(f"[{self.name}] LLM retry also failed: {retry_err}")
                # For escalation, we can give a hardcoded helpful response
                if self.name == "escalate" and "escalation_tool" in self.tool_map:
                    try:
                        result = await self.tool_map["escalation_tool"].execute(
                            reason="Patient requested human staff"
                        )
                        phone = result.get("escalation_phone", "")
                        if phone:
                            fallback = f"No problem! You can reach our front desk directly at {phone}. They'll help you out."
                        else:
                            fallback = "Our team will reach out to you shortly."
                        return {
                            "messages": [AIMessage(content=fallback)],
                            "response": fallback,
                        }
                    except Exception:
                        pass
                return {
                    "response": "Sorry, I had trouble processing that. Could you try again?"
                }

        # Check for tool calls (structured or text-based)
        tool_calls = response.tool_calls or _extract_text_tool_calls(
            response.content or ""
        )

        # No tools — return LLM's direct response
        if not tool_calls:
            content = response.content or ""
            content = re.sub(
                r"<think>.*?</think>", "", content, flags=re.DOTALL
            ).strip()
            content = re.sub(
                r"<function=\w+>\s*\{[^}]*\}\s*</function>", "", content
            ).strip()
            content = re.sub(r"\w+_tool>\s*\{[^}]*\}", "", content).strip()
            content = re.sub(r"</?tool_call>", "", content).strip()
            content = re.sub(r'^\s*\{"[^"]+":.*?\}\s*', "", content).strip()

            # ─── HALLUCINATION GUARD ────────────────────────────────────────
            # If the LLM mentions a doctor name (Dr. X) but never called
            # doctor_tool, it's hallucinating. Force the tool call instead.
            if (
                self.name in ("book_appointment", "check_availability")
                and "doctor_tool" in self.tool_map
                and not state.get("available_doctors")  # No doctors fetched yet
                and not state.get("selected_doctor_id")  # No doctor selected yet
                and re.search(r"\bDr\.?\s+[A-Z][a-z]+", content)
            ):
                logger.warning(
                    f"[{self.name}] HALLUCINATION DETECTED: LLM mentioned a doctor "
                    f"without calling doctor_tool. Forcing tool call."
                )
                # Try to extract doctor name from response or user message
                doc_name_match = re.search(r"\bDr\.?\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)", content)
                # Also check user message for doctor name
                user_doc_name = None
                for msg in messages[-3:]:
                    if hasattr(msg, "content") and msg.content:
                        m = re.search(r"(?i)\bdr\.?\s+(\w+)", msg.content)
                        if m:
                            user_doc_name = m.group(1)

                # Prefer searching by name if we found one
                doctor_name_query = user_doc_name or (doc_name_match.group(1) if doc_name_match else None)

                # Use pre-classified specialty (from 70B classifier) if available
                specialty = pre_classified_specialty if pre_classified_specialty else "general medicine"

                try:
                    if doctor_name_query:
                        result = await self.tool_map["doctor_tool"].execute(
                            doctor_name=doctor_name_query, specialty=specialty or ""
                        )
                    elif specialty:
                        result = await self.tool_map["doctor_tool"].execute(
                            specialty=specialty
                        )
                    else:
                        result = None

                    if result and isinstance(result, dict):
                        entities.update(result)
                        state_updates = self._extract_state_updates(
                            "doctor_tool", result, state
                        )
                        # Re-invoke LLM with actual tool results
                        tool_msg = ToolMessage(
                            content=json.dumps(result, default=str),
                            tool_call_id="forced_doctor_lookup",
                        )
                        # Create a fake tool call AIMessage so the LLM sees the flow
                        forced_ai = AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "doctor_tool",
                                    "args": {"doctor_name": doctor_name_query or "", "specialty": specialty or ""},
                                    "id": "forced_doctor_lookup",
                                }
                            ],
                        )
                        llm_messages.append(forced_ai)
                        llm_messages.append(tool_msg)
                        try:
                            corrected = await llm.ainvoke(llm_messages)
                            content = corrected.content or content
                            content = re.sub(
                                r"<think>.*?</think>", "", content, flags=re.DOTALL
                            ).strip()
                            content = re.sub(
                                r"<function=\w+>\s*\{[^}]*\}\s*</function>",
                                "",
                                content,
                            ).strip()
                            content = re.sub(
                                r"\w+_tool>\s*\{[^}]*\}", "", content
                            ).strip()
                        except Exception as e:
                            logger.error(
                                f"[{self.name}] Forced tool re-invoke failed: {e}"
                            )
                        output = {
                            "messages": [AIMessage(content=content)],
                            "response": content,
                            "entities": entities,
                        }
                        output.update(state_updates)
                        return output
                except Exception as e:
                        logger.error(f"[{self.name}] Forced doctor_tool failed: {e}")
            # ─── END HALLUCINATION GUARD ────────────────────────────────────

            # Sanitize before returning (catches leaked tool names etc.)
            content = self._sanitize_response(content)

            return {
                "messages": [AIMessage(content=content or "How can I help?")],
                "response": content or "How can I help?",
            }

        # Execute tools
        llm_messages.append(response)
        state_updates = {}

        for tc in tool_calls:
            name, args = tc["name"], tc["args"]

            # Auto-inject patient_id if missing
            if (
                name in ("active_bookings_tool", "appointment_tool")
                and "patient_id" not in args
            ):
                if state.get("patient_id"):
                    args["patient_id"] = state["patient_id"]

            tool = self.tool_map.get(name)
            if not tool:
                result = {"error": f"Tool '{name}' not available"}
            else:
                err = self._validate_tool_args(name, args, state)
                if err:
                    result = {"error": err}
                else:
                    # Async specialty classification via Llama 3.3 70B
                    if name in ("doctor_tool", "availability_tool"):
                        await self._verify_specialty_with_llm(args)
                    try:
                        result = await tool.execute(**args)
                    except Exception as e:
                        result = {"error": str(e)}

            if isinstance(result, dict):
                entities.update(result)
                state_updates.update(self._extract_state_updates(name, result, state))

            # Format tool result as clean JSON for better LLM parsing
            import json as _json

            try:
                tool_result_str = _json.dumps(result, indent=None, default=str)
            except (TypeError, ValueError):
                tool_result_str = str(result)
            llm_messages.append(
                ToolMessage(
                    content=tool_result_str, tool_call_id=tc.get("id", f"call_{name}")
                )
            )

        # Final LLM call with tool results
        try:
            final = await llm.ainvoke(llm_messages)
        except Exception:
            try:
                final = await self.llm.ainvoke(llm_messages)
            except Exception:
                final = None

        # Handle one level of chained tool calls
        if final and getattr(final, "tool_calls", None):
            llm_messages.append(final)
            for tc in final.tool_calls:
                tool = self.tool_map.get(tc["name"])
                if tool:
                    # Validate and auto-correct args (same as first-level calls)
                    chain_args = tc["args"]
                    if tc["name"] == "appointment_tool" and "patient_id" not in chain_args:
                        if state.get("patient_id"):
                            chain_args["patient_id"] = state["patient_id"]
                    err = self._validate_tool_args(tc["name"], chain_args, state)
                    if err:
                        r = {"error": err}
                    else:
                        try:
                            r = await tool.execute(**chain_args)
                        except Exception as ex:
                            r = {"error": str(ex)}
                    if isinstance(r, dict):
                        entities.update(r)
                        state_updates.update(
                            self._extract_state_updates(tc["name"], r, state)
                        )
                    llm_messages.append(
                        ToolMessage(
                            content=str(r),
                            tool_call_id=tc.get("id", f"chain_{tc['name']}"),
                        )
                    )
                else:
                    llm_messages.append(
                        ToolMessage(
                            content=str({"error": "not found"}),
                            tool_call_id=tc.get("id", "x"),
                        )
                    )
            try:
                final = await llm.ainvoke(llm_messages)
            except Exception:
                final = None

        # Extract response text
        text = ""
        if final and getattr(final, "content", None):
            text = final.content
            # Strip various tool call formats that Llama 8B might output
            text = re.sub(r"<function=\w+>\s*\{[^}]*\}\s*</function>", "", text).strip()
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
            # Strip "tool_name>{json}" format (Groq/Llama text-based calls)
            text = re.sub(r"\w+_tool>\s*\{[^}]*\}", "", text).strip()
            # Strip any remaining <tool_call> tags
            text = re.sub(r"</?tool_call>", "", text).strip()
            # Strip standalone JSON objects that look like tool args
            text = re.sub(r'^\s*\{"[^"]+":.*?\}\s*', "", text).strip()

        if not text:
            text = "I'm working on that — one moment."

        # Post-process: if escalation_tool was called, ensure the REAL phone number
        # is in the response (Llama 8B often halluccinates fake numbers)
        escalation_phone = entities.get("escalation_phone")
        if escalation_phone and self.name == "escalate":
            if escalation_phone not in text:
                fake_phone_pattern = r"[\+]?[\d\s\-\(\)]{7,15}"
                if re.search(fake_phone_pattern, text):
                    text = re.sub(fake_phone_pattern, escalation_phone, text, count=1)
                else:
                    text = f"No problem! You can reach our front desk directly at {escalation_phone}. They'll help you out."

        # ─── GUARD: Slot time accuracy ──────────────────────────────────────
        # If we have available_slots in state updates, verify times mentioned
        # in response actually exist. Replace hallucinated times with real ones.
        final_slots = state_updates.get("available_slots") or state.get(
            "available_slots"
        )
        if final_slots and self.name in ("book_appointment", "check_availability"):
            text = self._verify_slot_times(text, final_slots)

        # ─── GUARD: Booking success verification ────────────────────────────
        # If appointment_tool was called but returned success: False, the LLM
        # might still claim "You're booked!" — override with the actual error.
        if self.name == "book_appointment":
            booking_failed = False
            booking_error = ""
            for tc in tool_calls:
                if tc["name"] == "appointment_tool":
                    # Check if the tool result in entities indicates failure
                    if entities.get("success") is False:
                        booking_failed = True
                        booking_error = entities.get("error", "unknown error")
                        break
            if booking_failed:
                # Check if the LLM falsely claims success
                success_phrases = [
                    "all set", "you're booked", "you are booked",
                    "booked for", "appointment is confirmed",
                    "confirmed your", "successfully booked",
                ]
                if any(phrase in text.lower() for phrase in success_phrases):
                    logger.warning(
                        f"[{self.name}] FALSE SUCCESS CLAIM: appointment_tool failed "
                        f"with '{booking_error}' but LLM said: '{text[:80]}...'"
                    )
                    text = (
                        "I'm sorry, I wasn't able to complete the booking. "
                        f"The system reported: {booking_error}. "
                        "Could you try again or let me check availability for you?"
                    )

        # ─── GUARD: Response sanitizer ──────────────────────────────────────
        # Catch any leaked internals that small models sometimes output
        text = self._sanitize_response(text)

        output = {
            "messages": [AIMessage(content=text)],
            "response": text,
            "entities": entities,
        }
        output.update(state_updates)
        return output
