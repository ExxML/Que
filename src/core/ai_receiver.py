import threading

from PyQt6.QtCore import QObject, pyqtSignal

from core.ai_sender import AISender, InteractionRequest
from core.capture_evidence import CapturedUtterance
from ui.chat.chat_area import ChatArea


class AIReceiver(QObject):
    """Handle AI response streaming and chat area updates."""

    # Signals for cross-thread communication
    # Using threading instead of QThread due to compilation issues with Nuitka
    # Each signal carries a stream_id so stale signals from superseded streams are ignored
    finished = pyqtSignal(str, int)
    error = pyqtSignal(str, int)
    progress = pyqtSignal(str, int)
    status = pyqtSignal(
        str, int
    )  # What the AI is doing before its next text, such as reading a file
    usage = pyqtSignal(int, int, int)  # context tokens, context window, stream_id
    turn_started = pyqtSignal(object)  # request
    context_used = pyqtSignal(
        str, int, int
    )  # provider, context tokens, context window; sent just before turn_committed
    turn_committed = pyqtSignal(object, str, str)  # request, interaction_id, response
    reply_interrupted = pyqtSignal(
        str, str, bool
    )  # provider, partial response, stopped
    generating_changed = pyqtSignal(bool)  # Whether a reply is being generated

    def __init__(self, ai_sender: AISender, chat_area: ChatArea) -> None:
        super().__init__()
        self.ai_sender = ai_sender
        self.chat_area = chat_area
        self.ai_thread: threading.Thread | None = None
        self.stop_flag = threading.Event()  # Stop flag for the currently running stream
        self.stream_id: int = (
            0  # Incremented on each new stream; used to discard stale queued signals
        )
        self.request: InteractionRequest | None = None
        self.context_usage = (0, 0)  # The current stream's context tokens and window

        # Connect signals to response handlers once
        self.progress.connect(self._on_response_chunk)
        self.status.connect(self._on_response_status)
        self.usage.connect(self._on_response_usage)
        self.finished.connect(self._on_response_ready)
        self.error.connect(self._on_response_error)

    def handle_message(
        self,
        message: str,
        attachments: list[str] | None = None,
        transcript: str = "",
        transcript_seq: int = 0,
        display: str = "",
        *,
        utterances: tuple[CapturedUtterance, ...] = (),
    ) -> None:
        """Handle a user message by displaying it and starting AI generation.

        Args:
            message (str): The user's message text.
            attachments (list[str], optional): List of file paths to attach to the request.
            transcript (str): Audio transcript recorded since the last committed turn.
            transcript_seq (int): The last transcript segment included.
            display (str): Text shown in the chat instead of the message, if any.
            utterances (tuple[CapturedUtterance, ...]): Recorded speech with trusted speaker labels.
        """
        # Stop the current stream and finalize any in-progress bubble
        self.stop_flag.set()
        self._end_interrupted_turn()
        if self.chat_area.streaming_bubble is not None:
            self.chat_area.finalize_assistant_stream()

        # Advance stream_id so any signals already queued from the old stream are ignored
        self.stream_id += 1
        current_id = self.stream_id

        # Fresh stop flag for the new stream; capture locally so the thread always
        # checks its own flag even if self.stop_flag is later replaced
        self.stop_flag = threading.Event()
        local_flag = self.stop_flag

        request = self.ai_sender.prepare_request(
            message,
            attachments,
            transcript,
            transcript_seq,
            display,
            utterances=utterances,
        )
        self.request = request
        self.context_usage = (0, 0)

        # Immediately add user's message to the chat area
        self.chat_area.add_message(
            display or message,
            is_user=True,
            transcript=transcript,
            screenshots=tuple(attachments or ()),
        )
        self.turn_started.emit(request)

        # Start new thread
        self.ai_thread = threading.Thread(
            target=self._run, args=(request, current_id, local_flag), daemon=True
        )
        self.ai_thread.start()
        self.generating_changed.emit(True)

    def cancel(self) -> None:
        """Stop the reply being generated at the user's request, keeping what has streamed so far."""
        if self.request is None:
            return
        self._end_interrupted_turn(stopped=True)
        self.stop()
        self.chat_area.stop_assistant_stream()

    def stop(self) -> None:
        """Signal the current stream to stop and invalidate any queued signals."""
        self.stop_flag.set()
        self.ai_sender.invalidate_requests()
        self._end_interrupted_turn()
        self.stream_id += (
            1  # Discard any progress/finished/error signals already queued
        )
        self.generating_changed.emit(False)
        self.ai_sender.prewarm()  # The stopped turn's CLI is closing, so ready one for the retry

    def _end_interrupted_turn(self, stopped: bool = False) -> None:
        """Clear the interrupted request and send its streamed text to history.

        Args:
            stopped (bool): Whether the user stopped the reply, which is saved even without text.
        """
        request, self.request = self.request, None
        if request is not None and (stopped or self.chat_area.streaming_text.strip()):
            self.reply_interrupted.emit(
                request.provider, self.chat_area.streaming_text, stopped
            )

    def _run(
        self,
        interaction_request: InteractionRequest,
        stream_id: int,
        stop_flag: threading.Event,
    ) -> None:
        """Execute AI content generation and emit progress and completion signals.

        Args:
            interaction_request (InteractionRequest): The immutable request inputs.
            stream_id (int): The generation ID for this stream invocation.
            stop_flag (threading.Event): The cancellation flag for this stream.
        """
        try:
            interaction_id = self.ai_sender.send_message(
                interaction_request,
                lambda text: self._on_chunk(text, stream_id, stop_flag),
                stop_flag,
                lambda text: self._on_status(text, stream_id, stop_flag),
                lambda tokens, window: self.usage.emit(tokens, window, stream_id),
            )
            # Only emit finished if we weren't stopped
            if interaction_id is not None and not stop_flag.is_set():
                self.finished.emit(interaction_id, stream_id)

        except Exception as e:  # noqa: BLE001
            # Only emit error if we weren't stopped
            if not stop_flag.is_set():
                self.error.emit(str(e), stream_id)

    def _on_chunk(self, text: str, stream_id: int, stop_flag: threading.Event) -> None:
        """Handle a streamed text chunk by emitting it to the UI thread.

        Args:
            text (str): The text chunk received from the AI stream.
            stream_id (int): The generation ID for this stream invocation.
            stop_flag (threading.Event): The cancellation flag for this stream.
        """
        if text and not stop_flag.is_set():
            self.progress.emit(text, stream_id)

    def _on_status(self, text: str, stream_id: int, stop_flag: threading.Event) -> None:
        """Emit a tool-use status to the UI thread.

        Args:
            text (str): The status, such as the file being read.
            stream_id (int): The generation ID for this stream invocation.
            stop_flag (threading.Event): The cancellation flag for this stream.
        """
        if not stop_flag.is_set():
            self.status.emit(text, stream_id)

    def _on_response_ready(self, interaction_id: str, stream_id: int) -> None:
        """Handle successful AI response.

        Args:
            interaction_id (str): The successfully completed server interaction ID.
            stream_id (int): The generation ID of the completed stream.
        """
        if (
            stream_id != self.stream_id
            or self.stop_flag.is_set()
            or self.request is None
        ):
            return
        request, self.request = self.request, None
        self.generating_changed.emit(False)
        if not self.ai_sender.commit_interaction(request, interaction_id):
            return
        if self.context_usage[0]:
            self.context_used.emit(request.provider, *self.context_usage)
        self.turn_committed.emit(request, interaction_id, self.chat_area.streaming_text)
        self.chat_area.finalize_assistant_stream()

    def _on_response_error(self, error: str, stream_id: int) -> None:
        """Handle AI response error.

        Args:
            error (str): The error message from the AI response.
            stream_id (int): The generation ID of the stream that errored.
        """
        if stream_id != self.stream_id:
            return
        self._end_interrupted_turn()
        self.generating_changed.emit(False)
        error_msg = f"Error generating response: {error}"
        self.chat_area.show_stream_error(error_msg)
        self.ai_sender.prewarm()  # The failed turn used the waiting CLI, so ready one for the retry

    def _on_response_chunk(self, chunk: str, stream_id: int) -> None:
        """Stream chunk text into the current assistant bubble.

        Args:
            chunk (str): Text chunk from the AI response stream.
            stream_id (int): The generation ID that emitted this chunk.
        """
        if stream_id != self.stream_id:
            return
        # Lazily create the assistant bubble only when first chunk arrives
        if self.chat_area.streaming_bubble is None:
            self.chat_area.start_assistant_stream()
        self.chat_area.append_to_stream(chunk)

    def _on_response_usage(self, tokens: int, window: int, stream_id: int) -> None:
        """Keep the current stream's context size until its turn is committed.

        Args:
            tokens (int): The tokens in context after the reply.
            window (int): The model's context window, or 0 when unknown.
            stream_id (int): The generation ID that reported the usage.
        """
        if stream_id == self.stream_id:
            self.context_usage = (tokens, window)

    def _on_response_status(self, status: str, stream_id: int) -> None:
        """Show what the AI is doing in the current assistant bubble until its next text.

        Args:
            status (str): The status, such as the file being read.
            stream_id (int): The generation ID that emitted this status.
        """
        if stream_id != self.stream_id:
            return
        if self.chat_area.streaming_bubble is None:
            self.chat_area.start_assistant_stream()
        self.chat_area.set_stream_status(status)
