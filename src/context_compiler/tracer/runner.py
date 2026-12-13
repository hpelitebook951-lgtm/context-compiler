import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Literal, Optional

from ..slicer.models import AstSlicePayload
from .models import DynamicTracePayload, ExceptionSnapshot, LoopSummary, VariableDelta


class BoundedDynamicTracer:
    """
    Stage 3 Dynamic Tracer:
    Executes relevant tests under a bounded sys.monitoring hook to capture
    variable deltas, loop counts, and exception frames without trace bloat.
    """

    def __init__(self, timeout_seconds: int = 10):
        self.timeout_seconds = timeout_seconds

    def trace_slices(
        self,
        repo_root: str | Path,
        ast_payloads: list[AstSlicePayload],
        test_paths: Optional[list[str]] = None,
    ) -> DynamicTracePayload:
        root = Path(repo_root).resolve()
        targets = [
            {
                "file_path": node.file_path,
                "symbol": node.qualified_name,
                "start_line": node.start_line,
                "end_line": node.end_line,
            }
            for payload in ast_payloads
            for node in payload.focal_nodes
        ]

        if not targets:
            return DynamicTracePayload(status="skipped", error_reason="No focal AST nodes to trace")

        with tempfile.TemporaryDirectory(prefix="ctx_trace_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg_file = tmp_path / "trace_cfg.json"
            out_file = tmp_path / "trace_out.json"

            cfg_file.write_text(
                json.dumps({"repo_root": str(root), "targets": targets}),
                encoding="utf-8",
            )

            env = os.environ.copy()
            # Ensure src/ is importable by the pytest child process
            src_dir = str(Path(__file__).resolve().parents[2])
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
            env["CTX_COMPILER_TRACE_CFG"] = str(cfg_file)
            env["CTX_COMPILER_TRACE_OUT"] = str(out_file)

            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=no",
                "--no-header",
                "-p",
                "context_compiler.tracer.hook",
            ]
            if test_paths:
                cmd.extend(test_paths)

            start_t = time.perf_counter()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                elapsed = int((time.perf_counter() - start_t) * 1000)
                return DynamicTracePayload(
                    status="timeout",
                    execution_time_ms=elapsed,
                    error_reason=f"Pytest exceeded {self.timeout_seconds}s budget",
                )
            except Exception as exc:
                return DynamicTracePayload(
                    status="skipped",
                    error_reason=f"Tracer execution error: {exc}",
                )

            elapsed = int((time.perf_counter() - start_t) * 1000)

            # Exit code 5 in pytest means "no tests were collected"
            if proc.returncode == 5:
                return DynamicTracePayload(
                    status="skipped",
                    execution_time_ms=elapsed,
                    error_reason="No runnable pytest suite found",
                )

            if not out_file.is_file():
                err_detail = (proc.stderr or proc.stdout).strip().splitlines()
                reason = err_detail[-1] if err_detail else f"Pytest exited with code {proc.returncode} without trace output"
                return DynamicTracePayload(
                    status="skipped",
                    execution_time_ms=elapsed,
                    error_reason=reason,
                )

            raw_data = json.loads(out_file.read_text(encoding="utf-8"))
            exc_data = raw_data.get("exception")
            status: Literal["success", "failed"] = "failed" if proc.returncode != 0 else "success"

            return DynamicTracePayload(
                status=status,
                tests_executed=raw_data.get("tests_executed", []),
                execution_time_ms=elapsed,
                variable_deltas=[VariableDelta(**d) for d in raw_data.get("variable_deltas", [])],
                loop_summaries=[LoopSummary(**loop) for loop in raw_data.get("loop_summaries", [])],
                exception=ExceptionSnapshot(**exc_data) if exc_data else None,
            )