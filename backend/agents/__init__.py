"""LangGraph agent workflows for AgentX.

Imports are lazy so that importing submodules such as ``agents.planner`` or
``services.research_helper`` does not create a circular import cycle.
"""

from importlib import import_module

_EXPORTS = {
    "DEFAULT_MAX_OPERATIONS": "agents.browser_agent",
    "ExecutionState": "agents.browser_agent",
    "browser_execution_graph": "agents.browser_agent",
    "resume_browser_execution": "agents.browser_agent",
    "run_browser_execution": "agents.browser_agent",
    "OLLAMA_BASE_URL": "agents.planner",
    "OLLAMA_MODEL": "agents.planner",
    "AgentState": "agents.planner",
    "planner_graph": "agents.planner",
    "run_task_planner": "agents.planner",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module 'agents' has no attribute {name!r}")
    module = import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value
