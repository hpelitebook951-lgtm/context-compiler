from typing import Literal
from pydantic import BaseModel, Field


class StaticDiagnostic(BaseModel):
    tool: Literal["ruff", "mypy"]
    rule_code: str                # e.g., "F821", "operator"
    severity: Literal["error", "warning"]
    file_path: str
    line: int
    message: str
    auto_fixable: bool = False


class GatekeeperReport(BaseModel):
    diagnostics: list[StaticDiagnostic] = Field(default_factory=list)
    suppressed_count: int = 0
    tools_executed: list[str] = Field(default_factory=list)