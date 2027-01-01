import tempfile
import unittest
from pathlib import Path

from src.config import load_config
from src.nas import prepare


class TestNas(unittest.TestCase):
    def test_empty_mounts_and_recreation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = prepare(root)
            self.assertEqual(config, root / "data/config.yaml")
            cfg = load_config(config, allow_empty=True)
            self.assertEqual(cfg.targets, [])
            self.assertFalse(cfg.auth.enable_qr_login)
            self.assertFalse((root / "data/web_token.txt").exists())
            config.write_text("targets: ['123']\n")
            self.assertEqual(load_config(prepare(root)).targets[0].uid, "123")

    def test_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "config.yaml"
            old.write_text("targets: ['123']\n")
            self.assertEqual(prepare(root), old)
            self.assertFalse((root / "data/web_token.txt").exists())
