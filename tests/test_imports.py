"""Check first imports without loading the package to discover its modules."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sys
import unittest

from isolation import isolate


class ImportsTest(unittest.TestCase):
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
