"""Transcribe a segment on another machine.

The STT worker is the pipeline's bottleneck: this box transcribes slower than
real time, so when a fresh product arrives the queue fills and the producer
sheds novel audio (see Config.stt_max_queue). Adding a second worker thread
that hands its segment to a remote whisper.cpp service raises throughput
without touching capture or the gate.

Two properties make this safe:

* **No duplicate work.** Both workers pull from the same PriorityQueue, and
  ``queue.get()`` is already an atomic claim — a segment is transcribed by
  whoever takes it, never by both.
* **No lost work when the remote is down.** A remote worker only calls
  ``queue.get()`` while its circuit breaker is closed. If the far end is
  unreachable, slow or busy, the breaker opens and that thread stops consuming
  entirely, leaving every segment for the local worker. Failure degrades to
  exactly the old single-worker behaviour.

The far end returns whisper.cpp's own ``-ojf`` JSON, which is parsed by
stt.transcript_from_whisper_json — the same function the local path uses, so a
remote transcript cannot drift from a local one.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import Config
from .stt import STTError, _audio_ctx_for, _timeout_for, _wav_duration_s, \
    transcript_from_whisper_json


class RemoteSTTError(STTError):
    """A remote transcription failed. Subclasses STTError so existing handling applies."""


class RemoteBusy(RemoteSTTError):
    """The remote worker is already transcribing; it declined this segment."""


class CircuitBreaker:
    """Stop calling a dependency that keeps failing.

    Opens after ``threshold`` consecutive failures and stays open for
    ``cooldown_s``, then allows a single trial call. A success closes it.
    """

    def __init__(self, threshold: int, cooldown_s: float) -> None:
        self.threshold = max(1, threshold)
        self.cooldown_s = cooldown_s
        self.failures = 0
        self.opened_at: float | None = None

    def closed(self, now: float | None = None) -> bool:
        if self.opened_at is None:
            return True
        now = time.monotonic() if now is None else now
        if now - self.opened_at >= self.cooldown_s:
            # Half-open: let one call through to test the far end.
            self.opened_at = None
            self.failures = self.threshold - 1
            return True
        return False

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold and self.opened_at is None:
            self.opened_at = time.monotonic()


class RemoteTranscriber:
    """Callable transport: stage WAV -> POST -> Transcript.

    Signature matches stt.transcribe so it can be passed straight to
    stt.transcribe_samples as ``transport``.
    """

    def __init__(self, url: str, cfg: Config) -> None:
        self.url = url.rstrip("/")
        self.breaker = CircuitBreaker(cfg.stt_remote_fail_threshold,
                                      cfg.stt_remote_cooldown_s)
        self.ok_count = 0
        self.fail_count = 0

    # -- health ---------------------------------------------------------
    def available(self) -> bool:
        """Whether this worker should take a segment off the queue at all."""
        return self.breaker.closed()

    # -- transport ------------------------------------------------------
    def _query(self, wav_path: Path, cfg: Config) -> str:
        duration_s = _wav_duration_s(wav_path)
        params = {
            "threads": str(cfg.stt_remote_threads),
            "model": Path(cfg.whisper_model).name,
        }
        if cfg.whisper_dynamic_audio_ctx:
            params["audio_ctx"] = str(_audio_ctx_for(duration_s, cfg))
        if cfg.whisper_fast_decode:
            params["fast_decode"] = "1"
            params["max_ctx"] = str(cfg.whisper_prompt_max_ctx) if cfg.whisper_prompt else "0"
        if cfg.whisper_prompt:
            params["prompt"] = cfg.whisper_prompt
        return urllib.parse.urlencode(params)

    def __call__(self, wav_path: Path, cfg: Config) -> "object":
        duration_s = _wav_duration_s(wav_path)
        # Allow more wall clock than the local path: the far end may be slower
        # and the WAV has to cross the network.
        timeout_s = _timeout_for(duration_s, cfg) * cfg.stt_remote_timeout_mult
        url = f"{self.url}/transcribe?{self._query(wav_path, cfg)}"
        try:
            body = wav_path.read_bytes()
        except OSError as e:  # pragma: no cover - staging just wrote this file
            raise RemoteSTTError(f"could not read staged WAV: {e}") from e
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "audio/wav", "Content-Length": str(len(body))},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                payload = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read()).get("error", "")
            except Exception:  # noqa: BLE001 - error body is best-effort
                pass
            self._fail()
            if e.code == 503:
                raise RemoteBusy(f"remote STT busy: {detail or e.code}") from e
            raise RemoteSTTError(f"remote STT HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self._fail()
            raise RemoteSTTError(f"remote STT unreachable ({self.url}): {e}") from e
        except json.JSONDecodeError as e:
            self._fail()
            raise RemoteSTTError(f"remote STT returned non-JSON: {e}") from e

        if not payload.get("ok"):
            self._fail()
            raise RemoteSTTError(f"remote STT error: {payload.get('error')}")
        result = payload.get("result")
        if not isinstance(result, dict):
            self._fail()
            raise RemoteSTTError("remote STT response had no whisper JSON")
        self.breaker.record_success()
        self.ok_count += 1
        return transcript_from_whisper_json(result)

    def _fail(self) -> None:
        self.breaker.record_failure()
        self.fail_count += 1


def build_transcribers(cfg: Config) -> list[RemoteTranscriber]:
    """One transcriber per configured remote worker URL (empty when disabled)."""
    return [RemoteTranscriber(u, cfg) for u in cfg.stt_remote_urls]
