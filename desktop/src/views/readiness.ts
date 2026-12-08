// Recovery notices and actions for the current job or a saved recording.
import type { Bridge } from "../bridge";
import { button, h, replace } from "../dom";
import { tr } from "../i18n";
import type { Destination, Readiness, ReadinessRow } from "../types";
import { toneText, type MessageSlot } from "../ui";

/** Where a row's action leads; the page wires these to navigation. */
export interface ReadinessTargets {
  navigate: (destination: Destination, detail?: { recordingId?: string }) => void;
}

const REFRESH_GAP_MS = 1000;

export class ReadinessStrip {
  readonly element = h("div", { class: "card stack-sm readiness" });
  private last = 0;
  private timer: number | undefined;
  private attentionId: string | null = null;

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
    private readonly targets: ReadinessTargets,
  ) {
    this.element.hidden = true;
  }

  /** Refresh at most once a second; events (state pushes) call this, nothing polls. */
  refresh(): void {
    const wait = this.last + REFRESH_GAP_MS - Date.now();
    if (wait > 0) {
      window.clearTimeout(this.timer);
      this.timer = window.setTimeout(() => this.refresh(), wait);
      return;
    }
    this.last = Date.now();
    void this.bridge.call<Readiness>("recording.readiness").then(
      (readiness) => this.render(readiness),
      () => this.render({ rows: [{ key: "unavailable", tone: "warning", text: tr("Não foi possível verificar as gravações recentes."), action: tr("Tentar novamente") }], attentionId: null }),
    );
  }

  private render(readiness: Readiness): void {
    this.attentionId = readiness.attentionId;
    this.element.hidden = readiness.rows.length === 0;
    replace(
      this.element,
      ...readiness.rows.map((row) =>
        h(
          "div",
          { class: "readiness-row" },
          h("p", { class: toneText(row.tone) || "caption", text: row.text }),
          row.action ? button(row.action, () => void this.act(row), "quiet") : null,
        ),
      ),
    );
  }

  private async act(row: ReadinessRow): Promise<void> {
    if (row.key === "startup") {
      this.messages.fail(tr("Recuperação local pendente."), row.text, { tone: "warning" });
    } else if (row.key === "unavailable") {
      this.refresh();
    } else if (row.key === "attention") {
      this.targets.navigate("library", this.attentionId ? { recordingId: this.attentionId } : {});
    } else if (row.key === "job") {
      try {
        await this.bridge.call("recording.cancelProcessing");
      } catch (error) {
        this.messages.fail(tr("Não foi possível concluir a ação."), "", { error });
      }
      this.refresh();
    }
  }
}
