"""Pure, bounded projections for meeting readiness and truthful job progress."""

from dataclasses import dataclass
import math

from i18n import tr
from meeting_support import processing_job_label


@dataclass(frozen=True)
class StatusRow:
    key: str
    tone: str
    text: str
    action: str = ""


def recent_attention(items):
    """The attention window is exactly the loaded library page, never a total."""
    return [item for item in items if item.get("status") in {"failed", "partial", "interrupted"}]


def recording_notices(snapshot, *, startup_ready, startup_text, attention_count):
    """Only recovery, active work, or recordings that need the user's attention."""
    rows = []
    if not startup_ready:
        startup_text = " ".join(str(startup_text or "").split())[:320]
        rows.append(StatusRow("startup", "warning", startup_text or tr("Recuperação local pendente."),
                              tr("Ver detalhes")))
    if snapshot.get("processing"):
        rows.append(StatusRow("job", "info", tr("Em execução: {job}.", job=processing_job_label(snapshot)),
                              tr("Cancelar")))
    if attention_count:
        rows.append(StatusRow("attention", "warning",
                              tr("Gravações com problemas nesta página: {count}", count=attention_count), tr("Ver")))
    return rows


def processing_view(snapshot, selected, started, now):
    """Only the selected recording's job; percentage comes solely from export."""
    if not selected or not snapshot.get("processing") or snapshot.get("processing_session") != selected:
        return None
    elapsed = max(0, int(now - started))
    stage = snapshot.get("postprocess") or processing_job_label(snapshot)
    result = {"stage": str(stage or tr("Processando")), "elapsed": elapsed, "percent": None}
    export = snapshot.get("audio_export") or {}
    percent = export.get("percent")
    if export.get("session_id") == selected and export.get("stage") in {"preparing", "encoding", "finalizing"} \
            and isinstance(percent, (int, float)) and not isinstance(percent, bool) and math.isfinite(percent):
        result["percent"] = min(100, max(0, percent))
    return result


def completion_can_select(context, *, session, destination, navigation, section, selection=0):
    return context == (session, destination, navigation, section, selection)
