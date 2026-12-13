import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable

from .models import GatekeeperReport, StaticDiagnostic


class StaticGatekeeper:
    """
    Stage 1 Gatekeeper:
    Runs ruff and mypy locally on modified files, filters out auto-fixable style noise,
    and compresses semantic/type errors into single-line diagnostics.
    """

    # Style/whitespace rule prefixes that should not burn LLM reasoning tokens
    IGNORED_RUFF_PREFIXES = ("W", "D", "I", "COM", "Q", "UP")

    def inspect_files(
        self,
        repo_root: str | Path,
        file_paths: Iterable[str],
    ) -> GatekeeperReport:
        root = Path(repo_root).resolve()
        py_files = [fp for fp in sorted(set(file_paths)) if fp.endswith(".py") and (root / fp).is_file()]

        if not py_files:
            return GatekeeperReport()

        diagnostics: list[StaticDiagnostic] = []
        suppressed = 0
        tools_used: list[str] = []

        ruff_diags, ruff_suppressed, ruff_ran = self._run_ruff(root, py_files)
        if ruff_ran:
            tools_used.append("ruff")
            diagnostics.extend(ruff_diags)
            suppressed += ruff_suppressed

        mypy_diags, mypy_ran = self._run_mypy(root, py_files)
        if mypy_ran:
            tools_used.append("mypy")
            diagnostics.extend(mypy_diags)

        # Deduplicate identical (file_path, line, message) entries
        seen: set[tuple[str, int, str]] = set()
        unique_diags: list[StaticDiagnostic] = []
        for d in diagnostics:
            key = (d.file_path, d.line, d.message)
            if key not in seen:
                seen.add(key)
                unique_diags.append(d)

        return GatekeeperReport(
            diagnostics=unique_diags,
            suppressed_count=suppressed,
            tools_executed=tools_used,
        )

    @staticmethod
    def _normalize_rel_path(root: Path, raw_path: str) -> str:
        if not raw_path:
            return raw_path
        p = Path(raw_path)
        candidate = p if p.is_absolute() else (root / p)
        try:
            return candidate.resolve().relative_to(root).as_posix()
        except Exception:
            return p.as_posix()

    @staticmethod
    def _run_tool_cmd(
        tool: str, args: list[str], cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-m", tool, *args]
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 and f"No module named {tool}" in proc.stderr:
            exe = shutil.which(tool)
            if exe:
                proc = subprocess.run(
                    [exe, *args],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
        return proc

    def _run_ruff(
        self, root: Path, py_files: list[str]
    ) -> tuple[list[StaticDiagnostic], int, bool]:
        try:
            proc = self._run_tool_cmd(
                "ruff",
                ["check", "--output-format=json", *py_files],
                cwd=root,
                timeout=15,
            )
        except Exception:
            return [], 0, False

        # ruff exits 0 (clean) or 1 (lint issues found); >1 indicates tool/config error
        if proc.returncode not in (0, 1) or not proc.stdout.strip():
            return [], 0, False

        try:
            items = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return [], 0, False

        results: list[StaticDiagnostic] = []
        suppressed = 0

        for item in items:
            code = item.get("code") or "RUFF"
            fixable = item.get("fix") is not None

            # Drop pure formatting/import-order noise from LLM context
            if code.startswith(self.IGNORED_RUFF_PREFIXES):
                suppressed += 1
                continue

            rel_path = self._normalize_rel_path(root, item.get("filename", ""))
            line = item.get("location", {}).get("row", 1)
            msg = item.get("message", "").strip()

            results.append(
                StaticDiagnostic(
                    tool="ruff",
                    rule_code=code,
                    severity="warning" if fixable else "error",
                    file_path=rel_path,
                    line=line,
                    message=msg,
                    auto_fixable=fixable,
                )
            )

        return results, suppressed, True

    def _run_mypy(
        self, root: Path, py_files: list[str]
    ) -> tuple[list[StaticDiagnostic], bool]:
        try:
            proc = self._run_tool_cmd(
                "mypy",
                [
                    "--output=json",
                    "--ignore-missing-imports",
                    "--no-error-summary",
                    *py_files,
                ],
                cwd=root,
                timeout=20,
            )
        except Exception:
            return [], False

        if not proc.stdout.strip():
            return [], proc.returncode in (0, 1)

        results: list[StaticDiagnostic] = []
        parsed_any = False
        for line_str in proc.stdout.splitlines():
            line_str = line_str.strip()
            if not line_str.startswith("{"):
                continue
            try:
                item = json.loads(line_str)
            except json.JSONDecodeError:
                continue

            parsed_any = True
            if item.get("severity") == "note":
                continue

            rel_path = self._normalize_rel_path(root, item.get("file", ""))

            results.append(
                StaticDiagnostic(
                    tool="mypy",
                    rule_code=item.get("code") or "type-error",
                    severity="error" if item.get("severity") == "error" else "warning",
                    file_path=rel_path,
                    line=int(item.get("line", 1)),
                    message=item.get("message", "").strip(),
                    auto_fixable=False,
                )
            )

        if proc.returncode not in (0, 1) and not parsed_any:
            return [], False

        return results, True