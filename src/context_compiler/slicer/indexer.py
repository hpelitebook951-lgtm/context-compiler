from collections import defaultdict
from pathlib import Path
from typing import Iterable, Optional
import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

from .models import CalleeSignature

PY_LANGUAGE = Language(tspython.language())

DEFAULT_IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "build",
    "dist",
    ".eggs",
}


class RepoIndexer:
    """
    Indexes function and method signatures across a Python repository
    for fast 1-hop cross-file callee resolution.
    """

    def __init__(self, ignore_dirs: Optional[set[str]] = None):
        self.parser = Parser(PY_LANGUAGE)
        self.ignore_dirs = ignore_dirs or DEFAULT_IGNORE_DIRS
        # Maps bare function/method name -> list of matching CalleeSignature objects
        self.by_bare_name: dict[str, list[CalleeSignature]] = defaultdict(list)
        # Maps "ClassName.method" or "func_name" -> list of matching CalleeSignature objects
        self.by_qualified_name: dict[str, list[CalleeSignature]] = defaultdict(list)

    def index_repository(self, repo_root: str | Path) -> "RepoIndexer":
        root_path = Path(repo_root).resolve()
        for py_file in self._iter_python_files(root_path):
            rel_path = py_file.relative_to(root_path).as_posix()
            try:
                source_bytes = py_file.read_bytes()
            except OSError:
                continue
            self.index_file_bytes(rel_path, source_bytes)
        return self

    def index_file_bytes(self, rel_path: str, source_bytes: bytes) -> None:
        tree = self.parser.parse(source_bytes)
        self._walk_symbols(tree.root_node, source_bytes, rel_path, current_class=None)

    def resolve(
        self,
        call_name: str,
        receiver_hint: Optional[str] = None,
        prefer_file: Optional[str] = None,
        max_candidates: int = 2,
    ) -> list[CalleeSignature]:
        """
        Resolves a function or method call to 1-hop signatures.
        Uses receiver hints (e.g., `self.validate` -> `CurrentClass.validate`)
        and local-file preference to minimize polymorphic bloat.
        """
        if receiver_hint:
            qual = f"{receiver_hint}.{call_name}"
            qual_candidates = self.by_qualified_name.get(qual, [])
            if qual_candidates:
                if prefer_file:
                    same_file = [c for c in qual_candidates if c.file_path == prefer_file]
                    if same_file:
                        return same_file[:max_candidates]
                return qual_candidates[:max_candidates]

        candidates = self.by_bare_name.get(call_name, [])
        if not candidates:
            return []

        # Prefer definitions inside the same file first
        if prefer_file:
            same_file = [c for c in candidates if c.file_path == prefer_file]
            if same_file:
                return same_file[:max_candidates]

        return candidates[:max_candidates]

    def _iter_python_files(self, root: Path) -> Iterable[Path]:
        for path in root.rglob("*.py"):
            if any(part in self.ignore_dirs for part in path.parts):
                continue
            yield path

    def _walk_symbols(
        self,
        node: Node,
        source_bytes: bytes,
        rel_path: str,
        current_class: Optional[str],
    ) -> None:
        if node.type == "class_definition":
            cls_node = node.child_by_field_name("name")
            cls_name = self._text(cls_node, source_bytes) if cls_node else None
            for child in node.children:
                self._walk_symbols(child, source_bytes, rel_path, cls_name)
            return

        if node.type == "function_definition":
            name_node = node.child_by_field_name("name")
            params_node = node.child_by_field_name("parameters")
            return_node = node.child_by_field_name("return_type")
            body_node = node.child_by_field_name("body")

            if name_node and params_node:
                fn_name = self._text(name_node, source_bytes)
                # Skip dunder methods except __init__ to keep index clean
                if fn_name.startswith("__") and fn_name.endswith("__") and fn_name != "__init__":
                    return

                params = self._text(params_node, source_bytes)
                ret = f" -> {self._text(return_node, source_bytes)}" if return_node else ""
                signature = f"def {fn_name}{params}{ret}:"
                docstring = self._extract_docstring(body_node, source_bytes)
                qual_name = f"{current_class}.{fn_name}" if current_class else fn_name

                entry = CalleeSignature(
                    symbol_name=qual_name,
                    bare_name=fn_name,
                    file_path=rel_path,
                    signature=signature,
                    docstring=docstring,
                )
                self.by_bare_name[fn_name].append(entry)
                self.by_qualified_name[qual_name].append(entry)
            # Do not recurse into function bodies so nested local functions are not indexed
            return

        for child in node.children:
            self._walk_symbols(child, source_bytes, rel_path, current_class)

    def _extract_docstring(self, body_node: Optional[Node], source_bytes: bytes) -> Optional[str]:
        if not body_node or not body_node.children:
            return None
        first_stmt = body_node.children[0]
        if first_stmt.type == "expression_statement" and first_stmt.children:
            expr = first_stmt.children[0]
            if expr.type == "string":
                raw = self._text(expr, source_bytes).strip()
                for prefix in ("r", "u", "f", "b", "fr", "rf", "br", "rb"):
                    if raw.lower().startswith(prefix) and len(raw) > len(prefix) and raw[len(prefix)] in ("'", '"'):
                        raw = raw[len(prefix):]
                        break
                for quote in ('"""', "'''", '"', "'"):
                    if raw.startswith(quote) and raw.endswith(quote) and len(raw) >= 2 * len(quote):
                        raw = raw[len(quote):-len(quote)]
                        break
                raw = raw.strip()
                return raw.splitlines()[0].strip() if raw else None
        return None

    @staticmethod
    def _text(node: Node, source_bytes: bytes) -> str:
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")