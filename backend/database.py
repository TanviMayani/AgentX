"""
Database configuration and SQLAlchemy User model.

Reads DATABASE_URL from backend/.env, configures the SQLAlchemy engine and
session factory, and defines the `users` table used to store authenticated accounts.
"""

import logging
import os

from dotenv import load_dotenv
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    String,
    create_engine,
    func,
    inspect,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker

logger = logging.getLogger("google-login-api.database")

# Load environment variables from backend/.env if present.
load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Add it to backend/.env before starting the server."
    )

# pool_pre_ping checks that a pooled connection is alive before using it.
engine = create_engine(DATABASE_URL, pool_pre_ping=True)

# Session factory used to create a fresh database session per request.
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base class for all SQLAlchemy ORM models.
Base = declarative_base()


class User(Base):
    """Represents a registered user authenticated via Google Sign-In or manual login."""

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    google_id = Column(String, unique=True, index=True, nullable=True)
    email = Column(String, unique=True, index=True, nullable=False)
    name = Column(String, nullable=False)
    password_hash = Column(String, nullable=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


def init_db() -> None:
    """Verify PostgreSQL connectivity and safely create any missing tables."""
    # Log only non-secret connection details (never username, password, or full URL).
    db_host = engine.url.host or "localhost"
    db_port = engine.url.port or 5432
    db_name = engine.url.database or "unknown"
    logger.info(
        "Connecting to PostgreSQL database '%s' at %s:%s...",
        db_name,
        db_host,
        db_port,
    )

    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    logger.info("PostgreSQL connection verified.")

    existing_tables = set(inspect(engine).get_table_names())

    # Import AgentX ORM models and LangGraph checkpoint tables before create_all().
    import agent_models  # noqa: F401
    import agents.checkpointer  # noqa: F401

    # Additive creation only: creates missing tables without altering existing ones.
    Base.metadata.create_all(bind=engine)

    current_tables = set(inspect(engine).get_table_names())
    created_tables = sorted(current_tables - existing_tables)
    if created_tables:
        logger.info("Created new database tables: %s", ", ".join(created_tables))
    else:
        logger.info("All database tables already exist; no new tables created.")
    logger.info("Active database tables: %s", ", ".join(sorted(current_tables)))


def get_db():
    """FastAPI dependency that yields a SQLAlchemy session and closes it afterward."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
