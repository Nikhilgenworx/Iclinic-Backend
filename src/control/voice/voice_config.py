"""
Voice configuration — Twilio settings for outbound calls.
"""

from pathlib import Path

from pydantic_settings import BaseSettings

_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class VoiceConfig(BaseSettings):
    """Configuration for Twilio voice calls."""

    # Twilio
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""  # Your Twilio phone number (E.164 format)

    # Server base URL (for Twilio webhooks — use ngrok in dev)
    server_base_url: str = "http://localhost:8000"

    class Config:
        env_file = str(_ENV_FILE)
        extra = "ignore"


voice_config = VoiceConfig()
