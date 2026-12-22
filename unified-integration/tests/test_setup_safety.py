"""Exercise installer failure and path boundaries with disposable skill bundles."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sqlite3
import sys
import tempfile
import unittest

from helpers import UI_DIR


class SetupSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ae-setup-safety-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.unified = self.repo / 'unified-integration'
        self.unified.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.root / 'home'),
                        AGENT_MEMORY_ROOT=str(self.root / 'memory'),
                        AGENT_ENHANCEMENTS_BASE_DIR=str(self.repo))

    def merge_yaml(self, target, enhancement):
        # compression/config.yaml and compress.sh are committed: setup only
        # verifies them (never rewrites), so the committed config must be
        # machine-path free and survive setup_compression untouched.
        (self.unified / 'compression').mkdir()
        for name in ('config.yaml', 'compress.sh'):
            shutil.copy2(UI_DIR / 'compression' / name, self.unified / 'compression' / name)
        before = (self.unified / 'compression/config.yaml').read_bytes()
        source = (UI_DIR / 'setup.sh').read_text().rsplit('\nmain "$@"', 1)[0]
        script = self.unified / 'setup.sh'
        script.write_text(source + '\nsetup_compression\n')
        result = subprocess.run(['bash', str(script)], env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = (self.unified / 'compression/config.yaml').read_text()
        self.assertEqual(config.encode(), before)
        self.assertNotIn(str(UI_DIR), config)
        self.assertNotIn(str(self.root), config)


if __name__ == '__main__':
    unittest.main()
