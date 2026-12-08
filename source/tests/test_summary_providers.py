import http.client
import io
import json
import threading
import unittest
from unittest.mock import Mock, patch

import summary_providers as providers
from summary_runtime import SummaryOutputLimitError


KEY = "synthetic-fixture-value"
RESULT = '{"summary":"Synthetic result"}'
CHAT_RESPONSE = {"choices": [{"finish_reason": "stop", "message": {"content": RESULT}}]}


class _ResponseSocket:
    def __init__(self, payload):
        self.payload = payload

    def makefile(self, mode):
        return io.BytesIO(self.payload)


def _wire_response(status, body, headers=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode("utf-8")
    if headers is None:
        headers = f"Content-Length: {len(body)}\r\n"
    socket = _ResponseSocket(f"HTTP/1.1 {status} Fixture\r\n{headers}\r\n".encode("ascii") + body)
    response = http.client.HTTPResponse(socket)
    response.begin()
    return response


class ProviderTests(unittest.TestCase):
    def exchange(self, provider, model, response):
        connection = Mock()
        connection.getresponse.return_value = response
        with patch.object(providers.http.client, "HTTPSConnection", return_value=connection) as https:
            result = providers.generate(provider, model, KEY, "Return JSON.", "Synthetic transcript.")
        connection.close.assert_called_once()
        return result, https.call_args.args[0], connection.request.call_args

    def test_each_provider_uses_its_own_protocol(self):
        cases = (
            ("openai", "fixture-model", "api.openai.com", "/v1/chat/completions",
             "Authorization", f"Bearer {KEY}", CHAT_RESPONSE),
            ("openrouter", "fixture/model:free", "openrouter.ai", "/api/v1/chat/completions",
             "Authorization", f"Bearer {KEY}", CHAT_RESPONSE),
            ("anthropic", "fixture-model", "api.anthropic.com", "/v1/messages", "x-api-key", KEY,
             {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": "ignored"},
                                                    {"type": "text", "text": RESULT}]}),
            ("gemini", "models/fixture-model", "generativelanguage.googleapis.com",
             "/v1beta/models/fixture-model:generateContent", "x-goog-api-key", KEY,
             {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                 {"text": "ignored", "thought": True}, {"text": RESULT},
             ]}}]}),
        )
        for provider, model, host, path, header, value, payload in cases:
            with self.subTest(provider=provider):
                result, destination, request = self.exchange(provider, model, _wire_response(200, payload))
                self.assertEqual(result, RESULT)
                self.assertEqual(destination, host)
                self.assertEqual(request.args, ("POST", path))
                self.assertEqual(request.kwargs["headers"][header], value)
                self.assertEqual(request.kwargs["headers"]["Content-Type"], "application/json")
                wire = request.kwargs["body"]
                self.assertNotIn(KEY.encode("ascii"), wire)
                self.assertIn(b"Return JSON.", wire)
                self.assertIn(b"Synthetic transcript.", wire)
                body = json.loads(wire)
                if provider != "gemini":
                    self.assertEqual(body["model"], model)
                if provider == "openai":
                    self.assertIs(body["store"], False)
                if provider == "anthropic":
                    self.assertEqual(request.kwargs["headers"]["anthropic-version"], "2023-06-01")

    def test_http_errors_never_surface_the_provider_payload(self):
        cases = (
            ("openai", 401, "chave de API"),
            ("anthropic", 403, "não tem acesso"),
            ("openrouter", 402, "faturamento"),
            ("openai", 404, "ID do modelo"),
            ("openrouter", 429, "limite de uso"),
            ("openai", 503, "indisponível"),
            ("gemini", 400, "chave de API"),
        )
        for provider, status, message in cases:
            with self.subTest(provider=provider, status=status):
                response = _wire_response(status, {"error": {"message": KEY, "details": [{"reason": "API_KEY_INVALID"}]}})
                with self.assertRaisesRegex(providers.SummaryProviderError, message) as caught:
                    self.exchange(provider, "fixture", response)
                self.assertNotIn(KEY, str(caught.exception))

    def test_redirect_cannot_disclose_authentication(self):
        connection = Mock()
        connection.getresponse.return_value = _wire_response(307, b"", "Location: https://example.invalid/\r\n")
        with patch.object(providers.http.client, "HTTPSConnection", return_value=connection) as https:
            with self.assertRaisesRegex(providers.SummaryProviderError, "Nenhum redirecionamento"):
                providers.generate("openai", "fixture", KEY, "system", "prompt")
        https.assert_called_once()
        self.assertEqual(https.call_args.args[0], "api.openai.com")
        connection.request.assert_called_once()
        connection.close.assert_called_once()

    def test_invalid_or_truncated_output_is_rejected(self):
        cases = (
            ("openai", b"not json"),
            ("anthropic", {"stop_reason": "refusal", "content": [{"type": "text", "text": RESULT}]}),
            ("gemini", {"candidates": [{"finishReason": "SAFETY"}]}),
            ("openrouter", {"choices": [{"finish_reason": "stop", "message": {"content": None}}]}),
            ("openai", {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"summary": KEY})}}]}),
        )
        for provider, body in cases:
            with self.subTest(provider=provider):
                with self.assertRaisesRegex(providers.SummaryProviderError, "resposta inválida") as caught:
                    self.exchange(provider, "fixture", _wire_response(200, body))
                self.assertNotIn(KEY, str(caught.exception))

        self.assertTrue(providers._contains_key(r'{"summary":"synthetic-fixture-valu\u0065"}', KEY))
        truncated = {"choices": [{"finish_reason": "length", "message": {"content": RESULT}}]}
        with self.assertRaises(SummaryOutputLimitError):
            self.exchange("openai", "fixture", _wire_response(200, truncated))

    def test_payloads_are_bounded_before_parsing(self):
        with patch.object(providers.http.client, "HTTPSConnection") as https:
            with self.assertRaisesRegex(providers.SummaryProviderError, "excedeu o limite"):
                providers.generate("openai", "fixture", KEY, "system", "🌿" * providers._MAX_REQUEST_BYTES)
        https.assert_not_called()
        with patch.object(providers, "_MAX_RESPONSE_BYTES", 128):
            for headers in (None, ""):
                with self.subTest(headers=headers):
                    with self.assertRaisesRegex(providers.SummaryProviderError, "resposta inválida"):
                        self.exchange("openai", "fixture", _wire_response(200, b" " * 129, headers))

    def test_model_urls_and_headers_reject_invalid_input(self):
        with patch.object(providers.http.client, "HTTPSConnection") as https:
            for model in ("https://example.invalid", "models/../fixture", "models/fixture?x=1", "models/a\n"):
                with self.subTest(model=model):
                    with self.assertRaisesRegex(providers.SummaryProviderError, "ID de modelo válido"):
                        providers.generate("gemini", model, KEY, "system", "prompt")
            with self.assertRaisesRegex(providers.SummaryProviderError, "chave de API válida"):
                providers.generate("openai", "fixture", KEY + "\r\n", "system", "prompt")
        https.assert_not_called()

    def test_cancel_before_request_and_while_waiting(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(providers.http.client, "HTTPSConnection") as https:
            with self.assertRaisesRegex(providers.SummaryProviderError, "cancelado"):
                providers.generate("openai", "fixture", KEY, "system", "prompt", cancelled)
        https.assert_not_called()

        release = threading.Event()
        finished = threading.Event()
        cancelled.clear()

        def exchange(provider, host, path, headers, body, cancel_event, deadline):
            cancel_event.set()
            release.wait(2)
            finished.set()
            return CHAT_RESPONSE

        with patch.object(providers, "_exchange", side_effect=exchange):
            try:
                with self.assertRaisesRegex(providers.SummaryProviderError, "cancelado"):
                    providers.generate("openai", "fixture", KEY, "system", "prompt", cancelled)
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_network_exception_has_no_payload_or_cause_in_traceback(self):
        connection = Mock()
        connection.connect.side_effect = OSError(KEY)
        with patch.object(providers.http.client, "HTTPSConnection", return_value=connection):
            with self.assertRaisesRegex(providers.SummaryProviderError, "conexão") as caught:
                providers.generate("openai", "fixture", KEY, "system", "prompt")
        self.assertNotIn(KEY, str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)
        connection.close.assert_called_once()
