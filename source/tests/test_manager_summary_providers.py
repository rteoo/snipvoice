"""Summary settings may expose credential presence, never credential values."""

import json
import unittest
from unittest.mock import patch

from manager_bridge import INVALID_PARAMS, RpcFailure
from manager_summary_providers import SummaryProviderActions
from meeting_settings import resolve_summary_route
from summary_catalog import DEFAULT_SUMMARY_MODEL, summary_catalog
from summary_credentials import SummaryCredentialError


class SummaryProviderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.raw = {"other_setting": True}
        self.keys = {}
        self.persisted = []

        def persist(changes):
            self.persisted.append(changes)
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

    def test_local_model_choices_and_legacy_selection(self):
        self.raw.update(meeting_summary_provider="gemini", meeting_summary_api_model="example-model",
                        meeting_summary_model="gemma-3-1b-q4")
        view = self.actions.settings({})
        self.assertEqual(view["provider"], "gemini")
        self.assertEqual(view["localModel"], "gemma-4-e2b-q4")
        self.assertEqual([choice["id"] for choice in view["localModels"]],
                         [entry["id"] for entry in summary_catalog()])
        self.assertTrue(all(choice["label"] for choice in view["localModels"]))
        self.raw["meeting_summary_model"] = "unlisted"
        self.assertEqual(self.actions.settings({})["localModel"], DEFAULT_SUMMARY_MODEL)

    def test_local_provider_and_model_share_a_save_and_update_the_effective_route(self):
        self.raw.update(meeting_summary_provider="gemini", meeting_summary_api_model="example-model")
        result = self.actions.save({"provider": "local", "localModel": "gemma-4-e2b-q4"})
        self.assertEqual(self.persisted, [{"meeting_summary_provider": "local", "meeting_summary_api_model": "",
                                           "meeting_summary_model": "gemma-4-e2b-q4"}])
        self.assertEqual(result["localModel"], "gemma-4-e2b-q4")
        self.assertEqual(resolve_summary_route(self.raw), ("local", "gemma-4-e2b-q4"))
        self.vault.set_key("gemini", "sample-key")
        self.actions.save({"provider": "gemini", "model": "example-model", "localModel": DEFAULT_SUMMARY_MODEL})
        self.actions.save({"provider": "local"})
        self.assertNotIn("meeting_summary_model", self.persisted[1])
        self.assertNotIn("meeting_summary_model", self.persisted[2])
        self.assertEqual(resolve_summary_route(self.raw), ("local", "gemma-4-e2b-q4"))

    def test_invalid_local_model_is_refused_before_saving(self):
        for model in ("unlisted", None, ["gemma-4-e2b-q4"]):
            with self.subTest(model=model):
                with self.assertRaises(RpcFailure) as error:
                    self.actions.save({"provider": "local", "localModel": model})
                self.assertEqual(error.exception.code, INVALID_PARAMS)
        self.assertEqual(self.persisted, [])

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
