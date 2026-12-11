// Biblioteca: browse and select a recording, then read, summarize,
// export or delete it.
import { allowEngineForeground, type Bridge } from "../bridge";
import { button, flashCopied, h, icon, iconButton, ICONS, replace, STATE_ICONS, stateIcon } from "../dom";
import { tr } from "../i18n";
import type { FilesView, LibraryItem, LibraryPage, RecordingView, SessionDetail, SummaryView, Transcript, TrashPreview } from "../types";
import { confirmDialog, copyText, MessageSlot, pageHeader, toneText } from "../ui";
import { FilesPanel } from "./files";
import { lineStart, Player } from "./player";
import { SummaryPanel } from "./summary";
import { openTrash } from "./trash";

const MAX_BACK_STACK = 32;
const SEARCH_DELAY_MS = 180;
const TRANSCRIPTION_CHECK_MS = 2200;
type Style = "full_text" | "timestamped";
type Section = "transcript" | "summary" | "files";
type PendingTranscription = { id: string; observed: boolean };
const SECTIONS: Section[] = ["transcript", "summary", "files"];

export class LibraryView {
  readonly element: HTMLElement;
  readonly messages = new MessageSlot();
  private readonly listMessages = new MessageSlot();
  private items: LibraryItem[] = [];
  private query = "";
  private searchTimer?: number;
  private listPending = false;
  private cursor: unknown = null;
  private nextCursor: unknown = null;
  private backStack: unknown[] = [];
  private selected: string | null = null;
  private detail: SessionDetail | null = null;
  private transcript: Transcript | null = null;
  private style: Style = "full_text";
  private section: Section = "transcript";
  private summaryView: SummaryView | null = null;
  private filesView: FilesView | null | undefined;
  private readonly summary: SummaryPanel;
  private readonly files: FilesPanel;
  private readonly player: Player;
  private listToken = 0;
  private detailToken = 0;
  private transcriptToken = 0;
  private deferredDetailId: string | null = null;
  private recordingState: RecordingView | null = null;
  private transcription: PendingTranscription | null = null;
  private transcriptionTimer?: number;
  private importing = false;
  private readonly importButton = iconButton(tr("Importar áudio…"), ICONS.import, () => void this.importAudio());
  private readonly tbody = h("tbody");
  private readonly count = h("p", { class: "caption", attrs: { role: "status" } });
  private readonly pager = h("div", { class: "btn-row" });
  private readonly detailPane = h("div", { class: "detail-pane" });

  constructor(
    private readonly bridge: Bridge,
    private readonly enginePid: number,
    openProviderSettings: () => void,
  ) {
    this.summary = new SummaryPanel(bridge, this.messages, () => {
      this.showSection("transcript");
      this.detailPane.querySelector<HTMLElement>("#tab-transcript")?.focus();
    }, openProviderSettings);
    this.files = new FilesPanel(bridge, this.messages, enginePid, () => void this.deleteSelected(), (id) => void this.transcribe(id));
    this.player = new Player(bridge, this.messages);
    bridge.on<RecordingView>("recording.state", (view) => this.updateRecording(view));
    const search = h("input", { attrs: {
      type: "search", maxlength: 512, "aria-label": tr("Buscar gravações"), placeholder: tr("Buscar gravações"),
    } });
    search.addEventListener("input", () => this.search(search.value));
    this.element = h(
      "section",
      { class: "page" },
      pageHeader(
        tr("Biblioteca"),
        this.importButton,
        iconButton(tr("Lixeira…"), ICONS.trash, () => openTrash(this.bridge, () => void this.refresh())),
      ),
      this.messages.element,
      h(
        "div",
        { class: "library-split" },
        h(
          "div",
          { class: "library-list" },
          h("div", { class: "library-search" }, search, this.listMessages.element),
          h(
            "div",
            { class: "table-scroll" },
            h(
              "table",
              { class: "list" },
              h(
                "thead",
                {},
                h(
                  "tr",
                  {},
                  h("th", { class: "col-state", attrs: { scope: "col" } }, h("span", { class: "sr-only", text: tr("Estado") })),
                  h("th", { text: tr("Gravação"), attrs: { scope: "col" } }),
                ),
              ),
              this.tbody,
            ),
          ),
          h("div", { class: "list-footer" }, this.count, this.pager),
        ),
        this.detailPane,
      ),
    );
    this.renderDetail();
  }

  show(): void {
    void this.refresh();
    this.refreshSelected();
  }

  private refreshSelected(): void {
    if (!this.selected) return;
    if (this.detailPane.querySelector(".title-row input")) {
      this.deferredDetailId = this.selected;
      return;
    }
    this.deferredDetailId = null;
    void this.loadDetail(this.selected);
  }

  private updateRecording(view: RecordingView): void {
    this.player.update(view);
    const previous = this.recordingState;
    const wasBlocked = this.transcriptionBlocked;
    this.recordingState = view;
    const { capturing, processingSession, processingJob } = view;
    const transcription = this.transcription;
    if (transcription) {
      if (processingSession === transcription.id) {
        transcription.observed = true;
        window.clearTimeout(this.transcriptionTimer);
      } else if (transcription.observed) {
        this.finishTranscription(transcription.id);
        return;
      }
    }
    if (!previous || !this.element.isConnected) return;
    const jobChanged = previous.processingSession !== processingSession || previous.processingJob !== processingJob;
    if ((previous.capturing && !capturing) || jobChanged) void this.refresh();
    if (jobChanged && this.selected && previous.processingSession === this.selected) this.refreshSelected();
    else if (wasBlocked !== this.transcriptionBlocked) this.renderTranscriptionAction();
  }

  async open(id: string): Promise<void> {
    this.messages.clear();
    this.deferredDetailId = null;
    this.selected = id;
    if (this.detail?.id !== id) {
      this.detail = null;
      replace(this.detailPane, h("p", { class: "caption", text: tr("Carregando…") }));
    }
    // Rows stay in place so the focused row keeps focus while arrows move the selection.
    this.tbody.querySelectorAll("tr[data-id]").forEach((row) =>
      row.setAttribute("aria-selected", String(row.getAttribute("data-id") === id)));
    await this.loadDetail(id);
  }

  async refresh(reset = false): Promise<void> {
    window.clearTimeout(this.searchTimer);
    if (reset) this.resetPagination();
    this.lockPager();
    this.listMessages.clear();
    const token = ++this.listToken;
    try {
      const page = await this.bridge.call<LibraryPage>("library.list", { cursor: this.cursor, query: this.query });
      if (token !== this.listToken) return;
      if (page.cursorReset) this.resetPagination();
      this.items = page.items;
      this.nextCursor = page.nextCursor ?? null;
    } catch (error) {
      if (token !== this.listToken) return;
      this.listPending = false;
      this.listMessages.fail(tr("Não foi possível carregar a biblioteca"), "", { error, action: { label: tr("Tentar novamente"), run: () => void this.refresh() } });
      return;
    }
    this.listPending = false;
    this.renderRows();
  }

  private search(value: string): void {
    const query = value.trim();
    if (query === this.query) return;
    this.query = query;
    this.listToken++;
    this.resetPagination();
    this.lockPager();
    window.clearTimeout(this.searchTimer);
    this.searchTimer = window.setTimeout(() => void this.refresh(), SEARCH_DELAY_MS);
  }

  private resetPagination(): void {
    this.cursor = null;
    this.nextCursor = null;
    this.backStack = [];
  }

  private lockPager(): void {
    this.listPending = true;
    this.pager.querySelectorAll("button").forEach((control) => (control.disabled = true));
  }

  private page(direction: 1 | -1): void {
    if (this.listPending) return;
    if (direction === 1 && this.nextCursor !== null) {
      this.backStack = [...this.backStack, this.cursor].slice(-MAX_BACK_STACK);
      this.cursor = this.nextCursor;
    } else if (direction === -1 && this.backStack.length) {
      this.cursor = this.backStack[this.backStack.length - 1];
      this.backStack = this.backStack.slice(0, -1);
    } else {
      return;
    }
    void this.refresh();
  }

  private renderRows(): void {
    const active = document.activeElement;
    const focusedId = active instanceof HTMLTableRowElement && this.tbody.contains(active) ? active.dataset.id : undefined;
    const rows = this.items.map((item) => {
      const row = h(
        "tr",
        { attrs: { tabindex: 0, "aria-selected": item.id === this.selected ? "true" : "false", "data-id": item.id } },
        h("td", { class: "col-state" }, stateIcon(item.state, item.status)),
        h(
          "td",
          { class: "session", attrs: { title: item.title } },
          h("span", { class: "session-title", text: item.title }),
          h("span", { class: "caption", text: `${item.date} · ${item.duration}` }),
        ),
      );
      row.addEventListener("click", () => void this.open(item.id));
      row.addEventListener("keydown", (event) => {
        if (event.key === "Enter") void this.open(item.id);
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          const sibling = event.key === "ArrowDown" ? row.nextElementSibling : row.previousElementSibling;
          if (sibling instanceof HTMLElement && sibling.dataset.id) {
            sibling.focus();
            void this.open(sibling.dataset.id);
          }
        }
      });
      return row;
    });
    replace(
      this.tbody,
      ...(rows.length
        ? rows
        : [
            h(
              "tr",
              {},
              h(
                "td",
                { class: "empty", attrs: { colspan: 2 } },
                h("p", { text: this.query ? tr("Nenhuma gravação encontrada.") : tr("Nenhuma gravação ainda.") }),
              ),
            ),
          ]),
    );
    if (focusedId) rows.find((row) => row.dataset.id === focusedId)?.focus({ preventScroll: true });
    const count = this.items.length;
    const paged = this.backStack.length > 0 || this.nextCursor !== null;
    const words = count === 1 ? tr("1 gravação") : tr("{count} gravações", { count });
    this.count.textContent = paged ? tr("{count} · página {page}", { count: words, page: this.backStack.length + 1 }) : words;
    const previous = iconButton(tr("Página anterior"), ICONS.previous, () => this.page(-1));
    previous.classList.add("compact");
    previous.disabled = this.listPending || !this.backStack.length;
    const next = iconButton(tr("Próxima página"), ICONS.next, () => this.page(1));
    next.classList.add("compact");
    next.disabled = this.listPending || this.nextCursor === null;
    replace(this.pager, ...(paged ? [previous, next] : []));
  }

  private async loadDetail(id: string): Promise<void> {
    const token = ++this.detailToken;
    this.transcript = null;
    this.summaryView = null;
    this.filesView = undefined;
    // The summary needs only the id, so it loads while the session does.
    const summary = this.loadSummary(token, id);
    try {
      const detail = await this.bridge.call<SessionDetail>("library.get", { id });
      if (token !== this.detailToken) return;
      this.detail = detail;
      this.renderDetail();
      await Promise.all([this.loadTranscript(token), this.loadFiles(token, id), summary]);
    } catch (error) {
      if (token !== this.detailToken) return;
      this.detail = null;
      this.renderDetail();
      this.messages.fail(tr("Não foi possível abrir a gravação"), "", { error });
    }
  }

  private async loadTranscript(token = this.detailToken): Promise<void> {
    const detail = this.detail;
    if (!detail) return;
    const request = ++this.transcriptToken;
    try {
      const transcript = await this.bridge.call<Transcript>("library.transcript", { id: detail.id, revision: detail.revision, style: this.style, speakers: true });
      if (token !== this.detailToken || request !== this.transcriptToken) return;
      this.transcript = transcript;
    } catch (error) {
      if (token !== this.detailToken || request !== this.transcriptToken) return;
      this.transcript = null;
      this.messages.fail(tr("Não foi possível ler a transcrição"), "", { error });
    }
    if (this.section !== "files") this.renderSection();
  }

  private async loadFiles(token: number, id: string): Promise<void> {
    try {
      const view = await this.bridge.call<FilesView>("library.files", { id });
      if (token !== this.detailToken) return;
      this.filesView = view;
    } catch (error) {
      if (token !== this.detailToken) return;
      this.filesView = null;
      if (this.section === "files") this.messages.fail(tr("O áudio desta gravação não está disponível."), "", { error });
    }
    if (this.section === "files" || (this.section === "transcript" && this.transcript?.empty)) this.renderSection();
  }

  private async loadSummary(token: number, id: string): Promise<void> {
    try {
      const view = await this.bridge.call<SummaryView>("library.summary", { id });
      if (token !== this.detailToken) return;
      this.summaryView = view;
    } catch (error) {
      if (token !== this.detailToken) return;
      this.messages.fail(tr("Não foi possível carregar as versões do resumo"), "", { error });
    }
    // Only these sections read the summary; redrawing the others is wasted work.
    if (this.detail?.id === id && this.section === "summary") this.renderSection();
  }

  private renderDetail(): void {
    const detail = this.detail;
    if (!detail) {
      replace(this.detailPane, h("p", { class: "empty", text: tr("Selecione uma gravação para ler a transcrição.") }));
      return;
    }
    const title = h("h2", { class: "selectable", text: detail.title, attrs: { tabindex: -1 } });
    const rename = iconButton(tr("Renomear (F2)"), ICONS.rename, () => this.editTitle(title));
    rename.classList.add("compact");
    const labels: Record<Section, string> = { transcript: tr("Transcrição"), summary: tr("Resumo"), files: tr("Arquivos") };
    const tabs = h("div", { class: "tabs", attrs: { role: "tablist", "aria-label": tr("Seções da gravação") } });
    for (const section of SECTIONS) {
      const tab = h("button", {
        class: "tab",
        text: labels[section],
        attrs: { type: "button", role: "tab", id: `tab-${section}`, "aria-controls": "section-panel", "aria-selected": String(section === this.section), tabindex: section === this.section ? 0 : -1 },
      });
      tab.addEventListener("click", () => this.showSection(section));
      tab.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
        event.preventDefault();
        const step = event.key === "ArrowRight" ? 1 : SECTIONS.length - 1;
        const next = SECTIONS[(SECTIONS.indexOf(section) + step) % SECTIONS.length] ?? "transcript";
        this.showSection(next);
        tabs.querySelector<HTMLElement>(`#tab-${next}`)?.focus();
      });
      tabs.append(tab);
    }
    replace(
      this.detailPane,
      h(
        "div",
        { class: "detail-header" },
        h("div", { class: "title-row" }, title, rename),
        h("p", { class: "caption detail-meta" }, h("span", { class: "state-icon", attrs: { "data-state": detail.state } }, icon(STATE_ICONS[detail.state] ?? STATE_ICONS.unknown)), h("span", { class: toneText(detail.tone), text: detail.status }), ` · ${detail.date} · ${detail.duration}`),
      ),
      tabs,
      h("div", { class: "section-panel", attrs: { id: "section-panel", role: "tabpanel", "aria-labelledby": `tab-${this.section}` } }),
    );
    this.renderSection();
  }

  private showSection(section: Section): void {
    this.section = section;
    this.detailPane.querySelectorAll<HTMLElement>("[role=tab]").forEach((tab) => {
      const current = tab.id === `tab-${section}`;
      tab.setAttribute("aria-selected", String(current));
      tab.tabIndex = current ? 0 : -1;
    });
    this.detailPane.querySelector("[role=tabpanel]")?.setAttribute("aria-labelledby", `tab-${section}`);
    this.renderSection();
  }

  private renderSection(): void {
    const detail = this.detail;
    const panel = this.detailPane.querySelector<HTMLElement>("[role=tabpanel]");
    if (!detail || !panel) return;
    if (this.section === "summary") {
      this.summary.show(detail.id, this.summaryView, this.transcript ? !this.transcript.empty : detail.revision === null ? false : null);
      replace(panel, this.summary.element);
    } else if (this.section === "files") {
      this.files.show(detail.id, this.filesView, this.transcriptionBlocked);
      replace(panel, this.files.element);
    } else {
      replace(panel, ...this.transcriptSection());
    }
  }

  private transcriptSection(): (HTMLElement | null)[] {
    const styles = h(
      "div",
      { class: "segmented", attrs: { role: "group", "aria-label": tr("Formato da transcrição") } },
      ...([
        ["full_text", tr("Texto completo")],
        ["timestamped", tr("Com horários")],
      ] as const).map(([style, label]) =>
        button(label, () => {
          if (this.style === style) return;
          this.style = style;
          void this.loadTranscript();
        }),
      ),
    );
    styles.querySelectorAll("button").forEach((node, index) => node.setAttribute("aria-pressed", String((index === 0) === (this.style === "full_text"))));
    const transcript = this.transcript;
    const copy = iconButton(tr("Copiar transcrição"), ICONS.copy, () => void this.copyTranscript(copy));
    // A partial copy would pass for the whole transcript.
    copy.disabled = !transcript || transcript.empty || transcript.truncated;
    const body = !transcript
      ? h("p", { class: "caption", text: tr("Carregando transcrição…") })
      : transcript.empty
        ? h("div", { class: "empty stack-sm" },
          h("p", { text: tr("Esta gravação ainda não tem transcrição.") }),
          this.detail && this.filesView?.canTranscribe ? this.transcribeControl(this.detail.id) : null)
        : this.style === "timestamped" && this.detail?.playable
          ? this.timedTranscript(transcript.text)
          : speakerTranscript(transcript.text);
    if (this.detail) this.player.show(this.detail);
    return [
      this.player.element,
      h("div", { class: "detail-commands" }, styles, copy),
      transcript?.truncated ? h("p", { class: "caption text-warning", text: tr("Transcrição extensa: prévia limitada.") }) : null,
      body,
    ];
  }

  private get transcriptionBlocked(): boolean {
    const view = this.recordingState;
    return this.transcription !== null || Boolean(view && (view.state !== "idle" || view.processing || view.previewing));
  }

  private renderTranscriptionAction(): void {
    if (this.section === "files" || (this.section === "transcript" && this.transcript?.empty)) this.renderSection();
  }

  private transcribeControl(id: string): HTMLElement {
    const control = button(this.transcription?.id === id ? tr("Transcrevendo…") : tr("Transcrever áudio"), () => void this.transcribe(id), "primary");
    control.disabled = this.transcriptionBlocked;
    return control;
  }

  private async transcribe(id: string): Promise<void> {
    if (id !== this.selected || !this.filesView?.canTranscribe || this.transcriptionBlocked) return;
    const transcription = { id, observed: false };
    this.transcription = transcription;
    this.renderSection();
    try {
      await this.bridge.call("library.transcribe", { id });
      if (this.transcription !== transcription) return;
      if (this.selected === id) this.messages.say(tr("Processamento local iniciado. O resultado aparecerá quando terminar."));
      if (!transcription.observed) {
        this.transcriptionTimer = window.setTimeout(() => void this.checkTranscription(transcription), TRANSCRIPTION_CHECK_MS);
      }
    } catch (error) {
      if (this.transcription !== transcription) return;
      this.transcription = null;
      if (this.selected === id) this.messages.fail(tr("O processamento não começou"), "", { error });
      this.renderTranscriptionAction();
    }
  }

  private async checkTranscription(transcription: PendingTranscription): Promise<void> {
    const { id } = transcription;
    // A short job can finish between recorder pushes, so confirm that it actually ended.
    try {
      const view = await this.bridge.call<RecordingView>("recording.state");
      if (this.transcription !== transcription || transcription.observed) return;
      if (view.processingSession === id) {
        this.transcriptionTimer = window.setTimeout(() => void this.checkTranscription(transcription), TRANSCRIPTION_CHECK_MS);
        return;
      }
    } catch (error) {
      if (this.transcription !== transcription || transcription.observed) return;
      if (this.selected === id) this.messages.fail(tr("Não foi possível confirmar o processamento"), "", { error });
    }
    this.finishTranscription(id);
  }

  private finishTranscription(id: string): void {
    window.clearTimeout(this.transcriptionTimer);
    this.transcription = null;
    if (!this.element.isConnected) return;
    void this.refresh();
    if (this.selected === id) this.refreshSelected();
    else this.renderTranscriptionAction();
  }

  /** Timestamped lines that play from their time on click or Enter, as Tk's transcript rows do. */
  private timedTranscript(text: string): HTMLElement {
    const article = h("article", { class: "transcript selectable timed", attrs: { "aria-label": tr("Transcrição") } });
    for (const line of text.split(/\r?\n/)) {
      const start = lineStart(line);
      if (start === null) {
        article.append(h("p", { text: line }));
        continue;
      }
      const row = h("p", { class: "timed-line", text: line, attrs: { tabindex: 0, title: tr("Ouvir a partir deste trecho") } });
      row.addEventListener("click", () => {
        // A click that selects text is reading, not a request to play.
        if (!window.getSelection()?.toString()) void this.player.playFrom(start);
      });
      row.addEventListener("keydown", (event) => {
        if (event.key === "Enter") void this.player.playFrom(start);
      });
      article.append(row);
    }
    return article;
  }

  private async importAudio(): Promise<void> {
    if (this.importing) return;
    this.importing = true;
    this.importButton.disabled = true;
    try {
      await allowEngineForeground(this.enginePid);
      const result = await this.bridge.call<{ id: string | null }>("library.importAudio");
      if (!result.id) return;
      await this.refresh(true);
      await this.open(result.id);
      this.messages.say(tr("Áudio importado."));
    } catch (error) {
      void this.refresh();
      this.messages.fail(tr("Não foi possível importar o áudio"), "", { error });
    } finally {
      this.importing = false;
      this.importButton.disabled = false;
    }
  }

  private async deleteSelected(): Promise<void> {
    const detail = this.detail;
    if (!detail) return;
    let preview: TrashPreview;
    try {
      preview = await this.bridge.call<TrashPreview>("library.trashPreview", { id: detail.id });
    } catch (error) {
      this.messages.fail(tr("A prévia de retenção falhou"), "", { error });
      return;
    }
    if (!preview.eligible) {
      this.messages.fail(tr("A retenção foi bloqueada"), preview.reasons, { tone: "warning" });
      return;
    }
    const confirmed = await confirmDialog({ title: tr("Mover para a lixeira"), body: preview.question, confirm: tr("Mover para a lixeira"), danger: true, details: preview.details });
    if (!confirmed) return this.messages.say(tr("Nenhuma exclusão foi aplicada."));
    try {
      await this.bridge.call("library.trash", { token: preview.token });
    } catch (error) {
      this.messages.fail(tr("A retenção não foi aplicada"), "", { error });
      return;
    }
    this.detailToken++;
    this.selected = null;
    this.detail = null;
    this.renderDetail();
    void this.refresh();
    this.messages.fail(tr("Movida para a lixeira"), "", { tone: "success", action: { label: tr("Desfazer"), run: () => void this.undoTrash(detail.id) } });
  }

  private async undoTrash(id: string): Promise<void> {
    try {
      await this.bridge.call("library.restore", { id });
    } catch (error) {
      this.messages.fail(tr("Não foi possível restaurar a gravação"), tr("Abra a lixeira para tentar novamente."), { error });
      return;
    }
    await this.refresh();
    this.messages.say(tr("Gravação restaurada na biblioteca."));
  }

  editTitle(title = this.detailPane.querySelector("h2")): void {
    const detail = this.detail;
    if (!detail || !title) return;
    const input = h("input", { attrs: { type: "text", maxlength: 400, "aria-label": tr("Título da gravação") } });
    input.value = detail.title;
    let done = false;
    const finish = async (save: boolean) => {
      if (done) return;
      done = true;
      const value = input.value.trim();
      if (save && value && value !== detail.title) {
        try {
          const result = await this.bridge.call<{ title: string }>("library.rename", { id: detail.id, title: value });
          detail.title = result.title;
          const row = this.items.find((item) => item.id === detail.id);
          if (row) row.title = result.title;
          this.renderRows();
          if (this.query) void this.refresh();
          this.messages.say(tr("Título salvo"));
        } catch (error) {
          this.messages.fail(tr("Não foi possível salvar o título. Tente de novo."), "", { error });
        }
      }
      this.renderDetail();
      if (this.deferredDetailId === detail.id && this.selected === detail.id) this.refreshSelected();
    };
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || (event.key === "s" && event.ctrlKey)) {
        event.preventDefault();
        void finish(true);
      } else if (event.key === "Escape") {
        event.stopPropagation();
        void finish(false);
      }
    });
    input.addEventListener("blur", () => void finish(true));
    title.replaceWith(input);
    input.focus();
    input.select();
  }

  private async copyTranscript(control: HTMLButtonElement): Promise<void> {
    if (!this.transcript || this.transcript.empty) return;
    if (await copyText(this.transcript.text)) {
      flashCopied(control, tr("Copiar transcrição"));
      this.messages.say(tr("Transcrição copiada."));
    }
    else this.messages.fail(tr("Não foi possível copiar a transcrição"), tr("Selecione o texto e pressione Ctrl+C"), { tone: "warning" });
  }

  hasSelection(): boolean {
    return this.detail !== null;
  }
}

/**
 * Full text with a mark where the source changes. The engine starts such a paragraph
 * with the source's label ("Microfone: …"), in the window's language.
 */
function speakerTranscript(text: string): HTMLElement {
  const article = h("article", { class: "transcript selectable", attrs: { tabindex: 0, "aria-label": tr("Transcrição") } });
  const labels = [["microphone", tr("Microfone")], ["system", tr("Áudio do sistema")]] as const;
  let marked = false;
  for (const paragraph of text.split(/\n{2,}/)) {
    const source = labels.find(([, label]) => paragraph.startsWith(`${label}: `));
    if (source) {
      marked = true;
      article.append(h("p", { class: "speaker", text: source[1], attrs: { "data-track": source[0] } }));
    }
    article.append(h("p", { text: source ? paragraph.slice(source[1].length + 2) : paragraph }));
  }
  if (marked) article.classList.add("speakers");
  else article.replaceChildren(text);
  return article;
}
