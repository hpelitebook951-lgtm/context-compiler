from pathlib import Path
from typing import Iterable, Optional
from xml.sax.saxutils import escape

from ..models import ContextUnit, PackedReviewPayload, PriorityTier
from ..slicer.models import AstSlicePayload
from .token_counter import TokenCounter
from ..tracer.models import DynamicTracePayload
from ..gatekeeper.models import GatekeeperReport

class KnapsackContextPacker:
    """
    Stage 4 Context Packer:
    Converts stage payloads into prioritized ContextUnits, solves dependency-aware
    budgeted selection, and serializes a compact XML review prompt.
    """

    # Reserve overhead tokens for outer <review_context> wrapper tags
    ENVELOPE_OVERHEAD_TOKENS = 35

    def __init__(self, encoding_name: str = "cl100k_base"):
        self.counter = TokenCounter(encoding_name=encoding_name)

    def build_units_from_ast(self, payloads: list[AstSlicePayload]) -> list[ContextUnit]:
        """Adapts Stage 2 AstSlicePayload objects into prioritized ContextUnits."""
        units: list[ContextUnit] = []

        for payload in payloads:
            # 1. Focal AST Nodes (Tier 1: CRITICAL)
            for node in payload.focal_nodes:
                body = (
                    f'<focal_code file="{escape(node.file_path)}" '
                    f'symbol="{escape(node.qualified_name)}" '
                    f'lines="{node.start_line}-{node.end_line}">\n'
                    f"<diff>\n{node.unified_diff.strip()}\n</diff>\n"
                    f"<enclosing_ast>\n{node.full_node_source.strip()}\n</enclosing_ast>\n"
                    f"</focal_code>"
                )
                unit_id = f"ast:focal:{node.file_path}:{node.qualified_name}:{node.start_line}"
                units.append(
                    ContextUnit(
                        unit_id=unit_id,
                        source_stage="slicer",
                        tier=PriorityTier.CRITICAL,
                        file_path=node.file_path,
                        line_range=(node.start_line, node.end_line),
                        content=body,
                        token_count=self.counter.count(body),
                        signal_score=1.0,
                    )
                )

                # Preserved intent comments (Tier 3: SUPPORTING)
                if node.preserved_comments:
                    comments_text = "\n".join(node.preserved_comments)
                    c_block = (
                        f'<intent_comments file="{escape(node.file_path)}" '
                        f'symbol="{escape(node.qualified_name)}">\n'
                        f"{comments_text}\n</intent_comments>"
                    )
                    units.append(
                        ContextUnit(
                            unit_id=f"ast:comments:{node.file_path}:{node.qualified_name}:{node.start_line}",
                            source_stage="slicer",
                            tier=PriorityTier.SUPPORTING,
                            file_path=node.file_path,
                            line_range=(node.start_line, node.end_line),
                            content=c_block,
                            token_count=self.counter.count(c_block),
                            signal_score=0.85,
                            dependencies=[unit_id],
                        )
                    )

            # 2. Class Invariants (Tier 2: HIGH)
            if payload.class_invariants:
                inv_lines = "\n".join(payload.class_invariants)
                inv_block = (
                    f'<class_invariants file="{escape(payload.file_path)}">\n'
                    f"{inv_lines}\n</class_invariants>"
                )
                units.append(
                    ContextUnit(
                        unit_id=f"ast:invariants:{payload.file_path}",
                        source_stage="slicer",
                        tier=PriorityTier.HIGH,
                        file_path=payload.file_path,
                        line_range=(1, 1),
                        content=inv_block,
                        token_count=self.counter.count(inv_block),
                        signal_score=0.9,
                    )
                )

            # 3. 1-Hop Callee Signatures (Tier 3: SUPPORTING)
            for callee in payload.one_hop_callees:
                doc_part = f"  # {callee.docstring}" if callee.docstring else ""
                sig_line = f"{callee.file_path} :: {callee.signature}{doc_part}"
                sig_block = f"<callee_signature>{sig_line}</callee_signature>"
                units.append(
                    ContextUnit(
                        unit_id=f"ast:callee:{callee.file_path}:{callee.symbol_name}",
                        source_stage="slicer",
                        tier=PriorityTier.SUPPORTING,
                        file_path=callee.file_path,
                        line_range=(1, 1),
                        content=sig_block,
                        token_count=self.counter.count(sig_block),
                        signal_score=0.75,
                    )
                )

        return units

    def build_units_from_trace(self, trace: DynamicTracePayload) -> list[ContextUnit]:
        """Adapts Stage 3 DynamicTracePayload into prioritized ContextUnits."""
        if trace.status in ("skipped", "timeout"):
            return []

        units: list[ContextUnit] = []

        # 1. Runtime Exception Snapshot (Tier 1: CRITICAL)
        if trace.exception:
            exc = trace.exception
            locals_fmt = ", ".join(f"{k}={v}" for k, v in exc.local_vars.items())
            body = (
                f'<runtime_exception symbol="{escape(exc.symbol_name)}" '
                f'type="{escape(exc.exc_type)}" line="{exc.failing_line}" '
                f'msg="{escape(exc.exc_message)}">\n'
                f"locals: {locals_fmt}\n"
                f"</runtime_exception>"
            )
            units.append(
                ContextUnit(
                    unit_id=f"trace:exc:{exc.file_path}:{exc.failing_line}",
                    source_stage="tracer",
                    tier=PriorityTier.CRITICAL,
                    file_path=exc.file_path,
                    line_range=(exc.failing_line, exc.failing_line),
                    content=body,
                    token_count=self.counter.count(body),
                    signal_score=1.0,
                )
            )

        # 2. Mutated / Computed Variable Deltas (Tier 2: HIGH)
        if trace.variable_deltas:
            lines = []
            for d in trace.variable_deltas:
                if d.mutated:
                    lines.append(f"{d.symbol_name} :: {d.var_name} ({d.type_name}): {d.before_repr} -> {d.after_repr}")
                else:
                    lines.append(f"{d.symbol_name} :: {d.var_name} ({d.type_name}) = {d.after_repr}")
            body = "<runtime_deltas>\n" + "\n".join(lines) + "\n</runtime_deltas>"
            delta_file = trace.variable_deltas[0].file_path or trace.variable_deltas[0].symbol_name
            units.append(
                ContextUnit(
                    unit_id="trace:deltas",
                    source_stage="tracer",
                    tier=PriorityTier.HIGH,
                    file_path=delta_file,
                    line_range=(1, 1),
                    content=body,
                    token_count=self.counter.count(body),
                    signal_score=0.92,
                )
            )

        # 3. Collapsed Loop Hotspots (Tier 4: OPTIONAL)
        if trace.loop_summaries:
            loop_lines = [
                f"{loop.file_path}:L{loop.line} executed {loop.iterations}x"
                for loop in trace.loop_summaries
            ]
            body = "<loop_summaries>\n" + "\n".join(loop_lines) + "\n</loop_summaries>"
            units.append(
                ContextUnit(
                    unit_id="trace:loops",
                    source_stage="tracer",
                    tier=PriorityTier.OPTIONAL,
                    file_path=trace.loop_summaries[0].file_path,
                    line_range=(trace.loop_summaries[0].line, trace.loop_summaries[0].line),
                    content=body,
                    token_count=self.counter.count(body),
                    signal_score=0.4,
                )
            )

        return units

    def build_units_from_gatekeeper(self, report: GatekeeperReport) -> list[ContextUnit]:
        """Adapts Stage 1 StaticGatekeeper findings into prioritized ContextUnits."""
        if not report.diagnostics:
            return []

        units: list[ContextUnit] = []
        # Group diagnostics by (file, severity) so errors stay CRITICAL and warnings stay OPTIONAL
        grouped: dict[tuple[str, str], list[tuple[int, str]]] = {}
        for d in report.diagnostics:
            line_txt = f"{d.file_path}:{d.line} [{d.tool}:{d.rule_code}] {d.message}"
            grouped.setdefault((d.file_path, d.severity), []).append((d.line, line_txt))

        for (file_path, severity), entries in grouped.items():
            min_line = min(ln for ln, _ in entries)
            lines = [txt for _, txt in entries]
            tag_attr = f'file="{escape(file_path)}"'
            if severity == "warning":
                tag_attr += ' severity="warning"'
            body = (
                f"<static_diagnostics {tag_attr}>\n"
                + "\n".join(lines)
                + "\n</static_diagnostics>"
            )
            is_error = severity == "error"
            units.append(
                ContextUnit(
                    unit_id=f"gatekeeper:{file_path}" if is_error else f"gatekeeper:warn:{file_path}",
                    source_stage="gatekeeper",
                    tier=PriorityTier.CRITICAL if is_error else PriorityTier.OPTIONAL,
                    file_path=file_path,
                    line_range=(min_line, min_line),
                    content=body,
                    token_count=self.counter.count(body),
                    signal_score=0.98 if is_error else 0.45,
                )
            )

        return units

    def pack(
        self,
        units: list[ContextUnit],
        budget_limit: int = 2500,
        raw_baseline_tokens: Optional[int] = None,
        exclude_stages: Optional[Iterable[str]] = None,
    ) -> PackedReviewPayload:
        """
        Selects the highest-value ContextUnits fitting within `budget_limit`
        while respecting dependency constraints and stage ablation filters.
        """
        excluded = set(exclude_stages or [])
        candidates = [u for u in units if u.source_stage not in excluded]

        # Sort by PriorityTier ascending (1=CRITICAL first), then signal_score descending,
        # then smaller token_count first to maximize information density within a tier.
        candidates.sort(key=lambda u: (int(u.tier), -u.signal_score, u.token_count))

        # Deduplicate repeated unit_ids (e.g. shared 1-hop callees across modified files)
        deduped: list[ContextUnit] = []
        seen_unit_ids: set[str] = set()
        for unit in candidates:
            if unit.unit_id not in seen_unit_ids:
                seen_unit_ids.add(unit.unit_id)
                deduped.append(unit)

        envelope_overhead = self.counter.count(
            f'<review_context budget="{budget_limit}" used="{budget_limit}">\n\n</review_context>'
        )
        join_tokens = self.counter.count("\n\n")
        included: list[ContextUnit] = []
        included_ids: set[str] = set()
        dropped_ids: list[str] = []
        remaining_budget = max(0, budget_limit - envelope_overhead)

        for unit in deduped:
            # Verify all prerequisite units were already selected
            if any(dep_id not in included_ids for dep_id in unit.dependencies):
                dropped_ids.append(unit.unit_id)
                continue

            sep = join_tokens if included else 0
            if unit.token_count + sep <= remaining_budget:
                included.append(unit)
                included_ids.add(unit.unit_id)
                remaining_budget -= unit.token_count + sep
            else:
                dropped_ids.append(unit.unit_id)

        def _render(items: list[ContextUnit]) -> tuple[str, int]:
            body_xml = "\n\n".join(u.content for u in items)
            used = sum(u.token_count for u in items) + envelope_overhead
            for _ in range(3):
                prompt = (
                    f'<review_context budget="{budget_limit}" used="{used}">\n'
                    f"{body_xml}\n"
                    f"</review_context>"
                )
                actual = self.counter.count(prompt)
                if actual == used:
                    return prompt, actual
                used = actual
            return prompt, used

        # Re-order included units logically by file_path and line_range for clean LLM reading
        included.sort(key=lambda u: (u.file_path, int(u.tier), u.line_range[0]))
        rendered_prompt, tokens_used = _render(included)

        # Guard against BPE boundary variance pushing rendered tokens past budget_limit
        while included and tokens_used > budget_limit:
            lowest = max(included, key=lambda u: (int(u.tier), -u.signal_score, u.token_count))
            included.remove(lowest)
            included_ids.discard(lowest.unit_id)
            dropped_ids.append(lowest.unit_id)
            # Also drop any included units whose dependency was just removed
            orphans = [u for u in included if any(dep not in included_ids for dep in u.dependencies)]
            for orphan in orphans:
                included.remove(orphan)
                included_ids.discard(orphan.unit_id)
                dropped_ids.append(orphan.unit_id)
            rendered_prompt, tokens_used = _render(included)

        # Estimate baseline if caller didn't compute full-file baseline tokens
        baseline = raw_baseline_tokens if raw_baseline_tokens is not None else max(tokens_used, 1)
        compression = round(max(0.0, 1.0 - (tokens_used / baseline)), 4) if baseline > 0 else 0.0

        return PackedReviewPayload(
            budget_limit=budget_limit,
            tokens_used=tokens_used,
            raw_baseline_tokens=baseline,
            compression_ratio=compression,
            included_units=included,
            dropped_unit_ids=dropped_ids,
            rendered_prompt=rendered_prompt,
        )

    def compute_baseline_tokens(self, repo_root: str | Path, file_paths: Iterable[str]) -> int:
        """Computes exact full-file token cost for research compression benchmarks."""
        root = Path(repo_root).resolve()
        total = 0
        for rel_path in set(file_paths):
            full_path = root / rel_path
            if full_path.is_file():
                text = full_path.read_text(encoding="utf-8", errors="replace")
                total += self.counter.count(text)
        return total