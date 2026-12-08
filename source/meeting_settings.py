"""Validated recording settings, independent of push-to-talk preferences."""

import os
from dataclasses import dataclass

from i18n import N_, tr
from voice_catalog import DEFAULT_PROFILE, LANGUAGE_AUTO, RETIRED_PROFILES, is_selectable_profile, is_known_language
from voice_hotkey import parse_chord
from summary_catalog import DEFAULT_SUMMARY_MODEL, is_known_summary_model
from summary_providers import PROVIDERS as API_SUMMARY_PROVIDERS, is_valid_model

SOURCES = ("both", "microphone", "system")
MAX_DESTINATION_LENGTH = 4096
_MISSING = object()
LEGACY_SUMMARY_MODELS = {
    "qwen3-1.7b-q4": DEFAULT_SUMMARY_MODEL,
    "qwen3.5-0.8b-q4": DEFAULT_SUMMARY_MODEL,
    "lfm2.5-2.6b-q4": DEFAULT_SUMMARY_MODEL,
    "granite-3.3-2b-q4": DEFAULT_SUMMARY_MODEL,
    "granite-4.0-1b-q4": DEFAULT_SUMMARY_MODEL,
    "granite-4.2-3b-q4": DEFAULT_SUMMARY_MODEL,
    "gemma-3-1b-q4": "gemma-4-e2b-q4",
}


@dataclass(frozen=True)
class EndpointSelection:
    mode: str = "default"
    endpoint_id: str = ""
    default_role: str = "multimedia"

    def payload(self):
        return {"mode": self.mode, "endpoint_id": self.endpoint_id,
                "default_role": self.default_role}

    def argument(self):
        return self.endpoint_id if self.mode == "manual" else "default:" + self.default_role


def resolve_selection(value):
    if not isinstance(value, dict):
        return EndpointSelection()
    role = value.get("default_role", "multimedia")
    if role not in ("multimedia", "communications"):
        role = "multimedia"
    if value.get("mode") != "manual":
        return EndpointSelection(default_role=role)
    endpoint = value.get("endpoint_id")
    if (not isinstance(endpoint, str) or not endpoint.strip()
            or len(endpoint) > 1024 or any(ord(c) < 32 for c in endpoint)):
        raise ValueError(tr("Selecione novamente o dispositivo de áudio manual."))
    return EndpointSelection("manual", endpoint, role)


def _resolve_bool(value, name, default=False):
    """Resolve persisted switches without treating strings as truthy values."""
    if value is _MISSING:
        return default
    if not isinstance(value, bool):
        raise ValueError(tr("A opção {name} deve ser verdadeira ou falsa.", name=tr(name)))
    return value


def _resolve_destination(value):
    """Normalize a destination lexically; never inspect or create it."""
    if value is _MISSING:
        return ""
    if not isinstance(value, str):
        raise ValueError(tr("A pasta de gravações é inválida."))
    destination = value.strip()
    if not destination:
        return ""
    if (len(destination) > MAX_DESTINATION_LENGTH
            or any(ord(char) < 32 for char in destination)
            or not os.path.isabs(destination)):
        raise ValueError(tr("A pasta de gravações é inválida."))
    try:
        # normpath is deliberately lexical: the caller is responsible for
        # deciding whether the destination exists and for creating it later.
        return os.path.normpath(destination)
    except (OSError, ValueError):
        raise ValueError(tr("A pasta de gravações é inválida."))


# Stored meeting_profile value meaning "use the dictation model". It is the
# default, so one downloaded model serves dictation and recordings.
FOLLOW_DICTATION = "dictation"


def dictation_profile(data):
    """The dictation model when it can transcribe recordings, else the default."""
    profile = data.get("voice_profile", DEFAULT_PROFILE) if isinstance(data, dict) else DEFAULT_PROFILE
    return profile if is_selectable_profile(profile) else DEFAULT_PROFILE


@dataclass(frozen=True)
class MeetingSettings:
    sources: str = "both"
    microphone: EndpointSelection = EndpointSelection()
    system: EndpointSelection = EndpointSelection()
    hotkey: str = ""
    profile: str = DEFAULT_PROFILE
    language: str = LANGUAGE_AUTO
    summary_model: str = DEFAULT_SUMMARY_MODEL
    destination: str = ""
    input_enabled: bool = True
    output_enabled: bool = True
    auto_transcribe: bool = False
    auto_summary: bool = False
    voice_boost: bool = True
    follows_dictation: bool = True
    summary_provider: str = "local"
    summary_api_model: str = ""

    @property
    def profile_setting(self):
        """What is stored: the follow marker, or the explicitly chosen model."""
        return FOLLOW_DICTATION if self.follows_dictation else self.profile

    def payload(self):
        return {"meeting_sources": self.sources,
                "meeting_microphone": self.microphone.payload(),
                "meeting_system": self.system.payload(), "meeting_hotkey": self.hotkey,
                "meeting_profile": self.profile_setting, "meeting_language": self.language,
                "meeting_summary_model": self.summary_model,
                "meeting_summary_provider": self.summary_provider,
                "meeting_summary_api_model": self.summary_api_model,
                "meeting_destination": self.destination,
                "meeting_input_enabled": self.input_enabled,
                "meeting_output_enabled": self.output_enabled,
                "meeting_auto_transcribe": self.auto_transcribe,
                "meeting_auto_summary": self.auto_summary,
                "meeting_voice_boost": self.voice_boost}


def _resolve_local_summary_model(data):
    model = data.get("meeting_summary_model", DEFAULT_SUMMARY_MODEL)
    if isinstance(model, str):
        model = LEGACY_SUMMARY_MODELS.get(model, model)
    return model if isinstance(model, str) and is_known_summary_model(model) else DEFAULT_SUMMARY_MODEL


def resolve_summary_preferences(data):
    """Validate stored API routing before saving or starting a summary job."""
    provider = data.get("meeting_summary_provider", "local")
    if provider not in ("local", *API_SUMMARY_PROVIDERS):
        raise ValueError(tr("Selecione um provedor de resumo disponível."))
    if provider == "local":
        return provider, ""
    model = data.get("meeting_summary_api_model", "")
    if not isinstance(model, str):
        raise ValueError(tr("Informe um ID de modelo válido para o provedor de resumo."))
    model = model.strip()
    if model and not is_valid_model(provider, model):
        raise ValueError(tr("Informe um ID de modelo válido para o provedor de resumo."))
    return provider, model


def resolve_summary_route(data):
    provider, model = resolve_summary_preferences(data)
    return provider, _resolve_local_summary_model(data) if provider == "local" else model


def resolve_meeting_settings(value):
    data = value if isinstance(value, dict) else {}
    sources = data.get("meeting_sources", "both")
    if sources not in SOURCES:
        raise ValueError(tr("Escolha microfone, áudio do sistema ou ambos."))
    hotkey = data.get("meeting_hotkey", "")
    if not isinstance(hotkey, str):
        raise ValueError(tr("O atalho de gravação é inválido."))
    if hotkey.strip():
        chord = parse_chord(hotkey)
        if not chord.modifiers:
            raise ValueError(tr("O atalho de gravação é inválido."))
        hotkey = chord.spec
    else:
        hotkey = ""
    stored_profile = data.get("meeting_profile", FOLLOW_DICTATION)
    if stored_profile in RETIRED_PROFILES:
        stored_profile = FOLLOW_DICTATION
    follows_dictation = stored_profile == FOLLOW_DICTATION
    profile = dictation_profile(data) if follows_dictation else stored_profile
    if not is_selectable_profile(profile):
        raise ValueError(tr("Selecione um modelo local disponível para gravações."))
    language = data.get("meeting_language", LANGUAGE_AUTO)
    if not is_known_language(language):
        raise ValueError(tr("Selecione um idioma de transcrição válido."))
    # Migrate previous built-in IDs and former free-form Ollama settings.
    model = _resolve_local_summary_model(data)
    summary_provider = data.get("meeting_summary_provider", "local")
    if summary_provider not in ("local", *API_SUMMARY_PROVIDERS):
        summary_provider = "local"
    try:
        _, summary_api_model = resolve_summary_preferences(data)
    except ValueError:
        # A damaged summary preference must not prevent recording or settings
        # recovery. The job route independently validates the original values.
        summary_api_model = ""
    destination = _resolve_destination(data.get("meeting_destination", _MISSING))

    # New settings persist independent source switches. Older settings only
    # had meeting_sources, so migrate that enum without changing selection
    # semantics or manual endpoint identifiers.
    source_toggles = {
        "both": (True, True), "microphone": (True, False),
        "system": (False, True),
    }
    default_input, default_output = source_toggles[sources]
    input_value = data.get("meeting_input_enabled", _MISSING)
    output_value = data.get("meeting_output_enabled", _MISSING)
    input_enabled = _resolve_bool(input_value, N_("de entrada"), default_input)
    output_enabled = _resolve_bool(output_value, N_("de saída"), default_output)
    # Accept the track-oriented spelling used by early local recorder builds.
    if "meeting_microphone_enabled" in data and "meeting_input_enabled" not in data:
        input_enabled = _resolve_bool(data["meeting_microphone_enabled"],
                                      N_("de entrada"), default_input)
    if "meeting_system_enabled" in data and "meeting_output_enabled" not in data:
        output_enabled = _resolve_bool(data["meeting_system_enabled"],
                                       N_("de saída"), default_output)
    if not input_enabled and not output_enabled:
        raise ValueError(tr("Ative o microfone, o áudio do sistema ou ambos."))
    sources = ("both" if input_enabled and output_enabled else
               "microphone" if input_enabled else "system")

    auto_transcribe = _resolve_bool(data.get("meeting_auto_transcribe", _MISSING),
                                    N_("de transcrição automática"))
    auto_summary = _resolve_bool(data.get("meeting_auto_summary", _MISSING),
                                 N_("de resumo automático"))
    if auto_summary and not auto_transcribe:
        raise ValueError(tr("O resumo automático depende da transcrição automática."))
    voice_boost = _resolve_bool(data.get("meeting_voice_boost", _MISSING),
                                N_("de reforço do microfone"), default=True)
    return MeetingSettings(sources, resolve_selection(data.get("meeting_microphone")),
                           resolve_selection(data.get("meeting_system")), hotkey,
                           profile, language, model, destination, input_enabled,
                           output_enabled, auto_transcribe, auto_summary, voice_boost,
                           follows_dictation, summary_provider, summary_api_model)


def validate_hotkey_conflicts(settings):
    """Separate selective listeners must never suppress overlapping voice chords."""
    meeting = resolve_meeting_settings(settings)
    if not meeting.hotkey:
        return
    chord = parse_chord(meeting.hotkey)
    from voice_hotkey import DEFAULT_DICTATION_HOTKEY, DEFAULT_COMMAND_HOTKEY
    for name, default in (("voice_hotkey", DEFAULT_DICTATION_HOTKEY),
                          ("voice_command_hotkey", DEFAULT_COMMAND_HOTKEY)):
        other = parse_chord(settings.get(name, default))
        if chord.key == other.key and (chord.modifiers <= other.modifiers
                                       or other.modifiers <= chord.modifiers):
            raise ValueError(tr("O atalho de gravação se sobrepõe a um atalho de ditado ou comando."))
