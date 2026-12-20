"""Compiles Python source trees into in-place .pyc bytecode while preserving MVP AST transforms."""
import ast
import importlib._bootstrap_external as _be
import os
from pathlib import Path
import shutil
import sys

from . import ast_processor


def compile_tree_to_bytecode(target_dir: Path, apply_mvp_ast_on_agents: bool = True) -> int:
    count = 0
    for root, dirs, files in os.walk(target_dir):
        if "__pycache__" in dirs:
            shutil.rmtree(Path(root) / "__pycache__", ignore_errors=True)
            dirs.remove("__pycache__")
        for fn in list(files):
            if not fn.endswith(".py"):
                continue
            py_path = Path(root) / fn
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path))
            rel_parts = py_path.relative_to(target_dir).parts
            if apply_mvp_ast_on_agents and "agents" in rel_parts and fn != "__init__.py":
                tree = ast_processor.process_tree(tree, str(py_path))
            code_obj = compile(tree, filename=str(py_path), mode="exec")
            st = py_path.stat()
            pyc_bytes = _be._code_to_timestamp_pyc(code_obj, int(st.st_mtime), st.st_size)
            pyc_path = py_path.with_suffix(".pyc")
            pyc_path.write_bytes(pyc_bytes)
            py_path.unlink()
            count += 1
    return count


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        p = Path(arg).resolve()
        is_agents = "--no-mvp-ast" not in sys.argv
        if p.is_dir():
            n = compile_tree_to_bytecode(p, apply_mvp_ast_on_agents=is_agents)
            print(f"[mvp.bytecode_compiler] Compiled {n} module(s) to .pyc in {p}")
