"""Native Python tool wrappers — Layer A of the tool system.

Each wrapper exposes (1) a Pydantic input model that doubles as the
LLM tool schema and security guard, (2) a Pydantic output model
parsing structured tool output, (3) an execution adapter that runs
inside the sandbox. Stateful tools (``gdb``, ``msfconsole``, ``sqlmap``
interactive, ``nc``) are exposed as persistent shell sessions that
span multiple agent turns rather than one-shot subprocess calls
(tech-stack.md §6).

M1.3 ships only the primitives (Protocol, Pydantic bases, registry,
sandbox-profile catalogue). M1.4 lands the first concrete tool
(``nmap``) and ADR 0006 records the contract.
"""

from jinzo.tools.base import (
    SANDBOX_PROFILES,
    SandboxProfile,
    SandboxProfileSpec,
    Tool,
    ToolCallContext,
    ToolDispatchError,
    ToolError,
    ToolInput,
    ToolOutput,
    ToolSpec,
    ToolValidationError,
)
from jinzo.tools.bash import BashInput, BashOutput, BashTool
from jinzo.tools.registry import ToolRegistry
from jinzo.tools.submit_report import (
    RECON_REPORT_KIND,
    SubmitReportInput,
    SubmitReportOutput,
    SubmitReportTool,
)

__all__ = [
    "RECON_REPORT_KIND",
    "SANDBOX_PROFILES",
    "BashInput",
    "BashOutput",
    "BashTool",
    "SandboxProfile",
    "SandboxProfileSpec",
    "SubmitReportInput",
    "SubmitReportOutput",
    "SubmitReportTool",
    "Tool",
    "ToolCallContext",
    "ToolDispatchError",
    "ToolError",
    "ToolInput",
    "ToolOutput",
    "ToolRegistry",
    "ToolSpec",
    "ToolValidationError",
]
