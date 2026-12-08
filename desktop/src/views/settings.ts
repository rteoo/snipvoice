// Configurações: Geral applies immediately; Ditado, Gravação and Privacidade are saved
// drafts that survive switching sections; Modelos downloads and removes models.
import type { Bridge } from "../bridge";
import { h, replace } from "../dom";
import { tr } from "../i18n";
import { applyAppearance } from "../theme";
import type { Appearance, Hello, LocationView } from "../types";
import { MessageSlot, pageHeader } from "../ui";
import { LocationCard } from "./location";
import { ModelsSettings } from "./settings-models";
import { PrivacySettings } from "./settings-privacy";
import { RecordingSettings } from "./settings-recording";
import { DictationSettings } from "./dictation-settings";
import { settingsRadio } from "./settings-radio";
import "../styles/settings.css";

const APPEARANCES: [Appearance, () => string, () => string][] = [
  ["dark", () => tr("Escuro"), () => tr("Tema escuro fixo.")],
  ["light", () => tr("Claro"), () => tr("Tema claro fixo.")],
  ["system", () => tr("Sistema"), () => tr("Segue o tema do sistema.")],
];

type Section = "general" | "dictation" | "recording" | "privacy" | "models";
const SECTIONS: Section[] = ["general", "dictation", "recording", "privacy", "models"];

export class SettingsPage {
  readonly element: HTMLElement;
  readonly messages = new MessageSlot();
  private section: Section = "general";
  private readonly appearanceRow = h("div", { class: "segmented", attrs: { role: "radiogroup", "aria-labelledby": "appearance-heading" } });
  private readonly appearanceHint = h("p", { class: "caption" });
  private readonly selectAppearance: (value: Appearance) => void;
  private savedAppearance: Appearance;
  private appearanceWrite = Promise.resolve();
  private readonly tabs = h("div", { class: "tabs settings-tabs", attrs: { role: "tablist", "aria-label": tr("Seções das configurações") } });
  private readonly sectionSelect = h("select", { class: "settings-section-select", attrs: { "aria-label": tr("Seções das configurações"), "aria-controls": "settings-panel" } });
  private readonly panel = h("div", { class: "page-body settings", attrs: { role: "tabpanel", id: "settings-panel" } });
  private readonly general: HTMLElement;
  private readonly dataLocation: LocationCard;
  private readonly recording: RecordingSettings;
  private readonly dictation: DictationSettings;
  private readonly privacy: PrivacySettings;
  private readonly models: ModelsSettings;

  constructor(
    private readonly bridge: Bridge,
    private readonly hello: Hello,
    private readonly onLanguage: (language: string, catalog: Record<string, string>) => void,
    onLibraryChanged: () => void,
  ) {
    this.savedAppearance = hello.appearance;
    this.selectAppearance = settingsRadio(this.appearanceRow, APPEARANCES.map(([value, label]) => [value, label()]), (value) => this.setAppearance(value));
    this.dataLocation = new LocationCard(bridge, this.messages, "data", hello.enginePid);
    this.recording = new RecordingSettings(bridge, this.messages, hello.enginePid);
    this.dictation = new DictationSettings(bridge, this.messages);
    this.privacy = new PrivacySettings(bridge, this.messages, onLibraryChanged);
    this.models = new ModelsSettings(bridge, this.messages, hello.enginePid);
    const language = h("select", { attrs: { id: "language" } });
    for (const [code, name] of Object.entries(hello.languages)) {
      const option = h("option", { text: name, attrs: { value: code } });
      option.selected = code === hello.language;
      language.append(option);
    }
    language.addEventListener("change", () => void this.setLanguage(language));
    this.general = h(
      "div",
      { class: "stack settings-grid settings-general" },
      h(
        "div",
        { class: "card stack-sm" },
        h("h2", { text: tr("Idioma") }),
        h("label", { class: "field", attrs: { for: "language" } }, h("span", { text: tr("Idioma da interface") }), language),
      ),
      h("div", { class: "card stack-sm" }, h("h2", { text: tr("Aparência"), attrs: { id: "appearance-heading" } }), this.appearanceRow, this.appearanceHint),
      this.dataLocation.element,
    );
    const labels: Record<Section, string> = { general: tr("Geral"), dictation: tr("Ditado"), recording: tr("Gravação"), privacy: tr("Privacidade"), models: tr("Modelos") };
    for (const section of SECTIONS) {
      this.sectionSelect.append(h("option", { text: labels[section], attrs: { value: section } }));
      const tab = h("button", {
        class: "tab",
        text: labels[section],
        attrs: { type: "button", role: "tab", id: `settings-tab-${section}`, "aria-controls": "settings-panel" },
      });
      tab.addEventListener("click", () => this.show(section));
      tab.addEventListener("keydown", (event) => {
        let index: number;
        switch (event.key) {
          case "Home": index = 0; break;
          case "End": index = SECTIONS.length - 1; break;
          case "ArrowRight": index = (SECTIONS.indexOf(section) + 1) % SECTIONS.length; break;
          case "ArrowLeft": index = (SECTIONS.indexOf(section) - 1 + SECTIONS.length) % SECTIONS.length; break;
          default: return;
        }
        event.preventDefault();
        const next = SECTIONS[index] ?? "general";
        this.show(next);
        this.tabs.querySelector<HTMLElement>(`#settings-tab-${next}`)?.focus();
      });
      this.tabs.append(tab);
    }
    this.sectionSelect.addEventListener("change", () => this.show(this.sectionSelect.value as Section));
    this.element = h("section", { class: "page" }, pageHeader(tr("Configurações")), h("div", { class: "settings-head" }, this.tabs, this.sectionSelect), this.messages.element, this.panel);
    this.renderAppearance();
    this.show("general");
  }

  /** Opens one section; drafts keep their unsaved values while another is shown. */
  show(section: Section): void {
    this.finishShortcutCapture();
    if (this.section === "recording" && section !== "recording") this.clearSummaryKey();
    this.section = section;
    this.sectionSelect.value = section;
    this.tabs.querySelectorAll<HTMLElement>("[role=tab]").forEach((tab) => {
      const current = tab.id === `settings-tab-${section}`;
      tab.setAttribute("aria-selected", String(current));
      tab.tabIndex = current ? 0 : -1;
    });
    this.panel.setAttribute("aria-labelledby", `settings-tab-${section}`);
    this.messages.clear();
    if (section === "general") {
      replace(this.panel, this.general);
      void this.loadLocations();
    } else if (section === "dictation") {
      replace(this.panel, this.dictation.element);
      void this.dictation.load();
    } else if (section === "recording") {
      replace(this.panel, this.recording.element);
      void this.recording.load();
    } else if (section === "privacy") {
      replace(this.panel, this.privacy.element);
      void this.privacy.load();
    } else {
      replace(this.panel, this.models.element);
      void this.loadLocations();
    }
  }

  finishShortcutCapture(): void {
    this.dictation.finishShortcutCapture();
  }

  clearSummaryKey(): void {
    this.recording.clearSummaryKey();
  }

  private async loadLocations(): Promise<void> {
    try {
      const view = await this.bridge.call<Record<"data" | "models", LocationView>>("settings.locations");
      if (this.section === "general") this.dataLocation.show(view.data);
      else if (this.section === "models") await this.models.load(view.models);
    } catch (error) {
      this.messages.fail(tr("Não foi possível carregar as pastas"), "", { error });
      if (this.section === "models") await this.models.load();
    }
  }

  private renderAppearance(): void {
    const current = this.hello.appearance;
    this.selectAppearance(current);
    this.appearanceHint.textContent = APPEARANCES.find(([value]) => value === current)?.[2]() ?? "";
  }

  private setAppearance(value: Appearance): void {
    if (value === this.hello.appearance) return;
    this.hello.appearance = value;
    applyAppearance(value);
    this.renderAppearance();
    this.appearanceWrite = this.appearanceWrite.then(async () => {
      try {
        await this.bridge.call("app.setAppearance", { appearance: value });
        this.savedAppearance = value;
      } catch (error) {
        if (this.hello.appearance !== value) return;
        this.hello.appearance = this.savedAppearance;
        applyAppearance(this.savedAppearance);
        this.renderAppearance();
        if (this.appearanceRow.contains(document.activeElement)) this.appearanceRow.querySelector<HTMLElement>("[aria-checked=true]")?.focus();
        this.messages.fail(tr("Não foi possível salvar a aparência. Tente de novo."), "", { error });
      }
    });
  }

  private async setLanguage(select: HTMLSelectElement): Promise<void> {
    if (this.dictation.dirty || this.recording.dirty || this.privacy.dirty) {
      select.value = this.hello.language;
      this.messages.fail(tr("Alterações não salvas"), tr("Salve ou descarte as alterações antes de trocar o idioma; a janela é reconstruída."), { tone: "warning" });
      return;
    }
    select.disabled = true;
    try {
      const result = await this.bridge.call<{ language: string; catalog: Record<string, string> }>("app.setLanguage", { language: select.value });
      this.onLanguage(result.language, result.catalog);
    } catch (error) {
      select.value = this.hello.language;
      select.disabled = false;
      this.messages.fail(tr("Não foi possível salvar o idioma"), "", { error });
    }
  }
}
