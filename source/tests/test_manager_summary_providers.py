"""Summary settings may expose credential presence, never credential values."""

import json
import unittest
from unittest.mock import patch

from manager_bridge import RpcFailure
from manager_summary_providers import SummaryProviderActions
from summary_credentials import SummaryCredentialError


class SummaryProviderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.raw = {"other_setting": True}
        self.keys = {}

        def persist(changes):
            self.raw.update(changes)
            return True

        self.actions = SummaryProviderActions(lambda: dict(self.raw), persist)
        self.vault = self.enterContext(patch("manager_summary_providers.vault"))
        self.vault.SummaryCredentialError = SummaryCredentialError
        self.vault.has_key.side_effect = self.keys.__contains__
        self.vault.set_key.side_effect = self.keys.__setitem__
        self.vault.delete_key.side_effect = self.keys.__delitem__

    def test_default_and_missing_key(self):
        self.assertEqual(self.actions.settings({})["provider"], "local")
        with self.assertRaises(RpcFailure):
            self.actions.save({"provider": "openai", "model": "example-model"})
        self.assertEqual(self.raw, {"other_setting": True})

    def test_write_only_key_lifecycle(self):
        for secret in ("sample-first", "sample-replacement"):
            view = self.actions.set_key({"provider": "gemini", "key": secret})
            self.assertTrue(view["keys"]["gemini"])
            self.assertNotIn(secret, json.dumps([view, self.raw]))
        state = self.actions.save({"provider": "gemini", "model": "example-model", "key": "discard-extra-field"})
        self.assertEqual(state["provider"], "gemini")
        self.assertEqual(self.raw, {"other_setting": True, "meeting_summary_provider": "gemini",
                                    "meeting_summary_api_model": "example-model"})
        self.assertFalse(self.actions.delete_key({"provider": "gemini"})["keys"]["gemini"])

    def test_local_is_available_with_an_inaccessible_vault(self):
        self.vault.has_key.side_effect = SummaryCredentialError("unavailable")
        view = self.actions.save({"provider": "local"})
        self.assertFalse(view["keyStoreAvailable"])
        self.assertEqual(view["provider"], "local")

    def test_credential_failure_does_not_escape_into_diagnostics(self):
        self.vault.set_key.side_effect = OSError("synthetic-sensitive-value")
        with self.assertRaises(RpcFailure) as error:
            self.actions.set_key({"provider": "openrouter", "key": "synthetic-sensitive-value"})
        self.assertNotIn("synthetic-sensitive-value", str(error.exception))
        self.assertFalse(error.exception.detail)

    def test_invalid_arguments_rejected_before_writing_to_vault(self):
        for provider, key in (("local", "unused"), ("unlisted", "unused"), ("openai", "line\nbreak")):
            with self.subTest(provider=provider), self.assertRaises(RpcFailure):
                self.actions.set_key({"provider": provider, "key": key})
        self.vault.set_key.assert_not_called()
