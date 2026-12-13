"""Resident Haas ASR worker implementing OpenHinoVoice / speech.cpp protocol 4 over NDJSON."""

from __future__ import annotations

import array
import base64
import binascii
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import sys
import threading
from typing import Any, Mapping, Protocol, Sequence, TextIO

PROTOCOL_VERSION = 4
WORKER_VERSION = "haas-2"
TARGET_SAMPLE_RATE = 16000
CPU_THREADS = 8
MAX_SAMPLE_RATE = 384000


class Transcriber(Protocol):
    """Minimal inference contract so the protocol loop can be tested without torch."""

    def transcribe(self, samples_16k: Any, cancel_event: threading.Event) -> str:
        ...


class ProtocolError(ValueError):
    def __init__(self, code: str, message: str, request_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.request_id = request_id


@dataclass
class ChunkBuffer:
    next_seq: int = 0
    chunks: list[bytes] = field(default_factory=list)


@dataclass
class TranscribeJob:
    request_id: str
    pcm_le: bytes
    sample_rate: int
    cancel_event: threading.Event = field(default_factory=threading.Event)


class NdjsonWriter:
    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._stream.write(line + "\n")
            self._stream.flush()

    def ready(self, backend: str = "reference") -> None:
        self.send(
            {
                "type": "ready",
                "protocol": PROTOCOL_VERSION,
                "version": WORKER_VERSION,
                "engine": backend,
            }
        )

    def end(self, request_id: str, text: str, stop: str = "complete") -> None:
        self.send(
            {
                "type": "end",
                "id": request_id,
                "text": text,
                "stop": stop,
            }
        )

    def cancelled(self, request_id: str) -> None:
        self.send({"type": "cancelled", "id": request_id})

    def error(self, request_id: str, code: str, message: str) -> None:
        self.send(
            {
                "type": "error",
                "id": request_id,
                "error": {"code": code, "message": message},
            }
        )

    def fatal(self, code: str, message: str) -> None:
        self.send(
            {
                "type": "fatal",
                "error": {"code": code, "message": message},
            }
        )


def parse_cli_args(argv: Sequence[str]) -> Path:
    if len(argv) != 2 or argv[0] != "worker" or not argv[1].strip():
        raise ProtocolError(
            "invalid_args",
            "usage: haas_worker.py worker <model_path>",
        )
    return Path(argv[1]).expanduser().resolve()


def resolve_haas_redux_dir(
    model_path: Path, env: Mapping[str, str] | None = None
) -> Path:
    env_map = os.environ if env is None else env
    override = env_map.get("HAAS_REDUX_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return model_path.resolve().parent.parent


def _resample_linear_python(samples: list[float], src_rate: int, dst_rate: int) -> list[float]:
    n = len(samples)
    if n == 0 or src_rate == dst_rate:
        return samples
    out_len = max(1, round(n * dst_rate / src_rate))
    if out_len == 1 or n == 1:
        return [samples[0]]
    ratio = src_rate / dst_rate
    out: list[float] = []
    last_idx = n - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= last_idx:
            out.append(samples[last_idx])
        else:
            frac = pos - idx
            out.append(samples[idx] * (1.0 - frac) + samples[idx + 1] * frac)
    return out


@lru_cache(maxsize=1)
def _filter_48k():
    from scipy.signal import firwin

    return firwin(61, 1 / 3, window=("kaiser", 5.0)).astype("float32")


def pcm_s16le_to_16k(pcm_le: bytes, sample_rate: int) -> Any:
    """Convert mono s16le bytes at an arbitrary rate into 16kHz float32 samples."""
    if not isinstance(sample_rate, int) or isinstance(sample_rate, bool) or not (1 <= sample_rate <= MAX_SAMPLE_RATE):
        raise ValueError(f"unsupported sample_rate: {sample_rate}")
    if len(pcm_le) % 2 != 0:
        raise ValueError("PCM s16le byte length must be even")
    if not pcm_le:
        try:
            import numpy as np

            return np.zeros(0, dtype=np.float32)
        except ImportError:
            return []

    try:
        import numpy as np
    except ImportError:
        raw = array.array("h")
        raw.frombytes(pcm_le)
        if sys.byteorder != "little":
            raw.byteswap()
        samples = [s / 32768.0 for s in raw]
        return _resample_linear_python(samples, sample_rate, TARGET_SAMPLE_RATE)

    wave = np.frombuffer(pcm_le, dtype="<i2").astype(np.float32)
    wave *= 1.0 / 32768.0
    if sample_rate == TARGET_SAMPLE_RATE:
        return wave

    g = math.gcd(sample_rate, TARGET_SAMPLE_RATE)
    up = TARGET_SAMPLE_RATE // g
    down = sample_rate // g
    if max(up, down) <= 1000:
        try:
            from scipy.signal import resample_poly

            if sample_rate == 48000:
                taps = _filter_48k()
                frames = np.lib.stride_tricks.sliding_window_view(np.pad(wave, 30), len(taps))
                return np.einsum("ij,j->i", frames[::3], taps)
            return resample_poly(wave, up, down).astype(np.float32, copy=False)
        except ImportError:
            pass

    out_len = max(1, round(len(wave) * TARGET_SAMPLE_RATE / sample_rate))
    if out_len == 1 or len(wave) == 1:
        return wave[:1].astype(np.float32, copy=False)
    x_old = np.arange(len(wave), dtype=np.float64)
    x_new = np.linspace(0.0, len(wave) - 1, out_len, dtype=np.float64)
    return np.interp(x_new, x_old, wave).astype(np.float32, copy=False)


def load_backend(haas, torch, path: str, mode: str):
    if mode == "turbo" and torch.cuda.is_available():
        try:
            if torch.cuda.get_device_capability()[0] >= 8:
                from haas_turbo import Turbo

                return Turbo(haas.Haas.load(path, device="cuda:0", dtype=torch.bfloat16)), "turbo"
        except (ImportError, RuntimeError, MemoryError) as exc:
            print(f"CUDA initialization failed ({type(exc).__name__}), retrying on CPU", file=sys.stderr)
        torch.cuda.empty_cache()
    dtype_fn = getattr(haas, "inference_dtype", None)
    dtype = dtype_fn("cpu") if callable(dtype_fn) else torch.float32
    model = haas.Haas.load(path, device="cpu", dtype=dtype)
    if mode in ("fast", "turbo"):
        try:
            from haas_fast_cpu import optimize_cpu
        except ModuleNotFoundError as exc:
            if exc.name != "haas_fast_cpu":
                raise
            return model, "reference"

        try:
            return optimize_cpu(model), "fast"
        except (RuntimeError, NotImplementedError, AttributeError) as exc:
            print(f"CPU optimization failed ({type(exc).__name__}), reloading reference", file=sys.stderr)
        del model
        model = haas.Haas.load(path, device="cpu", dtype=dtype)
    return model, "reference"


class HaasEngine:
    """Owns one local model. Only the inference thread uses its recurrent state."""

    def __init__(self, model: Any, segments_fn: Any, torch_mod: Any, backend: str = "reference") -> None:
        self._model = model
        self._segments_fn = segments_fn
        self._torch = torch_mod
        self.backend = backend

    @classmethod
    def load(
        cls,
        model_path: Path,
        haas_dir: Path,
        threads: int = CPU_THREADS,
    ) -> "HaasEngine":
        if not model_path.is_file():
            raise ProtocolError("model_not_found", f"model file not found: {model_path}")
        if not (haas_dir / "haas.py").is_file():
            raise ProtocolError(
                "module_not_found",
                f"haas.py not found in {haas_dir}",
            )

        os.environ.setdefault("OMP_NUM_THREADS", str(threads))
        os.environ.setdefault("MKL_NUM_THREADS", str(threads))
        mode = os.environ.get("OHV_HAAS_ENGINE", "reference")
        if mode != "turbo":
            os.environ["CUDA_VISIBLE_DEVICES"] = ""

        for folder in (str(haas_dir), str(Path(__file__).resolve().parent)):
            if folder not in sys.path:
                sys.path.insert(0, folder)

        import haas
        import torch

        # Pre-import scipy.signal on the main thread to avoid Windows DLL loader
        # deadlocks when the first non-16kHz resample runs on the worker thread.
        try:
            from scipy.signal import resample_poly as _resample_poly  # noqa: F401
        except ImportError:
            pass

        torch.set_num_threads(threads)
        model, backend = load_backend(haas, torch, str(model_path), mode)
        return cls(model, haas.segments, torch, backend)

    def transcribe(self, samples_16k: Any, cancel_event: threading.Event) -> str:
        if cancel_event.is_set():
            return ""
        if len(samples_16k) == 0:
            return ""

        wave = self._torch.as_tensor(samples_16k, dtype=self._torch.float32)
        if wave.numel() == 0:
            return ""

        parts: list[str] = []
        for segment in self._segments_fn(wave):
            if cancel_event.is_set():
                return ""
            if self.backend == "turbo":
                result = self._model.transcribe([segment], cancelled=cancel_event.is_set)
            else:
                result = self._model.transcribe([segment])
            if cancel_event.is_set():
                return ""
            if result:
                parts.append(str(result[0]))
        return "".join(parts)


def _require_id(msg: dict[str, Any]) -> str:
    req_id = msg.get("id")
    if not isinstance(req_id, str) or not req_id:
        raise ProtocolError("invalid_id", "request id must be a non-empty string")
    return req_id


def parse_command(line: str) -> dict[str, Any]:
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError("invalid_json", f"malformed JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ProtocolError("invalid_message", "message must be a JSON object")
    msg_type = data.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise ProtocolError("invalid_type", "message type must be a non-empty string")
    return data


class WorkerSession:
    """Handles protocol 4 NDJSON commands with decoupled stdin intake and inference."""

    def __init__(self, engine: Transcriber, writer: NdjsonWriter) -> None:
        self._engine = engine
        self._writer = writer
        self._buffers: dict[str, ChunkBuffer] = {}
        self._errored_ids: set[str] = set()

        self._cond = threading.Condition()
        self._queue: deque[TranscribeJob] = deque()
        self._active_job: TranscribeJob | None = None
        self._eof = False

        self._worker_thread = threading.Thread(
            target=self._run_inference_loop,
            name="haas-inference",
            daemon=True,
        )

    def start(self) -> None:
        self._worker_thread.start()

    def close_and_join(self, *, drain: bool = True) -> None:
        with self._cond:
            if not drain:
                self._queue.clear()
                if self._active_job is not None:
                    self._active_job.cancel_event.set()
            self._eof = True
            self._cond.notify_all()
        self._worker_thread.join()

    def handle_line(self, line: str) -> bool:
        """Process one NDJSON line. Returns False on fatal protocol error."""
        stripped = line.strip()
        if not stripped:
            return True
        try:
            msg = parse_command(stripped)
            msg_type = msg["type"]
            if msg_type == "chunk":
                self._handle_chunk(msg)
            elif msg_type == "transcribe":
                self._handle_transcribe(msg)
            elif msg_type == "cancel":
                self._handle_cancel(msg)
            else:
                req_id = msg.get("id")
                if isinstance(req_id, str) and req_id:
                    self._writer.error(req_id, "unknown_type", f"unsupported message type: {msg_type}")
                else:
                    raise ProtocolError("unknown_type", f"unsupported message type: {msg_type}")
            return True
        except ProtocolError as exc:
            if exc.request_id is not None:
                self._writer.error(exc.request_id, exc.code, exc.message)
                return True
            self._writer.fatal(exc.code, exc.message)
            return False

    def _handle_chunk(self, msg: dict[str, Any]) -> None:
        req_id = _require_id(msg)
        seq = msg.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            self._mark_buffer_error(req_id)
            raise ProtocolError("invalid_seq", "chunk seq must be a non-negative integer", req_id)

        pcm_b64 = msg.get("pcm")
        if not isinstance(pcm_b64, str):
            self._mark_buffer_error(req_id)
            raise ProtocolError("invalid_pcm", "chunk pcm must be a base64 string", req_id)

        try:
            pcm_bytes = base64.b64decode(pcm_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            self._mark_buffer_error(req_id)
            raise ProtocolError("invalid_pcm", "chunk pcm is not valid base64", req_id) from exc

        if seq == 0:
            # seq 0 begins a fresh request lifecycle, allowing ID reuse across sessions.
            self._errored_ids.discard(req_id)
            self._buffers[req_id] = ChunkBuffer(next_seq=1, chunks=[pcm_bytes])
            return

        if req_id in self._errored_ids:
            return

        buf = self._buffers.get(req_id)
        if buf is None or seq != buf.next_seq:
            expected = 0 if buf is None else buf.next_seq
            self._mark_buffer_error(req_id)
            raise ProtocolError(
                "out_of_order_seq",
                f"expected chunk seq {expected}, got {seq}",
                req_id,
            )

        buf.chunks.append(pcm_bytes)
        buf.next_seq += 1

    def _handle_transcribe(self, msg: dict[str, Any]) -> None:
        req_id = _require_id(msg)
        if req_id in self._errored_ids:
            self._errored_ids.discard(req_id)
            self._buffers.pop(req_id, None)
            return

        sample_rate = msg.get("sample_rate")
        if (
            not isinstance(sample_rate, int)
            or isinstance(sample_rate, bool)
            or not (1 <= sample_rate <= MAX_SAMPLE_RATE)
        ):
            self._buffers.pop(req_id, None)
            raise ProtocolError(
                "invalid_sample_rate",
                "sample_rate must be a positive integer",
                req_id,
            )

        # Protocol 4 may pass "keywords" (or legacy "words"); Haas-ja-v1.0 has no
        # keyword biasing support, so validate type when present and ignore value.
        for key in ("keywords", "words"):
            if key in msg and msg[key] is not None and not isinstance(msg[key], str):
                self._buffers.pop(req_id, None)
                raise ProtocolError(
                    "invalid_keywords",
                    f"{key} must be a string",
                    req_id,
                )

        buf = self._buffers.pop(req_id, None)
        if buf is None:
            raise ProtocolError("missing_audio", f"no audio chunks received for {req_id}", req_id)

        pcm_le = b"".join(buf.chunks)
        if len(pcm_le) % 2 != 0:
            raise ProtocolError("invalid_pcm", "PCM s16le byte length must be even", req_id)
        job = TranscribeJob(request_id=req_id, pcm_le=pcm_le, sample_rate=sample_rate)
        with self._cond:
            self._queue.append(job)
            self._cond.notify()

    def _handle_cancel(self, msg: dict[str, Any]) -> None:
        req_id = _require_id(msg)
        self._buffers.pop(req_id, None)
        self._errored_ids.discard(req_id)

        cancelled_queued: list[TranscribeJob] = []
        with self._cond:
            if self._active_job is not None and self._active_job.request_id == req_id:
                self._active_job.cancel_event.set()
            if self._queue:
                remaining: deque[TranscribeJob] = deque()
                for job in self._queue:
                    if job.request_id == req_id:
                        job.cancel_event.set()
                        cancelled_queued.append(job)
                    else:
                        remaining.append(job)
                self._queue = remaining

        for job in cancelled_queued:
            self._writer.cancelled(job.request_id)

    def _mark_buffer_error(self, req_id: str) -> None:
        self._buffers.pop(req_id, None)
        self._errored_ids.add(req_id)

    def _run_inference_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._eof:
                    self._cond.wait()
                if not self._queue and self._eof:
                    return
                job = self._queue.popleft()
                self._active_job = job

            try:
                self._execute_job(job)
            finally:
                with self._cond:
                    if self._active_job is job:
                        self._active_job = None

    def _execute_job(self, job: TranscribeJob) -> None:
        if job.cancel_event.is_set():
            self._writer.cancelled(job.request_id)
            return

        try:
            samples_16k = pcm_s16le_to_16k(job.pcm_le, job.sample_rate)
            if job.cancel_event.is_set():
                self._writer.cancelled(job.request_id)
                return
            text = self._engine.transcribe(samples_16k, job.cancel_event)
        except Exception as exc:  # noqa: BLE001
            if job.cancel_event.is_set():
                self._writer.cancelled(job.request_id)
            else:
                self._writer.error(job.request_id, "inference_failed", str(exc) or exc.__class__.__name__)
            return

        if job.cancel_event.is_set():
            self._writer.cancelled(job.request_id)
            return

        self._writer.end(job.request_id, text.strip(), stop="complete")


def serve_streams(
    engine: Transcriber,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    writer = NdjsonWriter(stdout)
    session = WorkerSession(engine, writer)
    session.start()
    writer.ready(getattr(engine, "backend", "reference"))
    fatal = False
    try:
        for line in stdin:
            if not session.handle_line(line):
                fatal = True
                break
    finally:
        session.close_and_join(drain=not fatal)
    return 1 if fatal else 0


def _reconfigure_utf8(stream: TextIO) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    protocol_stdout = sys.stdout
    _reconfigure_utf8(sys.stdin)
    _reconfigure_utf8(protocol_stdout)
    # Keep NDJSON stdout clean even if imported libraries print diagnostics.
    sys.stdout = sys.stderr

    writer = NdjsonWriter(protocol_stdout)
    try:
        model_path = parse_cli_args(args)
        haas_dir = resolve_haas_redux_dir(model_path)
        engine = HaasEngine.load(model_path, haas_dir, threads=CPU_THREADS)
    except ProtocolError as exc:
        writer.fatal(exc.code, exc.message)
        return 1
    except Exception as exc:  # noqa: BLE001
        writer.fatal("startup_failed", str(exc) or exc.__class__.__name__)
        return 1

    return serve_streams(engine, sys.stdin, protocol_stdout)


if __name__ == "__main__":
    raise SystemExit(main())
