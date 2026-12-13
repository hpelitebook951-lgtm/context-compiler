from typing import Literal, Optional
from pydantic import BaseModel, Field


class VariableDelta(BaseModel):
    symbol_name: str              # e.g., "PaymentProcessor.apply_discount"
    file_path: Optional[str] = None
    var_name: str
    type_name: str
    before_repr: Optional[str] = None
    after_repr: Optional[str] = None
    mutated: bool = False


class LoopSummary(BaseModel):
    file_path: str
    line: int
    iterations: int


class ExceptionSnapshot(BaseModel):
    symbol_name: str
    exc_type: str
    exc_message: str
    file_path: str
    failing_line: int
    local_vars: dict[str, str] = Field(default_factory=dict)


class DynamicTracePayload(BaseModel):
    status: Literal["success", "failed", "timeout", "skipped"]
    tests_executed: list[str] = Field(default_factory=list)
    execution_time_ms: int = 0
    variable_deltas: list[VariableDelta] = Field(default_factory=list)
    loop_summaries: list[LoopSummary] = Field(default_factory=list)
    exception: Optional[ExceptionSnapshot] = None
    error_reason: Optional[str] = None