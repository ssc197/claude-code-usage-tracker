"""Settings backups written by install.py and uninstall.py."""
import importlib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class BackupTests(unittest.TestCase):
    FIXED = datetime(2026, 9, 10, 9, 0, 0, 0)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = self.dir / "settings.json"

    def tearDown(self):
        self._tmp.cleanup()

    def backups(self):
        return sorted(p for p in self.dir.iterdir() if p.name.startswith("settings.json.backup-"))

    def run_twice(self, module_name):
        module = importlib.import_module(module_name)
        clock = mock.Mock()
        clock.now.return_value = self.FIXED  # both backups in the same instant
        with mock.patch.object(module, "SETTINGS", self.settings), \
                mock.patch.object(module, "datetime", clock):
            self.settings.write_text('{"first": true}\n', encoding="utf-8")
            module.backup_settings()
            self.settings.write_text('{"second": true}\n', encoding="utf-8")
            module.backup_settings()
        contents = sorted(p.read_text(encoding="utf-8") for p in self.backups())
        self.assertEqual(contents, ['{"first": true}\n', '{"second": true}\n'])

    def test_install_never_overwrites_an_earlier_backup(self):
        self.run_twice("install")

    def test_uninstall_never_overwrites_an_earlier_backup(self):
        self.run_twice("uninstall")


if __name__ == "__main__":
    unittest.main()
