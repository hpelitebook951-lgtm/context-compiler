import re
import subprocess
from pathlib import Path
from typing import Literal, Optional
import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

from .indexer import RepoIndexer
from .models import AstSlicePayload, CalleeSignature, FocalNode

PY_LANGUAGE = Language(tspython.language())


class PythonAstSlicer:
    """
    Stage 2 AST Slicer: Maps git diff hunks to enclosing AST scopes,
    preserves control-flow & intent comments, extracts class invariants,
    and resolves 1-hop cross-file callee signatures.
    """

    def __init__(self, module_fallback_window: int = 3):
        self.parser = Parser(PY_LANGUAGE)
        self.module_fallback_window = module_fallback_window

    def slice_repository_diff(
        self,
        repo_root: str | Path,
        unified_diff: Optional[str] = None,
        base_ref: str = "HEAD",
    ) -> list[AstSlicePayload]:
        """
        High-level entry point for CLI and CI pipelines.
        Indexes the repo, runs `git diff` if diff text isn't provided,
        and slices all modified Python files.
        """
        root = Path(repo_root).resolve()
        if unified_diff is None:
            unified_diff = self._run_git_diff(root, base_ref)

        file_diffs = self._split_multi_file_diff(unified_diff)
        if not file_diffs:
            return []

        indexer = RepoIndexer().index_repository(root)
        payloads: list[AstSlicePayload] = []

        for rel_path, diff_text in file_diffs.items():
            if not rel_path.endswith(".py"):
                continue
            full_path = root / rel_path
            if not full_path.is_file():
                continue  # Deleted file

            source_code = full_path.read_text(encoding="utf-8", errors="replace")
            payload = self.slice_file(
                file_path=rel_path,
                source_code=source_code,
                unified_diff=diff_text,
                indexer=indexer,
            )
            if not payload.is_empty():
                payloads.append(payload)

        return payloads

    def slice_target_file(
        self,
        repo_root: str | Path,
        target_file: str,
        symbol_name: Optional[str] = None,
    ) -> list[AstSlicePayload]:
        """Slices a specific file (or function/method) directly without requiring a git diff."""
        root = Path(repo_root).resolve()
        target_path = Path(target_file)
        if target_path.is_absolute():
            try:
                normalized_rel = target_path.resolve().relative_to(root).as_posix()
            except ValueError:
                return []
        else:
            normalized_rel = target_path.as_posix()

        full_path = root / normalized_rel
        if not full_path.is_file():
            return []

        source_code = full_path.read_text(encoding="utf-8", errors="replace")
        source_bytes = source_code.encode("utf-8")
        tree = self.parser.parse(source_bytes)

        # Collect function/method spans so each scope becomes an individual FocalNode
        scope_spans: list[tuple[int, int]] = []

        def _collect_scopes(node: Node) -> None:
            is_fn_scope = node.type == "function_definition" or (
                node.type == "decorated_definition"
                and any(c.type == "function_definition" for c in node.children)
            )
            if is_fn_scope:
                s_line = node.start_point[0] + 1
                e_line = node.end_point[0] + 1
                scope_spans.append((s_line, e_line))
                return
            for child in node.children:
                _collect_scopes(child)

        _collect_scopes(tree.root_node)

        if scope_spans:
            synthetic_diff = "\n".join(
                f"@@ -{s},{max(e - s + 1, 1)} +{s},{max(e - s + 1, 1)} @@"
                for s, e in scope_spans
            ) + "\n"
        else:
            line_count = len(source_code.splitlines()) or 1
            synthetic_diff = f"@@ -1,{line_count} +1,{line_count} @@\n"

        indexer = RepoIndexer().index_repository(root)
        payload = self.slice_file(
            file_path=normalized_rel,
            source_code=source_code,
            unified_diff=synthetic_diff,
            indexer=indexer,
        )

        if symbol_name:
            matched = [
                n for n in payload.focal_nodes
                if symbol_name in n.qualified_name
            ]
            if not matched:
                return []
            if len(matched) < len(payload.focal_nodes):
                # Re-slice only matched spans so invariants & 1-hop callees stay scoped
                filtered_diff = "\n".join(
                    f"@@ -{n.start_line},{max(n.end_line - n.start_line + 1, 1)} "
                    f"+{n.start_line},{max(n.end_line - n.start_line + 1, 1)} @@"
                    for n in matched
                ) + "\n"
                payload = self.slice_file(
                    file_path=normalized_rel,
                    source_code=source_code,
                    unified_diff=filtered_diff,
                    indexer=indexer,
                )

        return [payload] if not payload.is_empty() else []

    def slice_file(
        self,
        file_path: str,
        source_code: str,
        unified_diff: str,
        indexer: Optional[RepoIndexer] = None,
    ) -> AstSlicePayload:
        """Slices a single Python file against its unified diff."""
        source_bytes = source_code.encode("utf-8")
        tree = self.parser.parse(source_bytes)
        root = tree.root_node

        # Build an on-the-fly single-file index if no repo-wide indexer was passed
        if indexer is None:
            indexer = RepoIndexer()
            indexer.index_file_bytes(file_path, source_bytes)

        hunks = self._parse_diff_hunks(unified_diff)
        if not hunks:
            return AstSlicePayload(file_path=file_path)

        focal_nodes: list[FocalNode] = []
        focal_by_span: dict[tuple[int, int], FocalNode] = {}
        seen_spans: set[tuple[int, int]] = set()
        class_invariants: list[str] = []
        seen_classes: set[int] = set()
        # Stores (call_name, receiver_class_hint)
        call_sites: set[tuple[str, Optional[str]]] = set()

        for start_line, end_line, hunk_diff in hunks:
            enclosing = self._find_enclosing_scope(root, start_line, end_line)

            if enclosing is not None:
                span = (enclosing.start_byte, enclosing.end_byte)
                if span in focal_by_span:
                    existing = focal_by_span[span]
                    if hunk_diff not in existing.unified_diff:
                        existing.unified_diff = f"{existing.unified_diff}\n{hunk_diff}".strip()
                    continue
                seen_spans.add(span)

                parent_class = self._find_parent_class(enclosing)
                cls_name = self._get_class_name(parent_class, source_bytes) if parent_class else None
                qual_name = self._get_qualified_name(enclosing, cls_name, source_bytes)
                node_type: Literal["function", "method", "module_block"] = (
                    "method" if parent_class else "function"
                )

                fn_node = FocalNode(
                    node_type=node_type,
                    qualified_name=qual_name,
                    file_path=file_path,
                    start_line=enclosing.start_point[0] + 1,
                    end_line=enclosing.end_point[0] + 1,
                    unified_diff=hunk_diff,
                    full_node_source=self._text(enclosing, source_bytes),
                    preserved_comments=self._extract_intent_comments(enclosing, source_bytes),
                )
                focal_by_span[span] = fn_node
                focal_nodes.append(fn_node)

                if parent_class and parent_class.id not in seen_classes:
                    seen_classes.add(parent_class.id)
                    class_invariants.extend(
                        self._extract_class_invariants(parent_class, source_bytes, file_path)
                    )

                call_sites.update(self._extract_call_sites(enclosing, source_bytes, cls_name))
            else:
                # Top-level module fallback (constants, imports, global wiring)
                fallback = self._extract_module_fallback(
                    root, source_bytes, file_path, start_line, end_line, hunk_diff
                )
                if fallback is not None:
                    span = (fallback.start_line, fallback.end_line)
                    if span in focal_by_span:
                        existing = focal_by_span[span]
                        if hunk_diff not in existing.unified_diff:
                            existing.unified_diff = f"{existing.unified_diff}\n{hunk_diff}".strip()
                    elif span not in seen_spans:
                        seen_spans.add(span)
                        focal_by_span[span] = fallback
                        focal_nodes.append(fallback)
                        # Also scan calls inside the fallback window
                        for child in root.children:
                            if (
                                child.start_point[0] + 1 >= fallback.start_line
                                and child.end_point[0] + 1 <= fallback.end_line
                            ):
                                call_sites.update(
                                    self._extract_call_sites(child, source_bytes, None)
                                )

        # Resolve 1-hop callees while skipping exact symbols already included in focal_nodes
        focal_keys = {(fn.file_path, fn.qualified_name) for fn in focal_nodes}
        one_hop_callees: list[CalleeSignature] = []
        seen_callee_keys: set[tuple[str, str]] = set()

        for call_name, receiver_hint in sorted(call_sites):
            matches = indexer.resolve(
                call_name=call_name,
                receiver_hint=receiver_hint,
                prefer_file=file_path,
            )
            for match in matches:
                key = (match.file_path, match.symbol_name)
                if key in focal_keys:
                    continue
                if key not in seen_callee_keys:
                    seen_callee_keys.add(key)
                    one_hop_callees.append(match)

        return AstSlicePayload(
            file_path=file_path,
            focal_nodes=focal_nodes,
            class_invariants=class_invariants,
            one_hop_callees=one_hop_callees,
        )

    # --- Top-Level Module Fallback ---

    def _extract_module_fallback(
        self,
        root: Node,
        source_bytes: bytes,
        file_path: str,
        start_line: int,
        end_line: int,
        unified_diff: str,
    ) -> Optional[FocalNode]:
        """
        Captures top-level statements overlapping a diff hunk plus +/- N sibling
        statements when changes happen outside any function or class.
        """
        top_children = [c for c in root.children if c.type != "comment"]
        if not top_children:
            return None

        target_start = start_line - 1
        target_end = end_line - 1

        overlapping_indices = [
            idx
            for idx, child in enumerate(top_children)
            if not (child.end_point[0] < target_start or child.start_point[0] > target_end)
        ]

        if not overlapping_indices:
            return None

        first_idx = max(0, min(overlapping_indices) - self.module_fallback_window)
        last_idx = min(len(top_children) - 1, max(overlapping_indices) + self.module_fallback_window)

        start_node = top_children[first_idx]
        end_node = top_children[last_idx]

        snippet = source_bytes[start_node.start_byte : end_node.end_byte].decode(
            "utf-8", errors="replace"
        )
        s_line = start_node.start_point[0] + 1
        e_line = end_node.end_point[0] + 1

        return FocalNode(
            node_type="module_block",
            qualified_name=f"<module:L{s_line}-L{e_line}>",
            file_path=file_path,
            start_line=s_line,
            end_line=e_line,
            unified_diff=unified_diff,
            full_node_source=snippet,
            preserved_comments=[],
        )

    # --- Git Diff Utilities ---

    @staticmethod
    def _run_git_diff(repo_root: Path, base_ref: str) -> str:
        # Walk up to check if inside a Git repository before invoking git diff
        if not any((parent / ".git").exists() for parent in (repo_root, *repo_root.parents)):
            return ""
        proc = subprocess.run(
            ["git", "diff", "-U3", base_ref],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else ""

    @staticmethod
    def _split_multi_file_diff(unified_diff: str) -> dict[str, str]:
        """Splits a multi-file `git diff` into {relative_file_path: file_diff_chunk}."""
        chunks: dict[str, str] = {}
        current_file: Optional[str] = None
        buffer: list[str] = []

        def _clean_diff_path(raw_path: str) -> str:
            path = raw_path.strip()
            if path.startswith('"') and path.endswith('"') and len(path) >= 2:
                path = path[1:-1]
            if path.startswith(("a/", "b/")):
                path = path[2:]
            return path

        for line in unified_diff.splitlines(keepends=True):
            if line.startswith("diff --git "):
                if current_file and buffer:
                    chunks[current_file] = "".join(buffer)
                buffer = [line]
                # Fallback path from header; may be refined by the '+++ ' line below
                stripped = line.strip()
                quoted_match = re.search(r'"b/([^"]+)"$', stripped)
                if quoted_match:
                    current_file = quoted_match.group(1)
                else:
                    match = re.search(r" b/(.+)$", stripped)
                    current_file = _clean_diff_path(match.group(1)) if match else None
            elif line.startswith("+++ ") and buffer:
                buffer.append(line)
                target = line[4:].strip()
                if target != "/dev/null":
                    current_file = _clean_diff_path(target)
                else:
                    current_file = None
            elif current_file is not None or buffer:
                buffer.append(line)

        if current_file and buffer:
            chunks[current_file] = "".join(buffer)

        return chunks

    @staticmethod
    def _parse_diff_line_ranges(unified_diff: str) -> list[tuple[int, int]]:
        return [(s, e) for s, e, _ in PythonAstSlicer._parse_diff_hunks(unified_diff)]

    @staticmethod
    def _parse_diff_hunks(unified_diff: str) -> list[tuple[int, int, str]]:
        """
        Extracts changed line ranges within each diff hunk along with the hunk's
        own unified diff text, excluding unchanged -U3 context bleed.
        """
        hunk_header = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
        lines = unified_diff.splitlines()
        hunks: list[tuple[int, int, str]] = []
        cur_start: Optional[int] = None
        cur_count: int = 1
        cur_lines: list[str] = []

        for line in lines:
            match = hunk_header.match(line)
            if match:
                if cur_start is not None:
                    hunks.append((cur_start, cur_count, "\n".join(cur_lines)))
                cur_start = int(match.group(1))
                cur_count = int(match.group(2)) if match.group(2) is not None else 1
                cur_lines = [line]
            elif cur_start is not None:
                cur_lines.append(line)

        if cur_start is not None:
            hunks.append((cur_start, cur_count, "\n".join(cur_lines)))

        results: list[tuple[int, int, str]] = []
        for new_start, new_count, hunk_text in hunks:
            body_lines = hunk_text.splitlines()[1:]
            cur_line = max(new_start, 1)
            changed_blocks: list[tuple[int, int]] = []
            block_start: Optional[int] = None
            block_end: Optional[int] = None

            for raw_line in body_lines:
                if raw_line.startswith("+"):
                    if block_start is None:
                        block_start = cur_line
                    block_end = cur_line
                    cur_line += 1
                elif raw_line.startswith("-"):
                    # Pure deletions still anchor to the current line in the new file
                    if block_start is None:
                        block_start = cur_line
                    block_end = max(block_end or cur_line, cur_line)
                elif raw_line.startswith("\\"):
                    continue
                else:
                    if block_start is not None and block_end is not None:
                        changed_blocks.append((block_start, block_end))
                        block_start = None
                        block_end = None
                    cur_line += 1

            if block_start is not None and block_end is not None:
                changed_blocks.append((block_start, block_end))

            if not changed_blocks:
                if not body_lines:
                    # Header-only synthetic hunk (e.g. slice_target_file) spans full count
                    s_line = max(new_start, 1)
                    e_line = s_line + max(new_count - 1, 0)
                    results.append((s_line, e_line, hunk_text))
                else:
                    results.append((max(new_start, 1), max(new_start, 1), hunk_text))
            else:
                for b_start, b_end in changed_blocks:
                    results.append((b_start, b_end, hunk_text))

        return results

    # --- AST Traversal Helpers ---

    def _find_enclosing_scope(self, root: Node, start_line: int, end_line: int) -> Optional[Node]:
        target_start = start_line - 1
        target_end = end_line - 1
        best_match: Optional[Node] = None

        def walk(node: Node):
            nonlocal best_match
            if node.start_point[0] <= target_start and node.end_point[0] >= target_end:
                is_fn_scope = node.type == "function_definition" or (
                    node.type == "decorated_definition"
                    and any(c.type == "function_definition" for c in node.children)
                )
                if is_fn_scope:
                    if best_match is None or not (
                        best_match.type == "decorated_definition"
                        and node.parent == best_match
                    ):
                        best_match = node
                for child in node.children:
                    walk(child)

        walk(root)
        return best_match

    def _find_parent_class(self, node: Node) -> Optional[Node]:
        curr = node.parent
        while curr is not None:
            if curr.type == "class_definition":
                return curr
            curr = curr.parent
        return None

    def _get_class_name(self, class_node: Node, source_bytes: bytes) -> Optional[str]:
        name_node = class_node.child_by_field_name("name")
        return self._text(name_node, source_bytes) if name_node else None

    def _get_qualified_name(
        self, node: Node, class_name: Optional[str], source_bytes: bytes
    ) -> str:
        func_node = node
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type == "function_definition":
                    func_node = child
                    break

        name_node = func_node.child_by_field_name("name")
        func_name = self._text(name_node, source_bytes) if name_node else "<anonymous>"
        return f"{class_name}.{func_name}" if class_name else func_name

    def _extract_intent_comments(self, node: Node, source_bytes: bytes) -> list[str]:
        keywords = ("FIXME", "TODO", "NOTE", "HACK", "INVARIANT", "WARNING", "BUG")
        results: list[str] = []

        def walk(n: Node):
            if n.type == "comment":
                text = self._text(n, source_bytes).strip()
                if any(kw in text.upper() for kw in keywords):
                    results.append(f"L{n.start_point[0] + 1}: {text}")
            for child in n.children:
                walk(child)

        walk(node)
        return results

    def _extract_class_invariants(
        self, class_node: Node, source_bytes: bytes, file_path: str
    ) -> list[str]:
        cls_name = self._get_class_name(class_node, source_bytes) or "Class"
        invariants: list[str] = []
        body = class_node.child_by_field_name("body")
        if not body:
            return invariants

        for child in body.children:
            if child.type == "expression_statement" and child.children:
                expr = child.children[0]
                if expr.type == "assignment":
                    invariants.append(f"{file_path} :: {cls_name}.{self._text(expr, source_bytes).strip()}")

            fn_node = child
            if child.type == "decorated_definition":
                fn_node = next(
                    (c for c in child.children if c.type == "function_definition"),
                    child,
                )

            if fn_node.type == "function_definition":
                name_node = fn_node.child_by_field_name("name")
                if name_node and self._text(name_node, source_bytes) == "__init__":
                    fn_body = fn_node.child_by_field_name("body")
                    if fn_body:
                        for stmt in fn_body.children:
                            if stmt.type == "expression_statement" and stmt.children:
                                expr = stmt.children[0]
                                if expr.type in ("assignment", "augmented_assignment"):
                                    lhs = expr.child_by_field_name("left")
                                    if lhs and self._text(lhs, source_bytes).strip().startswith("self."):
                                        text = self._text(stmt, source_bytes).strip()
                                        invariants.append(f"{file_path} :: {cls_name}.__init__ -> {text}")
        return invariants

    def _extract_call_sites(
        self, node: Node, source_bytes: bytes, current_class: Optional[str]
    ) -> set[tuple[str, Optional[str]]]:
        """Returns (method_or_func_name, receiver_class_hint) pairs."""
        calls: set[tuple[str, Optional[str]]] = set()

        def walk(n: Node):
            if n.type == "call":
                fn = n.child_by_field_name("function")
                if fn:
                    if fn.type == "identifier":
                        calls.add((self._text(fn, source_bytes), None))
                    elif fn.type == "attribute":
                        obj = fn.child_by_field_name("object")
                        attr = fn.child_by_field_name("attribute")
                        if attr:
                            attr_name = self._text(attr, source_bytes)
                            hint = (
                                current_class
                                if (obj and self._text(obj, source_bytes) == "self")
                                else None
                            )
                            calls.add((attr_name, hint))
            for child in n.children:
                walk(child)

        walk(node)
        return calls

    @staticmethod
    def _text(node: Node, source_bytes: bytes) -> str:
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")