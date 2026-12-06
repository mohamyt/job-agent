import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from integrations import accounts_log


class EncryptedAccountVaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.plain = root / "accounts.json"
        self.vault = root / "accounts.json.dpapi"
        self.paths = (
            mock.patch.object(accounts_log, "_ACCOUNTS_JSON", self.plain),
            mock.patch.object(accounts_log, "_ACCOUNTS_VAULT", self.vault),
        )
        for patcher in self.paths:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.crypto = mock.patch.object(
            accounts_log, "_dpapi_transform",
            side_effect=lambda value, *, protect: b"encrypted:" + value if protect else value.removeprefix(b"encrypted:"),
        )
        self.crypto.start()
        self.addCleanup(self.crypto.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_save_keeps_credentials_out_of_plaintext_file_and_round_trips(self):
        accounts_log.save_account_json("jobs.example.com", "candidate@example.com", "secret-password")

        self.assertTrue(self.vault.exists())
        self.assertFalse(self.plain.exists())
        self.assertNotIn(b"secret-password", self.vault.read_bytes())
        self.assertEqual(
            accounts_log.get_account_for_hostname("https://apply.jobs.example.com/form"),
            ("candidate@example.com", "secret-password"),
        )

    def test_legacy_plaintext_vault_migrates_and_is_removed(self):
        self.plain.write_text(json.dumps({
            "example.com": {"email": "candidate@example.com", "password": "legacy-secret"},
        }), encoding="utf-8")

        self.assertEqual(accounts_log.list_account_domains(), [("example.com", "candidate@example.com")])
        self.assertFalse(self.plain.exists())
        self.assertTrue(self.vault.exists())
        self.assertNotIn(b"legacy-secret", self.vault.read_bytes())

    def test_unreadable_encrypted_vault_fails_closed(self):
        self.vault.write_bytes(accounts_log._VAULT_PREFIX + b"not-valid-base64!")

        with self.assertRaisesRegex(RuntimeError, "encrypted site-credential vault"):
            accounts_log.list_account_domains()


if __name__ == "__main__":
    unittest.main()
