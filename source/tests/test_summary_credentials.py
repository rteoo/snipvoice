import ctypes
import unittest
from unittest.mock import Mock, patch

import summary_credentials as credentials


class CredentialTests(unittest.TestCase):
    def test_presence_check_does_not_request_key(self):
        backend = Mock()
        with patch.object(credentials, "_vault", return_value=backend):
            backend.read.return_value = None
            self.assertFalse(credentials.has_key("openai"))
            backend.read.return_value = True
            self.assertTrue(credentials.has_key("openai"))
        self.assertEqual([call.args for call in backend.read.call_args_list], [("openai",), ("openai",)])
        self.assertTrue(all(call.kwargs == {"presence_only": True} for call in backend.read.call_args_list))

    def test_key_is_read_written_and_deleted_through_vault_only(self):
        backend = Mock()
        key = "synthetic-fixture-value"
        with patch.object(credentials, "_vault", return_value=backend):
            backend.read.return_value = key
            credentials.set_key("gemini", key)
            self.assertEqual(credentials.get_key("gemini"), key)
            credentials.delete_key("gemini")
        backend.write.assert_called_once_with("gemini", key)
        backend.read.assert_called_once_with("gemini")
        backend.delete.assert_called_once_with("gemini")

    def test_invalid_operations_do_not_touch_the_vault(self):
        with patch.object(credentials, "_vault") as vault:
            for key in (None, "", "a b", "a\r\nb", "á", "a" * 2561):
                with self.subTest(key_type=type(key)), self.assertRaises(credentials.SummaryCredentialError):
                    credentials.set_key("openai", key)
            for operation in (credentials.get_key, credentials.has_key, credentials.delete_key):
                with self.assertRaises(credentials.SummaryCredentialError):
                    operation("local")
            with self.assertRaises(credentials.SummaryCredentialError):
                credentials.set_key("other", "synthetic-fixture-value")
        vault.assert_not_called()

    def test_native_blob_read_validates_size_and_encoding(self):
        buffer = ctypes.create_string_buffer(b"test")
        self.assertEqual(credentials._read_key(buffer, 4, "safe message"), "test")
        for value, size in ((None, 4), (buffer, 0), (buffer, 2561), (buffer, 5), (b"\xff", 1)):
            with self.subTest(size=size), self.assertRaisesRegex(credentials.SummaryCredentialError, "safe message"):
                credentials._read_key(value, size, "safe message")

    def test_unsupported_platform_has_no_fallback(self):
        with patch.object(credentials.sys, "platform", "unsupported"):
            with self.assertRaisesRegex(credentials.SummaryCredentialError, "Windows ou macOS"):
                credentials._vault.__wrapped__()
