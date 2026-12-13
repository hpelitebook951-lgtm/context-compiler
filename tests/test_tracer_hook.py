import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
HOOK_PATH = SRC_ROOT / "context_compiler" / "tracer" / "hook.py"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("context_compiler_tracer_hook_test", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook_module()


class TestTracerHook(unittest.TestCase):
    def test_safe_repr_bounds_depth_and_length(self):
        nested = {"a": [1, 2, 3, 4, 5], "b": {"c": {"d": 99}}}
        out = hook.safe_repr(nested)
        self.assertIn("...+2", out)
        self.assertLessEqual(len(out), hook.MAX_REPR_LEN)

        long_str = "x" * 100
        self.assertIn("...", hook.safe_repr(long_str))

    def test_snapshot_locals_skips_self_before_limit(self):
        collector = hook.BoundedTraceCollector(Path("."), [])
        locals_dict = {"self": object(), "__dunder__": 1}
        for i in range(hook.MAX_LOCAL_VARS):
            locals_dict[f"var_{i}"] = i
        frame = SimpleNamespace(f_locals=locals_dict)

        snap = collector.snapshot_locals(frame)  # type: ignore[arg-type]
        self.assertNotIn("self", snap)
        self.assertNotIn("__dunder__", snap)
        self.assertEqual(len(snap), hook.MAX_LOCAL_VARS)

    def test_delta_deduplication_and_unwind_cleanup(self):
        repo_root = Path(__file__).resolve().parent
        target_file = Path(__file__).name
        targets = [
            {"file_path": target_file, "symbol": "sample_fn", "start_line": 1, "end_line": 9999}
        ]
        collector = hook.BoundedTraceCollector(repo_root, targets)

        def sample_fn(x):
            y = x + 1
            return y

        code = sample_fn.__code__
        # Simulate 30 calls producing the same delta; unique cap should not starve new deltas
        for i in range(30):
            f_enter = SimpleNamespace(f_locals={"x": 1}, f_lineno=code.co_firstlineno)
            # Use distinct frame objects by keeping them alive only via id(f_enter)
            collector.on_enter(code, f_enter)  # type: ignore[arg-type]
            f_exit = f_enter
            f_exit.f_locals = {"x": 1, "y": 2}
            collector.on_exit(code, f_exit)  # type: ignore[arg-type]

        self.assertEqual(len(collector.deltas), 1)
        self.assertEqual(collector.deltas[0]["file_path"], target_file)

        # Verify on_unwind removes entry_states and preserves innermost target frame
        f_crash = SimpleNamespace(f_locals={"x": 0}, f_lineno=code.co_firstlineno + 1)
        collector.on_enter(code, f_crash)  # type: ignore[arg-type]
        self.assertIn(id(f_crash), collector.entry_states)
        exc = ZeroDivisionError("boom")
        collector.on_unwind(code, f_crash, exc)  # type: ignore[arg-type]
        self.assertNotIn(id(f_crash), collector.entry_states)
        self.assertIsNotNone(collector.pending_exception)
        self.assertEqual(collector.pending_exception["exc_type"], "ZeroDivisionError")

    def test_passing_test_clears_expected_exception_failing_promotes(self):
        prev_collector = hook._COLLECTOR
        try:
            collector = hook.BoundedTraceCollector(Path("."), [])
            collector.pending_exception = {
                "symbol_name": "fn",
                "exc_type": "ValueError",
                "exc_message": "expected",
                "file_path": "a.py",
                "failing_line": 10,
                "local_vars": {},
            }
            hook._COLLECTOR = collector

            hook.pytest_runtest_logreport(SimpleNamespace(when="call", nodeid="t1", outcome="passed"))
            self.assertIsNone(collector.pending_exception)
            self.assertIsNone(collector.exception_snapshot)

            collector.pending_exception = {
                "symbol_name": "fn",
                "exc_type": "RuntimeError",
                "exc_message": "crash",
                "file_path": "a.py",
                "failing_line": 20,
                "local_vars": {},
            }
            hook.pytest_runtest_logreport(SimpleNamespace(when="call", nodeid="t2", outcome="failed"))
            self.assertIsNotNone(collector.exception_snapshot)
            self.assertEqual(collector.exception_snapshot["exc_type"], "RuntimeError")
        finally:
            hook._COLLECTOR = prev_collector

    def test_acquire_tool_id_skips_busy_slots(self):
        class FakeMonitoring:
            def __init__(self):
                self.tools = {2: "busy_profiler", 3: "busy_other"}

            def get_tool(self, tid):
                return self.tools.get(tid)

            def use_tool_id(self, tid, name):
                if tid in self.tools:
                    raise ValueError("in use")
                self.tools[tid] = name

        mon = FakeMonitoring()
        tid = hook._acquire_tool_id(mon)
        self.assertEqual(tid, 4)
        self.assertEqual(mon.tools[2], "busy_profiler")


if __name__ == "__main__":
    unittest.main()
