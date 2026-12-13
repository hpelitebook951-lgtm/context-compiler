import sys
import unittest
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

try:
    import pydantic  # noqa: F401
    import tree_sitter  # noqa: F401
    import tree_sitter_python  # noqa: F401
    HAS_SLICER_DEPS = True
except ImportError:
    HAS_SLICER_DEPS = False


@unittest.skipUnless(HAS_SLICER_DEPS, "pydantic and tree-sitter-python are required")
class TestPythonAstSlicer(unittest.TestCase):
    def test_slicer_package_imports(self):
        from context_compiler.slicer import PythonAstSlicer, RepoIndexer

        self.assertIsNotNone(PythonAstSlicer)
        self.assertIsNotNone(RepoIndexer)

    def test_split_multi_file_diff_handles_quotes_and_deletions(self):
        from context_compiler.slicer.engine import PythonAstSlicer

        diff = (
            'diff --git "a/dir with space/mod.py" "b/dir with space/mod.py"\n'
            '--- "a/dir with space/mod.py"\n'
            '+++ "b/dir with space/mod.py"\n'
            "@@ -1,1 +1,1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
            "diff --git a/deleted.py b/deleted.py\n"
            "--- a/deleted.py\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-bye = True\n"
        )
        chunks = PythonAstSlicer._split_multi_file_diff(diff)
        self.assertIn("dir with space/mod.py", chunks)
        self.assertNotIn("deleted.py", chunks)

    def test_per_hunk_diff_and_context_bleed_avoidance(self):
        from context_compiler.slicer.engine import PythonAstSlicer

        source = (
            "def first():\n"
            "    return 1\n"
            "\n"
            "def second(x):\n"
            "    if x > 0:\n"
            "        return x + 1\n"
            "    return 0\n"
            "\n"
            "def third(y):\n"
            "    return y * 2\n"
        )
        # Hunk 1 modifies inside second() (line 6), with -U3 context bleeding into first()
        # Hunk 2 modifies inside third() (line 10)
        diff = (
            "@@ -3,6 +3,6 @@ def first():\n"
            " \n"
            " def second(x):\n"
            "     if x > 0:\n"
            "-        return x\n"
            "+        return x + 1\n"
            "     return 0\n"
            " \n"
            "@@ -9,2 +9,2 @@\n"
            " def third(y):\n"
            "-    return y\n"
            "+    return y * 2\n"
        )
        slicer = PythonAstSlicer()
        payload = slicer.slice_file("mod.py", source, diff)
        names = [n.qualified_name for n in payload.focal_nodes]
        self.assertEqual(names, ["second", "third"])
        self.assertIn("return x + 1", payload.focal_nodes[0].unified_diff)
        self.assertNotIn("return y * 2", payload.focal_nodes[0].unified_diff)

    def test_decorated_class_field_edit_not_anonymous_function(self):
        from context_compiler.slicer.engine import PythonAstSlicer

        source = (
            "@dataclass\n"
            "class Item:\n"
            "    price: float = 1.0\n"
            "\n"
            "    def total(self, qty: int) -> float:\n"
            "        return self.price * qty\n"
        )
        diff = "@@ -2,2 +2,2 @@\n class Item:\n-    price: float = 0.0\n+    price: float = 1.0\n"
        slicer = PythonAstSlicer()
        payload = slicer.slice_file("item.py", source, diff)
        self.assertTrue(payload.focal_nodes)
        self.assertEqual(payload.focal_nodes[0].node_type, "module_block")

    def test_indexer_cross_file_collision_and_nested_exclusion(self):
        from context_compiler.slicer.indexer import RepoIndexer

        idx = RepoIndexer()
        idx.index_file_bytes(
            "a.py",
            b"class Svc:\n    def run(self):\n        def _inner(): pass\n        return 1\n",
        )
        idx.index_file_bytes(
            "b.py",
            b"class Svc:\n    def run(self):\n        return 2\n",
        )
        self.assertEqual(idx.resolve("_inner"), [])
        res_a = idx.resolve("run", receiver_hint="Svc", prefer_file="a.py")
        self.assertEqual([r.file_path for r in res_a], ["a.py"])


if __name__ == "__main__":
    unittest.main()
