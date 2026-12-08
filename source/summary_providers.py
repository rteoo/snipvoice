"""Fixed-origin HTTPS adapters for opt-in meeting summary providers."""

from concurrent.futures import Future
import http.client
import json
import re
import threading
import time

from i18n import N_, tr
from summary_runtime import SummaryOutputLimitError


PROVIDERS = ("openai", "anthropic", "gemini", "openrouter")
MAX_KEY_BYTES = 2560  # Windows CRED_MAX_CREDENTIAL_BLOB_SIZE.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9][A-Za-z0-9_.:-]*)?")
_GEMINI_ID = re.compile(r"(?:models/)?[A-Za-z0-9][A-Za-z0-9_.-]*")

# ceiling: bound the input, output, and active connections for a summary turn.
# Revisit after measuring payload and latency on representative long meetings.
_MAX_REQUEST_BYTES = 256 * 1024
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_OUTPUT_TOKENS = 2048
_REQUEST_SECONDS = 90
_CONNECT_SECONDS = 20
_READ_SIZE = 16 * 1024
_ACTIVE_REQUESTS = threading.BoundedSemaphore(4)

_BAD_OUTPUT = N_("O provedor de resumo retornou uma resposta inválida. Escolha um modelo compatível com saída JSON.")
_NETWORK = N_("Não foi possível conectar ao provedor de resumo. Verifique a conexão e tente novamente.")
_TIMEOUT = N_("O provedor de resumo demorou demais para responder. Tente novamente.")
_CANCELLED = N_("O resumo foi cancelado; o resumo anterior foi preservado.")
_LIMIT = N_("O resumo atingiu o limite de geração antes de terminar; o resultado anterior foi preservado.")
_REQUEST_ERROR = N_("O provedor rejeitou o pedido de resumo. Confira o ID e os limites do modelo.")
_STATUS_ERRORS = {
    400: _REQUEST_ERROR,
    401: N_("O provedor de resumo rejeitou a chave de API. Confira ou substitua a chave salva."),
    402: N_("O provedor de resumo recusou a cobrança. Confira o saldo e o faturamento da conta."),
    403: N_("A chave de API não tem acesso ao provedor de resumo ou ao modelo selecionado."),
    404: N_("O modelo de resumo não está disponível no provedor. Confira o ID do modelo."),
    408: _TIMEOUT,
    413: N_("O pedido de resumo excedeu o limite do provedor. Escolha um modelo com mais contexto."),
    422: _REQUEST_ERROR,
    429: N_("O provedor de resumo atingiu o limite de uso. Aguarde ou confira a cota da conta."),
    504: _TIMEOUT,
}


class SummaryProviderError(RuntimeError):
    """A safe, user-facing failure from a summary provider."""


def is_valid_model(provider, model):
    """Validate an explicit model ID without querying or changing the provider."""
    if provider not in PROVIDERS or not isinstance(model, str) or len(model) > 200:
        return False
    pattern = _GEMINI_ID if provider == "gemini" else _MODEL_ID
    return pattern.fullmatch(model) is not None


def is_valid_key(key):
    return (isinstance(key, str) and 0 < len(key) <= MAX_KEY_BYTES
            and all("!" <= char <= "~" for char in key))


def _request_data(provider, model, key, system, prompt):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if provider == "anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        return "api.anthropic.com", "/v1/messages", headers, {
            "model": model, "max_tokens": _MAX_OUTPUT_TOKENS, "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
    if provider == "gemini":
        headers["x-goog-api-key"] = key
        path = f"/v1beta/models/{model.removeprefix('models/')}:generateContent"
        return "generativelanguage.googleapis.com", path, headers, {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": _MAX_OUTPUT_TOKENS,
                                 "responseMimeType": "application/json"},
        }
    headers["Authorization"] = f"Bearer {key}"
    body = {
        "model": model, "max_completion_tokens": _MAX_OUTPUT_TOKENS,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    }
    if provider == "openai":
        body.update({"response_format": {"type": "json_object"}, "store": False})
        return "api.openai.com", "/v1/chat/completions", headers, body
    return "openrouter.ai", "/api/v1/chat/completions", headers, body


def _check_stop(cancel_event, deadline):
    if cancel_event is not None and cancel_event.is_set():
        raise SummaryProviderError(tr(_CANCELLED))
    if time.monotonic() >= deadline:
        raise SummaryProviderError(tr(_TIMEOUT))


def _read_response(response, cancel_event, deadline):
    expected = response.length
    if expected is not None and expected > _MAX_RESPONSE_BYTES:
        raise SummaryProviderError(tr(_BAD_OUTPUT))
    contents = bytearray()
    while True:
        _check_stop(cancel_event, deadline)
        chunk = response.read1(min(_READ_SIZE, _MAX_RESPONSE_BYTES + 1 - len(contents)))
        if not chunk:
            break
        contents.extend(chunk)
        if len(contents) > _MAX_RESPONSE_BYTES:
            raise SummaryProviderError(tr(_BAD_OUTPUT))
    if expected is not None and len(contents) != expected:
        raise SummaryProviderError(tr(_BAD_OUTPUT))
    return contents


def _decode_response(contents):
    try:
        response = json.loads(contents.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise SummaryProviderError(tr(_BAD_OUTPUT)) from None
    if not isinstance(response, dict):
        raise SummaryProviderError(tr(_BAD_OUTPUT))
    return response


def _raise_http_error(status):
    if 300 <= status < 400:
        raise SummaryProviderError(tr("O provedor de resumo redirecionou o pedido. Nenhum redirecionamento foi seguido."))
    if status in _STATUS_ERRORS:
        raise SummaryProviderError(tr(_STATUS_ERRORS[status]))
    if 500 <= status < 600:
        raise SummaryProviderError(tr("O provedor de resumo está indisponível. Tente novamente mais tarde."))
    raise SummaryProviderError(tr(_REQUEST_ERROR))


def _invalid_gemini_key(response, cancel_event, deadline):
    try:
        error = _decode_response(_read_response(response, cancel_event, deadline)).get("error", {})
        return any(detail.get("reason") == "API_KEY_INVALID" for detail in error.get("details", []))
    except (AttributeError, TypeError, SummaryProviderError):
        _check_stop(cancel_event, deadline)
        return False


def _exchange(provider, host, path, headers, body, cancel_event, deadline):
    # A direct HTTPS connection has no automatic redirect or proxy handling.
    connection = http.client.HTTPSConnection(host, timeout=_CONNECT_SECONDS)
    try:
        _check_stop(cancel_event, deadline)
        connection.connect()
        _check_stop(cancel_event, deadline)
        connection.sock.settimeout(max(0.001, deadline - time.monotonic()))
        connection.request("POST", path, body=body, headers=headers)
        with connection.getresponse() as response:
            _check_stop(cancel_event, deadline)
            if response.status != 200:
                if provider == "gemini" and response.status == 400:
                    if _invalid_gemini_key(response, cancel_event, deadline):
                        _raise_http_error(401)
                _raise_http_error(response.status)
            return _decode_response(_read_response(response, cancel_event, deadline))
    except TimeoutError:
        raise SummaryProviderError(tr(_TIMEOUT)) from None
    except (OSError, http.client.HTTPException):
        raise SummaryProviderError(tr(_NETWORK)) from None
    finally:
        connection.close()


def _generate_request(provider, host, path, headers, body, cancel_event, deadline):
    if not _ACTIVE_REQUESTS.acquire(blocking=False):
        raise SummaryProviderError(tr("Há pedidos de resumo em andamento. Aguarde um momento e tente novamente."))
    result = Future()

    def run():
        try:
            result.set_result(_exchange(provider, host, path, headers, body, cancel_event, deadline))
        except SummaryProviderError as error:
            result.set_exception(error)
        except Exception:
            # Do not forward unexpected transport exceptions containing headers or body.
            result.set_exception(SummaryProviderError(tr(_NETWORK)))
        finally:
            _ACTIVE_REQUESTS.release()

    try:
        threading.Thread(target=run, name="summary-https", daemon=True).start()
    except RuntimeError:
        _ACTIVE_REQUESTS.release()
        raise SummaryProviderError(tr(_NETWORK)) from None
    # A cancelled caller can return even while the bounded socket I/O finishes.
    while True:
        _check_stop(cancel_event, deadline)
        try:
            return result.result(timeout=min(0.1, max(0, deadline - time.monotonic())))
        except TimeoutError:
            continue


def _response_text(provider, response):
    try:
        if "error" in response:
            code = response["error"].get("code")
            if type(code) is int and 400 <= code < 600:
                _raise_http_error(code)
            raise SummaryProviderError(tr(_BAD_OUTPUT))
        if provider == "anthropic":
            reason = response["stop_reason"]
            if reason == "max_tokens":
                raise SummaryOutputLimitError(tr(_LIMIT))
            if reason not in {"end_turn", "stop_sequence"}:
                raise SummaryProviderError(tr(_BAD_OUTPUT))
            text = "".join(part["text"] for part in response["content"] if part["type"] == "text")
        elif provider == "gemini":
            candidate = response["candidates"][0]
            reason = candidate["finishReason"]
            if reason == "MAX_TOKENS":
                raise SummaryOutputLimitError(tr(_LIMIT))
            if reason != "STOP":
                raise SummaryProviderError(tr(_BAD_OUTPUT))
            text = "".join(part["text"] for part in candidate["content"]["parts"]
                           if "text" in part and not part.get("thought"))
        else:
            choice = response["choices"][0]
            if choice["finish_reason"] == "length":
                raise SummaryOutputLimitError(tr(_LIMIT))
            if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
                raise SummaryProviderError(tr(_BAD_OUTPUT))
            text = choice["message"]["content"]
        if not isinstance(text, str) or not text.strip():
            raise SummaryProviderError(tr(_BAD_OUTPUT))
        text.encode("utf-8")
        return text
    except (AttributeError, IndexError, KeyError, TypeError, UnicodeError):
        raise SummaryProviderError(tr(_BAD_OUTPUT)) from None


def _contains_key(text, key):
    if key in text:
        return True
    try:
        document = json.loads(text)
        canonical = json.dumps(document, ensure_ascii=False)
    except (ValueError, RecursionError):
        return False
    return json.dumps(key)[1:-1] in canonical


def generate(provider, model, key, system, prompt, cancel_event=None):
    """Generate one summary response using only the selected provider and model."""
    deadline = time.monotonic() + _REQUEST_SECONDS
    _check_stop(cancel_event, deadline)
    if not is_valid_model(provider, model):
        raise SummaryProviderError(tr("Informe um ID de modelo válido para o provedor de resumo selecionado."))
    if not is_valid_key(key):
        raise SummaryProviderError(tr("Salve uma chave de API válida para o provedor de resumo selecionado."))
    if (not isinstance(system, str) or not isinstance(prompt, str)
            or len(system) + len(prompt) > _MAX_REQUEST_BYTES):
        raise SummaryProviderError(tr(_STATUS_ERRORS[413]))
    host, path, headers, payload = _request_data(provider, model, key, system, prompt)
    try:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeError:
        raise SummaryProviderError(tr("O texto enviado ao provedor de resumo contém caracteres inválidos.")) from None
    if len(body) > _MAX_REQUEST_BYTES:
        raise SummaryProviderError(tr(_STATUS_ERRORS[413]))
    _check_stop(cancel_event, deadline)
    response = _generate_request(provider, host, path, headers, body, cancel_event, deadline)
    _check_stop(cancel_event, deadline)
    text = _response_text(provider, response)
    if _contains_key(text, key):
        raise SummaryProviderError(tr(_BAD_OUTPUT))
    return text
