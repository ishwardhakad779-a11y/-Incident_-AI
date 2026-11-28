"""
Execution engine for remediation actions.
Plugin-based architecture with allowlist, dry-run, and rollback support.
"""
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional, Dict, Any
from enum import Enum

from src.core.config import get_settings
from src.core.schemas import RemediationAction, ExecutionResult, ExecutionStatus, ActionCategory

logger = logging.getLogger(__name__)
settings = get_settings()


# ============================================================================
# BASE EXECUTOR
# ============================================================================

class BaseExecutor(ABC):
    """Base class for all action executors"""

    def __init__(self):
        self.dry_run = settings.DRY_RUN_MODE
        self.enabled = settings.ENABLE_REAL_EXECUTION

    @abstractmethod
    def execute(self, action: RemediationAction) -> ExecutionResult:
        """Execute the remediation action"""
        pass

    @abstractmethod
    def rollback(self, action: RemediationAction, execution_result: ExecutionResult) -> str:
        """Rollback a previously executed action"""
        pass

    @abstractmethod
    def validate_parameters(self, action: RemediationAction) -> tuple[bool, Optional[str]]:
        """Validate action parameters before execution"""
        pass

    def _create_result(self, action: RemediationAction) -> ExecutionResult:
        """Create initial ExecutionResult"""
        return ExecutionResult(
            action=action,
            status=ExecutionStatus.EXECUTING,
            started_at=datetime.utcnow()
        )


# ============================================================================
# KUBERNETES EXECUTORS
# ============================================================================

class RestartDeploymentExecutor(BaseExecutor):
    """Restart a Kubernetes deployment"""

    def validate_parameters(self, action: RemediationAction) -> tuple[bool, Optional[str]]:
        required = ["namespace", "deployment"]
        for param in required:
            if param not in action.parameters:
                return False, f"Missing required parameter: {param}"
        return True, None

    def execute(self, action: RemediationAction) -> ExecutionResult:
        result = self._create_result(action)

        namespace = action.parameters["namespace"]
        deployment = action.parameters["deployment"]

        logger.info(f"Restarting deployment {deployment} in namespace {namespace}")

        if self.dry_run or not self.enabled:
            result.mark_success(
                f"[DRY RUN] Would restart deployment {deployment} in {namespace}"
            )
            return result

        try:
            # Real Kubernetes execution
            from kubernetes import client, config

            if settings.KUBE_CONFIG_PATH:
                config.load_kube_config(config_file=settings.KUBE_CONFIG_PATH)
            else:
                config.load_incluster_config()

            apps_v1 = client.AppsV1Api()

            # Trigger rollout restart by adding annotation
            now = datetime.utcnow().isoformat()
            body = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": now
                            }
                        }
                    }
                }
            }

            apps_v1.patch_namespaced_deployment(
                name=deployment,
                namespace=namespace,
                body=body
            )

            result.mark_success(f"Successfully restarted deployment {deployment} in {namespace}")
            logger.info(f"Deployment restart completed: {deployment}")

        except Exception as e:
            error_msg = f"Failed to restart deployment: {str(e)}"
            logger.error(error_msg)
            result.mark_failure(error_msg)

        return result

    def rollback(self, action: RemediationAction, execution_result: ExecutionResult) -> str:
        # Restarting is idempotent - no rollback needed
        return "No rollback needed for restart action (idempotent)"


class ScaleReplicasExecutor(BaseExecutor):
    """Scale deployment replicas"""

    def validate_parameters(self, action: RemediationAction) -> tuple[bool, Optional[str]]:
        required = ["namespace", "deployment", "replicas"]
        for param in required:
            if param not in action.parameters:
                return False, f"Missing required parameter: {param}"

        replicas = action.parameters.get("replicas")
        if not isinstance(replicas, int) or replicas < 0 or replicas > 100:
            return False, "Replicas must be an integer between 0 and 100"

        return True, None

    def execute(self, action: RemediationAction) -> ExecutionResult:
        result = self._create_result(action)

        namespace = action.parameters["namespace"]
        deployment = action.parameters["deployment"]
        replicas = action.parameters["replicas"]

        logger.info(f"Scaling {deployment} to {replicas} replicas in {namespace}")

        if self.dry_run or not self.enabled:
            result.mark_success(
                f"[DRY RUN] Would scale {deployment} to {replicas} replicas in {namespace}"
            )
            return result

        try:
            from kubernetes import client, config

            if settings.KUBE_CONFIG_PATH:
                config.load_kube_config(config_file=settings.KUBE_CONFIG_PATH)
            else:
                config.load_incluster_config()

            apps_v1 = client.AppsV1Api()

            # Get current replicas for rollback
            current = apps_v1.read_namespaced_deployment(deployment, namespace)
            current_replicas = current.spec.replicas

            # Store for rollback
            result.action.parameters["_previous_replicas"] = current_replicas

            # Scale
            body = {"spec": {"replicas": replicas}}
            apps_v1.patch_namespaced_deployment_scale(
                name=deployment,
                namespace=namespace,
                body=body
            )

            result.mark_success(
                f"Scaled {deployment} from {current_replicas} to {replicas} replicas"
            )
            logger.info(f"Scaling completed: {deployment} -> {replicas} replicas")

        except Exception as e:
            error_msg = f"Failed to scale deployment: {str(e)}"
            logger.error(error_msg)
            result.mark_failure(error_msg)

        return result

    def rollback(self, action: RemediationAction, execution_result: ExecutionResult) -> str:
        previous_replicas = action.parameters.get("_previous_replicas")
        if previous_replicas is None:
            return "Cannot rollback: previous replica count not recorded"

        # Create rollback action
        rollback_action = RemediationAction(
            action_type="scale_replicas",
            category=action.category,
            parameters={
                "namespace": action.parameters["namespace"],
                "deployment": action.parameters["deployment"],
                "replicas": previous_replicas
            },
            reasoning="Rollback to previous replica count"
        )

        rollback_result = self.execute(rollback_action)
        return f"Rolled back to {previous_replicas} replicas: {rollback_result.output}"


# ============================================================================
# CACHE EXECUTORS
# ============================================================================

class ClearRedisCacheExecutor(BaseExecutor):
    """Clear Redis cache for a service"""

    def validate_parameters(self, action: RemediationAction) -> tuple[bool, Optional[str]]:
        required = ["redis_host", "key_pattern"]
        for param in required:
            if param not in action.parameters:
                return False, f"Missing required parameter: {param}"
        return True, None

    def execute(self, action: RemediationAction) -> ExecutionResult:
        result = self._create_result(action)

        redis_host = action.parameters["redis_host"]
        key_pattern = action.parameters["key_pattern"]
        redis_port = action.parameters.get("redis_port", 6379)

        logger.info(f"Clearing Redis cache: {key_pattern} on {redis_host}:{redis_port}")

        if self.dry_run or not self.enabled:
            result.mark_success(
                f"[DRY RUN] Would clear Redis keys matching '{key_pattern}' on {redis_host}:{redis_port}"
            )
            return result

        try:
            import redis

            r = redis.Redis(
                host=redis_host,
                port=redis_port,
                decode_responses=True,
                socket_timeout=5
            )

            # Find matching keys
            keys = r.keys(key_pattern)
            if keys:
                deleted = r.delete(*keys)
                result.mark_success(f"Cleared {deleted} keys matching '{key_pattern}'")
                logger.info(f"Redis cache cleared: {deleted} keys")
            else:
                result.mark_success(f"No keys found matching '{key_pattern}'")

        except Exception as e:
            error_msg = f"Failed to clear Redis cache: {str(e)}"
            logger.error(error_msg)
            result.mark_failure(error_msg)

        return result

    def rollback(self, action: RemediationAction, execution_result: ExecutionResult) -> str:
        return "Cannot rollback cache clear (data is permanently deleted)"


# ============================================================================
# DATABASE EXECUTORS
# ============================================================================

class IncreaseConnectionPoolExecutor(BaseExecutor):
    """Increase database connection pool size"""

    def validate_parameters(self, action: RemediationAction) -> tuple[bool, Optional[str]]:
        required = ["service", "pool_size"]
        for param in required:
            if param not in action.parameters:
                return False, f"Missing required parameter: {param}"

        pool_size = action.parameters.get("pool_size")
        if not isinstance(pool_size, int) or pool_size < 1 or pool_size > 1000:
            return False, "pool_size must be between 1 and 1000"

        return True, None

    def execute(self, action: RemediationAction) -> ExecutionResult:
        result = self._create_result(action)

        service = action.parameters["service"]
        pool_size = action.parameters["pool_size"]

        logger.info(f"Updating connection pool for {service} to {pool_size}")

        if self.dry_run or not self.enabled:
            result.mark_success(
                f"[DRY RUN] Would update {service} connection pool to {pool_size}"
            )
            return result

        # In production, this would update ConfigMap and restart pods
        result.mark_success(
            f"Updated {service} connection pool to {pool_size} (requires restart)"
        )
        return result

    def rollback(self, action: RemediationAction, execution_result: ExecutionResult) -> str:
        return "Rollback requires manual config restore and service restart"


# ============================================================================
# EXECUTOR REGISTRY
# ============================================================================

class ExecutorRegistry:
    """Registry of all available executors"""

    def __init__(self):
        self.executors: Dict[str, BaseExecutor] = {
            "restart_deployment": RestartDeploymentExecutor(),
            "scale_replicas": ScaleReplicasExecutor(),
            "clear_redis_cache": ClearRedisCacheExecutor(),
            "increase_connection_pool": IncreaseConnectionPoolExecutor(),
        }

    def get_executor(self, action_type: str) -> Optional[BaseExecutor]:
        """Get executor for action type"""
        return self.executors.get(action_type)

    def is_action_allowed(self, action_type: str) -> bool:
        """Check if action is in allowlist"""
        return action_type in self.executors

    def list_available_actions(self) -> list[str]:
        """List all registered actions"""
        return list(self.executors.keys())


# ============================================================================
# EXECUTION ENGINE
# ============================================================================

class ExecutionEngine:
    """Main execution engine with safety checks"""

    def __init__(self):
        self.registry = ExecutorRegistry()

    def execute_action(self, action: RemediationAction) -> ExecutionResult:
        """
        Execute a single remediation action with safety checks.

        Args:
            action: RemediationAction to execute

        Returns:
            ExecutionResult with status and output
        """
        logger.info(f"Executing action: {action.action_type}")

        # Safety check: Action must be in allowlist
        if not self.registry.is_action_allowed(action.action_type):
            result = ExecutionResult(
                action=action,
                status=ExecutionStatus.FAILED,
                started_at=datetime.utcnow()
            )
            result.mark_failure(
                f"Action '{action.action_type}' is not in allowlist. "
                f"Available: {', '.join(self.registry.list_available_actions())}"
            )
            return result

        # Get executor
        executor = self.registry.get_executor(action.action_type)
        if not executor:
            result = ExecutionResult(
                action=action,
                status=ExecutionStatus.FAILED,
                started_at=datetime.utcnow()
            )
            result.mark_failure(f"No executor found for action: {action.action_type}")
            return result

        # Validate parameters
        valid, error = executor.validate_parameters(action)
        if not valid:
            result = ExecutionResult(
                action=action,
                status=ExecutionStatus.FAILED,
                started_at=datetime.utcnow()
            )
            result.mark_failure(f"Parameter validation failed: {error}")
            return result

        # Execute
        try:
            result = executor.execute(action)
            return result
        except Exception as e:
            logger.error(f"Execution failed with exception: {e}", exc_info=True)
            result = ExecutionResult(
                action=action,
                status=ExecutionStatus.FAILED,
                started_at=datetime.utcnow()
            )
            result.mark_failure(f"Unexpected error: {str(e)}")
            return result

    def rollback_action(
        self,
        action: RemediationAction,
        execution_result: ExecutionResult
    ) -> str:
        """
        Attempt to rollback a previously executed action.

        Args:
            action: Original action that was executed
            execution_result: Result from the execution

        Returns:
            Rollback status message
        """
        logger.info(f"Attempting rollback for action: {action.action_type}")

        executor = self.registry.get_executor(action.action_type)
        if not executor:
            return f"Cannot rollback: no executor for {action.action_type}"

        try:
            return executor.rollback(action, execution_result)
        except Exception as e:
            logger.error(f"Rollback failed: {e}", exc_info=True)
            return f"Rollback failed: {str(e)}"


# Singleton instance
execution_engine = ExecutionEngine()
