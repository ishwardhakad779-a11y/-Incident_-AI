"""
SQLAlchemy ORM models for PostgreSQL.
Immutable audit trails, proper indexing, and relationship management.
"""
from datetime import datetime
from typing import Optional
from sqlalchemy import (
    Column, Integer, String, Text, DateTime, Boolean, Float,
    ForeignKey, JSON, Index, Enum as SQLEnum, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, relationship
from sqlalchemy.sql import func

from src.core.schemas import SeverityLevel, ExecutionStatus, UserRole, ActionCategory

Base = declarative_base()


# ============================================================================
# USER MANAGEMENT
# ============================================================================

class UserModel(Base):
    """User accounts for RBAC"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    hashed_password = Column(String(255), nullable=False)
    role = Column(SQLEnum(UserRole), nullable=False, default=UserRole.VIEWER)
    is_active = Column(Boolean, default=True, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    last_login = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    incidents = relationship("IncidentModel", back_populates="creator", foreign_keys="IncidentModel.created_by_id")
    approvals = relationship("IncidentModel", back_populates="approver", foreign_keys="IncidentModel.approved_by_id")

    def __repr__(self):
        return f"<User(username='{self.username}', role='{self.role}')>"


# ============================================================================
# INCIDENTS
# ============================================================================

class IncidentModel(Base):
    """Core incident table"""
    __tablename__ = "incidents"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)
    severity = Column(SQLEnum(SeverityLevel), nullable=False, index=True)
    status = Column(SQLEnum(ExecutionStatus), nullable=False, default=ExecutionStatus.PENDING, index=True)

    # Source tracking
    source = Column(String(50), nullable=False, default="manual", index=True)
    source_id = Column(String(255), nullable=True)  # External alert ID
    incident_metadata = Column(JSON, nullable=False, default=dict)  # Renamed from 'metadata' (reserved in SQLAlchemy)

    # Diagnosis
    diagnosis_root_cause = Column(Text, nullable=True)
    diagnosis_reasoning = Column(Text, nullable=True)
    affected_components = Column(JSON, nullable=True)  # List of component names

    # Remediation
    remediation_plan = Column(JSON, nullable=True)  # Full RemediationPlan as JSON
    confidence_score = Column(Float, nullable=True)
    estimated_impact = Column(Text, nullable=True)
    rollback_plan = Column(Text, nullable=True)

    # Approval tracking
    approved_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approval_comment = Column(Text, nullable=True)

    # Execution tracking
    execution_started_at = Column(DateTime(timezone=True), nullable=True)
    execution_completed_at = Column(DateTime(timezone=True), nullable=True)
    execution_duration_seconds = Column(Float, nullable=True)
    execution_output = Column(Text, nullable=True)
    execution_error = Column(Text, nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    # Creator
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    # Relationships
    creator = relationship("UserModel", back_populates="incidents", foreign_keys=[created_by_id])
    approver = relationship("UserModel", back_populates="approvals", foreign_keys=[approved_by_id])
    audit_events = relationship("AuditEventModel", back_populates="incident", cascade="all, delete-orphan")
    execution_results = relationship("ExecutionResultModel", back_populates="incident", cascade="all, delete-orphan")

    # Indexes for common queries
    __table_args__ = (
        Index("idx_incident_status_created", "status", "created_at"),
        Index("idx_incident_severity_status", "severity", "status"),
    )

    def __repr__(self):
        return f"<Incident(id={self.id}, title='{self.title}', status='{self.status}')>"


# ============================================================================
# AUDIT TRAIL (Immutable)
# ============================================================================

class AuditEventModel(Base):
    """Immutable audit trail - every action is logged here"""
    __tablename__ = "audit_events"

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(String(64), unique=True, nullable=False, index=True)  # UUID

    incident_id = Column(Integer, ForeignKey("incidents.id"), nullable=False, index=True)
    event_type = Column(String(50), nullable=False, index=True)

    # Actor (user ID or 'system')
    actor = Column(String(255), nullable=False, index=True)

    # Event payload
    details = Column(JSON, nullable=False, default=dict)

    # Timestamp - immutable, set once
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    # Relationships
    incident = relationship("IncidentModel", back_populates="audit_events")

    # Indexes for audit queries
    __table_args__ = (
        Index("idx_audit_incident_timestamp", "incident_id", "timestamp"),
        Index("idx_audit_actor_timestamp", "actor", "timestamp"),
    )

    def __repr__(self):
        return f"<AuditEvent(event_type='{self.event_type}', actor='{self.actor}', timestamp='{self.timestamp}')>"


# ============================================================================
# EXECUTION RESULTS
# ============================================================================

class ExecutionResultModel(Base):
    """Detailed results of each remediation action execution"""
    __tablename__ = "execution_results"

    id = Column(Integer, primary_key=True, index=True)
    incident_id = Column(Integer, ForeignKey("incidents.id"), nullable=False, index=True)

    # Action details
    action_type = Column(String(100), nullable=False)
    action_category = Column(SQLEnum(ActionCategory), nullable=False)
    action_parameters = Column(JSON, nullable=False, default=dict)
    action_reasoning = Column(Text, nullable=True)

    # Execution status
    status = Column(SQLEnum(ExecutionStatus), nullable=False, default=ExecutionStatus.PENDING)

    # Results
    output = Column(Text, nullable=True)
    error = Column(Text, nullable=True)

    # Timing
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Float, nullable=True)

    # Rollback tracking
    rollback_executed = Column(Boolean, default=False)
    rollback_output = Column(Text, nullable=True)

    # Relationships
    incident = relationship("IncidentModel", back_populates="execution_results")

    __table_args__ = (
        Index("idx_execution_incident_status", "incident_id", "status"),
    )

    def __repr__(self):
        return f"<ExecutionResult(action_type='{self.action_type}', status='{self.status}')>"


# ============================================================================
# SYSTEM METRICS (for calibrating confidence scores)
# ============================================================================

class ActionSuccessMetric(Base):
    """
    Track historical success rates for action types to calibrate LLM confidence.
    This table helps answer: "For action X in scenario Y, what's the real success rate?"
    """
    __tablename__ = "action_success_metrics"

    id = Column(Integer, primary_key=True, index=True)

    action_type = Column(String(100), nullable=False, index=True)
    action_category = Column(SQLEnum(ActionCategory), nullable=False)

    # Success tracking
    total_executions = Column(Integer, nullable=False, default=0)
    successful_executions = Column(Integer, nullable=False, default=0)
    failed_executions = Column(Integer, nullable=False, default=0)

    # Calculated success rate (updated periodically)
    success_rate = Column(Float, nullable=False, default=0.0)

    # Context
    severity_context = Column(SQLEnum(SeverityLevel), nullable=True)  # Success rate per severity

    # Timestamps
    first_execution = Column(DateTime(timezone=True), server_default=func.now())
    last_execution = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    last_updated = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("action_type", "severity_context", name="uq_action_severity"),
        Index("idx_action_type_success_rate", "action_type", "success_rate"),
    )

    def __repr__(self):
        return f"<ActionSuccessMetric(action='{self.action_type}', rate={self.success_rate:.2f})>"
