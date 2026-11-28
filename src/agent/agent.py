"""
LLM Agent with structured outputs and retry logic.
Production-grade LLM orchestration with Pydantic validation.
"""
import logging
from typing import Optional
from datetime import datetime

from langchain_groq import ChatGroq
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type
)

from src.core.config import get_settings
from src.core.schemas import (
    DiagnosisOutput,
    RemediationPlan,
    RemediationAction,
    ActionCategory,
    SeverityLevel
)

logger = logging.getLogger(__name__)
settings = get_settings()


# ============================================================================
# LLM INITIALIZATION
# ============================================================================

def create_llm() -> ChatGroq:
    """Create LLM instance with retry configuration"""
    return ChatGroq(
        model=settings.LLM_MODEL,
        temperature=settings.LLM_TEMPERATURE,
        max_tokens=settings.LLM_MAX_TOKENS,
        timeout=settings.LLM_TIMEOUT_SECONDS,
        max_retries=settings.LLM_MAX_RETRIES,
        api_key=settings.GROQ_API_KEY
    )


# ============================================================================
# DIAGNOSIS AGENT
# ============================================================================

class DiagnosisAgent:
    """Diagnoses incidents and identifies root causes"""

    def __init__(self):
        self.llm = create_llm()
        self.structured_llm = self.llm.with_structured_output(DiagnosisOutput)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((Exception,)),
        before_sleep=lambda retry_state: logger.warning(
            f"Diagnosis attempt {retry_state.attempt_number} failed, retrying..."
        )
    )
    def diagnose(
        self,
        incident_description: str,
        metadata: Optional[dict] = None
    ) -> DiagnosisOutput:
        """
        Analyze incident and provide structured diagnosis.

        Args:
            incident_description: The incident alert/description
            metadata: Additional context (logs, metrics, traces)

        Returns:
            DiagnosisOutput with root cause, severity, and reasoning
        """
        logger.info("Starting incident diagnosis...")

        # Build context from metadata
        context_parts = []
        if metadata:
            if "logs" in metadata:
                context_parts.append(f"Recent logs:\n{metadata['logs']}")
            if "metrics" in metadata:
                context_parts.append(f"Metrics:\n{metadata['metrics']}")
            if "recent_deployments" in metadata:
                context_parts.append(f"Recent deployments:\n{metadata['recent_deployments']}")

        context_str = "\n\n".join(context_parts) if context_parts else "No additional context provided."

        prompt = f"""You are an expert SRE diagnostic agent. Analyze this production incident and provide a structured diagnosis.

INCIDENT REPORT:
{incident_description}

ADDITIONAL CONTEXT:
{context_str}

Your task:
1. Identify the most likely root cause (be specific and technical)
2. List all affected components/services
3. Assess severity level (critical/high/medium/low)
4. Provide your reasoning (chain-of-thought)

Guidelines:
- Be precise and actionable
- Consider correlation between symptoms
- Look for recent changes (deployments, config changes)
- Distinguish between symptoms and root causes
- Consider cascading failures

Respond with structured output only."""

        try:
            diagnosis = self.structured_llm.invoke(prompt)
            logger.info(f"Diagnosis completed: {diagnosis.root_cause[:100]}...")
            return diagnosis
        except Exception as e:
            logger.error(f"Diagnosis failed: {e}")
            raise


# ============================================================================
# REMEDIATION AGENT
# ============================================================================

class RemediationAgent:
    """Proposes remediation plans with confidence scores"""

    def __init__(self):
        self.llm = create_llm()
        self.structured_llm = self.llm.with_structured_output(RemediationPlan)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((Exception,)),
        before_sleep=lambda retry_state: logger.warning(
            f"Remediation attempt {retry_state.attempt_number} failed, retrying..."
        )
    )
    def propose_remediation(
        self,
        diagnosis: DiagnosisOutput,
        incident_description: str,
        historical_success_rates: Optional[dict] = None
    ) -> RemediationPlan:
        """
        Generate remediation plan based on diagnosis.

        Args:
            diagnosis: DiagnosisOutput from diagnosis agent
            incident_description: Original incident report
            historical_success_rates: Dict of action_type -> success_rate for calibration

        Returns:
            RemediationPlan with ordered actions and confidence score
        """
        logger.info("Generating remediation plan...")

        # Build historical context for confidence calibration
        historical_context = ""
        if historical_success_rates:
            historical_context = "\n\nHISTORICAL SUCCESS RATES:\n"
            for action, rate in historical_success_rates.items():
                historical_context += f"- {action}: {rate:.1%} success rate\n"

        prompt = f"""You are an expert SRE remediation agent. Based on this diagnosis, propose a concrete remediation plan.

DIAGNOSIS:
Root Cause: {diagnosis.root_cause}
Affected Components: {', '.join(diagnosis.affected_components)}
Severity: {diagnosis.severity}
Reasoning: {diagnosis.reasoning}

ORIGINAL INCIDENT:
{incident_description}
{historical_context}

Your task:
1. Propose 1-3 specific remediation actions (ordered by execution sequence)
2. For each action, specify:
   - action_type: kebab-case identifier (e.g., "restart_deployment", "scale_replicas")
   - category: risk level (read_only, safe_write, risky_write, destructive)
   - parameters: concrete values (namespace, deployment name, replica count, etc.)
   - reasoning: why this action fixes the issue
3. Provide realistic confidence_score (0.0-1.0) based on:
   - How well this fix matches the root cause
   - Historical success rates (if provided)
   - Potential for unintended consequences
4. Estimate impact and blast radius
5. Provide a rollback plan

AVAILABLE ACTION TYPES:
- restart_deployment: Restart a Kubernetes deployment
- scale_replicas: Scale deployment replicas up/down
- clear_redis_cache: Clear Redis cache for a service
- rotate_database_credentials: Rotate DB credentials and restart services
- rollback_deployment: Rollback to previous version
- increase_connection_pool: Update connection pool config
- drain_queue: Drain and reset message queue

GUIDELINES:
- Prefer least-risky actions first
- Never hallucinate high confidence - be realistic
- Real SRE confidence rarely exceeds 0.85
- Consider partial fixes (e.g., restart one pod before all)
- Avoid destructive actions unless absolutely necessary

Respond with structured output only."""

        try:
            plan = self.structured_llm.invoke(prompt)

            # Calibrate confidence based on historical data
            if historical_success_rates:
                plan = self._calibrate_confidence(plan, historical_success_rates)

            logger.info(f"Remediation plan generated with {len(plan.actions)} actions, confidence: {plan.confidence_score}")
            return plan
        except Exception as e:
            logger.error(f"Remediation planning failed: {e}")
            raise

    def _calibrate_confidence(
        self,
        plan: RemediationPlan,
        historical_rates: dict
    ) -> RemediationPlan:
        """
        Adjust LLM-reported confidence based on historical success rates.

        This prevents the LLM from hallucinating overconfident scores.
        """
        # Get average historical success rate for actions in the plan
        relevant_rates = []
        for action in plan.actions:
            if action.action_type in historical_rates:
                relevant_rates.append(historical_rates[action.action_type])

        if relevant_rates:
            avg_historical_rate = sum(relevant_rates) / len(relevant_rates)
            # Blend LLM confidence with historical data (70% historical, 30% LLM)
            calibrated_confidence = (0.7 * avg_historical_rate) + (0.3 * plan.confidence_score)
            plan.confidence_score = round(min(calibrated_confidence, 0.85), 2)
            logger.info(f"Calibrated confidence: {plan.confidence_score} (historical avg: {avg_historical_rate:.2f})")

        return plan


# ============================================================================
# COMBINED AGENT ORCHESTRATION
# ============================================================================

class IncidentResponseAgent:
    """
    Main agent orchestrator that combines diagnosis and remediation.
    """

    def __init__(self):
        self.diagnosis_agent = DiagnosisAgent()
        self.remediation_agent = RemediationAgent()

    async def analyze_incident(
        self,
        incident_description: str,
        metadata: Optional[dict] = None,
        historical_success_rates: Optional[dict] = None
    ) -> tuple[DiagnosisOutput, RemediationPlan]:
        """
        Full incident analysis pipeline.

        Args:
            incident_description: The incident alert
            metadata: Additional context
            historical_success_rates: Historical action success rates

        Returns:
            Tuple of (DiagnosisOutput, RemediationPlan)
        """
        logger.info("=== Starting Incident Analysis ===")
        start_time = datetime.utcnow()

        # Step 1: Diagnose
        diagnosis = self.diagnosis_agent.diagnose(incident_description, metadata)
        logger.info(f"Diagnosis completed: severity={diagnosis.severity}")

        # Step 2: Propose remediation
        remediation_plan = self.remediation_agent.propose_remediation(
            diagnosis,
            incident_description,
            historical_success_rates
        )
        logger.info(f"Remediation plan ready: {len(remediation_plan.actions)} actions")

        elapsed = (datetime.utcnow() - start_time).total_seconds()
        logger.info(f"=== Analysis Complete ({elapsed:.2f}s) ===")

        return diagnosis, remediation_plan
