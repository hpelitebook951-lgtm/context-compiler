import importlib.util
import sys
import unittest
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

TOKEN_COUNTER_PATH = SRC_ROOT / "context_compiler" / "packer" / "token_counter.py"
_tc_spec = importlib.util.spec_from_file_location("token_counter_test", TOKEN_COUNTER_PATH)
assert _tc_spec is not None and _tc_spec.loader is not None
_tc_mod = importlib.util.module_from_spec(_tc_spec)
_tc_spec.loader.exec_module(_tc_mod)
TokenCounter = _tc_mod.TokenCounter

try:
    import pydantic  # noqa: F401
    HAS_PYDANTIC = True
except ImportError:
    HAS_PYDANTIC = False


class TestTokenCounter(unittest.TestCase):
    def test_empty_and_non_empty_counts(self):
        counter = TokenCounter()
        self.assertEqual(counter.count(""), 0)
        self.assertGreater(counter.count("def hello():\n    return 42\n"), 0)


@unittest.skipUnless(HAS_PYDANTIC, "pydantic is required")
class TestPackerAndGatekeeper(unittest.TestCase):
    def test_pack_respects_budget_and_deduplicates_callees(self):
        from context_compiler.packer.engine import KnapsackContextPacker
        from context_compiler.slicer.models import AstSlicePayload, CalleeSignature
        from context_compiler.tracer.models import DynamicTracePayload, VariableDelta

        packer = KnapsackContextPacker()
        callee = CalleeSignature(
            symbol_name="shared_helper",
            bare_name="shared_helper",
            file_path="utils.py",
            signature="def shared_helper(x: int) -> int:",
        )
        p1 = AstSlicePayload(file_path="a.py", one_hop_callees=[callee])
        p2 = AstSlicePayload(file_path="b.py", one_hop_callees=[callee])
        units = packer.build_units_from_ast([p1, p2])

        trace = DynamicTracePayload(
            status="success",
            variable_deltas=[
                VariableDelta(
                    symbol_name="fn",
                    file_path="a.py",
                    var_name="x",
                    type_name="int",
                    after_repr="42",
                )
            ],
        )
        units.extend(packer.build_units_from_trace(trace))
        delta_unit = next(u for u in units if u.unit_id == "trace:deltas")
        self.assertEqual(delta_unit.file_path, "a.py")

        packed = packer.pack(units, budget_limit=200)
        callee_units = [u for u in packed.included_units if u.unit_id.startswith("ast:callee:")]
        self.assertEqual(len(callee_units), 1)
        self.assertLessEqual(packed.tokens_used, 200)
        self.assertIn(f'used="{packed.tokens_used}"', packed.rendered_prompt)

    def test_pack_small_budget_guards_overshoot(self):
        from context_compiler.models import ContextUnit, PriorityTier
        from context_compiler.packer.engine import KnapsackContextPacker

        packer = KnapsackContextPacker()
        units = [
            ContextUnit(
                unit_id=f"u{i}",
                source_stage="slicer",
                tier=PriorityTier.CRITICAL,
                file_path="a.py",
                line_range=(1, 1),
                content="x" * 60,
                token_count=packer.counter.count("x" * 60),
                signal_score=1.0,
            )
            for i in range(5)
        ]
        packed = packer.pack(units, budget_limit=50)
        self.assertLessEqual(packed.tokens_used, 50)

    def test_gatekeeper_separates_errors_and_warnings_and_normalizes_paths(self):
        from context_compiler.gatekeeper.models import GatekeeperReport, StaticDiagnostic
        from context_compiler.gatekeeper.runner import StaticGatekeeper
        from context_compiler.models import PriorityTier
        from context_compiler.packer.engine import KnapsackContextPacker

        root = Path(__file__).resolve().parents[1]
        norm = StaticGatekeeper._normalize_rel_path(root, "src/context_compiler/cli.py")
        self.assertEqual(norm, "src/context_compiler/cli.py")

        report = GatekeeperReport(
            diagnostics=[
                StaticDiagnostic(
                    tool="mypy",
                    rule_code="operator",
                    severity="error",
                    file_path="a.py",
                    line=10,
                    message="bad op",
                ),
                StaticDiagnostic(
                    tool="ruff",
                    rule_code="F401",
                    severity="warning",
                    file_path="a.py",
                    line=1,
                    message="unused import",
                    auto_fixable=True,
                ),
            ]
        )
        packer = KnapsackContextPacker()
        units = packer.build_units_from_gatekeeper(report)
        by_id = {u.unit_id: u for u in units}
        self.assertEqual(by_id["gatekeeper:a.py"].tier, PriorityTier.CRITICAL)
        self.assertEqual(by_id["gatekeeper:warn:a.py"].tier, PriorityTier.OPTIONAL)


if __name__ == "__main__":
    unittest.main()
