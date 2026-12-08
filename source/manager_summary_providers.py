"""Settings bridge for summary routing and write-only API credentials."""

import threading

import summary_credentials as vault
from i18n import tr
from manager_bridge import INVALID_PARAMS, RpcFailure
from meeting_settings import resolve_summary_route
from summary_catalog import is_known_summary_model, summary_catalog
from summary_providers import PROVIDERS, is_valid_key, is_valid_model


class SummaryProviderActions:
    def __init__(self, settings_getter, save_settings):
        self._settings_getter = settings_getter
        self._save_settings = save_settings
        self._lock = threading.RLock()

    def methods(self):
        return {
            "summary.providerSettings": self.settings,
            "summary.saveProvider": self.save,
            "summary.setKey": self.set_key,
            "summary.deleteKey": self.delete_key,
        }

    def _provider(self, params, *, allow_local=False):
        provider = params.get("provider")
        if provider not in PROVIDERS and not (allow_local and provider == "local"):
            raise RpcFailure(tr("Escolha um provedor de resumo válido."), code=INVALID_PARAMS)
        return provider

    def settings(self, _params):
        with self._lock:
            raw = self._settings_getter()
            provider = raw.get("meeting_summary_provider", "local")
            if provider not in PROVIDERS:
                provider = "local"
            model = raw.get("meeting_summary_api_model", "")
            if not is_valid_model(provider, model):
                model = ""
            _, local_model = resolve_summary_route({"meeting_summary_model": raw.get("meeting_summary_model")})
            local_models = [{"id": entry["id"], "label": tr(entry["label"])} for entry in summary_catalog()]
            try:
                keys = {provider: vault.has_key(provider) for provider in PROVIDERS}
                available = True
            except vault.SummaryCredentialError:
                keys = dict.fromkeys(PROVIDERS, False)
                available = False
            return {"provider": provider, "model": model, "localModel": local_model, "localModels": local_models,
                    "keys": keys, "keyStoreAvailable": available}

    def save(self, params):
        provider = self._provider(params, allow_local=True)
        payload = {"meeting_summary_provider": provider, "meeting_summary_api_model": ""}
        with self._lock:
            if provider == "local":
                if "localModel" in params:
                    model = params["localModel"]
                    if not isinstance(model, str) or not is_known_summary_model(model):
                        raise RpcFailure(tr("O modelo de resumo selecionado não existe no catálogo."),
                                         code=INVALID_PARAMS)
                    payload["meeting_summary_model"] = model
            else:
                model = params.get("model", "")
                if not isinstance(model, str) or not is_valid_model(provider, model):
                    raise RpcFailure(tr("Informe um identificador de modelo válido."), code=INVALID_PARAMS)
                if not self._vault_operation(vault.has_key, provider):
                    raise RpcFailure(tr("Salve uma chave de API para este provedor primeiro."), code=INVALID_PARAMS)
                payload["meeting_summary_api_model"] = model
            if not self._save_settings(payload):
                raise RpcFailure(tr("Não foi possível salvar. Tente novamente."))
            return self.settings({})

    @staticmethod
    def _vault_operation(operation, *args):
        try:
            return operation(*args)
        except Exception:
            # The bridge normally logs exception details. A native credential
            # failure must never echo the arguments passed to the operation.
            raise RpcFailure(tr("O cofre de credenciais não está disponível. Desbloqueie-o e tente novamente.")) from None

    def set_key(self, params):
        provider = self._provider(params)
        key = params.get("key")
        if not is_valid_key(key):
            raise RpcFailure(tr("Informe uma chave de API válida."), code=INVALID_PARAMS)
        with self._lock:
            self._vault_operation(vault.set_key, provider, key)
            return self.settings({})

    def delete_key(self, params):
        provider = self._provider(params)
        with self._lock:
            self._vault_operation(vault.delete_key, provider)
            return self.settings({})
