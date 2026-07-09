import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from src.config.settings import settings

# Cloud Run with Cloud SQL uses Unix socket at /cloudsql/<instance>
_CLOUDSQL_CONNECTION = os.environ.get(
    "CLOUDSQL_CONNECTION_NAME",
    "gwx-internship-2026-01:us-east1:gwx-csql-intern-01"
)
_SOCKET_PATH = f"/cloudsql/{_CLOUDSQL_CONNECTION}"

if os.path.exists("/cloudsql"):
    # Running on Cloud Run — use Unix socket
    DATABASE_URL = (
        f"postgresql+psycopg2://"
        f"{settings.POSTGRES_USER}:"
        f"{settings.POSTGRES_PASSWORD}@/"
        f"{settings.POSTGRES_DB}"
        f"?host={_SOCKET_PATH}"
    )
else:
    # Running locally — use TCP (host:port)
    DATABASE_URL = (
        f"postgresql+psycopg2://"
        f"{settings.POSTGRES_USER}:"
        f"{settings.POSTGRES_PASSWORD}@"
        f"{settings.POSTGRES_HOST}:"
        f"{settings.POSTGRES_PORT}/"
        f"{settings.POSTGRES_DB}"
    )

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=3,
    max_overflow=5,
    pool_timeout=10,
    pool_recycle=300,
    connect_args={"connect_timeout": 5},
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)
