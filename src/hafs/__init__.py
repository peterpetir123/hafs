"""HAFS core engine & terminal platform."""

from .engine import RunResult, run
from .evals import CaseResult, EvalReport, compare_evals, load_eval_report, load_eval_suite, run_eval, save_eval_report
from .gateway import GatewayConfig, QwenGateway, TenantLimiter
from .mcp import HttpMCPClient, MCPManager, StdioMCPClient
from .modes import DEFAULT_MODES, Mode, ModeManager
from .permissions import PermissionGate
from .promotion import PromotionCheck, check_promotion
from .providers import OpenAICompatProvider, Provider, Response, ScriptedProvider, ToolCall
from .runtime import RuntimeContext, open_runtime
from .sandbox import BubblewrapSandbox, SandboxConfig, SandboxResult
from .server import PlatformServer, ServerConfig
from .skills import Skill, SkillRegistry, parse_skill_markdown
from .spec import SpecError, load_spec, validate_spec
from .store import PlatformStore, SecretVault
from .subagent import SubagentBudget, SubagentConfig
from .tools import Tool, ToolRegistry, build_builtin_registry
from .trace import RecordingProvider, load_run, replay_run, save_run, spec_hash

__all__ = [
    "BubblewrapSandbox",
    "CaseResult",
    "DEFAULT_MODES",
    "EvalReport",
    "GatewayConfig",
    "HttpMCPClient",
    "MCPManager",
    "Mode",
    "ModeManager",
    "OpenAICompatProvider",
    "PermissionGate",
    "PlatformServer",
    "PlatformStore",
    "PromotionCheck",
    "Provider",
    "QwenGateway",
    "RecordingProvider",
    "Response",
    "RunResult",
    "RuntimeContext",
    "SandboxConfig",
    "SandboxResult",
    "ScriptedProvider",
    "SecretVault",
    "ServerConfig",
    "Skill",
    "SkillRegistry",
    "SpecError",
    "StdioMCPClient",
    "SubagentBudget",
    "SubagentConfig",
    "TenantLimiter",
    "Tool",
    "ToolCall",
    "ToolRegistry",
    "build_builtin_registry",
    "check_promotion",
    "compare_evals",
    "load_eval_report",
    "load_eval_suite",
    "load_run",
    "load_spec",
    "open_runtime",
    "parse_skill_markdown",
    "replay_run",
    "run",
    "run_eval",
    "save_eval_report",
    "save_run",
    "spec_hash",
    "validate_spec",
]
