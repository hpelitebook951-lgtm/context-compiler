# Context Compiler

**A token-budgeted static and dynamic context compiler for LLM-assisted code review.**

`context-compiler` sits between your codebase/test runner and an LLM code reviewer. Instead of dumping entire files or blind line windows into an LLM prompt, it compiles a high-signal, dependency-aware XML context bundle that fits strictly inside a target token budget.

---

## Why Context Compiler?

Standard AI code review workflows suffer from two opposite failure modes:
1. **Whole-File / Full-Diff Bloat:** Sending entire modified files burns thousands of tokens on unrelated functions, docstrings, and boilerplate—driving up latency and API costs.
2. **Naive Window Truncation:** Standard `git diff -U3` slices functions in half, stripping `try/except` blocks, class invariants, type signatures, and runtime state—causing LLMs to miss edge-case bugs or hallucinate false positives.

`context-compiler` solves both by treating context assembly as a **4-stage budgeted compilation pipeline**:

```text
[Git Diff / Repository]
         │
         ▼
1. Static Gatekeeper     ──► Runs ruff & mypy locally; suppresses style noise (0 LLM tokens)
         │
         ▼
2. Tree-sitter Slicer    ──► Extracts enclosing AST functions, class __init__ state & 1-hop signatures
         │
         ▼
3. Bounded Tracer        ──► Hooks sys.monitoring during pytest; captures variable deltas & crash frames
         │
         ▼
4. Knapsack Packer       ──► Ranks units by priority tier, packs under token budget, renders compact XML
```

## Key Features

- **Deterministic Gatekeeper (Stage 1):** Runs `ruff` and `mypy` in JSON mode, filters out auto-fixable formatting/whitespace warnings, and compresses semantic/type errors into single-line diagnostics.
- **Control-Flow-Preserving AST Slicer (Stage 2):** Uses `tree-sitter-python` to resolve `git diff` hunks to complete enclosing functions/methods (preserving `try/except`, early returns, and `FIXME`/`NOTE`/`INVARIANT` comments), extracts class `__init__` attributes, resolves 1-hop cross-file callee signatures, and handles top-level module edits via a bounded AST sibling window.
- **Bounded Dynamic Tracer (Stage 3):** Runs `pytest` under a strict wall-clock timeout using Python 3.12+ `sys.monitoring` (with an automatic `sys.settrace` fallback for Python 3.10–3.11). Collapses loop iterations into hit counts, enforces depth/length caps on object serialization, and captures variable state deltas and unhandled exception frames.
- **Dependency-Aware Knapsack Packer (Stage 4):** Measures exact token counts via `tiktoken`, prioritizes units across four tiers (`CRITICAL` → `HIGH` → `SUPPORTING` → `OPTIONAL`), enforces prerequisite dependencies, supports stage-level ablation (`exclude_stages`), and outputs a dense XML payload.

---

## Installation

Requires Python 3.10+ (Python 3.12+ recommended for low-overhead `sys.monitoring` tracing).

```bash
git clone https://github.com/hpelitebook951-lgtm/context-compiler.git
cd context-compiler
pip install -e ".[dev]"
```

## Quickstart

### 1. Command-Line Interface (`ctx-compile`)
Run inside any Git repository with uncommitted changes:

```bash
# Compile a review context capped at 2,000 tokens
ctx-compile --budget 2000

# Compare against a specific branch or commit
ctx-compile --base main --budget 2500

# Run in static-only mode (skip pytest dynamic tracing)
ctx-compile --no-trace --budget 1500

# Export full telemetry and token metrics as JSON
ctx-compile --json > review_payload.json
```

### 2. Python API

```python
from context_compiler import ContextCompiler

compiler = ContextCompiler(
    encoding_name="cl100k_base",
    module_fallback_window=3,
    trace_timeout=10,
)

result = compiler.compile_repo_diff(
    repo_root=".",
    budget_limit=2500,
    base_ref="HEAD",
    with_gatekeeper=True,
    with_trace=True,
)

print(f"Baseline tokens : {result.raw_baseline_tokens}")
print(f"Compiled tokens : {result.tokens_used}")
print(f"Token reduction : {result.compression_ratio * 100:.1f}%")
print(result.rendered_prompt)
```

### 3. Using Individual Stages
Each stage is decoupled via typed Pydantic models and can be invoked independently:

```python
from context_compiler import PythonAstSlicer, KnapsackContextPacker

slicer = PythonAstSlicer()
ast_payloads = slicer.slice_repository_diff(repo_root=".")

packer = KnapsackContextPacker()
units = packer.build_units_from_ast(ast_payloads)
packed = packer.pack(units, budget_limit=1500)
```

## Example Output Format

`context-compiler` serializes surviving units into a compact XML envelope designed to minimize structural token overhead:

```xml
<review_context budget="2500" used="486">
  <static_diagnostics file="billing/payment.py">
    billing/payment.py:18 [mypy:operator] Unsupported operand types for / ("float" and "Literal[0]")
  </static_diagnostics>

  <focal_code file="billing/payment.py" symbol="PaymentProcessor.apply_discount" lines="12-21">
    <diff>
    @@ -15,3 +15,4 @@
             if not self._validate_coupon(code):
                 return subtotal
    +        divisor = 100 - discount_pct
    +        return round(subtotal / (100 / divisor), 2)
    </diff>
    <enclosing_ast>
    def apply_discount(self, subtotal: float, discount_pct: float, code: str) -> float:
        # NOTE: discount_pct must never reach 100 or divisor becomes zero
        if not self._validate_coupon(code):
            return subtotal
        divisor = 100 - discount_pct
        return round(subtotal / (100 / divisor), 2)
    </enclosing_ast>
  </focal_code>

  <callee_signature>billing/payment.py :: def _validate_coupon(self, code: str) -> bool:  # Checks whether a promotional code is active and unexpired.</callee_signature>

  <runtime_exception symbol="PaymentProcessor.apply_discount" type="ZeroDivisionError" line="18" msg="division by zero">
    locals: subtotal=50.0, discount_pct=100.0, code='SAVE10', divisor=0.0
  </runtime_exception>
</review_context>
```

## Architecture & Priority Tiers

Every extracted artifact is converted into a `ContextUnit` and packed in strict priority order until `budget_limit` is reached:

| Tier | Priority | Included Artifacts |
| :--- | :--- | :--- |
| **Tier 1** | `CRITICAL` | Unified git diff, complete enclosing AST scope, runtime exception frames, filtered `ruff`/`mypy` errors |
| **Tier 2** | `HIGH` | Runtime variable entry/exit deltas, class `__init__` state invariants |
| **Tier 3** | `SUPPORTING` | 1-hop cross-file callee signatures + docstrings, `FIXME`/`NOTE`/`INVARIANT` comments |
| **Tier 4** | `OPTIONAL` | Collapsed loop execution counts (`line: executed Nx`), non-blocking `ruff`/`mypy` warnings |

## Ablation & Research Evaluation

`KnapsackContextPacker.pack()` natively supports stage-level ablation via `exclude_stages` so researchers can measure the marginal impact of each component on bug-detection recall and false-positive rates:

```python
# Static-only ablation (disables dynamic tracing telemetry)
static_only = compiler.compile_repo_diff(
    repo_root=".",
    budget_limit=2000,
    exclude_stages=["tracer"],
)
```

## Project Structure

```text
context-compiler/
├── pyproject.toml
├── README.md
├── src/
│   └── context_compiler/
│       ├── __init__.py
│       ├── cli.py                 # `ctx-compile` CLI entrypoint
│       ├── models.py              # Shared Intermediate Representation (ContextUnit, PackedReviewPayload)
│       ├── pipeline.py            # End-to-end 4-stage orchestrator
│       ├── gatekeeper/            # Stage 1: Ruff & MyPy diagnostic runner and deduplicator
│       ├── slicer/                # Stage 2: Tree-sitter AST slicer & cross-file RepoIndexer
│       ├── tracer/                # Stage 3: Bounded pytest + sys.monitoring delta/crash collector
│       └── packer/                # Stage 4: tiktoken counter, knapsack solver & XML renderer
└── tests/                         # Unit tests for slicer, tracer, gatekeeper, and packer
```

## License

MIT License — see [LICENSE](LICENSE).
