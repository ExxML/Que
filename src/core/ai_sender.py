import base64
import json
import mimetypes
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from html import escape
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from google import genai
from google.genai import interactions
from google.genai._gaos.utils.eventstreaming import Stream

from core.capture_evidence import (
    EVIDENCE_SCHEMA,
    EXTRACTION_TIMEOUT,
    CapturedUtterance,
    CaptureEvidence,
    CaptureImage,
    ExtractionSettings,
    extraction_input,
    parse_evidence,
    unique_screenshots,
)
from core.claude_bridge import ClaudeBridge, ClaudeTurn, join_system_prompt
from core.document_text import extract_text
from core.model_catalog import ModelOption
from core.project_sources import format_sources, plan_sources, source_files
from core.prompts import DEFAULT_PROMPTS, fill
from core.resume_facts import load_sheet
from core.settings import CONTEXT_DOCUMENTS, SettingsStore, facts_directory


@dataclass(frozen=True)
class InteractionRequest:
    """Capture one turn and its conversation generation before starting a worker."""

    message: str
    attachments: tuple[str, ...]
    model: str
    effort_level: str
    previous_interaction_id: str | None
    generation: int
    provider: str = "gemini"
    session_id: str = ""
    client: genai.Client | None = None
    claude_directory: Path | None = None
    transcript: str = ""
    transcript_seq: int = 0
    context: str = ""
    resume_details: tuple[tuple[str, str], ...] = ()
    display: str = ""  # Shown and saved in the chat instead of the message; never sent
    facts_directory: Path | None = (
        None  # The cache of fact sheets about linked resume folders
    )
    # Every prompt's text, snapshotted so later edits never change a prepared turn
    prompts: Mapping[str, str] = field(default_factory=lambda: DEFAULT_PROMPTS)
    utterances: tuple[CapturedUtterance, ...] = ()
    extraction: ExtractionSettings | None = None
    prompt_protection: bool = True
    source_skipped: tuple[
        str, ...
    ] = ()  # Linked folders whose source files are never sent
    # Claude gets the background in its cached system prompt on every turn instead of the first message
    cache_background: bool = False
    context_window: int = 0  # The model's input token limit, or 0 when unknown

    @property
    def prompt(self) -> str:
        """Return the answer prompt without extracted evidence."""
        return self.answer_prompt(CaptureEvidence())

    def answer_prompt(self, evidence: CaptureEvidence) -> str:
        """Render the request with its capture context and saved documents.

        A new conversation also reads each linked resume detail from disk, so call this off the Qt thread.

        Args:
            evidence (CaptureEvidence): The application-encoded screenshot and transcript evidence.

        Returns:
            str: The text sent to the provider.
        """
        prompt = self.message
        transcript = evidence.transcript
        if not self.prompt_protection:
            transcript = self.transcript or "\n".join(
                f"[{utterance.speaker}] {utterance.text}"
                for utterance in self.utterances
            )
        if transcript:
            prompt = fill(
                self.prompts["transcript"],
                transcript=transcript,
                message=prompt,
            )
        # Documents lead so new conversations share a prefix the provider can cache
        context = (
            self.background()
            if self.previous_interaction_id is None and not self.cache_background
            else ""
        )
        return "\n\n".join(
            part for part in (context, evidence.screenshots, prompt) if part
        )

    def background(self) -> str:
        """Render the instruction, documents and linked resume details that start a chat.

        Reads each linked resume detail from disk, so call this off the Qt thread.

        Returns:
            str: The background, or an empty string when there is none.
        """
        return _background(
            self.context,
            self.resume_details,
            self.provider == "claude",
            self.prompts,
            self.facts_directory,
            self.source_skipped,
        )

    @property
    def folders(self) -> tuple[Path, ...]:
        """Return the linked resume folders that Claude may read on every turn.

        Returns:
            tuple[Path, ...]: The linked paths that are existing folders.
        """
        return tuple(
            Path(path) for _name, path in self.resume_details if Path(path).is_dir()
        )


class AISender:
    """Route captured turns while keeping provider conversation state on the Qt thread."""

    def __init__(
        self,
        settings_store: SettingsStore | None = None,
        client: genai.Client | None = None,
        live: bool = False,
    ) -> None:
        self.settings_store = settings_store or SettingsStore()
        self.api_key = self.settings_store.gemini_key()
        self.client = client or (
            genai.Client(api_key=self.api_key) if self.api_key else None
        )
        self.provider = self.settings_store.provider()
        self.claude_bridge = ClaudeBridge(live=live)
        self.facts_directory = facts_directory(self.settings_store)
        self.next_session_id = str(
            uuid4()
        )  # Known ahead so a new chat's CLI can start early
        saved_directory = self.settings_store.claude_directory()
        self.claude_directory = Path(saved_directory) if saved_directory else None
        self.contexts: dict[str, str | None] = {"gemini": None, "claude": None}
        self.claude_session_id = ""
        self.models: dict[str, ModelOption] = {}
        self.model = ""
        self.effort_level = "default"
        self.previous_interaction_id: str | None = None
        self.generation = 0

    def configure(self, provider: str, api_key: str) -> None:
        """Apply provider credentials without mixing conversation identifiers.

        Args:
            provider (str): The chosen provider.
            api_key (str): The saved Gemini credential.
        """
        if provider not in ("gemini", "claude"):
            raise ValueError("Unknown AI provider.")
        self.invalidate_requests()
        self.contexts[self.provider] = self.previous_interaction_id
        self.set_gemini_key(api_key)
        self.provider = provider
        self.previous_interaction_id = self.contexts[provider]
        self.models = {}
        self.model = ""
        self.effort_level = "default"
        self.prewarm()

    def set_gemini_key(self, api_key: str) -> None:
        """Refresh the shared Gemini client when its credential changes.

        Args:
            api_key (str): The saved Gemini credential.
        """
        if self.api_key == api_key:
            return
        self.client = genai.Client(api_key=api_key) if api_key else None
        self.api_key = api_key
        self.contexts["gemini"] = None

    def set_models(self, models: tuple[ModelOption, ...]) -> None:
        """Install a discovered catalog on the Qt thread and select an available model.

        Args:
            models (tuple[ModelOption, ...]): The compatible model catalog.
        """
        self.models = {model.model_id: model for model in models}
        if not models:
            self.model = ""
            self.effort_level = "default"
            self.prewarm()
        elif self.model not in self.models:
            self.set_model(models[0].model_id)
        else:
            self.set_model(self.model)

    def set_model(self, model_id: str) -> None:
        """Set the model for subsequent turns without resetting conversation context.

        Args:
            model_id (str): The Gemini model identifier.
        """
        levels = self.models[model_id].effort_levels
        self.model = model_id
        if self.effort_level not in levels:
            self.effort_level = levels[0]
        self.prewarm()

    def set_effort_level(self, effort_level: str) -> None:
        """Select a supported reasoning effort for subsequent turns.

        Args:
            effort_level (str): The reasoning level supported by the active model.
        """
        if effort_level not in self.models[self.model].effort_levels:
            raise ValueError(
                f"Unsupported effort level for {self.model}: {effort_level}"
            )
        self.effort_level = effort_level
        self.prewarm()

    def prewarm(self) -> None:
        """Prepare the independent Claude processes needed by the next turn."""
        selection = self._extraction_settings()
        prompts = self.settings_store.prompts()
        protected = self.settings_store.prompt_protection()
        self.claude_bridge.prewarm_extractor(
            selection
            if protected and self.model and selection.provider == "claude"
            else None,
            system_prompt=prompts["capture_extraction"],
        )
        if self.provider != "claude" or not self.model:
            self.claude_bridge.prewarm(None)
            return
        checkpoint = self.previous_interaction_id
        blank_slate = self.settings_store.blank_slate()
        details = () if blank_slate else tuple(self.settings_store.resume_details())
        # The parts of the cached background; it is read from disk when the CLI starts, off the Qt thread
        parts = (
            (
                self._context(),
                details,
                True,
                prompts,
                self.facts_directory,
                tuple(self.settings_store.source_skipped()),
            )
            if self.settings_store.cache_background() and not blank_slate
            else None
        )
        self.claude_bridge.prewarm(
            ClaudeTurn(
                self.model,
                self.effort_level,
                self.claude_session_id if checkpoint else self.next_session_id,
                checkpoint,
                self.claude_directory,
                tuple(Path(path) for _name, path in details if Path(path).is_dir()),
                prompts["capture_answer"] if protected or parts is not None else "",
                parts,
                None if parts is None else partial(_background, *parts),
            )
        )

    def invalidate_requests(self) -> None:
        """Invalidate outstanding requests on the Qt thread without losing context."""
        self.generation += 1

    def reset_chat(self) -> None:
        """Forget the conversation chain and invalidate outstanding requests."""
        self.invalidate_requests()
        self.previous_interaction_id = None
        self.contexts = {"gemini": None, "claude": None}
        self.claude_session_id = ""
        self.prewarm()

    def restore_chat(self, interaction_id: str | None, session_id: str) -> None:
        """Resume a saved conversation of the active provider.

        Args:
            interaction_id (str | None): The last accepted server interaction ID.
            session_id (str): The saved Claude session UUID, or an empty string for Gemini.
        """
        self.reset_chat()
        self.previous_interaction_id = interaction_id
        self.contexts[self.provider] = interaction_id
        self.claude_session_id = session_id
        self.prewarm()

    def prepare_request(
        self,
        message: str,
        attachments: list[str] | None = None,
        transcript: str = "",
        transcript_seq: int = 0,
        display: str = "",
        *,
        utterances: tuple[CapturedUtterance, ...] = (),
    ) -> InteractionRequest:
        """Snapshot a new turn on the Qt thread and supersede older requests.

        Args:
            message (str): The new user message.
            attachments (list[str], optional): Paths to this turn's attachments.
            transcript (str): Audio transcript recorded since the last committed turn.
            transcript_seq (int): The last transcript segment included.
            display (str): Text shown and saved in the chat instead of the message, if any.
            utterances (tuple[CapturedUtterance, ...]): Recorded speech with trusted speaker labels.

        Returns:
            InteractionRequest: The immutable worker inputs.
        """
        if not self.model:
            raise RuntimeError(
                "Models are not loaded. Open Settings to connect your AI provider."
            )
        self.invalidate_requests()
        # Blank-slate chats send no instruction, documents or linked resume details
        blank_slate = self.settings_store.blank_slate()
        cache_background = (
            self.provider == "claude"
            and self.settings_store.cache_background()
            and not blank_slate
        )
        session_id = self.claude_session_id
        option = self.models.get(self.model)
        if not self.previous_interaction_id:
            # A retried first turn never resumes the session of an uncommitted one
            session_id, self.next_session_id = self.next_session_id, str(uuid4())
        return InteractionRequest(
            message,
            tuple(attachments or []),
            self.model,
            self.effort_level,
            self.previous_interaction_id,
            self.generation,
            self.provider,
            session_id,
            self.client,
            self.claude_directory,
            transcript,
            transcript_seq,
            # Providers keep earlier turns, so the instruction and documents are sent once per conversation
            # unless they go in Claude's system prompt, which is sent every turn
            ""
            if blank_slate or (self.previous_interaction_id and not cache_background)
            else self._context(),
            # Snapshotted every turn because Claude needs folder access after the first
            () if blank_slate else tuple(self.settings_store.resume_details()),
            display,
            self.facts_directory,
            self.settings_store.prompts(),
            utterances,
            self._extraction_settings(),
            self.settings_store.prompt_protection(),
            tuple(self.settings_store.source_skipped()),
            cache_background,
            option.context_window if option is not None else 0,
        )

    def commit_interaction(
        self, interaction_request: InteractionRequest, interaction_id: str
    ) -> bool:
        """Accept a successful current turn on the Qt thread.

        Args:
            interaction_request (InteractionRequest): The completed request snapshot.
            interaction_id (str): The completed server interaction identifier.

        Returns:
            bool: Whether this result advanced the conversation.
        """
        if not interaction_id or interaction_request.generation != self.generation:
            return False
        self.previous_interaction_id = interaction_id
        self.contexts[interaction_request.provider] = interaction_id
        if interaction_request.provider == "claude":
            self.claude_session_id = interaction_request.session_id
        self.invalidate_requests()
        self.prewarm()
        return True

    def send_message(
        self,
        interaction_request: InteractionRequest,
        on_chunk: Callable[[str], None],
        stop_flag: threading.Event,
        on_status: Callable[[str], None] | None = None,
        on_usage: Callable[[int, int], None] | None = None,
    ) -> str | None:
        """Stream a captured turn without modifying shared conversation state.

        Args:
            interaction_request (InteractionRequest): The captured turn and settings.
            on_chunk (Callable[[str], None]): Callback for visible response text.
            stop_flag (threading.Event): The request's cancellation flag.
            on_status (Callable[[str], None], optional): Callback describing Claude's tool use.
            on_usage (Callable[[int, int], None], optional): Callback given the tokens in context
                after the reply and the context window, or 0 when the window is unknown.

        Returns:
            str | None: The completed interaction ID, or None when canceled.
        """
        request = interaction_request
        if stop_flag.is_set():
            return None
        capture = self._reply_capture(request, stop_flag, on_status)
        if capture is None or stop_flag.is_set():
            return None
        attachments, evidence = capture
        prompt = request.answer_prompt(evidence)
        system_prompt = (
            request.prompts["capture_answer"] if request.prompt_protection else ""
        )
        if request.provider == "claude":
            if request.cache_background:
                # Kept whatever the protection setting, so toggling it never re-caches the background
                system_prompt = join_system_prompt(
                    request.prompts["capture_answer"], request.background()
                )
            return self.claude_bridge.send_message(
                prompt,
                attachments,
                request.model,
                request.effort_level,
                request.session_id,
                request.previous_interaction_id,
                request.claude_directory,
                on_chunk,
                stop_flag,
                request.folders,
                on_status,
                system_prompt=system_prompt,
                on_usage=on_usage,
            )
        client = request.client
        if client is None:
            raise RuntimeError("Add your Gemini API key in Settings first.")
        parts = _gemini_parts(attachments, prompt)
        if stop_flag.is_set():
            return None
        options: _AnswerInstructions = (
            {"system_instruction": system_prompt} if system_prompt else {}
        )
        try:
            stream = client.interactions.create(
                model=request.model,
                input=parts,
                previous_interaction_id=request.previous_interaction_id,
                generation_config=(
                    {}
                    if request.effort_level == "default"
                    else {"thinking_level": request.effort_level}
                ),
                store=True,
                stream=True,
                **options,
            )
            completed = _read_gemini_stream(stream, on_chunk, stop_flag)
            if completed is None:
                return None
            if not completed.interaction.id:
                raise RuntimeError("Gemini returned an unsuccessful interaction.")
            usage = completed.interaction.usage
            if usage is not None and on_usage is not None:
                on_usage(
                    (usage.total_input_tokens or 0) + (usage.total_output_tokens or 0),
                    request.context_window,
                )
            return completed.interaction.id
        except Exception as exc:
            if stop_flag.is_set():
                return None
            if request.previous_interaction_id:
                context_error = (
                    "The saved interaction is expired or unavailable. "
                    if getattr(exc, "status_code", getattr(exc, "code", None)) == 404
                    and "interaction" in str(exc).lower()
                    else ""
                )
                raise RuntimeError(
                    "Gemini could not complete this request. Context has not been reset. "
                    f"{context_error}Check the provider error below before retrying. "
                    f"Details: {exc}"
                ) from exc
            raise

    def _extraction_settings(self) -> ExtractionSettings:
        """Resolve the configured extractor independently of the reply effort.

        Returns:
            ExtractionSettings: The provider, model, and effort to snapshot.
        """
        selection = self.settings_store.capture_extraction()
        if selection.provider in ("claude", "gemini"):
            return selection
        return ExtractionSettings(self.provider, self.model)

    def _reply_capture(
        self,
        request: InteractionRequest,
        stop_flag: threading.Event,
        on_status: Callable[[str], None] | None,
    ) -> tuple[tuple[str, ...], CaptureEvidence] | None:
        """Prepare attachments and evidence according to the turn's saved setting.

        Args:
            request (InteractionRequest): The turn and its protection state.
            stop_flag (threading.Event): The request's cancellation flag.
            on_status (Callable[[str], None] | None): Report extraction progress.

        Returns:
            tuple[tuple[str, ...], CaptureEvidence] | None: Reply attachments and evidence, or None on cancellation.
        """
        if not request.prompt_protection:
            return request.attachments, CaptureEvidence()
        screenshots: list[str] = []
        documents: list[str] = []
        for path in request.attachments:
            kind = mimetypes.guess_type(path)[0] or ""
            (screenshots if kind.startswith("image/") else documents).append(path)
        evidence = self._extract_capture(
            request, tuple(screenshots), stop_flag, on_status
        )
        return None if evidence is None else (tuple(documents), evidence)

    def _extract_capture(
        self,
        request: InteractionRequest,
        screenshots: tuple[str, ...],
        stop_flag: threading.Event,
        on_status: Callable[[str], None] | None,
    ) -> CaptureEvidence | None:
        """Extract and validate capture evidence before any stateful answer request.

        Args:
            request (InteractionRequest): The turn and its captured transcript.
            screenshots (tuple[str, ...]): The image attachments in capture order.
            stop_flag (threading.Event): The request's cancellation flag.
            on_status (Callable[[str], None] | None): Report preparation progress.

        Returns:
            CaptureEvidence | None: Validated evidence, or None on cancellation.
        """
        utterances = request.utterances
        if not utterances and request.transcript:
            utterances = (CapturedUtterance("Unknown", request.transcript),)
        if not screenshots and not utterances:
            return CaptureEvidence()
        selection = request.extraction or ExtractionSettings(
            request.provider, request.model
        )
        if selection.provider == "gemini" and request.client is None:
            raise RuntimeError(
                "Add your Gemini API key in Settings to use Gemini for capture extraction."
            )
        if on_status is not None:
            on_status("Reading captured context…")
        if stop_flag.is_set():
            return None
        try:
            images, screenshot_order = unique_screenshots(screenshots)
            prompt = extraction_input(len(images), utterances, screenshot_order)
            if stop_flag.is_set():
                return None
            response = (
                self.claude_bridge.extract_evidence(
                    prompt,
                    images,
                    selection.model,
                    stop_flag,
                    effort=selection.effort,
                    system_prompt=request.prompts["capture_extraction"],
                )
                if selection.provider == "claude"
                else _gemini_extract(
                    request.client,
                    selection,
                    images,
                    prompt,
                    stop_flag,
                    system_prompt=request.prompts["capture_extraction"],
                )
            )
            if stop_flag.is_set():
                return None
            return parse_evidence(response, len(images), utterances, screenshot_order)
        except Exception as exc:
            if stop_flag.is_set():
                return None
            raise RuntimeError(
                "Could not read the captured context. Check Capture extraction in Settings and retry with a fresh capture."
            ) from exc

    def _context(self) -> str:
        """Wrap the user's saved instruction, job details and documents as background for a new conversation.

        Returns:
            str: The instruction, job details and documents, or an empty string when none is saved.
        """
        parts: list[str] = []
        prompts = self.settings_store.prompts()
        instruction = self.settings_store.instruction()
        if instruction:
            parts.append(fill(prompts["instructions"], instruction=instruction))
        job_details = self.settings_store.job_details()
        if job_details:
            parts.append(fill(prompts["job_details"], job_details=job_details))
        documents = self.settings_store.context_documents()
        sections = [
            f"<{kind}>\n{documents[kind][1]}\n</{kind}>"
            for kind in CONTEXT_DOCUMENTS
            if kind in documents
        ]
        if sections:
            parts.append(fill(prompts["documents"], documents="\n".join(sections)))
        return "\n\n".join(parts)


class _AnswerInstructions(TypedDict, total=False):
    """Supply a Gemini system instruction only for protected replies."""

    system_instruction: str


def _gemini_parts(attachments: Iterable[str], prompt: str) -> list[dict[str, str]]:
    """Encode the supplied attachments and the text block for Gemini.

    Args:
        attachments (Iterable[str]): Paths to the allowed attachments.
        prompt (str): The text to append after the attachments.

    Returns:
        list[dict[str, str]]: The provider's input parts in order.
    """
    parts: list[dict[str, str]] = []
    for filepath in attachments:
        path = Path(filepath)
        mime_type = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
        if mime_type.startswith("text/"):
            parts.append(
                {
                    "type": "text",
                    "text": path.read_text(encoding="utf-8", errors="replace"),
                }
            )
            continue
        kind = mime_type.split("/")[0]
        if kind not in ("image", "audio", "video"):
            kind = "document"
        parts.append(
            {
                "type": kind,
                "mime_type": mime_type,
                "data": base64.b64encode(path.read_bytes()).decode("ascii"),
            }
        )
    parts.append({"type": "text", "text": prompt})
    return parts


def _gemini_extract(
    client: genai.Client | None,
    selection: ExtractionSettings,
    screenshots: tuple[CaptureImage, ...],
    prompt: str,
    stop_flag: threading.Event,
    *,
    system_prompt: str,
) -> object:
    """Collect the isolated Gemini response without streaming it into the chat.

    Args:
        client (genai.Client | None): The snapshotted Gemini client.
        selection (ExtractionSettings): The chosen extraction model and effort.
        screenshots (tuple[CaptureImage, ...]): The distinct images in attachment order.
        prompt (str): The JSON input describing the captures.
        stop_flag (threading.Event): The request's cancellation flag.
        system_prompt (str): The snapshotted extraction instructions.

    Returns:
        object: The decoded extraction result, or None on cancellation.
    """
    assert client is not None
    parts = [
        {"type": "image", "mime_type": image.mime_type, "data": image.data}
        for image in screenshots
    ]
    parts.append({"type": "text", "text": prompt})
    stream = client.interactions.create(
        model=selection.model,
        input=parts,
        system_instruction=system_prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": EVIDENCE_SCHEMA,
        },
        tools=[],
        store=False,
        stream=True,
        generation_config={}
        if selection.effort == "default"
        else {"thinking_level": selection.effort},
        timeout=EXTRACTION_TIMEOUT,
    )
    chunks: list[str] = []
    if _read_gemini_stream(stream, chunks.append, stop_flag) is None:
        return None
    return json.loads("".join(chunks))


def _read_gemini_stream(
    stream: Stream[interactions.InteractionSSEEvent] | interactions.Interaction,
    on_chunk: Callable[[str], None],
    stop_flag: threading.Event,
) -> interactions.InteractionCompletedEvent | None:
    """Deliver text deltas and require a successful final Gemini event.

    Args:
        stream (Stream | interactions.Interaction): The response to a streaming request.
        on_chunk (Callable[[str], None]): Receive each text delta.
        stop_flag (threading.Event): The request's cancellation flag.

    Returns:
        interactions.InteractionCompletedEvent | None: Completion, or None on cancellation.
    """
    if isinstance(stream, interactions.Interaction):
        raise RuntimeError("Gemini did not return the requested stream.")  # noqa: TRY004
    completed: interactions.InteractionCompletedEvent | None = None
    try:
        for event in stream:
            if stop_flag.is_set():
                return None
            if isinstance(event, interactions.StepDelta):
                if isinstance(event.delta, interactions.TextDelta) and event.delta.text:
                    on_chunk(event.delta.text)
            elif isinstance(event, interactions.ErrorEvent):
                detail = (
                    event.error.message if event.error else "Unknown streaming error."
                )
                raise RuntimeError(detail)  # noqa: TRY004
            elif isinstance(event, interactions.InteractionCompletedEvent):
                if event.interaction.status != "completed":
                    raise RuntimeError("Gemini returned an unsuccessful interaction.")
                completed = event
    finally:
        cast(Callable[[], None], stream.close)()
    if stop_flag.is_set():
        return None
    if completed is None:
        raise RuntimeError("Gemini stream ended without successful completion.")
    return completed


def _background(
    context: str,
    details: tuple[tuple[str, str], ...],
    browse: bool,
    prompts: Mapping[str, str],
    facts_directory: Path | None,
    source_skipped: tuple[str, ...],
) -> str:
    """Join the instruction and documents with the linked resume details read fresh from disk.

    Args:
        context (str): The wrapped instruction, job details and documents.
        details (tuple[tuple[str, str], ...]): The item name and file or folder path of each link.
        browse (bool): Whether the provider can open linked folders with file tools.
        prompts (Mapping[str, str]): The current text of every prompt.
        facts_directory (Path | None): The cache of fact sheets about linked folders, if any.
        source_skipped (tuple[str, ...]): Linked folders whose source files are never sent.

    Returns:
        str: The background, or an empty string when there is none.
    """
    if not details:
        return context
    resume_details = _resume_details_context(
        details, browse, prompts, facts_directory, source_skipped
    )
    return f"{context}\n\n{resume_details}" if context else resume_details


def _resume_details_context(
    details: tuple[tuple[str, str], ...],
    browse: bool,
    prompts: Mapping[str, str],
    facts_directory: Path | None = None,
    source_skipped: tuple[str, ...] = (),
) -> str:
    """Read each linked resume detail fresh so edits to its notes apply to the next new chat.

    Folders not in source_skipped send every text file they hold.

    Args:
        details (tuple[tuple[str, str], ...]): The item name and file or folder path of each link.
        browse (bool): Whether the provider can open linked folders with file tools.
        prompts (Mapping[str, str]): The current text of every prompt.
        facts_directory (Path | None): The cache of fact sheets about linked folders, if any.
        source_skipped (tuple[str, ...]): Linked folders whose source files are never sent.

    Returns:
        str: The details wrapped as background for a new conversation.
    """
    sections = []
    plan = plan_sources([path for _name, path in details], source_skipped)
    for name, path in details:
        source = Path(path)
        sheet = (
            load_sheet(facts_directory, source)
            if facts_directory is not None and source.is_dir()
            else None
        )
        if not source.exists():
            body = prompts["missing_detail"]
        elif plan.get(path, (0, False))[1]:
            files = fill(
                prompts["source_detail"], files=format_sources(source_files(source))
            )
            # The sheet still gives the overview; the files replace the file tools
            body = (
                f"{_fact_sheet_body(*sheet, False, prompts)}\n\n{files}"
                if sheet
                else files
            )
        elif sheet is not None:
            body = _fact_sheet_body(*sheet, browse, prompts)
        elif source.is_dir() and browse:
            body = prompts["browsable_folder"]
        elif source.is_dir():
            readme = next(
                (
                    source / readme_name
                    for readme_name in ("README.md", "README.txt")
                    if (source / readme_name).is_file()
                ),
                None,
            )
            body = (
                fill(prompts["readme_detail"], readme=_read_detail(readme, prompts))
                if readme
                else prompts["closed_folder"]
            )
        else:
            body = _read_detail(source, prompts)
        sections.append(
            f'<detail name="{escape(name or source.name)}" path="{escape(path)}">\n{body}\n</detail>'
        )
    return fill(prompts["resume_details"], details="\n".join(sections))


def _fact_sheet_body(
    text: str, current: bool, browse: bool, prompts: Mapping[str, str]
) -> str:
    """Present a linked folder's fact sheet, warning when the folder changed after it was written.

    Args:
        text (str): The fact sheet.
        current (bool): Whether the folder is unchanged since the sheet was written.
        browse (bool): Whether the provider can open the folder with file tools.
        prompts (Mapping[str, str]): The current text of every prompt.

    Returns:
        str: The detail body sent to the provider.
    """
    body = fill(prompts["fact_sheet_detail"], sheet=text)
    if not current:
        body = f"{prompts['stale_fact_sheet']} {body}"
    if browse:
        guidance = prompts["fact_sheet_first" if current else "fact_sheet_first_stale"]
        body += f"\n\n{guidance}"
    return body


def _read_detail(path: Path, prompts: Mapping[str, str]) -> str:
    """Extract a linked file's text, or explain why it cannot be used.

    Args:
        path (Path): The linked file.
        prompts (Mapping[str, str]): The current text of every prompt.

    Returns:
        str: The file text, or a note that it is unavailable.
    """
    try:
        return extract_text(path)
    except ValueError as error:
        return fill(prompts["unreadable_detail"], error=str(error))
