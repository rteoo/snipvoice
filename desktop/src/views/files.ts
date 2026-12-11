// Arquivos: export text, download or prepare the final audio, and the danger zone.
import { allowEngineForeground, type Bridge } from "../bridge";
import { button, h, replace } from "../dom";
import { tr } from "../i18n";
import type { FilesView, SaveResult } from "../types";
import type { MessageSlot } from "../ui";

export class FilesPanel {
  readonly element = h("div", { class: "section-body stack" });
  private sessionId: string | null = null;
  private view: FilesView | null | undefined;
  private busy = false;
  private transcriptionBlocked = false;
  private includeTimestamps = false;
  private includeSpeakers = true;

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
    private readonly enginePid: number,
    private readonly onDelete: () => void,
    private readonly onTranscribe: (id: string) => void,
  ) {}

  show(sessionId: string, view: FilesView | null | undefined, transcriptionBlocked: boolean): void {
    this.sessionId = sessionId;
    this.view = view;
    this.transcriptionBlocked = transcriptionBlocked;
    this.render();
  }

  private render(): void {
    const view = this.view;
    const exportText = (format: "markdown" | "text") => void this.save("library.exportText", { format, includeTimestamps: this.includeTimestamps, includeSpeakers: this.includeSpeakers }, (name) => tr("Transcrição exportada como {name}.", { name }));
    const markdown = button(tr("Markdown…"), () => exportText("markdown"));
    const text = button(tr("Texto…"), () => exportText("text"));
    const option = (label: string, checked: boolean, set: (value: boolean) => void) => h("label", { class: "check" },
      h("input", {
        attrs: { type: "checkbox", checked, disabled: this.busy },
        on: { change: (event) => set((event.currentTarget as HTMLInputElement).checked) },
      }),
      h("span", { text: label }),
    );
    const timestamps = option(tr("Incluir horários"), this.includeTimestamps, (value) => (this.includeTimestamps = value));
    const speakers = option(tr("Identificar fontes (Microfone / Áudio do sistema)"), this.includeSpeakers, (value) => (this.includeSpeakers = value));
    const download = button(tr("Baixar áudio final…"), () => void this.save("library.exportAudio", {}, (name) => tr("Áudio final salvo como {name}.", { name })), "primary");
    download.disabled = this.busy || !view?.final;
    const prepare = view?.canPrepare ? button(tr("Preparar áudio final"), () => void this.prepareAudio()) : null;
    const sessionId = this.sessionId;
    const transcribe = view?.canTranscribe && sessionId ? button(tr("Transcrever áudio"), () => this.onTranscribe(sessionId)) : null;
    if (transcribe) transcribe.disabled = this.busy || this.transcriptionBlocked;
    if (prepare) prepare.disabled = this.busy;
    for (const control of [markdown, text]) control.disabled = this.busy;
    const remove = button(tr("Excluir gravação…"), () => this.onDelete(), "danger");
    remove.disabled = this.busy;
    const audioFacts = view === undefined
      ? tr("Carregando…")
      : view === null ? tr("O áudio desta gravação não está disponível.")
        : view.final
        ? `${tr("O áudio mixado usado para ouvir e baixar.")} ${view.final.format} · ${view.final.size}.`
        : tr("Esta gravação ainda não tem áudio final salvo.");
    replace(
      this.element,
      h("section", { class: "card stack-sm" }, h("h3", { text: tr("Exportar texto") }), timestamps, speakers, h("div", { class: "btn-row" }, markdown, text)),
      h("section", { class: "card stack-sm" }, h("h3", { text: tr("Áudio final") }), h("p", { class: "caption", text: audioFacts }), h("div", { class: "btn-row" }, download, prepare, transcribe)),
      h("section", { class: "card stack-sm danger-zone" }, h("h3", { text: tr("Zona de risco") }), h("p", { class: "caption", text: tr("Vai para a lixeira, de onde ainda pode ser restaurada.") }), h("div", { class: "btn-row" }, remove)),
    );
  }

  private async save(method: string, params: Record<string, string | boolean>, receipt: (name: string) => string): Promise<void> {
    const sessionId = this.sessionId;
    if (!sessionId || this.busy) return;
    this.busy = true;
    this.render();
    try {
      await allowEngineForeground(this.enginePid);
      const result = await this.bridge.call<SaveResult>(method, { id: sessionId, ...params });
      if (result.saved) this.messages.say(receipt(result.name));
    } catch (error) {
      this.messages.fail(tr("Não foi possível concluir a operação"), "", { error });
    }
    this.busy = false;
    this.render();
  }

  private async prepareAudio(): Promise<void> {
    const sessionId = this.sessionId;
    if (!sessionId || this.busy) return;
    this.busy = true;
    this.render();
    try {
      await this.bridge.call("library.prepareAudio", { id: sessionId });
      this.messages.say(tr("Processamento local iniciado. O resultado aparecerá quando terminar."));
    } catch (error) {
      this.messages.fail(tr("O processamento não começou"), "", { error });
    } finally {
      this.busy = false;
      this.render();
    }
  }
}
