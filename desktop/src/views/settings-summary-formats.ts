// Configurações › Gravação › Formatos de resumo: create, duplicate, edit, switch off
// and delete the formats the Library offers when generating a summary.
import type { Bridge } from "../bridge";
import { button, h, iconButton, ICONS, replace } from "../dom";
import { tr } from "../i18n";
import type { Confirmable, SummaryProfile } from "../types";
import { confirmDialog, type MessageSlot } from "../ui";

export class SummaryFormatsCard {
  readonly element = h("section", { class: "card stack-sm summary-formats" });
  private profiles: SummaryProfile[] | null = null;
  private busy = false;
  private token = 0;

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
  ) {}

  async load(): Promise<void> {
    // Settings visits and saves both reload; only the newest answer is shown.
    const token = ++this.token;
    if (this.profiles === null) this.render();
    try {
      const { profiles } = await this.bridge.call<{ profiles: SummaryProfile[] }>("library.profiles");
      if (token !== this.token) return;
      this.profiles = profiles;
    } catch (error) {
      if (token !== this.token) return;
      this.profiles ??= [];
      this.messages.fail(tr("Não foi possível carregar os formatos de resumo"), "", { error });
    }
    this.render();
  }

  private render(): void {
    const heading = h("h2", { text: tr("Formatos de resumo") });
    const create = button(tr("Criar formato…"), () => void this.edit("create"), "quiet");
    create.disabled = this.busy;
    if (this.profiles === null) {
      replace(this.element, heading, h("p", { class: "caption", text: tr("Carregando…") }));
      return;
    }
    const rows = this.profiles.map((profile) => {
      const actions = [
        iconButton(tr("Duplicar…"), ICONS.copy, () => void this.edit("duplicate", profile)),
        profile.custom ? iconButton(tr("Editar…"), ICONS.rename, () => void this.edit("edit", profile)) : null,
        profile.custom ? iconButton(tr("Excluir…"), ICONS.trash, () => void this.remove(profile)) : null,
      ].filter((control): control is HTMLButtonElement => control !== null);
      let toggle: HTMLInputElement | null = null;
      if (profile.custom) {
        toggle = h("input", { attrs: { type: "checkbox", role: "switch", "aria-label": tr("Ativar {name}", { name: profile.name }), "data-focus": `on-${profile.id}` } });
        toggle.checked = !profile.disabled;
        toggle.addEventListener("change", () => void this.setEnabled(profile));
      }
      for (const control of actions) {
        control.classList.add("compact");
        control.dataset.focus = `${control.getAttribute("aria-label")}-${profile.id}`;
      }
      for (const control of [...actions, toggle]) if (control) control.disabled = this.busy;
      return h(
        "li",
        { class: profile.disabled ? "format-row is-off" : "format-row" },
        h("div", { class: "format-name" },
          h("span", { text: profile.name }),
          h("small", { class: "caption", text: profile.disabled ? tr("desativado") : profile.description })),
        toggle ? h("label", { class: "switch" }, toggle) : null,
        h("div", { class: "format-actions" }, ...actions),
      );
    });
    replace(this.element, h("div", { class: "card-head" }, heading, create), h("ul", { class: "format-list" }, ...rows));
  }

  private async run(work: () => Promise<void>, failure: string): Promise<void> {
    if (this.busy) return;
    this.busy = true;
    const focused = (document.activeElement as HTMLElement | null)?.dataset.focus ?? "";
    this.render();
    try {
      await work();
    } catch (error) {
      this.messages.fail(failure, "", { error });
    }
    this.busy = false;
    await this.load();
    // A deleted row takes its button with it; focus falls back to Create.
    const target = focused ? this.element.querySelector<HTMLElement>(`[data-focus="${CSS.escape(focused)}"]`) : null;
    (target ?? this.element.querySelector<HTMLElement>(".card-head .btn"))?.focus();
  }

  private async edit(mode: "create" | "duplicate" | "edit", base?: SummaryProfile): Promise<void> {
    const values = await profileDialog(
      mode === "duplicate" && base ? tr("{name} (cópia)", { name: base.baseName || base.name }) : mode === "edit" && base ? base.baseName : "",
      base && mode !== "create" ? base.instructions : "",
    );
    if (!values) return;
    await this.run(async () => {
      await this.bridge.call("library.saveProfile", { mode, baseId: base?.id ?? "", ...values });
      this.messages.say(tr("Perfil de relatório salvo."));
    }, tr("Não foi possível salvar o perfil"));
  }

  private setEnabled(profile: SummaryProfile): Promise<void> {
    return this.run(async () => {
      await this.bridge.call("library.setProfileEnabled", { profileId: profile.id, enabled: profile.disabled });
    }, tr("Não foi possível salvar o perfil"));
  }

  private async remove(profile: SummaryProfile): Promise<void> {
    const first = await this.bridge.call<Confirmable>("library.deleteProfile", { profileId: profile.id }).catch((error: unknown) => {
      this.messages.fail(tr("Não foi possível salvar o perfil"), "", { error });
      return null;
    });
    if (first?.status !== "confirm" || !(await confirmDialog({ title: first.title, body: first.message, confirm: tr("Excluir"), danger: true }))) return;
    await this.run(async () => {
      await this.bridge.call("library.deleteProfile", { profileId: profile.id, confirmed: true });
    }, tr("Não foi possível salvar o perfil"));
  }
}

/** The custom-format form: a name and optional extra instructions, with the Tk limits. */
function profileDialog(name: string, instructions: string): Promise<{ name: string; instructions: string } | null> {
  return new Promise((resolve) => {
    const opener = document.activeElement as HTMLElement | null;
    const dialog = h("dialog", { attrs: { "aria-labelledby": "profile-title" } });
    const nameInput = h("input", { attrs: { type: "text", maxlength: 128 } });
    nameInput.value = name;
    const instructionsInput = h("textarea", { attrs: { rows: 5, maxlength: 2000 } });
    instructionsInput.value = instructions;
    const status = h("p", { class: "caption text-warning", attrs: { role: "status" } });
    const finish = (value: { name: string; instructions: string } | null) => {
      dialog.close();
      dialog.remove();
      opener?.focus();
      resolve(value);
    };
    const save = button(tr("Salvar"), () => {
      if (!nameInput.value.trim() || nameInput.value.length > 128) {
        status.textContent = tr("Nome: use de 1 a 128 caracteres.");
        return;
      }
      finish({ name: nameInput.value.trim(), instructions: instructionsInput.value });
    }, "primary");
    dialog.append(
      h("h2", { text: tr("Formato personalizado"), attrs: { id: "profile-title" } }),
      h("label", { class: "field" }, h("span", { text: tr("Nome") }), nameInput),
      h("label", { class: "field" }, h("span", { text: tr("Instruções adicionais") }), instructionsInput),
      status,
      h("div", { class: "dialog-actions" }, button(tr("Cancelar"), () => finish(null)), save),
    );
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      finish(null);
    });
    document.body.append(dialog);
    dialog.showModal();
    nameInput.focus();
  });
}
