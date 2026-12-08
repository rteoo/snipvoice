"""Actionable notices for the desktop recorder; model preparation belongs to the engine."""

from i18n import tr
from manager_bridge import TONES
from ops_status import StatusRow, recent_attention, recording_notices

# The attention count covers the library's first page, as the Tk strip does.
ATTENTION_PAGE = 50


class ReadinessActions:
    def __init__(self, *, meetings, startup_status):
        self.meetings = meetings
        self.startup_status = startup_status

    def methods(self):
        return {"recording.readiness": self.readiness}

    def readiness(self, _params):
        read_error = None
        try:
            page = self.meetings.list_sessions_page(limit=ATTENTION_PAGE, cursor=None, query="", status="")
            attention = recent_attention(page.get("items", ()) if isinstance(page, dict) else ())
        except Exception:  # noqa: BLE001 - keep capture and startup recovery available
            attention = []
            read_error = StatusRow("unavailable", "warning", tr("Não foi possível verificar as gravações recentes."),
                                   tr("Tentar novamente"))
        ready, message = self.startup_status()
        rows = recording_notices(self.meetings.snapshot() or {}, startup_ready=ready,
                                 startup_text=tr(message) if message else "", attention_count=len(attention))
        if read_error:
            rows.append(read_error)
        return {
            "rows": [{"key": row.key, "tone": TONES.get(row.tone, "muted"),
                      "text": row.text, "action": row.action} for row in rows],
            "attentionId": attention[0].get("id") if attention else None,
        }
