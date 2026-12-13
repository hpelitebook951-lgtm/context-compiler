from typing import Literal, Optional
from pydantic import BaseModel, Field


class CalleeSignature(BaseModel):
    symbol_name: str              # e.g., "TaxService.calculate" or "compute_hash"
    bare_name: str                # e.g., "calculate" or "compute_hash"
    file_path: str
    signature: str                # e.g., "def calculate(self, amount: float) -> float:"
    docstring: Optional[str] = None


class FocalNode(BaseModel):
    node_type: Literal["function", "method", "module_block"]
    qualified_name: str           # e.g., "PaymentProcessor.apply_discount" or "<module:L12-L24>"
    file_path: str
    start_line: int
    end_line: int
    unified_diff: str
    full_node_source: str
    preserved_comments: list[str] = Field(default_factory=list)


class AstSlicePayload(BaseModel):
    file_path: str
    focal_nodes: list[FocalNode] = Field(default_factory=list)
    class_invariants: list[str] = Field(default_factory=list)
    one_hop_callees: list[CalleeSignature] = Field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.focal_nodes