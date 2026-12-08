import { RpcError, type Bridge } from "../bridge";
import { button, h } from "../dom";
import { tr } from "../i18n";
import type { SummaryProvider, SummaryProviderSettings } from "../types";

export const SUMMARY_PROVIDERS: Record<SummaryProvider, string> = {
  local: "Local",
  openai: "OpenAI",
  anthropic: "Anthropic",
  gemini: "Google AI Studio (Gemini)",
  openrouter: "OpenRouter",
};

const STORE_UNAVAILABLE = "O cofre de credenciais não está disponível. Desbloqueie-o e tente novamente.";

export class SummaryProviderSettingsCard {
  readonly element = h("section", { class: "card stack-sm settings-summary-provider" });
  private readonly provider = h("select", { attrs: { id: "summary-provider" } });
  private readonly localModel = h("select", { attrs: { id: "summary-local-model" } });
  private readonly localFields = h("div", {}, h("label", { class: "field" }, h("span", { text: tr("Modelo de resumo local") }), this.localModel));
  private readonly model = h("input", { attrs: { type: "text", autocomplete: "off", spellcheck: "false", maxlength: 200 } });
  private readonly key = h("input", { attrs: { type: "password", autocomplete: "off", spellcheck: "false", maxlength: 2560, "aria-describedby": "summary-key-status" } });
  private readonly keyStatus = h("p", { class: "caption", attrs: { id: "summary-key-status" } });
  private readonly downstream = h("p", { class: "caption", text: tr("O OpenRouter pode enviar o texto a outro provedor que execute o modelo escolhido.") });
  private readonly active = h("p", { class: "caption" });
  private readonly status = h("p", { class: "caption", attrs: { role: "status" } });
  private readonly save = button(tr("Salvar provedor"), () => void this.saveProvider(), "primary");
  private readonly discard = button(tr("Descartar"), () => this.resetDraft(), "quiet");
  private readonly saveKey = button(tr("Salvar chave de API"), () => void this.writeKey());
  private readonly deleteKey = button(tr("Remover chave de API"), () => void this.writeKey(true), "quiet");
  private readonly retry = button(tr("Tentar novamente"), () => void this.request("summary.providerSettings", {}, "", !this.view));
  private readonly remoteFields = h(
    "div",
    {},
    h("p", {
      class: "caption",
      attrs: { id: "summary-provider-disclosure" },
      text: tr("Ao salvar um provedor externo, os resumos automáticos e manuais enviam o texto da transcrição ao serviço escolhido e podem gerar cobranças. Selecione Local e salve para interromper novos envios."),
    }),
    h("label", { class: "field" }, h("span", { text: tr("Identificador do modelo") }), this.model),
    h("label", { class: "field" }, h("span", { text: tr("Chave de API") }), this.key),
    this.keyStatus,
    h("div", { class: "btn-row" }, this.saveKey, this.deleteKey),
    this.downstream,
  );
  private view: SummaryProviderSettings | null = null;
  private busy = false;

  constructor(private readonly bridge: Bridge) {
    for (const [id, label] of Object.entries(SUMMARY_PROVIDERS)) {
      this.provider.append(h("option", { text: tr(label), attrs: { value: id } }));
    }
    this.provider.addEventListener("change", () => {
      this.clearKey();
      this.model.value = this.provider.value === this.view?.provider ? this.view.model : "";
      this.status.textContent = "";
      this.sync();
    });
    this.model.addEventListener("input", () => this.sync());
    this.localModel.addEventListener("change", () => this.sync());
    this.key.addEventListener("input", () => this.sync());
    this.element.append(
      h("h2", { text: tr("Geração de resumos") }),
      this.active,
      h("div", { class: "field" }, h("label", { text: tr("Provedor de resumo"), attrs: { for: "summary-provider" } }), this.provider),
      this.localFields, this.remoteFields,
      h("div", { class: "btn-row" }, this.discard, this.save, this.retry),
      this.status,
    );
    this.sync();
  }

  get dirty(): boolean {
    return !!this.view && (this.provider.value !== this.view.provider || (this.provider.value === "local"
      ? this.localModel.value !== this.view.localModel : this.model.value.trim() !== this.view.model));
  }

  clearKey(): void {
    this.key.value = "";
    this.sync();
  }

  async load(): Promise<void> {
    if (this.dirty || this.busy) return;
    await this.request("summary.providerSettings", {}, "", true);
  }

  private resetDraft(): void {
    if (!this.view) return;
    this.provider.value = this.view.provider;
    this.model.value = this.view.model;
    this.localModel.value = this.view.localModel;
    this.status.textContent = "";
    this.clearKey();
  }

  private sync(): void {
    const provider = this.provider.value as SummaryProvider;
    const local = provider === "local";
    const keySaved = !local && this.view?.keys[provider] === true;
    const vaultUnavailable = this.view?.keyStoreAvailable === false;
    const disabled = this.busy || !this.view;
    this.remoteFields.hidden = local || !this.view;
    if (this.remoteFields.hidden) this.provider.removeAttribute("aria-describedby");
    else this.provider.setAttribute("aria-describedby", "summary-provider-disclosure");
    this.localFields.hidden = !local || !this.view;
    this.localModel.disabled = disabled;
    this.downstream.hidden = provider !== "openrouter";
    this.provider.disabled = disabled;
    this.model.disabled = disabled;
    this.key.disabled = disabled || vaultUnavailable;
    this.save.disabled = disabled || !this.dirty || (!local && (!this.model.value.trim() || !keySaved));
    this.discard.disabled = disabled || !this.dirty;
    this.saveKey.disabled = disabled || vaultUnavailable || !this.key.value.trim();
    this.deleteKey.disabled = disabled || vaultUnavailable || !keySaved;
    this.retry.hidden = this.busy || (!!this.view && !vaultUnavailable);
    this.keyStatus.textContent = vaultUnavailable
      ? tr(STORE_UNAVAILABLE)
      : keySaved ? tr("Chave de API salva") : tr("Nenhuma chave de API salva");
    this.active.textContent = this.view
      ? tr("Provedor ativo: {provider}", { provider: tr(SUMMARY_PROVIDERS[this.view.provider]) })
      : "";
  }

  private async saveProvider(): Promise<void> {
    const provider = this.provider.value;
    const model = provider === "local" ? "" : this.model.value.trim();
    this.clearKey();
    const params: Record<string, unknown> = { provider };
    if (provider !== "local") params.model = model;
    else if (this.localModel.value !== this.view?.localModel) params.localModel = this.localModel.value;
    await this.request("summary.saveProvider", params, tr("Provedor de resumo salvo."), true);
  }

  private async writeKey(remove = false): Promise<void> {
    const provider = this.provider.value;
    const key = this.key.value.trim();
    this.clearKey();
    if (remove) {
      await this.request("summary.deleteKey", { provider }, tr("Chave de API removida."));
    } else {
      await this.request("summary.setKey", { provider, key }, tr("Chave de API salva."));
    }
  }

  private async request(method: string, params: Record<string, unknown>, receipt: string, resetDraft = false): Promise<void> {
    if (this.busy) return;
    this.busy = true;
    this.status.textContent = tr(method === "summary.providerSettings" ? "Carregando…" : "Salvando…");
    this.sync();
    try {
      this.view = await this.bridge.call<SummaryProviderSettings>(method, params);
      if (resetDraft) {
        this.provider.value = this.view.provider;
        this.model.value = this.view.model;
        this.localModel.replaceChildren(...this.view.localModels.map(({ id, label }) =>
          h("option", { text: label, attrs: { value: id } })));
        this.localModel.value = this.view.localModel;
      }
      this.status.textContent = receipt;
    } catch (error) {
      this.status.textContent = error instanceof RpcError ? error.message : tr("Não foi possível concluir a operação");
    } finally {
      this.busy = false;
      this.sync();
    }
  }
}
