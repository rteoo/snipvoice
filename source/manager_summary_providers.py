"""Settings bridge for summary routing and write-only API credentials."""

import threading

import summary_credentials as vault
from i18n import tr
from manager_bridge import INVALID_PARAMS, RpcFailure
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
            try:
                keys = {provider: vault.has_key(provider) for provider in PROVIDERS}
                available = True
            except vault.SummaryCredentialError:
                keys = dict.fromkeys(PROVIDERS, False)
                available = False
            return {"provider": provider, "model": model,
                    "keys": keys, "keyStoreAvailable": available}

    def save(self, params):
        provider = self._provider(params, allow_local=True)
        model = params.get("model", "")
        with self._lock:
            if provider == "local":
                model = ""
            else:
                if not isinstance(model, str) or not is_valid_model(provider, model):
                    raise RpcFailure(tr("Informe um identificador de modelo válido."), code=INVALID_PARAMS)
                if not self._vault_operation(vault.has_key, provider):
                    raise RpcFailure(tr("Salve uma chave de API para este provedor primeiro."), code=INVALID_PARAMS)
            if not self._save_settings({"meeting_summary_provider": provider, "meeting_summary_api_model": model}):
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
