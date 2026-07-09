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
            calls.append({"name": name, "args": json.loads(args_str), "id": f"text_call_{name}"})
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
                suffix = f" (id: {related_id})" if related_id and related_id != val else ""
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
                        doc = f" with {item.get('doctor_name', '')}" if item.get("doctor_name") else ""
                        lines.append(f"  {i}. {item.get('start', '?')}{doc} (start_iso: {item.get('start_iso')}, doctor_id: {item.get('doctor_id')})")
                    elif key == "available_doctors":
                        lines.append(f"  {i}. {item.get('full_name', item.get('doctor_name', '?'))} (doctor_id: {item.get('doctor_id')})")
                    elif key == "active_bookings":
                        lines.append(f"  {i}. {item.get('start_datetime', '?')} with {item.get('doctor_name', '?')} (appointment_id: {item.get('appointment_id')})")

        # Booking history — simple flat list, no instructions
        history = state.get("booking_history")
        if history:
            lines.append("\nBOOKING HISTORY:")
            for h in history[:5]:
                lines.append(f"  - {h.get('doctor_name', '?')} ({h.get('specialty', '?')}) — {h.get('status', '?')} — {h.get('date', '?')}")

        return "\n".join(lines) if lines else ""

    # ─── State Transitions (deterministic) ──────────────────────────────────────

    def _extract_state_updates(self, tool_name: str, result: dict, state: dict = None) -> dict:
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
                    flat_slots.append({**slot, "doctor_id": doc.get("doctor_id"), "doctor_name": doc.get("doctor_name")})
            if flat_slots:
                u["available_slots"] = flat_slots
                u["pending_action"] = "choose_slot"
                # Only update doctor selection if not already set
                if not selected_doc_id:
                    unique = {s["doctor_id"]: s["doctor_name"] for s in flat_slots if s.get("doctor_id")}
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
            u.update({"selected_appointment_id": result.get("appointment_id"), "pending_action": None,
                      "available_slots": None, "available_doctors": None, "selected_slot": None,
                      "selected_doctor_id": None, "selected_doctor_name": None,
                      "selected_specialty": None, "selected_appointment_type_id": None,
                      "selected_appointment_type": None, "active_bookings": None})

        elif tool_name == "active_bookings_tool":
            bookings = result.get("active_bookings", [])
            u["active_bookings"] = bookings
            if len(bookings) == 1:
                u["selected_appointment_id"] = bookings[0].get("appointment_id")
                # Set pending action based on current intent context
                current_intent = state.get("current_intent", "")
                if "reschedule" in (current_intent or ""):
                    u["pending_action"] = "confirm_reschedule"
                else:
                    u["pending_action"] = "confirm_cancel"
            elif bookings:
                u["pending_action"] = "choose_appointment"
            else:
                u["pending_action"] = None

        elif tool_name == "reschedule_tool" and result.get("success"):
            u.update({"pending_action": None, "selected_slot": None, "active_bookings": None,
                      "available_slots": None, "selected_doctor_id": None, "selected_doctor_name": None,
                      "selected_specialty": None, "selected_appointment_id": None})

        elif tool_name == "cancellation_tool" and result.get("success"):
            u.update({"pending_action": None, "selected_appointment_id": None, "active_bookings": None,
                      "selected_doctor_id": None, "selected_doctor_name": None,
                      "selected_specialty": None, "available_slots": None})

        elif tool_name == "escalation_tool":
            u["pending_action"] = None

        return u

    # ─── Input Validation ───────────────────────────────────────────────────────

    def _validate_tool_args(self, tool_name: str, args: dict, state: dict) -> str | None:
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
        return None

    # ─── Main Execution ─────────────────────────────────────────────────────────

    async def __call__(self, state):
        messages = state["messages"]
        entities = state.get("entities", {})

        # Prepare LLM with tools
        llm_tools = [ToolAdapter.adapt(tool) for tool in self.tools]
        llm = self.llm.bind_tools(llm_tools) if llm_tools else self.llm

        # Build prompt with context
        context = self._build_state_context(state)
        today = _dt.now().strftime("%A, %B %d, %Y")
        prompt = f"{self.system_prompt}\n\nTODAY: {today}"
        if context:
            prompt += f"\n\nCONTEXT:\n{context}"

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
                        result = await self.tool_map["escalation_tool"].execute(reason="Patient requested human staff")
                        phone = result.get("escalation_phone", "")
                        if phone:
                            fallback = f"No problem! You can reach our front desk directly at {phone}. They'll help you out."
                        else:
                            fallback = "Our team will reach out to you shortly."
                        return {"messages": [AIMessage(content=fallback)], "response": fallback}
                    except Exception:
                        pass
                return {"response": "Sorry, I had trouble processing that. Could you try again?"}

        # Check for tool calls (structured or text-based)
        tool_calls = response.tool_calls or _extract_text_tool_calls(response.content or "")

        # No tools — return LLM's direct response
        if not tool_calls:
            content = response.content or ""
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            content = re.sub(r"<function=\w+>\s*\{[^}]*\}\s*</function>", "", content).strip()
            content = re.sub(r"\w+_tool>\s*\{[^}]*\}", "", content).strip()
            content = re.sub(r"</?tool_call>", "", content).strip()
            content = re.sub(r'^\s*\{"[^"]+":.*?\}\s*', "", content).strip()
            return {"messages": [AIMessage(content=content or "How can I help?")], "response": content or "How can I help?"}

        # Execute tools
        llm_messages.append(response)
        state_updates = {}

        for tc in tool_calls:
            name, args = tc["name"], tc["args"]

            # Auto-inject patient_id if missing
            if name in ("active_bookings_tool", "appointment_tool") and "patient_id" not in args:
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
            llm_messages.append(ToolMessage(content=tool_result_str, tool_call_id=tc.get("id", f"call_{name}")))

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
                    try:
                        r = await tool.execute(**tc["args"])
                    except Exception as ex:
                        r = {"error": str(ex)}
                    if isinstance(r, dict):
                        entities.update(r)
                        state_updates.update(self._extract_state_updates(tc["name"], r, state))
                    llm_messages.append(ToolMessage(content=str(r), tool_call_id=tc.get("id", f"chain_{tc['name']}")))
                else:
                    llm_messages.append(ToolMessage(content=str({"error": "not found"}), tool_call_id=tc.get("id", "x")))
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
            # Check if the real phone is already in the response
            if escalation_phone not in text:
                # Replace any fake phone number patterns or just override the response
                # Pattern: digits with optional +, -, spaces, parens
                fake_phone_pattern = r'[\+]?[\d\s\-\(\)]{7,15}'
                if re.search(fake_phone_pattern, text):
                    text = re.sub(fake_phone_pattern, escalation_phone, text, count=1)
                else:
                    text = f"No problem! You can reach our front desk directly at {escalation_phone}. They'll help you out."

        output = {"messages": [AIMessage(content=text)], "response": text, "entities": entities}
        output.update(state_updates)
        return output
