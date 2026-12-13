import json
import os
import sys
from collections import Counter
from pathlib import Path
from types import CodeType, FrameType
from typing import Any, Optional

MAX_REPR_LEN = 80
MAX_COLLECTION_ITEMS = 3
MAX_LOCAL_VARS = 12


def safe_repr(obj: Any, depth: int = 0) -> str:
    """Bounded, side-effect-safe object serializer (max depth 2, max 80 chars)."""
    if obj is None or isinstance(obj, (bool, int, float)):
        return repr(obj)
    if isinstance(obj, str):
        return repr(obj[:60] + ("..." if len(obj) > 60 else ""))
    if depth >= 2:
        return f"<{type(obj).__name__}>"

    try:
        if isinstance(obj, (list, tuple, set)):
            items = list(obj)[:MAX_COLLECTION_ITEMS]
            inner = ", ".join(safe_repr(x, depth + 1) for x in items)
            suffix = f", ...+{len(obj) - MAX_COLLECTION_ITEMS}" if len(obj) > MAX_COLLECTION_ITEMS else ""
            brackets = ("(", ")") if isinstance(obj, tuple) else ("{", "}") if isinstance(obj, set) else ("[", "]")
            return f"{brackets[0]}{inner}{suffix}{brackets[1]}"[:MAX_REPR_LEN]

        if isinstance(obj, dict):
            items = list(obj.items())[:MAX_COLLECTION_ITEMS]
            inner = ", ".join(f"{safe_repr(k, depth + 1)}: {safe_repr(v, depth + 1)}" for k, v in items)
            suffix = f", ...+{len(obj) - MAX_COLLECTION_ITEMS}" if len(obj) > MAX_COLLECTION_ITEMS else ""
            return f"{{{inner}{suffix}}}"[:MAX_REPR_LEN]

        # Avoid triggering expensive __repr__ on complex objects/ORMs
        if hasattr(obj, "__dict__") and not isinstance(obj, type):
            attrs = list(obj.__dict__.items())[:3]
            attr_str = ", ".join(f"{k}={safe_repr(v, depth + 1)}" for k, v in attrs if not k.startswith("_"))
            return f"{type(obj).__name__}({attr_str})"[:MAX_REPR_LEN]

        raw = repr(obj)
        return raw[:MAX_REPR_LEN] + ("..." if len(raw) > MAX_REPR_LEN else "")
    except Exception:
        return f"<unserializable:{type(obj).__name__}>"


class BoundedTraceCollector:
    """Collects entry/exit variable deltas, loop counts, and crash frames for target scopes."""

    def __init__(self, repo_root: Path, targets: list[dict[str, Any]]):
        self.repo_root = repo_root.resolve()
        # targets: [{"file_path": "a.py", "symbol": "fn", "start_line": 10, "end_line": 25}]
        self.targets = targets
        self.line_hits: Counter[tuple[str, int]] = Counter()
        self.entry_states: dict[int, dict[str, tuple[str, str]]] = {}
        self.deltas: list[dict[str, Any]] = []
        self._seen_delta_keys: set[tuple[str, str, Optional[str]]] = set()
        self.exception_snapshot: Optional[dict[str, Any]] = None
        self.pending_exception: Optional[dict[str, Any]] = None
        self._pending_exc_obj: Optional[BaseException] = None
        self.tests_run: list[str] = []
        self._watched_codes: dict[CodeType, dict[str, Any]] = {}
        self._ignored_codes: set[CodeType] = set()

    def match_code(self, code: CodeType) -> Optional[dict[str, Any]]:
        if code in self._watched_codes:
            return self._watched_codes[code]
        if code in self._ignored_codes:
            return None

        try:
            code_path = Path(code.co_filename).resolve()
            rel_path = code_path.relative_to(self.repo_root).as_posix()
        except Exception:
            self._ignored_codes.add(code)
            return None

        first_line = code.co_firstlineno
        for t in self.targets:
            if t["file_path"] == rel_path and t["start_line"] <= first_line <= t["end_line"]:
                self._watched_codes[code] = t
                return t

        self._ignored_codes.add(code)
        return None

    def snapshot_locals(self, frame: FrameType) -> dict[str, tuple[str, str]]:
        snap: dict[str, tuple[str, str]] = {}
        for k, v in frame.f_locals.items():
            if k.startswith("__") or k == "self":
                continue
            snap[k] = (type(v).__name__, safe_repr(v))
            if len(snap) >= MAX_LOCAL_VARS:
                break
        return snap

    def _record_delta(self, delta: dict[str, Any]) -> None:
        if len(self.deltas) >= 25:
            return
        key = (delta["symbol_name"], delta["var_name"], delta["after_repr"])
        if key not in self._seen_delta_keys:
            self._seen_delta_keys.add(key)
            self.deltas.append(delta)

    def on_enter(self, code: CodeType, frame: FrameType) -> None:
        target = self.match_code(code)
        if not target:
            return
        # Cap total recorded unique deltas across test suite to prevent memory/token bloat
        if len(self.deltas) < 25:
            self.entry_states[id(frame)] = self.snapshot_locals(frame)

    def on_line(self, code: CodeType, line_number: int) -> None:
        target = self.match_code(code)
        if target:
            self.line_hits[(target["file_path"], line_number)] += 1

    def on_exit(self, code: CodeType, frame: FrameType) -> None:
        target = self.match_code(code)
        if not target:
            return
        before = self.entry_states.pop(id(frame), None)
        if before is None or len(self.deltas) >= 25:
            return

        after = self.snapshot_locals(frame)
        for var_name, (after_type, after_val) in after.items():
            if var_name in before:
                _, before_val = before[var_name]
                if before_val != after_val:
                    self._record_delta(
                        {
                            "symbol_name": target["symbol"],
                            "file_path": target["file_path"],
                            "var_name": var_name,
                            "type_name": after_type,
                            "before_repr": before_val,
                            "after_repr": after_val,
                            "mutated": True,
                        }
                    )
            else:
                # Newly computed local variable inside the modified scope
                self._record_delta(
                    {
                        "symbol_name": target["symbol"],
                        "file_path": target["file_path"],
                        "var_name": var_name,
                        "type_name": after_type,
                        "before_repr": None,
                        "after_repr": after_val,
                        "mutated": False,
                    }
                )

    def on_unwind(self, code: CodeType, frame: FrameType, exc: BaseException) -> None:
        """Clears frame entry state and records unhandled exceptions unwinding a target."""
        self.entry_states.pop(id(frame), None)
        self.on_exception(code, frame, exc)

    def on_exception(self, code: CodeType, frame: FrameType, exc: BaseException) -> None:
        target = self.match_code(code)
        if not target or self.exception_snapshot is not None:
            return
        if isinstance(exc, (StopIteration, GeneratorExit)):
            return
        # Preserve the innermost originating target frame as the exception unwinds upward
        if self._pending_exc_obj is exc and self.pending_exception is not None:
            return

        locals_map = {k: val for k, (_, val) in self.snapshot_locals(frame).items()}
        self._pending_exc_obj = exc
        self.pending_exception = {
            "symbol_name": target["symbol"],
            "exc_type": type(exc).__name__,
            "exc_message": str(exc)[:160],
            "file_path": target["file_path"],
            "failing_line": frame.f_lineno,
            "local_vars": locals_map,
        }


# --- Pytest Plugin Entrypoints ---

_COLLECTOR: Optional[BoundedTraceCollector] = None
_ACTIVE_TOOL_ID: Optional[int] = None


def _acquire_tool_id(mon: Any) -> Optional[int]:
    for tid in (3, 4, 5, 2, 1):
        try:
            if mon.get_tool(tid) is None:
                mon.use_tool_id(tid, "context_compiler_tracer")
                return tid
        except ValueError:
            continue
    return None


def pytest_sessionstart(session):
    global _COLLECTOR, _ACTIVE_TOOL_ID
    config_path = os.environ.get("CTX_COMPILER_TRACE_CFG")
    if not config_path or not Path(config_path).is_file():
        return

    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    _COLLECTOR = BoundedTraceCollector(Path(cfg["repo_root"]), cfg["targets"])

    if hasattr(sys, "monitoring"):
        mon = sys.monitoring
        tool_id = _acquire_tool_id(mon)
        if tool_id is None:
            return
        _ACTIVE_TOOL_ID = tool_id

        events = mon.events
        mon.set_events(
            tool_id,
            events.PY_START | events.PY_RETURN | events.LINE | events.PY_UNWIND,
        )

        mon.register_callback(
            tool_id,
            events.PY_START,
            lambda code, offset: _COLLECTOR.on_enter(code, sys._getframe(1)),  # type: ignore
        )
        mon.register_callback(
            tool_id,
            events.LINE,
            lambda code, line: _COLLECTOR.on_line(code, line),  # type: ignore
        )
        mon.register_callback(
            tool_id,
            events.PY_RETURN,
            lambda code, offset, retval: _COLLECTOR.on_exit(code, sys._getframe(1)),  # type: ignore
        )
        mon.register_callback(
            tool_id,
            events.PY_UNWIND,
            lambda code, offset, exc: _COLLECTOR.on_unwind(code, sys._getframe(1), exc),  # type: ignore
        )
    else:
        # Python < 3.12 fallback
        def _legacy_trace(frame: FrameType, event: str, arg: Any):
            if _COLLECTOR is None:
                return None
            if event == "call":
                if _COLLECTOR.match_code(frame.f_code):
                    _COLLECTOR.on_enter(frame.f_code, frame)
                    return _legacy_trace
                return None
            elif event == "line":
                _COLLECTOR.on_line(frame.f_code, frame.f_lineno)
            elif event == "return":
                _COLLECTOR.on_exit(frame.f_code, frame)
            elif event == "exception":
                _COLLECTOR.on_exception(frame.f_code, frame, arg[1])
            return _legacy_trace

        sys.settrace(_legacy_trace)


def pytest_runtest_logreport(report):
    if _COLLECTOR is None or report.when != "call":
        return
    _COLLECTOR.tests_run.append(f"{report.nodeid} [{report.outcome}]")
    if report.outcome == "passed":
        # Discard caught or expected (e.g. pytest.raises) exceptions from passing tests
        _COLLECTOR.pending_exception = None
        _COLLECTOR._pending_exc_obj = None
    elif report.outcome == "failed" and _COLLECTOR.exception_snapshot is None:
        if _COLLECTOR.pending_exception is not None:
            _COLLECTOR.exception_snapshot = _COLLECTOR.pending_exception
        _COLLECTOR.pending_exception = None
        _COLLECTOR._pending_exc_obj = None


def pytest_sessionfinish(session, exitstatus):
    global _ACTIVE_TOOL_ID
    if _COLLECTOR is None:
        return

    if hasattr(sys, "monitoring") and _ACTIVE_TOOL_ID is not None:
        try:
            sys.monitoring.set_events(_ACTIVE_TOOL_ID, 0)
            sys.monitoring.free_tool_id(_ACTIVE_TOOL_ID)
        except Exception:
            pass
        _ACTIVE_TOOL_ID = None
    elif not hasattr(sys, "monitoring"):
        sys.settrace(None)

    if exitstatus != 0 and _COLLECTOR.exception_snapshot is None and _COLLECTOR.pending_exception is not None:
        _COLLECTOR.exception_snapshot = _COLLECTOR.pending_exception

    out_path = os.environ.get("CTX_COMPILER_TRACE_OUT")
    if not out_path:
        return

    # Only report lines executed > 5 times as collapsed loop hotspots
    loops = [
        {"file_path": fp, "line": ln, "iterations": cnt}
        for (fp, ln), cnt in sorted(_COLLECTOR.line_hits.items(), key=lambda x: -x[1])
        if cnt > 5
    ][:10]

    result = {
        "tests_executed": _COLLECTOR.tests_run[:15],
        "variable_deltas": _COLLECTOR.deltas[:12],
        "loop_summaries": loops,
        "exception": _COLLECTOR.exception_snapshot,
    }
    Path(out_path).write_text(json.dumps(result, indent=2), encoding="utf-8")