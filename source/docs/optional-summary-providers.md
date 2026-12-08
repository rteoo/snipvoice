# Optional API providers for meeting summaries

## User experience

Existing installations and new profiles use local summaries. In Recording settings the user may choose OpenAI, Anthropic, Google AI Studio (Gemini), or OpenRouter, enter a model ID, and save a provider key in a masked password field. The interface states that automatic and manually requested summaries send transcript text to the selected service and may incur charges. For OpenRouter, the selected model can be served by a downstream provider. Choosing Local stops new remote requests. Manual and automatic generation use the same effective configuration. Chat, transcription, audio capture, and dictation retain their existing local behavior.

## Credentials and settings

Store one replaceable and removable key per provider in Windows Credential Manager or macOS Keychain, scoped to the current OS user and application. If secure storage is unavailable, refuse credential operations and surface recovery guidance. Ordinary settings may contain the provider ID and model ID. Never persist key material in application files, logs, telemetry, history, backups, environment variables, browser storage, or process arguments. The settings bridge accepts a key only when writing one and returns presence or absence. Clear the input after saving and never populate it from storage.

## Request contract

Use fixed HTTPS service origins, bounded requests and responses, and provider authentication headers. Refuse redirects. Send only the text and instructions needed for the summary. Preserve the local summary format, timestamp references, cancellation and recoverable recording history. Select an explicit provider and model for each job. Never switch providers or start a local download as recovery for a failed remote summary. Report invalid credentials, unavailable models, throttling, network failures and malformed responses without copying provider payloads or credentials into diagnostics.

| Provider ID | API | Authentication |
| --- | --- | --- |
| openai | [Chat Completions](https://platform.openai.com/docs/api-reference/chat/create) | Bearer token |
| anthropic | [Messages](https://platform.claude.com/docs/en/api/messages) | x-api-key and API version header |
| gemini | [generateContent](https://ai.google.dev/api/generate-content) | x-goog-api-key |
| openrouter | [Chat Completions](https://openrouter.ai/docs/api-reference/chat-completion) | Bearer token |

## Data flow and recovery

1. The manager submits the masked field to the engine over the existing local bridge. The engine writes the key to the OS vault and acknowledges the operation with credential presence. A separate settings save selects the provider and model.
2. At summary generation, the engine reads the current routing preference and opens the credential for the selected provider. A missing key or inaccessible vault leaves the transcript available for retry. Saving a key alone never enables remote summaries.
3. The selected adapter receives bounded report instructions, including user-supplied focus and template guidance, and the transcript evidence required for that request. Long meetings use the existing chunk and reduction pipeline. A remote provider sees the content it processes. An already transmitted request cannot be recalled by cancelling a job or switching to Local.
4. The engine validates the returned structure and segment references before saving a report revision. Remote provenance records the provider and model ID. It must not imply that a locally verified model file generated the report.

OS credential protection applies at rest. The app and the provider necessarily handle the key in memory during authentication. A compromised signed-in account or provider lies outside that protection. Device moves require key entry on the destination machine. Deleting a saved key removes SnipVoice's copy; revoking it for all use is a separate action in the provider account.

## Settings API

The settings API exposes four operations over the existing private manager bridge:

| Method | Input | Effect |
| --- | --- | --- |
| `summary.providerSettings` | Empty object | Read the active provider, API model ID, saved local model ID, local model choices, credential-presence flags and vault availability |
| `summary.setKey` | Provider ID and key | Create or replace that provider's credential |
| `summary.deleteKey` | Provider ID | Remove that provider's credential |
| `summary.saveProvider` | Provider ID and either an API `model` or an optional `localModel` for Local | Save Local and its model choice together, or activate an API route after verifying that the provider has a saved key |

All four return the same status shape. Credential presence means the vault contains an entry. Authentication and model access are established only when the provider accepts a generation request.

## Acceptance

- Saving settings alone makes no generation request. Local operation requires neither credentials nor connectivity for an installed model.
- Verify create, replace, presence and deletion with synthetic credentials. Reopening settings never reveals a saved key.
- Exercise each adapter against fixtures, including failed authentication, throttling, invalid output and cancellation. Preserve an existing summary if regeneration fails.
- Exercise automatic generation and Library regeneration on the selected route. Credentials, audio bytes and unrelated meeting metadata must be absent from stored results and diagnostics.
- Exercise settings and key management in both the desktop manager and the native fallback. Use synthetic transcripts for integration tests. Live billable calls require separate authorization.
