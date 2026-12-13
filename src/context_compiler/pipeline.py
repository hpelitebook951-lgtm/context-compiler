from pathlib import Path
from typing import Iterable, Optional

from .gatekeeper.runner import StaticGatekeeper
from .models import ContextUnit, PackedReviewPayload
from .packer.engine import KnapsackContextPacker
from .slicer.engine import PythonAstSlicer
from .tracer.runner import BoundedDynamicTracer


class ContextCompiler:
    """
    End-to-end 4-stage token-optimizing code review context pipeline:
      1. StaticGatekeeper (ruff + mypy deterministic filtering)
      2. PythonAstSlicer (tree-sitter AST & 1-hop dependency slicing)
      3. BoundedDynamicTracer (sys.monitoring runtime deltas & crash frames)
      4. KnapsackContextPacker (tiktoken budgeted selection & XML rendering)
    """

    def __init__(
        self,
        encoding_name: str = "cl100k_base",
        module_fallback_window: int = 3,
        trace_timeout: int = 10,
    ):
        self.gatekeeper = StaticGatekeeper()
        self.slicer = PythonAstSlicer(module_fallback_window=module_fallback_window)
        self.tracer = BoundedDynamicTracer(timeout_seconds=trace_timeout)
        self.packer = KnapsackContextPacker(encoding_name=encoding_name)

    def compile_repo_diff(
        self,
        repo_root: str | Path = ".",
        budget_limit: int = 2500,
        unified_diff: Optional[str] = None,
        base_ref: str = "HEAD",
        target_file: Optional[str] = None,
        symbol_name: Optional[str] = None,
        with_gatekeeper: bool = True,
        with_trace: bool = True,
        test_paths: Optional[list[str]] = None,
        extra_units: Optional[list[ContextUnit]] = None,
        exclude_stages: Optional[Iterable[str]] = None,
    ) -> PackedReviewPayload:
        root = Path(repo_root).resolve()

        # Stage 2: AST Slicing (either direct file target or git diff)
        if target_file:
            ast_payloads = self.slicer.slice_target_file(
                repo_root=root,
                target_file=target_file,
                symbol_name=symbol_name,
            )
        else:
            ast_payloads = self.slicer.slice_repository_diff(
                repo_root=root,
                unified_diff=unified_diff,
                base_ref=base_ref,
            )

        modified_files = [p.file_path for p in ast_payloads]
        units: list[ContextUnit] = self.packer.build_units_from_ast(ast_payloads)

        # Stage 1: Deterministic Gatekeeper
        if with_gatekeeper and modified_files:
            gk_report = self.gatekeeper.inspect_files(root, modified_files)
            units.extend(self.packer.build_units_from_gatekeeper(gk_report))

        # Stage 3: Bounded Dynamic Tracer
        if with_trace and ast_payloads:
            trace_payload = self.tracer.trace_slices(
                repo_root=root,
                ast_payloads=ast_payloads,
                test_paths=test_paths,
            )
            units.extend(self.packer.build_units_from_trace(trace_payload))

        if extra_units:
            units.extend(extra_units)

        # Stage 4: Budgeted Knapsack Packing
        baseline_tokens = self.packer.compute_baseline_tokens(root, modified_files)
        return self.packer.pack(
            units=units,
            budget_limit=budget_limit,
            raw_baseline_tokens=baseline_tokens,
            exclude_stages=exclude_stages,
        )