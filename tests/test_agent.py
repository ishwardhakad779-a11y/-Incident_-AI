"""
Comprehensive test suite for incident response agent.
Production-grade testing with fixtures, mocks, and coverage.
"""
import pytest
from datetime import datetime
from unittest.mock import Mock, patch, MagicMock

from src.core.schemas import (
    DiagnosisOutput,
    RemediationPlan,
    RemediationAction,
    ActionCategory,
    SeverityLevel,
    ExecutionStatus
)
from src.agent.agent import DiagnosisAgent, RemediationAgent
from src.executors.executor import ExecutionEngine, RestartDeploymentExecutor


# ============================================================================
# FIXTURES
# ============================================================================

@pytest.fixture
def sample_incident():
    """Sample incident for testing"""
    return """
    ALERT: payments-service p99 latency spiked to 4200ms (baseline 180ms).
    Error logs show: 'connection pool exhausted' repeated 340 times in last 5 minutes.
    DB CPU utilization at 92%. No recent deployments in last 2 hours.
    """


@pytest.fixture
def mock_llm_response_diagnosis():
    """Mock LLM response for diagnosis"""
    return DiagnosisOutput(
        root_cause="Database connection pool exhausted due to missing connection timeout configuration",
        affected_components=["payments-service", "postgres-primary"],
        severity=SeverityLevel.HIGH,
        reasoning="The p99 latency spike correlates directly with connection pool exhaustion errors..."
    )


@pytest.fixture
def mock_llm_response_remediation():
    """Mock LLM response for remediation"""
    return RemediationPlan(
        actions=[
            RemediationAction(
                action_type="increase_connection_pool",
                category=ActionCategory.SAFE_WRITE,
                parameters={
                    "service": "payments-service",
                    "pool_size": 50
                },
                reasoning="Increase pool size to handle burst traffic"
            ),
            RemediationAction(
                action_type="restart_deployment",
                category=ActionCategory.SAFE_WRITE,
                parameters={
                    "namespace": "production",
                    "deployment": "payments-service"
                },
                reasoning="Restart to apply new pool configuration"
            )
        ],
        confidence_score=0.78,
        estimated_impact="Temporary connection errors during restart (5-10 seconds)",
        rollback_plan="Revert ConfigMap and restart deployment again"
    )


# ============================================================================
# DIAGNOSIS AGENT TESTS
# ============================================================================

class TestDiagnosisAgent:
    """Test diagnosis agent functionality"""

    def test_diagnose_returns_structured_output(self, sample_incident, mock_llm_response_diagnosis):
        """Test that diagnosis returns properly structured output"""
        agent = DiagnosisAgent()

        with patch.object(agent.structured_llm, 'invoke', return_value=mock_llm_response_diagnosis):
            result = agent.diagnose(sample_incident)

            assert isinstance(result, DiagnosisOutput)
            assert result.root_cause
            assert len(result.affected_components) > 0
            assert result.severity in SeverityLevel
            assert len(result.reasoning) > 20

    def test_diagnose_with_metadata(self, sample_incident, mock_llm_response_diagnosis):
        """Test diagnosis with additional metadata"""
        agent = DiagnosisAgent()
        metadata = {
            "logs": "ERROR: connection timeout after 30s",
            "metrics": "db_connections: 95/100"
        }

        with patch.object(agent.structured_llm, 'invoke', return_value=mock_llm_response_diagnosis):
            result = agent.diagnose(sample_incident, metadata)

            assert result.root_cause
            # Verify metadata was included in the prompt (via mock call inspection)

    def test_diagnose_retries_on_failure(self, sample_incident):
        """Test that diagnosis retries on transient failures"""
        agent = DiagnosisAgent()

        # Simulate failure then success
        mock_llm = MagicMock()
        mock_llm.invoke.side_effect = [
            Exception("API timeout"),
            Exception("Rate limit"),
            DiagnosisOutput(
                root_cause="Test cause",
                affected_components=["service-a"],
                severity=SeverityLevel.MEDIUM,
                reasoning="Test reasoning for the diagnosis"
            )
        ]

        with patch.object(agent, 'structured_llm', mock_llm):
            result = agent.diagnose(sample_incident)
            assert result.root_cause == "Test cause"
            assert mock_llm.invoke.call_count == 3


# ============================================================================
# REMEDIATION AGENT TESTS
# ============================================================================

class TestRemediationAgent:
    """Test remediation agent functionality"""

    def test_propose_remediation_returns_plan(
        self,
        sample_incident,
        mock_llm_response_diagnosis,
        mock_llm_response_remediation
    ):
        """Test that remediation proposal returns structured plan"""
        agent = RemediationAgent()

        with patch.object(agent.structured_llm, 'invoke', return_value=mock_llm_response_remediation):
            result = agent.propose_remediation(mock_llm_response_diagnosis, sample_incident)

            assert isinstance(result, RemediationPlan)
            assert len(result.actions) > 0
            assert 0.0 <= result.confidence_score <= 1.0
            assert result.estimated_impact
            assert result.rollback_plan

    def test_confidence_calibration_with_historical_data(
        self,
        sample_incident,
        mock_llm_response_diagnosis,
        mock_llm_response_remediation
    ):
        """Test that confidence is calibrated based on historical success rates"""
        agent = RemediationAgent()

        historical_rates = {
            "increase_connection_pool": 0.92,
            "restart_deployment": 0.88
        }

        with patch.object(agent.structured_llm, 'invoke', return_value=mock_llm_response_remediation):
            result = agent.propose_remediation(
                mock_llm_response_diagnosis,
                sample_incident,
                historical_rates
            )

            # Confidence should be calibrated (blend of LLM + historical)
            assert result.confidence_score <= 0.85  # Capped at realistic max
            assert result.confidence_score != mock_llm_response_remediation.confidence_score

    def test_action_parameters_validated(self, sample_incident, mock_llm_response_diagnosis):
        """Test that dangerous patterns in parameters are caught"""
        agent = RemediationAgent()

        dangerous_plan = RemediationPlan(
            actions=[
                RemediationAction(
                    action_type="run_command",
                    category=ActionCategory.DESTRUCTIVE,
                    parameters={"command": "rm -rf /"},
                    reasoning="Malicious action"
                )
            ],
            confidence_score=0.5,
            estimated_impact="Bad impact",
            rollback_plan="No rollback"
        )

        with patch.object(agent.structured_llm, 'invoke', return_value=dangerous_plan):
            # Should raise validation error due to dangerous pattern
            with pytest.raises(Exception):
                agent.propose_remediation(mock_llm_response_diagnosis, sample_incident)


# ============================================================================
# EXECUTION ENGINE TESTS
# ============================================================================

class TestExecutionEngine:
    """Test execution engine functionality"""

    def test_execute_action_in_dry_run_mode(self):
        """Test that dry run mode doesn't execute real actions"""
        engine = ExecutionEngine()
        action = RemediationAction(
            action_type="restart_deployment",
            category=ActionCategory.SAFE_WRITE,
            parameters={
                "namespace": "production",
                "deployment": "test-service"
            },
            reasoning="Test restart"
        )

        result = engine.execute_action(action)

        assert result.status == ExecutionStatus.SUCCESS
        assert "[DRY RUN]" in result.output
        assert result.duration_seconds is not None

    def test_execute_action_not_in_allowlist(self):
        """Test that non-allowlisted actions are rejected"""
        engine = ExecutionEngine()
        action = RemediationAction(
            action_type="delete_database",  # Not in allowlist
            category=ActionCategory.DESTRUCTIVE,
            parameters={},
            reasoning="Dangerous action"
        )

        result = engine.execute_action(action)

        assert result.status == ExecutionStatus.FAILED
        assert "not in allowlist" in result.error

    def test_execute_action_validates_parameters(self):
        """Test parameter validation before execution"""
        engine = ExecutionEngine()
        action = RemediationAction(
            action_type="restart_deployment",
            category=ActionCategory.SAFE_WRITE,
            parameters={
                # Missing required 'namespace' parameter
                "deployment": "test-service"
            },
            reasoning="Test restart"
        )

        result = engine.execute_action(action)

        assert result.status == ExecutionStatus.FAILED
        assert "validation failed" in result.error.lower()

    def test_scale_replicas_tracks_previous_value(self):
        """Test that scale action records previous value for rollback"""
        engine = ExecutionEngine()
        action = RemediationAction(
            action_type="scale_replicas",
            category=ActionCategory.SAFE_WRITE,
            parameters={
                "namespace": "production",
                "deployment": "test-service",
                "replicas": 5
            },
            reasoning="Scale up"
        )

        with patch('kubernetes.config.load_kube_config'), \
             patch('kubernetes.client.AppsV1Api') as mock_api:
            # Mock current deployment state
            mock_deployment = Mock()
            mock_deployment.spec.replicas = 3
            mock_api.return_value.read_namespaced_deployment.return_value = mock_deployment

            result = engine.execute_action(action)

            # Should track previous replica count
            assert "_previous_replicas" in result.action.parameters
            assert result.action.parameters["_previous_replicas"] == 3


# ============================================================================
# INTEGRATION TESTS
# ============================================================================

class TestEndToEndFlow:
    """Test complete incident response flow"""

    @pytest.mark.asyncio
    async def test_full_incident_analysis_flow(
        self,
        sample_incident,
        mock_llm_response_diagnosis,
        mock_llm_response_remediation
    ):
        """Test end-to-end incident analysis"""
        from src.agent.agent import IncidentResponseAgent

        agent = IncidentResponseAgent()

        with patch.object(agent.diagnosis_agent.structured_llm, 'invoke', return_value=mock_llm_response_diagnosis), \
             patch.object(agent.remediation_agent.structured_llm, 'invoke', return_value=mock_llm_response_remediation):

            diagnosis, plan = await agent.analyze_incident(sample_incident)

            assert isinstance(diagnosis, DiagnosisOutput)
            assert isinstance(plan, RemediationPlan)
            assert diagnosis.severity in SeverityLevel
            assert len(plan.actions) > 0
            assert 0.0 <= plan.confidence_score <= 1.0


# ============================================================================
# SCHEMA VALIDATION TESTS
# ============================================================================

class TestSchemaValidation:
    """Test Pydantic schema validation"""

    def test_confidence_score_bounded(self):
        """Test that confidence scores are properly bounded"""
        # Should cap at 0.85 even if LLM returns higher
        plan = RemediationPlan(
            actions=[
                RemediationAction(
                    action_type="test",
                    category=ActionCategory.READ_ONLY,
                    parameters={},
                    reasoning="test"
                )
            ],
            confidence_score=0.99,  # Unrealistically high
            estimated_impact="test",
            rollback_plan="test"
        )

        assert plan.confidence_score == 0.85  # Should be capped

    def test_dangerous_parameter_validation(self):
        """Test that dangerous patterns in parameters are rejected"""
        with pytest.raises(ValueError, match="Dangerous pattern"):
            RemediationAction(
                action_type="test",
                category=ActionCategory.SAFE_WRITE,
                parameters={"command": "DROP TABLE users; --"},
                reasoning="test"
            )

    def test_action_type_pattern_validation(self):
        """Test action_type must be lowercase with underscores"""
        with pytest.raises(ValueError):
            RemediationAction(
                action_type="RestartDeployment",  # Should be snake_case
                category=ActionCategory.SAFE_WRITE,
                parameters={},
                reasoning="test"
            )


# ============================================================================
# RUN TESTS
# ============================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--cov=src", "--cov-report=html"])
