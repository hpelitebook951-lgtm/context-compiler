import argparse
import sys
from pathlib import Path

from .pipeline import ContextCompiler


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ctx-compile",
        description="Compile a token-budgeted LLM code review context from a Git diff.",
    )
    parser.add_argument("--repo", default=".", help="Path to Git repository root (default: .)")
    parser.add_argument("--base", default="HEAD", help="Git ref to diff against (default: HEAD)")
    parser.add_argument("--budget", type=int, default=2500, help="Max token budget (default: 2500)")
    parser.add_argument("--no-trace", action="store_true", help="Disable dynamic pytest/sys.monitoring stage")
    parser.add_argument("--no-lint", action="store_true", help="Disable static ruff/mypy gatekeeper stage")
    parser.add_argument("--json", action="store_true", help="Output full PackedReviewPayload as JSON")

    args = parser.parse_args()
    compiler = ContextCompiler()

    try:
        result = compiler.compile_repo_diff(
            repo_root=Path(args.repo),
            budget_limit=args.budget,
            base_ref=args.base,
            with_gatekeeper=not args.no_lint,
            with_trace=not args.no_trace,
        )
    except RuntimeError as exc:
        sys.stderr.write(f"[context-compiler] Error: {exc}\n")
        sys.exit(1)

    if args.json:
        print(result.model_dump_json(indent=2))
        return

    sys.stderr.write(
        f"[context-compiler] Baseline: {result.raw_baseline_tokens} tokens | "
        f"Compiled: {result.tokens_used}/{result.budget_limit} tokens | "
        f"Saved: {result.compression_ratio * 100:.1f}%\n"
    )
    print(result.rendered_prompt)


if __name__ == "__main__":
    main()