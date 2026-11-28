"""
FastAPI application with production-grade endpoints, authentication, and error handling.
"""
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import jwt

from src.core.config import get_settings
from src.core.schemas import User, UserRole, TokenData, IncidentCreate, IncidentResponse
from src.database.database import get_db, create_tables, init_db, check_db_connection
from src.database.models import UserModel, IncidentModel
from src.agent.agent import IncidentResponseAgent
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
settings = get_settings()

# ============================================================================
# LIFESPAN MANAGEMENT
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown logic"""
    # Startup
    logger.info("🚀 Starting up Incident Response Agent...")

    # Check database connection
    if not check_db_connection():
        logger.error("❌ Database connection failed")
        raise RuntimeError("Cannot connect to database")

    # Initialize database
    create_tables()
    init_db()
    logger.info("✅ Database initialized")

    yield

    # Shutdown
    logger.info("🛑 Shutting down...")


# ============================================================================
# APPLICATION FACTORY
# ============================================================================

def create_app() -> FastAPI:
    """Create and configure FastAPI application"""

    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        description="Production-grade autonomous incident response system",
        lifespan=lifespan,
        debug=settings.DEBUG
    )

    # Add CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Initialize agent
    agent = IncidentResponseAgent()

    # ========================================================================
    # HEALTH CHECK
    # ========================================================================

    @app.get("/health", tags=["Health"])
    async def health_check():
        """Health check endpoint"""
        return {
            "status": "healthy",
            "timestamp": datetime.utcnow().isoformat(),
            "environment": settings.ENVIRONMENT,
            "version": settings.APP_VERSION
        }

    # ========================================================================
    # AUTHENTICATION
    # ========================================================================

    def create_access_token(username: str, role: UserRole) -> str:
        """Create JWT token"""
        payload = {
            "username": username,
            "role": role.value,
            "exp": datetime.utcnow() + timedelta(minutes=settings.JWT_EXPIRATION_MINUTES)
        }
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
        return token

    def verify_token(token: str) -> TokenData:
        """Verify JWT token"""
        try:
            payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
            username = payload.get("username")
            role = payload.get("role")
            if username is None:
                raise HTTPException(status_code=401, detail="Invalid token")
            return TokenData(username=username, role=UserRole(role), exp=datetime.fromtimestamp(payload["exp"]))
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token expired")
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="Invalid token")

    @app.post("/auth/login", tags=["Authentication"])
    async def login(username: str, password: str, db: Session = Depends(get_db)):
        """Login and get JWT token"""
        from passlib.context import CryptContext

        pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
        user = db.query(UserModel).filter(UserModel.username == username).first()

        if not user or not pwd_context.verify(password, user.hashed_password):
            raise HTTPException(status_code=401, detail="Invalid credentials")

        if not user.is_active:
            raise HTTPException(status_code=403, detail="User is inactive")

        user.last_login = datetime.utcnow()
        db.commit()

        token = create_access_token(user.username, user.role)
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {
                "username": user.username,
                "role": user.role.value
            }
        }

    # ========================================================================
    # DEPENDENCY: GET CURRENT USER
    # ========================================================================

    async def get_current_user(
        authorization: str = None,
        db: Session = Depends(get_db)
    ) -> User:
        """Extract and validate current user from JWT token"""
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing or invalid authorization header")

        token = authorization.replace("Bearer ", "")
        token_data = verify_token(token)

        user = db.query(UserModel).filter(UserModel.username == token_data.username).first()
        if not user:
            raise HTTPException(status_code=401, detail="User not found")

        return User(
            username=user.username,
            email=user.email,
            role=user.role,
            is_active=user.is_active
        )

    # ========================================================================
    # INCIDENTS API
    # ========================================================================

    @app.post("/incidents", response_model=IncidentResponse, tags=["Incidents"])
    async def create_incident(
        incident: IncidentCreate,
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """Create and analyze a new incident"""
        logger.info(f"Creating incident: {incident.title} (user: {current_user.username})")

        # Create incident record
        db_incident = IncidentModel(
            title=incident.title,
            description=incident.description,
            severity=incident.severity,
            source=incident.source,
            incident_metadata=incident.metadata,  # Fixed: renamed from 'metadata'
            created_by_id=current_user.username,  # In production, resolve to user ID
            status="pending"
        )
        db.add(db_incident)
        db.commit()
        db.refresh(db_incident)

        # Run analysis asynchronously (for now, synchronous for demo)
        try:
            diagnosis, plan = await agent.analyze_incident(
                incident.description,
                incident.metadata
            )

            # Store diagnosis
            db_incident.diagnosis_root_cause = diagnosis.root_cause
            db_incident.diagnosis_reasoning = diagnosis.reasoning
            db_incident.affected_components = diagnosis.affected_components
            db_incident.remediation_plan = plan.model_dump()
            db_incident.confidence_score = plan.confidence_score
            db_incident.estimated_impact = plan.estimated_impact
            db_incident.rollback_plan = plan.rollback_plan

            db.commit()
            db.refresh(db_incident)

        except Exception as e:
            logger.error(f"Incident analysis failed: {e}", exc_info=True)
            db_incident.status = "failed"
            db.commit()
            raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")

        return IncidentResponse.from_orm(db_incident)

    @app.get("/incidents/{incident_id}", response_model=IncidentResponse, tags=["Incidents"])
    async def get_incident(
        incident_id: int,
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """Get incident details"""
        incident = db.query(IncidentModel).filter(IncidentModel.id == incident_id).first()
        if not incident:
            raise HTTPException(status_code=404, detail="Incident not found")

        return IncidentResponse.from_orm(incident)

    @app.post("/incidents/{incident_id}/approve", tags=["Incidents"])
    async def approve_incident(
        incident_id: int,
        comment: str = "",
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """Approve remediation for an incident"""
        # Check authorization
        if current_user.role not in [UserRole.OPERATOR, UserRole.ADMIN]:
            raise HTTPException(status_code=403, detail="Insufficient permissions")

        incident = db.query(IncidentModel).filter(IncidentModel.id == incident_id).first()
        if not incident:
            raise HTTPException(status_code=404, detail="Incident not found")

        incident.approved_by_id = current_user.username
        incident.approved_at = datetime.utcnow()
        incident.approval_comment = comment
        incident.status = "approved"

        db.commit()
        db.refresh(incident)

        logger.info(f"Incident {incident_id} approved by {current_user.username}")

        return IncidentResponse.from_orm(incident)

    @app.post("/incidents/{incident_id}/reject", tags=["Incidents"])
    async def reject_incident(
        incident_id: int,
        reason: str = "",
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """Reject remediation for an incident"""
        if current_user.role not in [UserRole.OPERATOR, UserRole.ADMIN]:
            raise HTTPException(status_code=403, detail="Insufficient permissions")

        incident = db.query(IncidentModel).filter(IncidentModel.id == incident_id).first()
        if not incident:
            raise HTTPException(status_code=404, detail="Incident not found")

        incident.status = "rejected"
        incident.approval_comment = reason

        db.commit()
        db.refresh(incident)

        logger.info(f"Incident {incident_id} rejected by {current_user.username}")

        return IncidentResponse.from_orm(incident)

    @app.get("/incidents", tags=["Incidents"])
    async def list_incidents(
        skip: int = 0,
        limit: int = 10,
        status: str = None,
        severity: str = None,
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """List incidents with filtering"""
        query = db.query(IncidentModel)

        if status:
            query = query.filter(IncidentModel.status == status)
        if severity:
            query = query.filter(IncidentModel.severity == severity)

        incidents = query.offset(skip).limit(limit).all()
        total = query.count()

        return {
            "total": total,
            "skip": skip,
            "limit": limit,
            "incidents": [IncidentResponse.from_orm(inc) for inc in incidents]
        }

    # ========================================================================
    # AUDIT LOGS API
    # ========================================================================

    @app.get("/audit/incidents/{incident_id}", tags=["Audit"])
    async def get_incident_audit(
        incident_id: int,
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        """Get audit trail for an incident"""
        from src.database.models import AuditEventModel

        events = db.query(AuditEventModel).filter(
            AuditEventModel.incident_id == incident_id
        ).order_by(AuditEventModel.timestamp).all()

        return {
            "incident_id": incident_id,
            "events": [
                {
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "actor": event.actor,
                    "timestamp": event.timestamp.isoformat(),
                    "details": event.details
                }
                for event in events
            ]
        }

    # ========================================================================
    # SYSTEM ENDPOINTS
    # ========================================================================

    @app.get("/system/config", tags=["System"])
    async def get_config(current_user: User = Depends(get_current_user)):
        """Get system configuration (admin only)"""
        if current_user.role != UserRole.ADMIN:
            raise HTTPException(status_code=403, detail="Admin access required")

        return {
            "environment": settings.ENVIRONMENT,
            "llm_model": settings.LLM_MODEL,
            "dry_run_mode": settings.DRY_RUN_MODE,
            "enable_real_execution": settings.ENABLE_REAL_EXECUTION,
        }

    # ========================================================================
    # ERROR HANDLERS
    # ========================================================================

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request, exc):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.detail,
                "timestamp": datetime.utcnow().isoformat()
            }
        )

    @app.exception_handler(Exception)
    async def general_exception_handler(request, exc):
        logger.error(f"Unhandled exception: {exc}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat()
            }
        )

    return app


# Create app instance
app = create_app()
