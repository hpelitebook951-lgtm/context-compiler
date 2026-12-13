import argparse
import sys
from pathlib import Path

from .pipeline import ContextCompiler


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ctx-compile",
        description="Compile a token-budgeted LLM code review context from a Git diff or target file.",
    )
    parser.add_argument("--repo", default=".", help="Path to repository root (default: .)")
    parser.add_argument("--base", default="HEAD", help="Git ref to diff against (default: HEAD)")
    parser.add_argument("--file", default=None, help="Target a specific Python file directly (bypasses git diff)")
    parser.add_argument("--symbol", default=None, help="Filter to a specific function or Class.method name")
    parser.add_argument("--test-path", action="append", default=None, help="Specific pytest file/dir to run")
    parser.add_argument("--budget", type=int, default=2500, help="Max token budget (default: 2500)")
    parser.add_argument("--no-trace", action="store_true", help="Disable dynamic pytest/sys.monitoring stage")
    parser.add_argument("--no-lint", action="store_true", help="Disable static ruff/mypy gatekeeper stage")
    parser.add_argument("--json", action="store_true", help="Output full PackedReviewPayload as JSON")

    args = parser.parse_args()
    compiler = ContextCompiler()

    result = compiler.compile_repo_diff(
        repo_root=Path(args.repo),
        budget_limit=args.budget,
        base_ref=args.base,
        target_file=args.file,
        symbol_name=args.symbol,
        with_gatekeeper=not args.no_lint,
        with_trace=not args.no_trace,
        test_paths=args.test_path,
    )

    if args.json:
        print(result.model_dump_json(indent=2))
        return

    if not result.included_units:
        sys.stderr.write(
            "[context-compiler] No modified Python scopes found. "
            "If this folder has no git diff, pass --file <path/to/file.py>.\n"
        )
        return

    sys.stderr.write(
        f"[context-compiler] Baseline: {result.raw_baseline_tokens} tokens | "
        f"Compiled: {result.tokens_used}/{result.budget_limit} tokens | "
        f"Saved: {result.compression_ratio * 100:.1f}%\n"
    )
    print(result.rendered_prompt)


if __name__ == "__main__":
    main()
