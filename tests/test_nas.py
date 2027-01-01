import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import load_config
from src.nas import prepare


class TestNas(unittest.TestCase):
    @patch.dict(os.environ, {"WEIBO_WEB_TOKEN": ""})
    def test_empty_mounts_and_recreation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = prepare(root)
            self.assertEqual(config, root / "data/config.yaml")
            cfg = load_config(config, allow_empty=True)
            self.assertEqual(cfg.targets, [])
            self.assertFalse(cfg.auth.enable_qr_login)
            token = os.environ.pop("WEIBO_WEB_TOKEN")
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual((root / "data/web_token.txt").read_text().strip(), token)
            config.write_text("targets: ['123']\n")
            self.assertEqual(load_config(prepare(root)).targets[0].uid, "123")
            self.assertEqual(os.environ["WEIBO_WEB_TOKEN"], token)

    @patch.dict(os.environ, {"WEIBO_WEB_TOKEN": "provided-test-token"})
    def test_existing_config_and_token_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "config.yaml"
            old.write_text("targets: ['123']\n")
            self.assertEqual(prepare(root), old)
            self.assertFalse((root / "data/web_token.txt").exists())
            self.assertEqual(os.environ["WEIBO_WEB_TOKEN"], "provided-test-token")
