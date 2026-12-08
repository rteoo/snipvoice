// Ditado editors as modal dialogs: spoken commands, transcript corrections and
// licenses. Each edits a private draft; nothing is stored until Save.
import type { Bridge } from "../bridge";
import { button, h, replace } from "../dom";
import { tr } from "../i18n";
import type { Correction, VoiceCommand } from "../types";
import { confirmDialog } from "../ui";

function modal(title: string, wide = false): { dialog: HTMLDialogElement; close: () => void } {
  const opener = document.activeElement as HTMLElement | null;
  const dialog = h("dialog", { class: wide ? "editor-dialog" : "", attrs: { "aria-labelledby": "editor-title" } });
  dialog.append(h("h2", { text: title, attrs: { id: "editor-title" } }));
  const close = () => {
    dialog.close();
    dialog.remove();
    opener?.focus();
  };
  document.body.append(dialog);
  return { dialog, close };
}

/** A list of pairs with a form under it: select a row to edit it, or start a new one. */
function pairEditor<T>(options: {
  title: string;
  intro: string;
  columns: [string, string];
  load: () => Promise<T[]>;
  save: (items: T[], baseline: T[]) => Promise<void>;
  read: (item: T) => [string, string];
  make: (first: string, second: string) => T;
  check: (item: T, items: T[], editing: number | null) => string;
  multiline: boolean;
  empty: string;
}): Promise<boolean> {
  return new Promise((resolve) => {
    const { dialog, close } = modal(options.title, true);
    let baseline: T[] = [];
    let items: T[] = [];
    let editing: number | null = null;
    let phase: "loading" | "unavailable" | "ready" | "saving" = "loading";
    let deciding = false;
    const status = h("p", { class: "caption", attrs: { role: "status", "aria-live": "polite" } });
    const tbody = h("tbody");
    const first = h("input", { attrs: { type: "text", id: "editor-first", maxlength: 160 } });
    const second = options.multiline ? h("textarea", { attrs: { id: "editor-second", rows: 4 } }) : h("input", { attrs: { type: "text", id: "editor-second" } });
    const apply = button(tr("Aplicar"), () => commit());
    const remove = button(tr("Remover"), () => removeSelected(), "quiet");
    const add = button(tr("Novo"), () => void select(null), "quiet");
    const save = button(tr("Salvar"), () => void persist(), "primary");
    const cancel = button(tr("Cancelar"), () => void leave());
    const retry = button(tr("Tentar novamente"), () => void load(), "quiet");
    const selected = (): [string, string] => editing === null ? ["", ""] : options.read(items[editing] as T);
    const pending = () => {
      const [one, two] = selected();
      return first.value !== one || second.value !== two;
    };
    const dirty = () => pending() || JSON.stringify(items) !== JSON.stringify(baseline);
    const updateControls = () => {
      const ready = phase === "ready";
      first.disabled = second.disabled = add.disabled = !ready;
      apply.disabled = !ready || !pending();
      remove.disabled = !ready || editing === null;
      save.disabled = !ready || !dirty();
      cancel.disabled = phase === "saving";
      retry.hidden = phase !== "unavailable";
      tbody.inert = !ready;
    };
    const finish = (saved: boolean) => {
      close();
      resolve(saved);
    };
    const confirmDiscard = async (body: string): Promise<boolean> => {
      deciding = true;
      try {
        return await confirmDialog({ title: tr("Alterações não salvas"), body, confirm: tr("Descartar"), danger: true });
      } finally {
        deciding = false;
      }
    };
    const leave = async () => {
      if (phase === "saving" || deciding) return;
      if (dirty() && !(await confirmDiscard(tr("Descartar as alterações deste editor?")))) return;
      finish(false);
    };
    const fill = (index: number | null) => {
      editing = index;
      const [one, two] = selected();
      first.value = one;
      second.value = two;
      tbody.querySelectorAll("tr[data-index]").forEach((row) => row.setAttribute("aria-selected", String(Number(row.getAttribute("data-index")) === index)));
      updateControls();
    };
    const select = async (index: number | null) => {
      if (phase !== "ready" || deciding) return;
      if (index === null || index !== editing) {
        if (pending() && !(await confirmDiscard(tr("Descartar as alterações desta linha?")))) return;
        status.textContent = "";
        fill(index);
      }
      first.focus();
    };
    const render = () => {
      replace(
        tbody,
        ...(items.length
          ? items.map((item, index) => {
              const [one, two] = options.read(item);
              const row = h("tr", { attrs: { tabindex: 0, "data-index": index, "aria-selected": String(index === editing) } }, h("td", { text: one, attrs: { title: one } }), h("td", { text: two.split(/\s+/).join(" ").slice(0, 120), attrs: { title: two } }));
              row.addEventListener("click", () => void select(index));
              row.addEventListener("keydown", (event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  void select(index);
                }
              });
              return row;
            })
          : [h("tr", {}, h("td", { class: "empty", text: options.empty, attrs: { colspan: 2 } }))]),
      );
      updateControls();
    };
    const withPendingRow = (): T[] | null => {
      if (!pending()) return items;
      const item = options.make(first.value, second.value);
      const problem = options.check(item, items, editing);
      if (problem) {
        status.textContent = problem;
        first.focus();
        return null;
      }
      return editing === null ? [...items, item] : items.map((current, index) => (index === editing ? item : current));
    };
    const commit = () => {
      if (phase !== "ready" || deciding) return;
      const candidate = withPendingRow();
      if (!candidate) return;
      items = candidate;
      status.textContent = "";
      fill(null);
      render();
      first.focus();
    };
    const removeSelected = () => {
      if (phase !== "ready" || deciding || editing === null) return;
      items = items.filter((_item, index) => index !== editing);
      status.textContent = "";
      fill(null);
      render();
      first.focus();
    };
    const persist = async () => {
      if (phase !== "ready" || deciding || !dirty()) return;
      const candidate = withPendingRow();
      if (!candidate) return;
      phase = "saving";
      updateControls();
      status.textContent = tr("Salvando…");
      try {
        await options.save(candidate, baseline);
        finish(true);
      } catch (error) {
        phase = "ready";
        status.textContent = error instanceof Error ? error.message : String(error);
        updateControls();
        save.focus();
      }
    };
    for (const field of [first, second]) field.addEventListener("input", () => {
      status.textContent = "";
      updateControls();
    });
    const load = async () => {
      phase = "loading";
      status.textContent = tr("Carregando…");
      updateControls();
      try {
        const loaded = await options.load();
        if (!dialog.open) return;
        baseline = loaded;
        items = [...loaded];
        phase = "ready";
        status.textContent = "";
        render();
        first.focus();
      } catch (error) {
        if (!dialog.open) return;
        phase = "unavailable";
        status.textContent = error instanceof Error ? error.message : String(error);
        updateControls();
        retry.focus();
      }
    };
    dialog.append(
      h("p", { class: "caption", text: options.intro }),
      h("div", { class: "table-scroll" }, h("table", { class: "list" }, h("thead", {}, h("tr", {}, ...options.columns.map((label) => h("th", { text: label, attrs: { scope: "col" } })))), tbody)),
      h("label", { class: "field" }, h("span", { text: options.columns[0] }), first),
      h("label", { class: "field" }, h("span", { text: options.columns[1] }), second),
      h("div", { class: "btn-row" }, add, apply, remove),
      status,
      h("div", { class: "dialog-actions" }, retry, cancel, save),
    );
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      void leave();
    });
    updateControls();
    dialog.showModal();
    void load();
  });
}

export function commandsDialog(bridge: Bridge): Promise<boolean> {
  return pairEditor<VoiceCommand>({
    title: tr("Comandos por voz"),
    intro: tr("Associe uma frase falada ao texto que deseja inserir. O comando deve corresponder à frase inteira."),
    columns: [tr("Frase falada"), tr("Texto a inserir")],
    load: async () => (await bridge.call<{ commands: VoiceCommand[] }>("dictation.commands")).commands,
    save: async (commands, baseline) => void (await bridge.call("dictation.saveCommands", { commands, baseline })),
    read: (item) => [item.phrase, item.text],
    make: (phrase, text) => ({ phrase: phrase.split(/\s+/).filter(Boolean).join(" ").toLowerCase(), text }),
    check: (item, items, editing) => {
      if (!item.phrase || item.phrase.startsWith("_") || item.phrase.length > 160) return tr("Use uma frase de até 160 caracteres, sem começar com sublinhado.");
      if (!item.text.trim() || item.text.length > 100_000) return tr("Informe um texto de até 100.000 caracteres para inserir.");
      if (items.some((other, index) => index !== editing && other.phrase.toLowerCase() === item.phrase)) return tr("Já existe um comando com essa frase.");
      return "";
    },
    multiline: true,
    empty: tr("Nenhum comando. Adicione uma frase e o texto abaixo."),
  });
}

export function correctionsDialog(bridge: Bridge): Promise<boolean> {
  return pairEditor<Correction>({
    title: tr("Correções da transcrição"),
    intro: tr("Corrija termos recorrentes reconhecidos incorretamente."),
    columns: [tr("Texto reconhecido incorretamente:"), tr("Substituir por:")],
    load: async () => (await bridge.call<{ items: Correction[] }>("dictation.corrections")).items,
    save: async (items, baseline) => void (await bridge.call("dictation.saveCorrections", { items, baseline })),
    read: (item) => [item.source, item.replacement],
    make: (source, replacement) => ({ source: source.trim(), replacement }),
    check: (item, items, editing) => {
      if (!item.source || !item.replacement.trim()) return tr("O texto não pode ser vazio ou muito longo.");
      if (items.some((other, index) => index !== editing && other.source.toLowerCase() === item.source.toLowerCase())) return tr("Revise os termos informados.");
      return "";
    },
    multiline: false,
    empty: tr("Nenhuma correção ainda."),
  });
}

export async function licensesDialog(bridge: Bridge): Promise<void> {
  const { dialog, close } = modal(tr("Licenças e atribuições"), true);
  const body = h("pre", { class: "licenses selectable", text: tr("Carregando…") });
  dialog.append(body, h("div", { class: "dialog-actions" }, button(tr("Fechar"), close, "primary")));
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  dialog.showModal();
  try {
    body.textContent = (await bridge.call<{ lines: string[] }>("dictation.licenses")).lines.join("\n");
  } catch (error) {
    body.textContent = error instanceof Error ? error.message : String(error);
  }
}
