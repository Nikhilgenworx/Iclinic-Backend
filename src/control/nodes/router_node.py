"""
Router Node — classifies intent using LLM and sets current_intent in state.
"""

import logging

from control.models.intent import Intent

logger = logging.getLogger(__name__)


class RouterNode:
    def __init__(self, intent_router):
        """
        Args:
            intent_router: An object with a .route(text) method that returns
                           a RoutingResult (works with LLMIntentRouter or IntentRouter).
        """
        self.intent_router = intent_router

    async def __call__(self, state):
        messages = state["messages"]
        previous_intent = state.get("current_intent", None)
        state.get("pending_action", None)

        # Get latest human message
        latest_message = ""
        for msg in reversed(messages):
            if hasattr(msg, "content") and msg.content:
                if msg.type == "human":
                    latest_message = msg.content
                    break

        if not latest_message:
            return {"current_intent": Intent.GENERAL.value}

        # ─── FAST PATH: Skip LLM router for short continuation replies ──────────
        # If there's a pending action and the user gives a short reply, it's almost
        # certainly continuing the same flow. Save ~500ms by skipping the router LLM.
        # Only exception: explicit intent-switch keywords.
        if previous_intent and len(latest_message.split()) <= 8:
            lower = latest_message.lower().strip()

            # Explicit intent switches — these ALWAYS override the fast path
            intent_switch_patterns = (
                "cancel",
                "reschedule",
                "move my appointment",
                "talk to a human",
                "speak to someone",
                "connect me to staff",
                "i want to book",
                "new appointment",
                "real person",
                "different doctor",
                "change doctor",
                "book an appointment",
                "book appointment",
                "schedule",
                # Symptom mentions = new booking intent
                "headache",
                "fever",
                "pain",
                "sick",
                "hurt",
                "cough",
                "dizziness",
                "nausea",
                "rash",
                "check up",
                "consultation",
            )
            if any(p in lower for p in intent_switch_patterns):
                # Let the LLM router handle intent classification
                pass
            else:
                # Short reply during an active flow → continue same intent
                # This covers confirmations like "yes", "ye", "yep", "10", "sure"
                logger.debug(
                    f"[ROUTER] Fast path → reusing intent '{previous_intent}' (short reply in active flow)"
                )
                return {"current_intent": previous_intent}

        # ─── FULL LLM CLASSIFICATION ────────────────────────────────────────────
        # Build compact conversation context (last 4 messages — less tokens = faster)
        recent_messages = []
        for msg in messages[-4:]:
            if hasattr(msg, "content") and msg.content:
                role = "User" if msg.type == "human" else "Assistant"
                # Truncate long assistant messages to save tokens
                content = msg.content[:200] if role == "Assistant" else msg.content
                recent_messages.append(f"{role}: {content}")

        conversation_text = "\n".join(recent_messages)

        # Append previous intent as hint for the router
        if previous_intent:
            conversation_text += f"\n[Previous intent: {previous_intent}]"

        # Route using LLM (async)
        routing_result = await self.intent_router.route(conversation_text)

        if routing_result.intents:
            top_intent = routing_result.intents[0].intent
            logger.debug(
                f"[ROUTER] Intent → {top_intent.value} (score: {routing_result.intents[0].score:.3f})"
            )
            return {"current_intent": top_intent.value}

        logger.debug("[ROUTER] No intent matched → general")
        return {"current_intent": Intent.GENERAL.value}
