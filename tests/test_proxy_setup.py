"""Проверки изменения конфигурации прокси без обращения к Telegram."""

import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values

from tools.configure_webshare_backbone import MIDAS_PROXY, save_verified_proxies, webshare_proxy


class WebshareSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = Path(directory.name) / ".env"
        self.original = (
            "BOT_TOKEN=fixture\n"
            "TELEGRAM_PROXY=invalid\n"
            f"TELEGRAM_PROXY_FALLBACKS={MIDAS_PROXY},invalid,socks5://backup.example:1080\n"
        )
        self.env.write_text(self.original, encoding="utf-8")
        self.env.chmod(0o640)
        self.primary = webshare_proxy("p.example:80:test-1:secret@:/#test")

    def test_export_encodes_credentials_and_rejects_bad_rows(self):
        self.assertEqual(self.primary, "socks5://test-1:secret%40%3A%2F%23test@p.example:80")
        for row in ("p.example:bad:test:secret", "p.example:80", "p.example:80::secret"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                webshare_proxy(row)

    def test_writes_config_and_private_backup_after_probe(self):
        with patch("tools.configure_webshare_backbone.subprocess.run") as probe:
            probe.return_value = subprocess.CompletedProcess([], 0)
            backup = save_verified_proxies(self.env, self.primary)
        self.assertIn("--check-telegram-proxies", probe.call_args.args[0])
        self.assertEqual(probe.call_args.kwargs["env"]["TELEGRAM_PROXY"], self.primary)
        self.assertEqual(probe.call_args.kwargs["env"]["TELEGRAM_PROXY_FALLBACKS"], MIDAS_PROXY)
        values = dotenv_values(self.env)
        self.assertEqual(values["BOT_TOKEN"], "fixture")
        self.assertEqual(values["TELEGRAM_PROXY"], self.primary)
        self.assertEqual(values["TELEGRAM_PROXY_FALLBACKS"], f"{MIDAS_PROXY},socks5://backup.example:1080")
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o640)
        self.assertEqual(backup.read_text(encoding="utf-8"), self.original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_failed_probe_preserves_original(self):
        with patch("tools.configure_webshare_backbone.subprocess.run") as probe:
            probe.return_value = subprocess.CompletedProcess([], 1)
            with self.assertRaises(ValueError):
                save_verified_proxies(self.env, self.primary)
        self.assertEqual(self.env.read_text(encoding="utf-8"), self.original)
        self.assertEqual(list(self.env.parent.iterdir()), [self.env])
