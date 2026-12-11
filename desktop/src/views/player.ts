// Playback of a recording's saved final audio. The engine plays it; its
// progress arrives with every recording.state push.
import type { Bridge } from "../bridge";
import { h, iconButton, ICONS, replace, setIcon } from "../dom";
import { tr } from "../i18n";
import type { RecordingView, SessionDetail } from "../types";
import type { MessageSlot } from "../ui";

const clock = (seconds: number): string => new Date(Math.max(0, Math.floor(seconds)) * 1000).toISOString().slice(11, 19);

/** "00:01:02 Microfone: text" (meeting_text._timestamped) → 62; null without a leading time. */
export function lineStart(line: string): number | null {
  const match = /^(\d{2,}):([0-5]\d):([0-5]\d)(?=[\s:])/.exec(line.trim());
  return match ? Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]) : null;
}

export class Player {
  readonly element = h("div", { class: "player" });
  private detail: SessionDetail | null = null;
  private playback: RecordingView["playback"] | null = null;
  private generation = -1;
  private blocked = "";
  private dragging = false;
  private failedGeneration = -1;
  /** Where a pause asked the engine to stop, so its end keeps the place instead of rewinding. */
  private pausedAt: number | null = null;
  private readonly toggle = iconButton(tr("Reproduzir"), ICONS.play, () => void this.togglePlayback(), "primary");
  private readonly slider = h("input", { attrs: { type: "range", min: 0, step: 1, "aria-label": tr("Posição do áudio") } });
  private readonly time = h("span", { class: "caption num" });
  private readonly status = h("p", { class: "caption", attrs: { role: "status" } });

  constructor(
    private readonly bridge: Bridge,
    private readonly messages: MessageSlot,
  ) {
    this.slider.addEventListener("pointerdown", () => (this.dragging = true));
    this.slider.addEventListener("input", () => (this.time.textContent = `${clock(Number(this.slider.value))} / ${clock(this.duration)}`));
    this.slider.addEventListener("change", () => {
      this.dragging = false;
      if (this.playing) void this.play(Number(this.slider.value));
    });
    replace(this.element, this.toggle, this.slider, this.time, this.status);
  }

  private get duration(): number {
    return this.detail?.durationSeconds ?? 0;
  }

  private get playing(): boolean {
    return Boolean(this.playback?.active && this.playback.sessionId === this.detail?.id);
  }

  show(detail: SessionDetail): void {
    if (detail.id !== this.detail?.id) {
      this.slider.value = "0";
    }
    if (detail.id !== this.detail?.id || detail.playable !== this.detail?.playable) {
      this.status.textContent = detail.playable ? tr("Pronto para ouvir.") : tr("Esta gravação ainda não tem áudio final salvo.");
    }
    this.detail = detail;
    this.slider.max = String(Math.max(1, Math.round(this.duration)));
    this.element.hidden = false;
    this.sync();
  }

  /** Apply the engine's playback state, ignoring generations older than one already applied. */
  update({ playback, state, capturing, processing, processingJob, previewing }: RecordingView): void {
    if (playback.generation < this.generation) return;
    const ended = this.playing && !playback.active && playback.generation === this.generation && !playback.failed;
    const wasBlocked = this.blocked;
    this.blocked = capturing ? tr("Finalize a captura antes de reproduzir uma gravação.")
      : processing ? tr("Aguarde {job} terminar.", { job: processingJob || tr("o processamento") })
      : state !== "idle" || previewing ? tr("A reprodução não está disponível durante outra operação.") : "";
    this.generation = playback.generation;
    this.playback = playback;
    const paused = ended && this.pausedAt !== null;
    if (ended) this.slider.value = String(paused ? this.pausedAt : 0);
    if (!playback.active) this.pausedAt = null;
    if (paused) this.status.textContent = tr("Reprodução pausada.");
    else if (this.detail?.playable && (ended || (wasBlocked && !this.blocked))) {
      this.status.textContent = tr("Pronto para ouvir.");
    }
    if (playback.failed && playback.sessionId === this.detail?.id && playback.generation !== this.failedGeneration) {
      this.failedGeneration = playback.generation;
      this.status.textContent = tr("A reprodução falhou.");
      this.messages.fail(tr("A reprodução falhou"), tr("Tente de novo. O áudio final continua salvo."));
    }
    this.sync();
  }

  /** Play from a transcript line's timestamp. */
  async playFrom(seconds: number): Promise<void> {
    if (this.blocked) return;
    this.slider.value = String(Math.round(seconds));
    await this.play(seconds);
  }

  private sync(): void {
    const detail = this.detail;
    if (!detail) return;
    const playing = this.playing;
    if (playing !== (this.toggle.dataset.playing === "true")) {
      this.toggle.dataset.playing = String(playing);
      setIcon(this.toggle, playing ? ICONS.pause : ICONS.play, playing ? tr("Pausar") : tr("Reproduzir"));
    }
    this.toggle.disabled = !detail.playable || (!playing && !!this.blocked);
    this.slider.disabled = !detail.playable || !!this.blocked;
    const position = playing ? (this.playback?.position ?? 0) : Number(this.slider.value);
    if (playing && !this.dragging) this.slider.value = String(Math.round(position));
    this.time.textContent = `${clock(position)} / ${clock(this.duration)}`;
    if (playing) this.status.textContent = tr("Reproduzindo {track} · {time}", { track: tr("Áudio final"), time: clock(position) });
    else if (detail.playable && this.blocked) this.status.textContent = this.blocked;
  }

  private async togglePlayback(): Promise<void> {
    if (this.playing) {
      // The engine only stops; keeping the position here makes it a pause.
      this.pausedAt = Math.round(this.playback?.position ?? Number(this.slider.value));
      try {
        await this.bridge.call("library.stopPlayback");
      } catch (error) {
        this.pausedAt = null;
        this.messages.fail(tr("Não foi possível concluir a ação."), "", { error });
      }
      return;
    }
    const start = Number(this.slider.value);
    await this.play(this.duration && start >= this.duration ? 0 : start);
  }

  private async play(start: number): Promise<void> {
    const detail = this.detail;
    if (!detail?.playable || this.blocked) return;
    this.status.textContent = tr("Iniciando reprodução…");
    try {
      await this.bridge.call("library.play", { id: detail.id, start });
    } catch (error) {
      this.status.textContent = tr("Não foi possível reproduzir o áudio.");
      this.messages.fail(tr("Não foi possível reproduzir o áudio"), "", { error });
    }
  }
}
