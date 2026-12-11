// Gravação: check sources, record, and read the recorder's state.
import { RpcError, type Bridge } from "../bridge";
import { button, h, iconButton, ICONS, replace, setIcon } from "../dom";
import { tr } from "../i18n";
import type { Destination, Device, EndpointSelection, RecordingView, SourceChoice, SourceChoices, SourceTestResult, StartResult, TrackView } from "../types";
import { confirmDialog, MessageSlot, pageHeader, toneClass, toneText } from "../ui";
import { ReadinessStrip } from "./readiness";

type Track = keyof SourceChoices;
const TRACKS: Track[] = ["microphone", "system"];

interface Option {
  label: string;
  selection: EndpointSelection;
}

function deviceName(device: Device, track: Track): string {
  return device.name && device.name !== device.id ? device.name : track === "microphone" ? tr("Dispositivo de entrada") : tr("Dispositivo de saída");
}

function sameSelection(a: EndpointSelection, b: EndpointSelection): boolean {
  return a.mode === "manual" ? b.mode === "manual" && a.endpoint_id === b.endpoint_id : b.mode === "default" && a.default_role === b.default_role;
}

function sourceLabel(devices: Device[], track: Track, choice: SourceChoice, endpointId: string | null): string {
  if (!choice.enabled) return tr("Desativado");
  const mine = devices.filter((device) => device.kind === track);
  if (endpointId) {
    const current = mine.find((device) => device.id === endpointId);
    return current ? deviceName(current, track) : tr("Dispositivo em uso");
  }
  if (choice.selection.mode === "manual") {
    const selected = mine.find((device) => sameSelection(choice.selection, { mode: "manual", endpoint_id: device.id }));
    return selected ? deviceName(selected, track) : tr("Dispositivo selecionado indisponível");
  }
  const calls = choice.selection.default_role === "communications";
  const label = calls ? tr("Padrão para chamadas") : tr("Padrão do sistema");
  const device = mine.find((item) => item[calls ? "communicationsDefault" : "default"] === true);
  return device ? `${label} · ${deviceName(device, track)}` : label;
}

/** Mirrors meeting_gui.endpoint_options: defaults first, then devices; a missing pinned device stays visible. */
function endpointOptions(devices: Device[], track: Track, current: EndpointSelection): Option[] {
  const mine = devices.filter((device) => device.kind === track && device.id);
  const options: Option[] = [];
  for (const [label, flag, role] of [
    [tr("Padrão do sistema"), "default", "multimedia"],
    [tr("Padrão para chamadas"), "communicationsDefault", "communications"],
  ] as const) {
    const device = mine.find((item) => item[flag] === true);
    options.push({ label: device ? `${label} · ${deviceName(device, track)}` : label, selection: { mode: "default", default_role: role } });
  }
  const used = new Set(options.map((option) => option.label));
  for (const device of mine) {
    let label = deviceName(device, track);
    for (let suffix = 2; used.has(label); suffix++) label = `${deviceName(device, track)} (${suffix})`;
    used.add(label);
    options.push({ label, selection: { mode: "manual", endpoint_id: device.id } });
  }
  if (current.mode === "manual" && !mine.some((device) => device.id === current.endpoint_id)) {
    options.push({ label: tr("Dispositivo selecionado indisponível"), selection: current });
  }
  return options;
}

/** Mirrors meeting_gui.endpoint_hint. Returns [text, isWarning]. */
function endpointHint(devices: Device[] | null, track: Track, choice: SourceChoice): [string, boolean] {
  if (!choice.enabled) return [tr("Desativado · não será incluído na próxima gravação."), false];
  if (devices === null) return [tr("Buscando dispositivos…"), false];
  const mine = devices.filter((device) => device.kind === track && device.id);
  const selection = choice.selection;
  if (selection.mode === "manual") {
    if (!mine.some((device) => device.id === selection.endpoint_id)) return [tr("Dispositivo desconectado. Conecte-o ou escolha outro."), true];
    return [tr("Usa sempre este dispositivo, mesmo se o padrão do sistema mudar."), false];
  }
  const flag = selection.default_role === "communications" ? "communicationsDefault" : "default";
  if (!mine.length || (mine.some((device) => device[flag] !== null) && !mine.some((device) => device[flag] === true))) {
    return [tr("Nenhum dispositivo padrão disponível. Conecte um ou escolha outro."), true];
  }
  return selection.default_role === "communications"
    ? [tr("Automático · acompanha o dispositivo padrão para chamadas."), false]
    : [tr("Automático · acompanha o dispositivo padrão do sistema."), false];
}

export class RecordingPage {
  readonly element: HTMLElement;
  readonly messages = new MessageSlot();
  private view: RecordingView | null = null;
  private devices: Device[] | null = null;
  private choices: SourceChoices | null = null;
  private initialization: Promise<void> | null = null;
  private statePushes = 0;
  private deviceRefresh: Promise<void> | null = null;
  private observedEndpoints = "";
  private readonly title = h("input", { attrs: { type: "text", maxlength: 400, id: "recording-title", autocomplete: "off" } });
  private readonly sourceRows = h("div", { class: "source-grid" });
  private readonly sourceScope = h("p", { class: "caption" });
  private readonly sourceDetails = h("details", { class: "source-details" });
  private readonly status = h("span", { class: "status-chip" });
  private readonly elapsed = h("span", { class: "recording-clock", attrs: { role: "timer", "aria-label": tr("Duração") } });
  private readonly transport = h("div", { class: "btn-row" });
  private readonly startButton = button(tr("Iniciar gravação"), () => void this.start(), "primary");
  private readonly chord = h("span", { class: "kbd" });
  private readonly stopButton = button(tr("Parar e salvar"), () => void this.command("recording.stop", tr("Não foi possível parar a gravação")), "primary");
  private readonly pauseButton = iconButton(tr("Pausar"), ICONS.pause, () => void this.command(this.view?.paused ? "recording.resume" : "recording.pause", tr("Não foi possível pausar a gravação")), "neutral");
  private readonly interruptButton = button(tr("Interromper e gravar"), () => void this.interruptAndRecord());
  private readonly blocked = h("p", { class: "caption" });
  private readonly lostSlot = h("div");
  private readonly lostAlerts = new Map<Track, { key: number; element: HTMLElement }>();
  private readonly recordingError = new MessageSlot();
  private errorKey = "";
  private readonly exportProgress = h("progress", { attrs: { max: 100 } });
  private readonly meters = h("div", { class: "source-grid" });
  private readonly waveform = h("canvas", { class: "waveform", attrs: { height: 120, "aria-hidden": "true" } });
  private readonly previewButton = button(tr("Testar fontes"), () => void this.preview());
  private readonly previewStatus = h("p", { class: "caption", attrs: { role: "status" } });
  private busy = false;
  private previewRunning = false;
  private startAfterInterrupt = false;
  readonly readiness: ReadinessStrip;

  /** Set by the shell: where readiness actions lead. */
  onNavigate: (destination: Destination, detail?: { settings?: "models"; recordingId?: string }) => void = () => {};

  constructor(private readonly bridge: Bridge) {
    this.readiness = new ReadinessStrip(bridge, this.messages, { navigate: (destination, detail) => this.onNavigate(destination, detail) });
    this.title.placeholder = tr("Opcional");
    this.startButton.append(this.chord);
    this.transport.append(this.startButton, this.stopButton, this.pauseButton, this.interruptButton);
    this.renderTransport();
    this.exportProgress.hidden = true;
    this.sourceDetails.append(
      h("summary", { text: tr("Título e fontes de áudio") }),
      h("div", { class: "stack-sm" },
        h("label", { class: "field", attrs: { for: "recording-title" } }, h("span", { text: tr("Título da gravação") }), this.title),
        this.sourceScope,
        this.sourceRows,
        h("div", { class: "btn-row" }, this.previewButton, iconButton(tr("Atualizar dispositivos"), ICONS.refresh, () => void this.refreshSources())),
        this.previewStatus),
    );
    this.element = h(
      "section",
      { class: "page", attrs: { "aria-labelledby": "recording-heading" } },
      pageHeader(tr("Gravação")),
      this.messages.element,
      h(
        "div",
        { class: "page-body" },
        h(
          "div",
          { class: "recording-workspace stack" },
          h(
            "div",
            { class: "card stack monitor" },
            this.recordingError.element, this.lostSlot,
            h("div", { class: "monitor-state" }, h("div", { class: "monitor-time" }, this.status, this.elapsed), this.transport),
            this.blocked, this.exportProgress, this.meters, this.waveform,
            this.sourceDetails,
          ),
          this.readiness.element,
        ),
      ),
    );
    this.element.querySelector("h1")?.setAttribute("id", "recording-heading");
    bridge.on<RecordingView>("recording.state", (view) => {
      this.statePushes += 1;
      this.render(view);
    });
    bridge.on<{ origin: string }>("recording.requestStart", () => void this.start());
    this.readiness.refresh();
    void this.initializeSources();
    void this.refreshState();
  }

  get navState(): string {
    if (!this.view) return "";
    return this.view.capturing ? `● ${this.view.status.split(" · ").slice(0, 2).join(" · ")}` : "";
  }

  onChange: () => void = () => {};

  private async refreshState(): Promise<void> {
    const version = this.statePushes;
    try {
      // The host can keep its last sent state while the page reloads.
      const view = await this.bridge.call<RecordingView>("recording.state");
      if (version === this.statePushes) this.render(view);
    } catch (error) {
      if (version !== this.statePushes) return;
      this.messages.fail(tr("Não foi possível ler o estado da gravação"), "", {
        error, action: { label: tr("Tentar novamente"), run: () => void this.refreshState() },
      });
    }
  }

  private initializeSources(): Promise<void> {
    if (this.initialization) return this.initialization;
    this.messages.clear();
    this.initialization = Promise.all([
      this.bridge.call<SourceChoices>("recording.sources"),
      this.refreshDevices(false),
    ]).then(([choices]) => {
      this.choices = choices;
    }).catch((error: unknown) => {
      this.sourceDetails.open = true;
      this.messages.fail(tr("Não foi possível carregar as fontes salvas"), "", {
        error,
        action: { label: tr("Tentar novamente"), run: () => void this.initializeSources() },
      });
    }).finally(() => {
      this.initialization = null;
      this.renderSources();
      this.renderTransport();
      this.renderMeters();
    });
    this.renderTransport();
    return this.initialization;
  }

  private async refreshSources(): Promise<void> {
    if (!this.choices) await this.initializeSources();
    else await this.refreshDevices(true);
  }

  private refreshDevices(announce: boolean): Promise<void> {
    return this.deviceRefresh ??= this.loadDevices(announce).finally(() => {
      this.deviceRefresh = null;
    });
  }

  private async loadDevices(announce: boolean): Promise<void> {
    try {
      const { devices } = await this.bridge.call<{ devices: Device[] }>("recording.devices");
      this.devices = devices;
      if (announce) this.messages.say(tr("Dispositivos atualizados."));
    } catch (error) {
      this.devices = this.devices ?? [];
      this.messages.fail(tr("Não foi possível listar os dispositivos"), tr("Confira as fontes e tente de novo."), { error });
    }
    this.renderSources();
    this.renderMeters();
  }

  private renderSources(): void {
    const choices = this.choices;
    if (!choices) return;
    this.sourceScope.textContent = this.view?.capturing
      ? tr("Alterações nas fontes valem a partir da próxima gravação nesta janela.")
      : tr("Fontes para a próxima gravação. Ao reabrir a janela, as preferências salvas voltam a valer.");
    const focusId = this.sourceRows.contains(document.activeElement) ? document.activeElement?.id : "";
    replace(
      this.sourceRows,
      ...TRACKS.map((track) => {
        const choice = choices[track];
        const id = `source-${track}`;
        const check = h("input", { attrs: { type: "checkbox", id: `${id}-on` } });
        check.checked = choice.enabled;
        check.addEventListener("change", () => {
          choice.enabled = check.checked;
          this.previewStatus.textContent = "";
          this.renderSources();
          this.renderMeters();
        });
        const select = h("select", { attrs: { id, "aria-labelledby": `${id}-label`, "aria-describedby": `${id}-hint` } });
        const options = endpointOptions(this.devices ?? [], track, choice.selection);
        options.forEach((option, index) => {
          const node = h("option", { text: option.label, attrs: { value: index } });
          node.selected = sameSelection(choice.selection, option.selection);
          select.append(node);
        });
        select.disabled = !choice.enabled || this.devices === null;
        select.addEventListener("change", () => {
          const option = options[Number(select.value)];
          if (option) choice.selection = option.selection;
          this.previewStatus.textContent = "";
          this.renderSources();
          this.renderMeters();
        });
        const [hint, warning] = endpointHint(this.devices, track, choice);
        if (warning && !this.view?.capturing) this.sourceDetails.open = true;
        return h(
          "div",
          { class: "field" },
          h("label", { class: "switch", attrs: { for: `${id}-on` } }, check, h("span", { text: track === "microphone" ? tr("Microfone") : tr("Áudio do sistema"), attrs: { id: `${id}-label` } })),
          select,
          h("small", { class: warning ? "text-warning" : "", text: hint, attrs: { id: `${id}-hint` } }),
        );
      }),
    );
    if (focusId) this.sourceRows.querySelector<HTMLElement>(`#${CSS.escape(focusId)}`)?.focus();
  }

  private reviewSources(track?: Track): void {
    this.sourceDetails.open = true;
    const select = track ? this.sourceRows.querySelector<HTMLSelectElement>(`#source-${track}`) : null;
    if (select && !select.disabled) select.focus();
    else (this.sourceRows.querySelector<HTMLElement>(track ? `#source-${track}-on` : "input")
      ?? this.sourceDetails.querySelector("summary"))?.focus();
  }

  async start(): Promise<void> {
    if (this.busy) return;
    this.busy = true;
    this.renderTransport();
    try {
      // The tray and hotkey can request Start before the saved sources arrive.
      if (this.initialization) await this.initialization;
      if (!this.choices) return;
      const sources = structuredClone(this.choices);
      if (!sources.microphone.enabled && !sources.system.enabled) {
        this.messages.fail(tr("Revise as configurações da gravação"), tr("Ative pelo menos uma fonte de áudio."), { tone: "warning" });
        this.reviewSources();
        return;
      }
      const title = this.title.value;
      const result = await this.bridge.call<StartResult>("recording.start", { title, sources });
      if (result.status === "consent") {
        const accepted = await confirmDialog({ title: tr("Aviso de gravação"), body: result.notice, confirm: tr("Confirmar e iniciar"), selectable: true });
        if (!accepted) {
          this.messages.say(tr("Gravação cancelada no aviso de consentimento."));
          return;
        }
        await this.bridge.call<StartResult>("recording.start", { title, sources, consent: true });
      }
      this.messages.clear();
      this.title.value = "";
    } catch (error) {
      this.messages.fail(tr("Gravação não iniciada"), "", {
        tone: "warning", error, action: { label: tr("Conferir fontes"), run: () => this.reviewSources() },
      });
    } finally {
      this.busy = false;
      this.renderTransport();
    }
  }

  private async command(method: string, failure: string): Promise<void> {
    try {
      await this.bridge.call(method);
    } catch (error) {
      this.messages.fail(failure, "", { error });
    }
  }

  private async interruptAndRecord(): Promise<void> {
    const view = this.view;
    if (!view?.canInterrupt) return;
    const accepted = await confirmDialog({
      title: tr("Interromper e gravar"),
      body: `${tr("Interromper {job} e começar a gravar?", { job: view.processingJob })}\n\n${tr(
        "Essa tarefa para antes de terminar. Execute-a de novo depois. A gravação começa assim que ela parar.",
      )}`,
      confirm: tr("Interromper e gravar"),
    });
    if (!accepted) return;
    this.startAfterInterrupt = true;
    this.messages.say(tr("Interrompendo {job}; a gravação começa em seguida.", { job: view.processingJob }));
    try {
      await this.bridge.call("recording.cancelProcessing");
    } catch (error) {
      this.startAfterInterrupt = false;
      this.messages.fail(tr("Não foi possível interromper o processamento"), tr("A gravação não começou. Tente de novo."), { error });
    }
  }

  private async preview(): Promise<void> {
    if (!this.choices || this.previewRunning) return;
    const sources = structuredClone(this.choices);
    this.previewRunning = true;
    this.renderTransport();
    this.previewStatus.textContent = tr("Testando por 3 segundos. Fale ou reproduza áudio nas fontes escolhidas…");
    try {
      const { tracks } = await this.bridge.call<SourceTestResult>("recording.preview", { sources });
      if (TRACKS.some((track) => this.choices?.[track].enabled !== sources[track].enabled
        || !sameSelection(this.choices[track].selection, sources[track].selection))) {
        this.previewStatus.textContent = tr("Fontes alteradas. Teste novamente antes de gravar.");
        return;
      }
      const results = { failed: tr("falhou"), signal: tr("sinal detectado"), silent: tr("sem sinal detectado") };
      const labels = { microphone: tr("Microfone"), system: tr("Áudio do sistema") };
      this.previewStatus.textContent = tracks.map(({ track, state }) => `${labels[track]}: ${results[state]}`).join(" · ");
    } catch (error) {
      this.previewStatus.textContent = "";
      this.messages.fail(tr("Não foi possível testar as fontes"), "", { error });
    } finally {
      this.previewRunning = false;
      this.renderTransport();
    }
  }

  private render(view: RecordingView): void {
    const wasCapturing = this.view?.capturing;
    // A job starting or ending, or a capture changing state, changes what is ready.
    if (this.view?.processing !== view.processing || this.view?.state !== view.state) this.readiness.refresh();
    this.view = view;
    const endpoints = TRACKS.map((track) => view.tracks[track].endpointId ?? "").join("\n");
    if (!this.deviceRefresh && endpoints !== this.observedEndpoints) {
      this.observedEndpoints = endpoints;
      if (TRACKS.some((track) => {
        const endpoint = view.tracks[track].endpointId;
        return endpoint && !this.devices?.some((device) => device.kind === track && device.id === endpoint);
      })) void this.refreshDevices(false);
    }
    this.status.className = `status-chip ${toneClass(view.tone)}`;
    this.status.textContent = view.status.split(" · ").filter((part) => part !== view.elapsed).join(" · ");
    this.elapsed.textContent = view.elapsed;
    this.title.disabled = view.capturing;
    if (wasCapturing !== view.capturing) this.renderSources();
    this.renderTransport();
    if (this.startAfterInterrupt && view.canStart) {
      this.startAfterInterrupt = false;
      void this.start();
    }
    this.renderAlerts(view);
    this.exportProgress.hidden = !view.export;
    if (view.export) {
      if (view.export.percent === null) this.exportProgress.removeAttribute("value");
      else this.exportProgress.value = view.export.percent;
    }
    this.renderMeters();
    this.waveform.hidden = !(view.capturing || view.previewing);
    if (!this.waveform.hidden) this.drawWaveform(view);
    this.onChange();
  }

  private renderTransport(): void {
    const view = this.view;
    this.startButton.hidden = Boolean(view?.canStop);
    this.startButton.disabled = !this.choices || this.busy || this.previewRunning || !view?.canStart;
    this.previewButton.disabled = !this.choices || this.busy || this.previewRunning || Boolean(view?.capturing || view?.previewing);
    this.chord.hidden = !view?.hotkey;
    this.chord.textContent = view?.hotkey ?? "";
    this.stopButton.hidden = !view?.canStop;
    this.pauseButton.hidden = !view?.canStop || !view.canPause;
    if (String(Boolean(view?.paused)) !== this.pauseButton.dataset.paused) {
      this.pauseButton.dataset.paused = String(Boolean(view?.paused));
      setIcon(this.pauseButton, view?.paused ? ICONS.record : ICONS.pause, view?.paused ? tr("Retomar") : tr("Pausar"));
    }
    this.interruptButton.hidden = !view?.canInterrupt || Boolean(view?.canStop);
    const reason = !this.choices && this.initialization ? tr("Carregando as configurações de gravação…")
      : view && !view.capturing && !view.canStart ? view.hold || (view.startBlocker ? tr("Aguardando {job}.", { job: view.startBlocker }) : "") : "";
    this.blocked.textContent = reason;
    this.blocked.hidden = !reason;
  }

  private renderAlerts(view: RecordingView): void {
    for (const [track, alert] of this.lostAlerts) {
      if (view.lost.some((lost) => lost.track === track && lost.since === alert.key)) continue;
      alert.element.remove();
      this.lostAlerts.delete(track);
    }
    for (const lost of view.lost) {
      if (this.lostAlerts.has(lost.track)) continue;
      const element = h(
        "div",
        { class: "infobar warning", attrs: { role: "alert" } },
        h("span", { class: "glyph", text: "⚠", attrs: { "aria-hidden": "true" } }),
        h(
          "div",
          { class: "stack-sm" },
          h("span", { class: "title-line", text: tr("Sem áudio {source}", { source: lost.label }) }),
          h("p", { text: tr("A gravação continua e retoma sozinha quando o áudio voltar.") }),
          h("p", { class: "caption", text: tr("Trocar o dispositivo vale a partir da próxima gravação. Para continuar agora, reconecte o dispositivo.") }),
        ),
        h("div", { class: "actions" }, button(tr("Trocar dispositivo"), () => this.reviewSources(lost.track))),
      );
      this.lostAlerts.set(lost.track, { key: lost.since, element });
      this.lostSlot.append(element);
    }
    const key = view.error ? JSON.stringify([view.error, view.errorSession, view.attempt, view.capturing]) : "";
    if (key === this.errorKey) return;
    this.errorKey = key;
    if (!view.error) {
      this.recordingError.clear();
      return;
    }
    const error = new RpcError(-32000, "", { detail: view.error });
    const session = view.errorSession;
    if (view.capturing) {
      this.recordingError.fail(tr("A gravação encontrou um problema"), tr("A gravação continua. Os detalhes explicam o que aconteceu."), { error, tone: "warning" });
    } else {
      this.recordingError.fail(tr("A última gravação terminou com um problema"), session
        ? tr("Confira na Biblioteca o que foi preservado.")
        : tr("Verifique as fontes de áudio e tente novamente."), {
        error,
        action: session
          ? { label: tr("Abrir Biblioteca"), run: () => this.onNavigate("library", { recordingId: session }) }
          : { label: tr("Conferir fontes"), run: () => this.reviewSources() },
      });
    }
  }

  private renderMeters(): void {
    const view = this.view;
    if (!view) return;
    replace(this.meters, ...TRACKS.map((source) => this.meter(source, view.tracks[source], view.capturing || view.previewing)));
  }

  private meter(source: Track, track: TrackView, monitoring: boolean): HTMLElement {
    const fill = h("div", { class: "meter-fill" });
    fill.style.width = `${Math.round(track.level * 100)}%`;
    const choice = (this.view?.activeSources ?? this.choices)?.[source];
    const label = choice ? sourceLabel(this.devices ?? [], source, choice, track.endpointId)
      : this.initialization ? tr("Carregando fontes…") : tr("Fonte indisponível");
    const percent = Math.round(track.level * 100);
    return h(
      "div",
      { class: "meter", attrs: { "data-source": source } },
      h("div", { class: "btn-row meter-head" }, h("span", { text: track.label }), monitoring && choice?.enabled ? h("span", { class: "caption", text: track.reading }) : null),
      h("small", { class: "caption", text: label }),
      h("div", { class: "meter-track", attrs: { role: "meter", "aria-label": track.label, "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": percent } }, fill),
      monitoring && track.health ? h("small", { class: `caption ${toneText(track.tone)}`, text: track.health }) : null,
    );
  }

  private drawWaveform(view: RecordingView): void {
    const canvas = this.waveform;
    const width = canvas.clientWidth || 400;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(120 * ratio);
    const context = canvas.getContext("2d");
    if (!context) return;
    const styles = getComputedStyle(document.documentElement);
    const colors = {
      microphone: styles.getPropertyValue(view.paused ? "--color-chart-neutral" : "--color-chart-primary"),
      system: styles.getPropertyValue(view.paused ? "--color-chart-neutral" : "--color-chart-secondary"),
    };
    context.clearRect(0, 0, canvas.width, canvas.height);
    const lane = canvas.height / 2;
    TRACKS.forEach((track, index) => {
      const points = view.tracks[track].waveform;
      if (!points.length) return;
      const middle = lane * index + lane / 2;
      const step = canvas.width / Math.max(points.length, 360);
      context.fillStyle = colors[track].trim();
      points.forEach((value, i) => {
        const height = Math.max(1 * ratio, decibelScale(value) * (lane - 8 * ratio));
        context.fillRect(i * step, middle - height / 2, Math.max(1, step - ratio), height);
      });
    });
  }
}

/**
 * The meters' -60 dB to 0 dB scale (meeting_gui.meter_value). A linear amplitude would
 * draw a -30 dBFS microphone as a flat line beside louder system audio.
 */
function decibelScale(amplitude: number): number {
  if (!(amplitude > 0)) return 0;
  return Math.max(0, Math.min(1, 1 + Math.log10(Math.min(1, amplitude)) / 3));
}
