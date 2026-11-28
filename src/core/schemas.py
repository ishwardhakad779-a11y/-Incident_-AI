"""
Core Pydantic schemas for structured LLM outputs and API contracts.
Production-grade type safety with validation.
"""

from datetime import datetime
from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, field_validator, ConfigDict


class SeverityLevel(str, Enum):
    """Incident severity levels"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ActionCategory(str, Enum):
    """Categories of remediation actions - used for RBAC"""

    READ_ONLY = "read_only"  # Log queries, metric checks
    SAFE_WRITE = "safe_write"  # Restart pod, clear cache
    RISKY_WRITE = "risky_write"  # Scale down, modify config
    DESTRUCTIVE = "destructive"  # Delete resources, rollback


class ExecutionStatus(str, Enum):
    """Execution lifecycle states"""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    SUCCESS = "success"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


# ============================================================================
# LLM STRUCTURED OUTPUTS
# ============================================================================


class DiagnosisOutput(BaseModel):
    """Structured output from diagnosis agent"""

    root_cause: str = Field(
        ...,
        description="Technical root cause in 2-3 sentences",
        min_length=10,
        max_length=500,
    )
    affected_components: List[str] = Field(
        default_factory=list, description="List of affected services/components"
    )
    severity: SeverityLevel = Field(..., description="Assessed severity level")
    reasoning: str = Field(
        ...,
        description="Chain-of-thought reasoning that led to this diagnosis",
        min_length=20,
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "root_cause": "Database connection pool exhausted due to missing connection timeout configuration",
                "affected_components": ["payments-service", "postgres-primary"],
                "severity": "high",
                "reasoning": "p99 latency spike correlates with connection pool exhaustion errors...",
            }
        }
    )


class RemediationAction(BaseModel):
    """Single remediation step"""

    action_type: str = Field(
        ...,
        description="Type of action (e.g., 'restart_deployment', 'scale_replicas')",
        pattern="^[a-z_]+$",
    )
    category: ActionCategory = Field(..., description="Risk category of this action")
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Action parameters (e.g., {'namespace': 'prod', 'deployment': 'payments'})",
    )
    reasoning: str = Field(
        ..., description="Why this action will fix the issue", min_length=10
    )

    @field_validator("parameters")
    @classmethod
    def validate_parameters(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure parameters don't contain dangerous patterns"""
        # Prevent command injection attempts
        dangerous_patterns = ["rm -rf", "DROP TABLE", "DELETE FROM", "; --", "&&", "||"]
        str_repr = str(v).lower()
        for pattern in dangerous_patterns:
            if pattern.lower() in str_repr:
                raise ValueError(f"Dangerous pattern detected in parameters: {pattern}")
        return v


class RemediationPlan(BaseModel):
    """Complete remediation plan from LLM"""

    actions: List[RemediationAction] = Field(
        ...,
        description="Ordered list of remediation actions",
        min_length=1,
        max_length=5,
    )
    confidence_score: float = Field(
        ...,
        description="Calibrated confidence (0.0-1.0) based on historical success rates",
        ge=0.0,
        le=1.0,
    )
    estimated_impact: str = Field(
        ...,
        description="Expected impact and blast radius",
        min_length=300,
        max_length=1500,
    )
    rollback_plan: str = Field(
        ..., description="How to rollback if this fails", min_length=10, max_length=300
    )

    @field_validator("confidence_score")
    @classmethod
    def validate_confidence(cls, v: float) -> float:
        """Ensure confidence is realistic (not hallucinated high confidence)"""
        # Real-world SRE systems rarely exceed 0.85 confidence
        if v > 0.95:
            return 0.85  # Cap at realistic maximum
        return round(v, 2)


# ============================================================================
# DATABASE MODELS (Pydantic schemas for API)
# ============================================================================


class IncidentCreate(BaseModel):
    """Schema for creating a new incident"""

    title: str = Field(..., min_length=5, max_length=200)
    description: str = Field(..., min_length=10)
    severity: SeverityLevel
    source: str = Field(
        default="manual",
        description="Source of alert (e.g., 'alertmanager', 'pagerduty', 'manual')",
    )
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="Additional context (logs, metrics, traces)"
    )


class IncidentResponse(BaseModel):
    """Schema for incident API responses"""

    id: int
    title: str
    description: str
    severity: SeverityLevel
    status: ExecutionStatus
    diagnosis: Optional[DiagnosisOutput] = None
    remediation_plan: Optional[RemediationPlan] = None
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AuditEvent(BaseModel):
    """Immutable audit trail event"""

    event_id: str
    incident_id: int
    event_type: str = Field(
        ...,
        description="Event type (e.g., 'diagnosis_completed', 'human_approved', 'execution_started')",
    )
    actor: str = Field(
        ..., description="Who/what triggered this event (user ID or 'system')"
    )
    details: Dict[str, Any]
    timestamp: datetime = Field(default_factory=datetime.utcnow)

    model_config = ConfigDict(frozen=True)  # Immutable


# ============================================================================
# EXECUTION RESULTS
# ============================================================================


class ExecutionResult(BaseModel):
    """Result of executing a remediation action"""

    action: RemediationAction
    status: ExecutionStatus
    output: str = Field(default="", description="Command output or API response")
    error: Optional[str] = None
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None

    def mark_success(self, output: str) -> None:
        """Mark execution as successful"""
        self.status = ExecutionStatus.SUCCESS
        self.output = output
        self.completed_at = datetime.utcnow()
        if self.started_at:
            self.duration_seconds = (
                self.completed_at - self.started_at
            ).total_seconds()

    def mark_failure(self, error: str) -> None:
        """Mark execution as failed"""
        self.status = ExecutionStatus.FAILED
        self.error = error
        self.completed_at = datetime.utcnow()
        if self.started_at:
            self.duration_seconds = (
                self.completed_at - self.started_at
            ).total_seconds()


# ============================================================================
# USER & AUTH
# ============================================================================


class UserRole(str, Enum):
    """User roles for RBAC"""

    VIEWER = "viewer"  # Can view incidents
    OPERATOR = "operator"  # Can approve SAFE_WRITE actions
    ADMIN = "admin"  # Can approve RISKY_WRITE and DESTRUCTIVE actions


class User(BaseModel):
    """User schema"""

    username: str = Field(..., pattern="^[a-zA-Z0-9_-]{3,50}$")
    email: str
    role: UserRole = UserRole.VIEWER
    is_active: bool = True

    model_config = ConfigDict(from_attributes=True)


class TokenData(BaseModel):
    """JWT token payload"""

    username: str
    role: UserRole
    exp: datetime
