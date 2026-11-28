"""
Database connection, session management, and initialization.
"""
import logging
from typing import Generator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import QueuePool

from src.core.config import get_settings
from src.database.models import Base

logger = logging.getLogger(__name__)
settings = get_settings()


# ============================================================================
# ENGINE CONFIGURATION
# ============================================================================

# Detect if using SQLite vs PostgreSQL
is_sqlite = settings.DATABASE_URL.startswith('sqlite')

if is_sqlite:
    # SQLite configuration (for development/testing)
    engine = create_engine(
        settings.DATABASE_URL,
        echo=settings.DB_ECHO,
        connect_args={"check_same_thread": False}  # Allow multi-threading for SQLite
    )
else:
    # PostgreSQL configuration (for production)
    engine = create_engine(
        settings.DATABASE_URL,
        poolclass=QueuePool,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,  # Verify connections before using them
        echo=settings.DB_ECHO,
        connect_args={
            "connect_timeout": 10,
            "options": "-c timezone=utc"
        }
    )

    # Enable PostgreSQL statement timeout to prevent long-running queries
    @event.listens_for(engine, "connect")
    def set_postgres_pragma(dbapi_connection, connection_record):
        """Set PostgreSQL session parameters"""
        cursor = dbapi_connection.cursor()
        cursor.execute("SET statement_timeout = '30s'")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# ============================================================================
# SESSION MANAGEMENT
# ============================================================================

def get_db() -> Generator[Session, None, None]:
    """
    FastAPI dependency for database sessions.

    Usage:
        @app.get("/incidents")
        def get_incidents(db: Session = Depends(get_db)):
            return db.query(IncidentModel).all()
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def get_db_context():
    """
    Context manager for database sessions outside FastAPI.

    Usage:
        with get_db_context() as db:
            incident = db.query(IncidentModel).first()
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ============================================================================
# DATABASE INITIALIZATION
# ============================================================================

def create_tables():
    """Create all tables in the database"""
    logger.info("Creating database tables...")
    Base.metadata.create_all(bind=engine)
    logger.info("Database tables created successfully")


def drop_tables():
    """Drop all tables (use with caution!)"""
    logger.warning("Dropping all database tables...")
    Base.metadata.drop_all(bind=engine)
    logger.info("Database tables dropped")


def init_db():
    """Initialize database with default data"""
    from src.database.models import UserModel
    from src.core.schemas import UserRole
    from passlib.context import CryptContext

    pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

    with get_db_context() as db:
        # Create default admin user if not exists
        admin_user = db.query(UserModel).filter(UserModel.username == "admin").first()
        if not admin_user:
            logger.info("Creating default admin user...")
            admin_user = UserModel(
                username="admin",
                email="admin@incident-response.local",
                hashed_password=pwd_context.hash("admin123"),  # Change in production!
                role=UserRole.ADMIN,
                is_active=True
            )
            db.add(admin_user)
            db.commit()
            logger.info("Default admin user created (username: admin, password: admin123)")

        # Create default operator user
        operator_user = db.query(UserModel).filter(UserModel.username == "operator").first()
        if not operator_user:
            logger.info("Creating default operator user...")
            operator_user = UserModel(
                username="operator",
                email="operator@incident-response.local",
                hashed_password=pwd_context.hash("operator123"),
                role=UserRole.OPERATOR,
                is_active=True
            )
            db.add(operator_user)
            db.commit()
            logger.info("Default operator user created (username: operator, password: operator123)")


def check_db_connection() -> bool:
    """Health check for database connectivity"""
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as e:
        logger.error(f"Database connection check failed: {e}")
        return False


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def get_or_create(db: Session, model, defaults=None, **kwargs):
    """
    Get an existing record or create a new one.

    Args:
        db: Database session
        model: SQLAlchemy model class
        defaults: Dict of default values for creation
        **kwargs: Filter criteria

    Returns:
        Tuple of (instance, created: bool)
    """
    instance = db.query(model).filter_by(**kwargs).first()
    if instance:
        return instance, False

    params = {**kwargs, **(defaults or {})}
    instance = model(**params)
    db.add(instance)
    db.commit()
    db.refresh(instance)
    return instance, True
