// Ditado settings: model, language, shortcuts and mode (saved together), plus
// the commands, corrections and licenses editors and model removal.
import type { Bridge } from "../bridge";
import { button, h, replace } from "../dom";
import { tr } from "../i18n";
import type { Confirmable, DictationSettingsView, DictationValues } from "../types";
import { confirmDialog, type MessageSlot } from "../ui";
import { commandsDialog, correctionsDialog, licensesDialog } from "./dictation-dialogs";
import { saveBar } from "./settings-recording";
import { settingsRadio } from "./settings-radio";

/** A chord as the engine stores it ("ctrl+alt+space"), from one key press; null for a lone modifier. */
export function chordFromEvent(event: KeyboardEvent): string | null {
  const code = event.code;
  let key: string;
  if (/^Key[A-Z]$/.test(code)) key = code.slice(3).toLowerCase();
  else if (/^Digit\d$/.test(code)) key = code.slice(5);
  else if (/^F([1-9]|1\d|2[0-4])$/.test(code)) key = code.toLowerCase();
  else if (code === "Space") key = "space";
  else if (code === "Enter" || code === "NumpadEnter") key = "enter";
  else if (["Control", "Alt", "Shift", "Meta", "OS"].some((name) => event.key.startsWith(name))) return null;
  else if (event.key.length === 1) key = event.key.toLowerCase();
  else return null;
  const modifiers = [event.ctrlKey && "ctrl", event.altKey && "alt", event.shiftKey && "shift", event.metaKey && "win"].filter(Boolean);
  return [...modifiers, key].join("+");
}

export const chordLabel = (spec: string): string => spec === "ctrl_r" ? tr("Ctrl direito")
  : spec.split("+").filter(Boolean).map((part) => part[0]?.toUpperCase() + part.slice(1)).join(" + ");

const shortcutHint = () => tr("Selecione o campo e pressione o atalho. Para o Ctrl direito sozinho, pressione e solte. Tab avança e Esc sai do campo.");

function modeHelp(mode: DictationValues["activationMode"]): string {
  if (mode === "hold") return tr("Segure o atalho para falar e solte para concluir. Esc cancela.");
  if (mode === "toggle") return tr("Pressione o mesmo atalho para iniciar e parar. Esc cancela.");
  return tr("Toque rápido para iniciar ou parar. Segure para falar e solte para concluir. Esc cancela.");
}

export class DictationSettings {
  readonly element = h("div", { class: "stack settings-grid settings-dictation" });
  private view: DictationSettingsView | null = null;
  private draft: DictationValues | null = null;
  private saving = false;
  private receipt = "";
  private shortcutNote = "";
  private shortcutEdits = Promise.resolve();

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
  ) {}

  get dirty(): boolean {
    return this.view !== null && this.draft !== null && JSON.stringify(this.draft) !== JSON.stringify(this.view.values);
  }

  async load(): Promise<void> {
    if (this.dirty) return this.render();
    try {
      this.accept(await this.bridge.call<DictationSettingsView>("dictation.settings"));
    } catch (error) {
      this.messages.fail(tr("Não foi possível carregar as configurações do ditado"), "", { error });
    }
    this.render();
  }

  private accept(view: DictationSettingsView): void {
    this.view = view;
    this.draft = { ...view.values };
  }

  private render(): void {
    const view = this.view;
    const draft = this.draft;
    if (!view || !draft) {
      replace(this.element, h("p", { class: "caption", text: tr("Carregando…") }));
      return;
    }
    const focused = this.element.contains(document.activeElement) ? document.activeElement?.id : "";
    this.finishShortcutCapture();
    const profile = h("select", { attrs: { id: "dictation-profile" } });
    for (const choice of view.profiles) profile.append(h("option", { text: choice.label, attrs: { value: choice.id } }));
    profile.value = draft.profile;
    profile.addEventListener("change", () => {
      draft.profile = profile.value;
      const allowed = view.languages[draft.profile] ?? [];
      if (!allowed.some((choice) => choice.id === draft.language)) draft.language = allowed[0]?.id ?? "auto";
      this.render();
    });
    const language = h("select", { attrs: { id: "dictation-language" } });
    for (const choice of view.languages[draft.profile] ?? []) language.append(h("option", { text: choice.label, attrs: { value: choice.id } }));
    language.value = draft.language;
    language.addEventListener("change", () => {
      draft.language = language.value;
      this.renderBar();
    });
    const modes = h("div", { class: "segmented", attrs: { id: "dictation-mode", role: "radiogroup", "aria-label": tr("Modo de gravação:") } });
    const modeDescription = h("p", { class: "caption", text: modeHelp(draft.activationMode) });
    const selectMode = settingsRadio(modes, [
      ["smart", tr("Inteligente")],
      ["hold", tr("Segure para falar")],
      ["toggle", tr("Iniciar / Parar (mãos livres)")],
    ], (value) => {
      draft.activationMode = value;
      selectMode(value);
      modeDescription.textContent = modeHelp(value);
      this.renderBar();
    });
    selectMode(draft.activationMode);
    const remove = button(tr("Remover modelo"), () => void this.removeModel(), "quiet");
    remove.disabled = !view.profiles.find((choice) => choice.id === view.values.profile)?.installed;
    const advanced = h("details", { class: "settings-advanced" },
      h("summary", { text: tr("Opções avançadas de modelos") }),
      h("label", { class: "field" }, h("span", { text: tr("Modelo de transcrição local") }), profile),
      remove,
    );
    advanced.open = this.element.querySelector<HTMLDetailsElement>(".settings-advanced")?.open ?? false;
    replace(
      this.element,
      h(
        "section",
        { class: "card stack-sm" },
        h("h2", { text: tr("Idioma") }),
        h("label", { class: "field" }, h("span", { text: tr("Idioma") }), language),
        advanced,
      ),
      h(
        "section",
        { class: "card stack-sm" },
        h("h2", { text: tr("Atalhos") }),
        this.shortcutField("dictation-hotkey", tr("Ditado:"), "hotkey"),
        this.shortcutField("dictation-command-hotkey", tr("Comando por voz:"), "commandHotkey"),
        h("p", { class: "caption", attrs: { role: "status", id: "dictation-shortcut-status" }, text: this.shortcutNote || shortcutHint() }),
        h("div", { class: "field" }, h("span", { text: tr("Modo de gravação:") }), modes),
        modeDescription,
      ),
      h(
        "section",
        { class: "card stack-sm settings-wide" },
        h("h2", { text: tr("Comandos por voz") }),
        h("p", { class: "caption dictation-counts", text: this.counts(view) }),
        h(
          "div",
          { class: "btn-row" },
          button(tr("Configurar comandos…"), () => void commandsDialog(this.bridge).then((saved) => { if (saved) void this.refreshCounts(); })),
          button(tr("Correções…"), () => void correctionsDialog(this.bridge).then((saved) => { if (saved) void this.refreshCounts(); })),
          button(tr("Recarregar comandos"), () => void this.reloadCommands(), "quiet"),
          button(tr("Licenças e atribuições…"), () => void licensesDialog(this.bridge), "quiet"),
        ),
      ),
      h("div", { class: "save-slot" }),
    );
    if (focused) this.element.querySelector<HTMLElement>(`#${focused}`)?.focus();
    this.renderBar();
  }

  finishShortcutCapture(): void {
    const active = document.activeElement;
    if (active instanceof HTMLInputElement && this.element.contains(active) && active.hasAttribute("data-shortcut-capture")) active.blur();
  }

  /** Record a chord on press or standalone Right Ctrl on release while global shortcuts are paused. */
  private shortcutField(id: string, label: string, field: "hotkey" | "commandHotkey"): HTMLElement {
    const draft = this.draft;
    const input = h("input", { attrs: { id, type: "text", readonly: "", autocomplete: "off", "data-shortcut-capture": true, "aria-describedby": "dictation-shortcut-status" } });
    input.value = draft ? chordLabel(draft[field]) : "";
    let ready = false;
    let focusVersion = 0;
    const pressed = new Set<string>();
    let rightCtrlOnly = false;
    const capture = (chord: string) => {
      if (!this.draft) return;
      this.draft[field] = chord;
      input.value = chordLabel(chord);
      this.renderBar();
    };
    input.addEventListener("focus", () => {
      const version = ++focusVersion;
      this.shortcutEdits = this.shortcutEdits.then(async () => {
        if (version !== focusVersion) return;
        const result = await this.bridge.call<{ ready: boolean; message: string }>("dictation.beginShortcutEdit");
        if (version !== focusVersion) return;
        ready = result.ready;
        this.note(result.message);
      }).catch((error: unknown) => this.messages.fail(tr("Não foi possível concluir a ação."), "", { error }));
    });
    input.addEventListener("blur", () => {
      focusVersion++;
      ready = false;
      pressed.clear();
      rightCtrlOnly = false;
      this.note("");
      // A failure here would leave the global shortcuts paused, so it must show.
      this.shortcutEdits = this.shortcutEdits.then(async () => { await this.bridge.call("dictation.endShortcutEdit"); }).catch((error: unknown) =>
        this.messages.fail(tr("Os atalhos globais podem continuar pausados"), tr("Feche e abra a janela para retomá-los."), { error }));
    });
    input.addEventListener("keydown", (event) => {
      if (event.code !== "ControlRight") rightCtrlOnly = false;
      if (event.key === "Tab") return;
      event.preventDefault();
      event.stopPropagation();
      if (event.key === "Escape") return input.blur();
      const key = event.code || event.key;
      if (key === "ControlRight") {
        if (!event.repeat && !pressed.has(key)) {
          rightCtrlOnly = ready && !pressed.size && !event.altKey && !event.shiftKey && !event.metaKey;
        }
        pressed.add(key);
        return;
      }
      pressed.add(key);
      if (!ready) return;
      const chord = chordFromEvent(event);
      if (!chord) return;
      if (!chord.includes("+")) return this.note(tr("Pressione e solte o Ctrl direito ou use uma combinação de modificador e tecla."));
      capture(chord);
    });
    input.addEventListener("keyup", (event) => {
      pressed.delete(event.code || event.key);
      const captureRightCtrl = rightCtrlOnly && event.code === "ControlRight" && !event.ctrlKey;
      rightCtrlOnly = false;
      if (ready && captureRightCtrl) capture("ctrl_r");
    });
    return h("label", { class: "field" }, h("span", { text: label }), input);
  }

  private note(text: string): void {
    this.shortcutNote = text;
    const status = this.element.querySelector<HTMLElement>(".card [role=status]");
    if (status) status.textContent = text || shortcutHint();
  }

  private renderBar(): void {
    const slot = this.element.querySelector(".save-slot");
    if (slot) replace(slot as HTMLElement, saveBar({ dirty: this.dirty, saving: this.saving, receipt: this.receipt }, () => this.discard(), () => void this.save()));
  }

  private discard(): void {
    if (!this.view) return;
    this.accept(this.view);
    this.render();
  }

  private async save(confirmed = false): Promise<void> {
    if (!this.draft || this.saving) return;
    this.saving = true;
    this.renderBar();
    try {
      const result = await this.bridge.call<{ status: "saved"; settings: DictationSettingsView } | { status: "confirm"; title: string; message: string }>("dictation.save", { values: this.draft, confirmed });
      if (result.status === "confirm") {
        this.saving = false;
        if (await confirmDialog({ title: result.title, body: result.message, confirm: tr("Baixar e salvar") })) return this.save(true);
        return this.renderBar();
      }
      this.accept(result.settings);
      this.receipt = tr("Configurações do ditado salvas.");
      this.messages.clear();
    } catch (error) {
      this.messages.fail(tr("Não foi possível salvar. Tente novamente."), "", { error });
    }
    this.saving = false;
    this.render();
  }

  private counts(view: DictationSettingsView): string {
    const commands = view.commands === 1 ? tr("1 comando") : tr("{count} comandos", { count: view.commands });
    const corrections = view.corrections === 1 ? tr("1 correção") : tr("{count} correções", { count: view.corrections });
    return `${commands} · ${corrections}`;
  }

  private async refreshCounts(): Promise<void> {
    try {
      const fresh = await this.bridge.call<DictationSettingsView>("dictation.settings");
      if (this.view) Object.assign(this.view, { commands: fresh.commands, corrections: fresh.corrections });
      const counts = this.element.querySelector(".dictation-counts");
      if (counts) counts.textContent = this.counts(fresh);
    } catch (error) {
      this.messages.fail(tr("Não foi possível carregar as configurações do ditado"), "", { error });
    }
  }

  private async reloadCommands(): Promise<void> {
    try {
      await this.bridge.call("dictation.reloadCommands");
      this.messages.say(tr("Comandos recarregados."));
      await this.refreshCounts();
    } catch (error) {
      this.messages.fail(tr("Não foi possível concluir a ação."), "", { error });
    }
  }

  private async removeModel(): Promise<void> {
    try {
      const first = await this.bridge.call<Confirmable>("dictation.removeModel");
      if (first.status !== "confirm" || !(await confirmDialog({ title: first.title, body: first.message, confirm: tr("Remover"), danger: true }))) return;
      await this.bridge.call("dictation.removeModel", { confirmed: true });
      this.messages.say(tr("Modelo removido. A entrada por voz foi desligada."));
      this.view = null;
      await this.load();
    } catch (error) {
      this.messages.fail(tr("Não foi possível remover o modelo."), "", { error });
    }
  }
}
