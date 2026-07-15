from control.config.openrouter_config import OpenRouterConfig
from langchain_openai import ChatOpenAI


class LLMFactory:
    @staticmethod
    def get_llm(temperature: float = 0.0):
        config = OpenRouterConfig()

        return ChatOpenAI(
            model=config.default_model,
            api_key=config.api_key,
            base_url=config.base_url,
            temperature=temperature,
            max_tokens=1024,
            timeout=60,
            max_retries=3,
        )

    @staticmethod
    def get_voice_llm(temperature: float = 0.0):
        """LLM for voice — uses same 70B model for accuracy, higher timeout for reliability."""
        config = OpenRouterConfig()

        return ChatOpenAI(
            model=config.default_model,  # Same 70B model as chat
            api_key=config.api_key,
            base_url=config.base_url,
            temperature=temperature,
            max_tokens=200,
            timeout=45,
            max_retries=2,
        )

    @staticmethod
    def get_router_llm():
        """Lightweight, fast LLM for intent classification only.
        Uses low max_tokens since it only needs to output a single word."""
        config = OpenRouterConfig()

        return ChatOpenAI(
            model=config.router_model,
            api_key=config.router_api_key,
            base_url=config.router_base_url,
            temperature=0.0,
            max_tokens=10,
            timeout=5,
            max_retries=0,
        )

    @staticmethod
    def get_specialty_classifier():
        """LLM for symptom → specialty classification.
        Uses Llama 3.3 70B on Groq — large enough to classify accurately."""
        config = OpenRouterConfig()

        return ChatOpenAI(
            model="llama-3.3-70b-versatile",
            api_key=config.groq_api_key,
            base_url="https://api.groq.com/openai/v1",
            temperature=0.0,
            max_tokens=20,
            timeout=8,
            max_retries=1,
        )
