"""
Event condition evaluator for script-based conditions.
"""

import logging
import textwrap
from datetime import tzinfo
from typing import Any

from family_assistant.scripting.config import ScriptConfig
from family_assistant.scripting.errors import ScriptExecutionError, ScriptSyntaxError
from family_assistant.scripting.monty_engine import MontyEngine
from family_assistant.storage.types import EventConditionEvaluatorConfig

logger = logging.getLogger(__name__)


class EventConditionEvaluator:
    """Evaluates condition scripts for event matching."""

    def __init__(
        self,
        config: EventConditionEvaluatorConfig | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """
        Initialize the event condition evaluator.

        Args:
            config: Optional configuration dictionary with settings like
                   script_execution_timeout_ms and script_size_limit_bytes
            timezone: Timezone for time API functions in condition scripts.
                     Required so that time_now() returns local wall-clock time
                     rather than silently falling back to UTC.
        """
        # Restricted config for event conditions.
        # Note: We intentionally create a new MontyEngine instance here rather than
        # using dependency injection to ensure complete isolation and security.
        # Tool access is denied. The cheap pure-Python helpers (json, time) are
        # exposed so conditions can do simple things like check the current time,
        # but the LLM API is not — event conditions are evaluated on every
        # incoming event, must run within a tight (~100ms) timeout, and an LLM
        # call would be both impractical and an exfiltration vector.
        timeout_ms = (config or {}).get("script_execution_timeout_ms", 100)
        self.config = ScriptConfig(
            max_execution_time=timeout_ms / 1000.0,  # Convert to seconds
            enable_print=False,
            enable_debug=False,
            deny_all_tools=True,
            enable_json_api=True,
            enable_time_api=True,
            enable_llm_api=False,
        )
        self.engine = MontyEngine(
            tools_provider=None, config=self.config, default_timezone=timezone
        )

    # ast-grep-ignore: no-dict-any - event_data is arbitrary JSON from external sources (Home Assistant, webhooks) with no fixed schema
    async def evaluate_condition(self, script: str, event_data: dict[str, Any]) -> bool:
        """
        Evaluate a condition script against event data.

        Args:
            script: The script to evaluate
            event_data: The event data to make available to the script

        Returns:
            Boolean indicating whether the condition matches

        Raises:
            ScriptSyntaxError: If the script has invalid syntax
            ScriptExecutionError: If the script fails during execution
        """
        # For event conditions, wrap simple expressions in return statement
        # or use the script as-is if it already contains return.
        if "return" not in script:
            wrapped_script = f"""
def _evaluate():
    return {script}

_evaluate()
"""
        else:
            indented_script = textwrap.indent(script, "    ")
            wrapped_script = f"""
def _evaluate():
{indented_script}

_evaluate()
"""

        try:
            result = await self.engine.evaluate_async(
                wrapped_script,
                globals_dict={"event": event_data},
                execution_context=None,
            )

            # Ensure boolean result
            if not isinstance(result, bool):
                raise ScriptExecutionError(
                    f"Script must return boolean, got {type(result).__name__}"
                )

            return result

        except ScriptSyntaxError, ScriptExecutionError:
            # Re-raise script errors as-is
            raise
        except Exception as e:
            # Wrap other errors
            raise ScriptExecutionError(f"Script execution failed: {e!s}") from e
