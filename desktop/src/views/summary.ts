// Resumo: the newest summary, generated again with a format and an optional focus.
// Formats are managed in Configurações › Gravação.
import { RpcError, type Bridge } from "../bridge";
import { button, flashCopied, h, iconButton, ICONS, replace } from "../dom";
import { tr } from "../i18n";
import type { SummaryView } from "../types";
import { copyText, type MessageSlot } from "../ui";
import { SUMMARY_PROVIDERS } from "./settings-summary-provider";

const MAX_FOCUS = 600;
export const CANCELLED = -32001;

/** Headings end with ":" and bullets start with "• " in the engine's summary text. */
export function summaryBody(text: string): HTMLElement {
  const article = h("article", { class: "summary selectable", attrs: { tabindex: 0 } });
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    if (line.startsWith("• ")) article.append(h("p", { class: "bullet", text: line.slice(2) }));
    else if (line.endsWith(":")) article.append(h("h3", { text: line.slice(0, -1) }));
    else article.append(h("p", { text: line }));
  }
  return article;
}

export class SummaryPanel {
  readonly element = h("div", { class: "section-body stack" });
  private sessionId: string | null = null;
  private view: SummaryView | null = null;
  private transcriptReady: boolean | null = null;
  private profileId = "";
  private focusText = "";
  private pending: string | null = null;
  private token = 0;

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
    private readonly openTranscript: () => void,
    private readonly openSettings: () => void,
  ) {}

  show(sessionId: string, view: SummaryView | null, transcriptReady: boolean | null): void {
    if (sessionId !== this.sessionId) {
      this.focusText = "";
      this.profileId = "";
    }
    this.sessionId = sessionId;
    this.view = view;
    this.transcriptReady = transcriptReady;
    const usable = view?.profiles.filter((profile) => !profile.disabled) ?? [];
    if (view && !usable.some((profile) => profile.id === this.profileId)) this.profileId = usable.some((profile) => profile.id === view.profileId) ? view.profileId : usable[0]?.id ?? "";
    this.render();
  }

  private render(): void {
    const view = this.view;
    if (!view) {
      replace(this.element, h("p", { class: "caption", text: tr("Carregando resumo…") }));
      return;
    }
    const busy = this.pending !== null;
    const here = this.pending === this.sessionId;
    const provider = view.summaryProvider;
    const remote = provider && provider !== "local" ? SUMMARY_PROVIDERS[provider] : "";
    const remoteNeedsSetup = Boolean(remote && view.summaryReady === false);
    const profiles = view.profiles.filter((profile) => !profile.disabled);

    const select = h("select", { attrs: { id: "summary-format", "aria-label": tr("Formato") } });
    for (const profile of profiles) select.append(h("option", { text: profile.name, attrs: { value: profile.id } }));
    select.value = this.profileId;
    select.title = profiles.find((profile) => profile.id === this.profileId)?.description ?? "";
    select.addEventListener("change", () => {
      this.profileId = select.value;
      select.title = profiles.find((profile) => profile.id === this.profileId)?.description ?? "";
    });
    select.disabled = busy;
    const focus = h("input", { attrs: { id: "summary-focus", type: "text", maxlength: MAX_FOCUS, "aria-label": tr("Foco adicional (opcional, até 600 caracteres)") } });
    focus.placeholder = tr("Foco (opcional)");
    focus.value = this.focusText;
    focus.disabled = busy;
    focus.addEventListener("input", () => (this.focusText = focus.value));
    focus.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) void this.generate();
    });
    const generateLabel = here ? tr("Gerando…") : view.text ? tr("Gerar outra versão") : tr("Gerar resumo");
    const generate = iconButton(generateLabel, ICONS.ai, () => void this.generate(), view.text ? "neutral" : "primary");
    generate.disabled = busy || remoteNeedsSetup || this.transcriptReady !== true || !profiles.length;
    const cancel = here ? iconButton(tr("Cancelar"), ICONS.close, () => void this.cancel()) : null;
    const formats = iconButton(tr("Gerenciar formatos de resumo"), ICONS.settings, this.openSettings);
    const copy = iconButton(tr("Copiar resumo"), ICONS.copy, () => void this.copy(copy));
    copy.disabled = !view.text;
    const canGenerate = this.transcriptReady === true || here;

    const status = here
      ? tr("Gerando {name}… O resumo atual será preservado.", { name: select.selectedOptions[0]?.text ?? "" })
      : remoteNeedsSetup ? tr("Confira o modelo e a chave de API do provedor nas configurações de gravação.")
      : remote ? tr("Gerar um resumo envia o texto da transcrição para {provider} e pode gerar cobranças.", { provider: remote })
      : view.name;
    replace(
      this.element,
      canGenerate
        ? h("div", { class: "summary-toolbar" }, select, focus, generate, cancel, formats)
        : null,
      status || view.text ? h("div", { class: "detail-commands" }, h("p", { class: "caption", text: status, attrs: { role: "status" } }), view.text ? copy : null) : null,
      remoteNeedsSetup ? h("div", { class: "btn-row" }, button(tr("Configurar provedor"), this.openSettings)) : null,
      view.text ? summaryBody(view.text) : null,
      this.transcriptReady === false && !here ? h("div", { class: "empty stack-sm" },
        h("p", { text: tr("Transcreva esta gravação antes de gerar o resumo.") }),
        button(tr("Abrir transcrição"), this.openTranscript)) : null,
      this.transcriptReady === true && !view.text && !here ? h("p", { class: "empty", text: tr("Escolha um formato e gere o resumo.") }) : null,
    );
  }

  private async generate(): Promise<void> {
    const sessionId = this.sessionId;
    if (!sessionId || this.pending || this.transcriptReady !== true || !this.profileId) return;
    if (this.view?.summaryProvider && this.view.summaryProvider !== "local" && this.view.summaryReady === false) return;
    const token = ++this.token;
    this.pending = sessionId;
    this.messages.clear();
    this.render();
    try {
      const view = await this.bridge.call<SummaryView>("library.generateSummary", { id: sessionId, profileId: this.profileId, focus: this.focusText });
      if (token !== this.token) return;
      this.pending = null;
      if (this.sessionId === sessionId) {
        this.view = view;
        this.focusText = "";
        this.messages.say(tr("Resumo salvo nesta gravação. Você pode copiar ou gerar outra versão."));
      }
    } catch (error) {
      if (token !== this.token) return;
      this.pending = null;
      if (error instanceof RpcError && error.code === CANCELLED) {
        this.messages.fail(tr("O resumo foi cancelado"), tr("O resumo anterior foi preservado. Gere de novo quando quiser."), { tone: "warning" });
      } else {
        this.messages.fail(tr("Não foi possível gerar o resumo"), "", { error, action: { label: tr("Gerar resumo"), run: () => void this.generate() } });
      }
    }
    this.render();
  }

  private async cancel(): Promise<void> {
    try {
      await this.bridge.call("library.cancelJob", { kind: "summary" });
    } catch (error) {
      this.messages.fail(tr("Não foi possível concluir a ação."), "", { error });
    }
  }

  private async copy(control: HTMLButtonElement): Promise<void> {
    if (!this.view?.text) return;
    if (await copyText(this.view.text)) {
      flashCopied(control, tr("Copiar resumo"));
      this.messages.say(tr("Resumo copiado."));
    } else this.messages.fail(tr("Não foi possível copiar o resumo"), tr("Selecione o texto e pressione Ctrl+C"), { tone: "warning" });
  }
}
