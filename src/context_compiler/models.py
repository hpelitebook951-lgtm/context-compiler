from enum import IntEnum
from typing import Literal

from pydantic import BaseModel, Field


class PriorityTier(IntEnum):
    CRITICAL = 1      # Git diff, enclosing modified function, hard errors
    HIGH = 2          # Runtime exception/delta, class invariants (__init__)
    SUPPORTING = 3    # 1-hop callee signatures, docstrings, intent comments
    OPTIONAL = 4      # Loop frequency summaries, non-blocking warnings


class ContextUnit(BaseModel):
    unit_id: str
    source_stage: Literal["gatekeeper", "slicer", "tracer"]
    tier: PriorityTier
    file_path: str
    line_range: tuple[int, int]
    content: str
    token_count: int
    signal_score: float = 0.5
    dependencies: list[str] = Field(default_factory=list)


class PackedReviewPayload(BaseModel):
    budget_limit: int
    tokens_used: int
    raw_baseline_tokens: int
    compression_ratio: float
    included_units: list[ContextUnit]
    dropped_unit_ids: list[str]
    rendered_prompt: str