"""Check first imports without loading the package to discover its modules."""
from concurrent.futures import ThreadPoolExecutor
import ast
import builtins
from pathlib import Path
import os
import subprocess
import symtable
import sys
import unittest

from isolation import isolate

ROOT = Path(__file__).resolve().parents[1]
MODULE_NAMES = set(dir(builtins)) | {
    '__file__', '__name__', '__doc__', '__spec__', '__loader__', '__package__', '__builtins__', '__path__',
    '__cached__', '__annotations__', '__dict__', '__debug__'}
# A class body reads these from its own namespace, which Python fills before running it.
CLASS_NAMES = {'__module__', '__qualname__', '__firstlineno__'}
BINDS = ('is_assigned', 'is_imported', 'is_namespace', 'is_parameter')


def unbound_names(path):
    """Names the module reads but binds nowhere, with the line of their first read."""
    source = path.read_text(encoding='utf-8')
    tree = ast.parse(source, str(path))
    reads, notes = {}, []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            reads[node.id] = min(node.lineno, reads.get(node.id, node.lineno))
        elif isinstance(node, ast.ImportFrom) and any(alias.name == '*' for alias in node.names):
            raise AssertionError(f'{path}: a star import hides which names are bound')
        elif isinstance(node, (ast.arg, ast.AnnAssign)) and node.annotation:
            notes.append(node.annotation)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns:
            notes.append(node.returns)
    top = symtable.symtable(source, str(path), 'exec')
    bound = {symbol.get_name() for symbol in top.get_symbols() if any(getattr(symbol, b)() for b in BINDS)}
    if path.name == '__init__.py':
        # A package's namespace is its __init__'s: importing a submodule anywhere binds the submodule's name.
        bound |= {p.stem for p in path.parent.glob('*.py')} | {p.parent.name for p in path.parent.glob('*/__init__.py')}
    # With 'from __future__ import annotations' symtable skips annotations, but typing.get_type_hints still
    # resolves them, in the module or in the class or function around them: a name any scope binds counts.
    noted = {node.id for note in notes for node in ast.walk(note) if isinstance(node, ast.Name)}
    wanted, anywhere = set(), set(bound)
    tables = [top]
    while tables:
        table = tables.pop()
        tables += table.get_children()
        for symbol in table.get_symbols():
            binds = any(getattr(symbol, b)() for b in BINDS)
            if binds:
                anywhere.add(symbol.get_name())
            if table.get_type() == 'class' and symbol.get_name() in CLASS_NAMES:
                continue
            if table.get_type() not in ('module', 'function', 'class'):
                # An annotation or type-parameter scope (3.12+) also sees the class around it.
                if symbol.is_referenced() and not binds and not symbol.is_free():
                    noted.add(symbol.get_name())
            elif table is top:
                if symbol.is_referenced():
                    wanted.add(symbol.get_name())
            elif symbol.is_declared_global():
                (bound if binds else wanted).add(symbol.get_name())
            # symtable takes any function named 'top' for the module, so a name it binds is never a global read.
            elif symbol.is_referenced() and not binds and not symbol.is_free() and (
                    symbol.is_global() or table.get_type() == 'class'):
                wanted.add(symbol.get_name())
    # Only names the source reads: the compiler adds its own, such as 3.14's __conditional_annotations__.
    missing = (wanted - bound) | (noted - anywhere)
    return {name: reads[name] for name in missing - MODULE_NAMES if name in reads}


class ImportsTest(unittest.TestCase):
    def test_no_module_reads_a_name_it_binds_nowhere(self):
        """A misspelt or never-imported name raises NameError only when its line runs, which tests may never reach."""
        roots = [ROOT / 'src' / 'multiverse'] + sorted(p for p in (ROOT / 'plugins').iterdir() if any(p.glob('*.py')))
        found = [f'{path.relative_to(ROOT)}:{line}: {name}'
                 for root in roots for path in sorted(root.rglob('*.py'))
                 if not any(part.startswith('.') for part in path.relative_to(root).parts)
                 for name, line in sorted(unbound_names(path).items(), key=lambda item: item[1])]
        self.assertEqual(found, [])

    def test_each_module_can_be_imported_first(self):
        """An earlier import can hide a circular dependency that breaks a CLI or worker entry point."""
        home = isolate(self)
        source = Path(__file__).resolve().parents[1] / 'src'
        environment = {**os.environ, 'PYTHONPATH': str(source)}
        script = 'from importlib import import_module\nimport sys\nimport_module(sys.argv[1])'
        modules = []
        for path in sorted((source / 'multiverse').rglob('*.py')):
            parts = path.relative_to(source).with_suffix('').parts
            if parts[-1] == '__init__':
                parts = parts[:-1]
            modules.append('.'.join(parts))
        with ThreadPoolExecutor(max_workers=4) as pool:
            checks = {
                module: pool.submit(subprocess.run, [sys.executable, '-c', script, module],
                                    cwd=home, env=environment, capture_output=True, text=True, timeout=120)
                for module in modules
            }
            for module, check in checks.items():
                with self.subTest(module=module):
                    result = check.result()
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
