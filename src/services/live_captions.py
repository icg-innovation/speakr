"""Opt-in captions for CPD's single-process, threaded Speakr portal."""

from array import array
import io
import logging
from pathlib import Path
from queue import Queue, Empty
import re
import subprocess
import threading
import time
import uuid
import wave

import requests

ASR = "http://127.0.0.1:9000"
RATE = 16000
STREAMS = {}
LOCK = threading.Lock()


def recognize(client, stream_id, pcm, language):
    """One Fast request at a time per recording, through the usual mTLS client."""
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        wav.writeframes(pcm)
    response = client.post(
        ASR + "/jobs",
        params={"model": "fast", "language": language},
        headers={"X-Speakr-Stream": stream_id},
        files={"audio_file": ("caption.wav", audio.getvalue(), "audio/wav")},
        timeout=8,
    )
    response.raise_for_status()
    url = ASR + "/jobs/" + response.json()["job_id"]
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        time.sleep(0.6)
        response = client.get(url, timeout=6)
        response.raise_for_status()
        status = response.json()["status"]
        if status == "done":
            result = client.get(url + "/result", timeout=6)
            result.raise_for_status()
            return result.json()
        if status not in ("queued", "running"):
            break
    raise RuntimeError("Caption worker unavailable")


def windows(source):
    """Cut on a pause after 1.5 s or at the quietest recent frame by 6 s.

    Use all samples exactly once, including trailing speech. Energy is used
    only to choose a boundary. Quiet audio is not assumed to be silence.
    """
    frame = RATE * 2 // 50
    pcm = bytearray()
    energy = []
    quiet = 0
    while block := source.read(frame):
        pcm.extend(block)
        samples = array("h", block)
        rms = (sum(x * x for x in samples) / len(samples)) ** 0.5
        energy.append(rms)
        floor = max(60, min(400, max(energy) * 0.07))
        quiet = quiet + 1 if rms < floor else 0
        if len(energy) >= 75 and quiet >= 12:
            cut = len(energy)
        elif len(energy) >= 300:
            cut = min(range(len(energy) - 1, len(energy) - 51, -1), key=energy.__getitem__) + 1
        else:
            continue
        yield bytes(pcm[: cut * frame])
        del pcm[: cut * frame]
        del energy[:cut]
        quiet = 0
    if pcm:
        yield bytes(pcm)


def timed_part(result, start, duration):
    """Do not silently accept an empty or unaligned section as complete."""
    text = result["text"].strip()
    words = result["words"]
    if not text or not words:
        raise ValueError("No aligned speech in non-silent audio")
    timed = []
    previous = 0
    for w in words:
        a, b = w["start"], w["end"]
        if not (previous <= a <= b <= duration + 0.15 and a < duration):
            raise ValueError("Invalid word alignment")
        timed.append({"start": start + a, "end": start + min(duration, b), "text": w["text"]})
        previous = a
    return {"start": timed[0]["start"], "end": timed[-1]["end"], "text": text, "words": timed}


class Stream:
    def __init__(self, language, mime):
        self.language = language
        self.stream_id = uuid.uuid4().hex
        self.format = {"audio/webm": "matroska", "audio/mp4": "mov", "audio/ogg": "ogg"}[mime]
        self.inbox = Queue(maxsize=64)
        self.feed_lock = threading.Lock()
        self.count = self.total = 0
        self.parts = []
        self.samples = 0
        self.gap = False
        self.sealed = self.failed = self.fed = False
        self.complete = threading.Event()
        self.touched = time.monotonic()
        self.process = None

    def append(self, directory, count, finish):
        # Only committed chunks. Bound both the catch-up work per poll
        # and the buffer retained when a GPU is slow or preempted.
        if self.sealed or self.failed:
            return
        self.touched = time.monotonic()
        if count - self.count > 32:
            raise ValueError("Caption backlog")
        while self.count < count:
            path = directory / f"chunk-{self.count + 1:06d}.bin"
            with path.open("rb") as f:
                block = f.read(512 * 1024 + 1)
            self.push_chunk(block)
        if finish:
            self.sealed = True
            self.inbox.put_nowait(None)

    def push_chunk(self, block):
        if not block or len(block) > 512 * 1024:
            raise ValueError("Unexpected caption chunk")
        if self.count and (block.startswith((b"\x1aE\xdf\xa3", b"OggS\x00\x02")) or block[4:8] == b"ftyp"):
            raise ValueError("Resumed capture")
        self.inbox.put_nowait(block)
        self.total += len(block)
        self.count += 1

    def final_text(self, row, language):
        if (
            self.sealed
            and self.language == language
            and self.count == row.chunk_count
            and self.total == row.bytes_received
            and self.complete.wait(45)
            and not self.failed
            and not self.gap
            and (not row.audio_duration_seconds or abs(row.audio_duration_seconds - self.samples / RATE) < 1)
        ):
            return " ".join(p["text"] for p in self.parts) or None
        self.stop()
        return None

    def stop(self):
        self.failed = True
        if self.process is not None:
            self.process.kill()

    def feed(self, pipe):
        try:
            with pipe:
                while not self.failed:
                    try:
                        block = self.inbox.get(timeout=1)
                    except Empty:
                        continue
                    if block is None:
                        self.fed = True
                        return
                    pipe.write(block)
                    pipe.flush()
        except OSError:
            self.stop()

    def run(self):
        try:
            with (
                requests.Session() as client,
                subprocess.Popen(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-xerror",
                        "-protocol_whitelist",
                        "pipe",
                        "-f",
                        self.format,
                        "-threads",
                        "1",
                        "-probesize",
                        "32768",
                        "-analyzeduration",
                        "100000",
                        "-i",
                        "pipe:0",
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        str(RATE),
                        "-f",
                        "s16le",
                        "pipe:1",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                ) as proc,
            ):
                self.process = proc
                writer = threading.Thread(target=self.feed, args=(proc.stdin,), daemon=True)
                writer.start()
                try:
                    for pcm in windows(proc.stdout):
                        if self.failed:
                            return
                        start = self.samples / RATE
                        self.samples += len(pcm) // 2
                        if any(pcm):
                            result = recognize(client, self.stream_id, pcm, self.language)
                            try:
                                self.parts.append(timed_part(result, start, len(pcm) / (RATE * 2)))
                            except (ValueError, KeyError, TypeError):
                                # Continue showing subsequent captions, but never promote
                                # a transcript that could have skipped a quiet speaker.
                                self.gap = True
                    if proc.wait(timeout=5) or not self.fed:
                        raise RuntimeError("Incomplete decode")
                finally:
                    proc.kill()
                    writer.join(timeout=2)
        except Exception as exc:
            logging.warning("Live captions unavailable (%s)", type(exc).__name__)
            self.failed = True
        finally:
            self.complete.set()


def accept_chunk(session, index, block):
    """Forward committed recorder data without holding up the normal upload.

    A concurrent poll can have already delivered the same chunk from disk.
    Missing earlier chunks are caught up by append, including at Stop.
    """
    key = session.user_id, session.id
    with LOCK:
        stream = STREAMS.get(key)
    if not stream or not stream.feed_lock.acquire(blocking=False):
        return
    try:
        if not stream.sealed and not stream.failed and index == stream.count + 1:
            stream.push_chunk(block)
    except Exception:
        stream.stop()
    finally:
        stream.feed_lock.release()


def expire():
    while True:
        time.sleep(10)
        with LOCK:
            for key, stream in list(STREAMS.items()):
                if time.monotonic() - stream.touched > (600 if stream.sealed else 60):
                    STREAMS.pop(key).stop()


def take_transcript(task_key, language):
    from flask import current_app, has_app_context

    if not has_app_context() or not current_app.config.get("LIVE_CAPTIONS"):
        return None

    # Only Speakr's first whole-recording transcription job. Never match
    # reprocessing, a chunk, a different owner or a partial recording.
    from src.database import db
    from src.models import ProcessingJob, Recording, RecordingSession

    match = re.fullmatch(r"speakr-(\d+)-(\d+)-[0-9a-f]{16}", task_key or "")
    if not match or not STREAMS:
        return None
    recording, job = map(int, match.groups())
    with db.engine.connect() as conn:
        row = conn.execute(
            db.select(
                RecordingSession.user_id,
                RecordingSession.id,
                RecordingSession.chunk_count,
                RecordingSession.bytes_received,
                Recording.audio_duration_seconds,
            )
            .select_from(RecordingSession)
            .join(ProcessingJob, ProcessingJob.recording_id == RecordingSession.finalized_recording_id)
            .join(Recording, Recording.id == ProcessingJob.recording_id)
            .where(
                ProcessingJob.id == job,
                ProcessingJob.recording_id == recording,
                ProcessingJob.user_id == RecordingSession.user_id,
                Recording.user_id == RecordingSession.user_id,
                ProcessingJob.job_type == "transcribe",
                ProcessingJob.status == "processing",
                RecordingSession.status == "finalized",
                RecordingSession.kind == "recorder",
            )
        ).first()
    if row:
        with LOCK:
            stream = STREAMS.pop((row.user_id, row.id), None)
        if stream:
            return stream.final_text(row, language)
    return None


def install(app):
    from flask import abort, jsonify, request
    from flask_login import current_user, login_required
    from src.api.recording_sessions import _session_dir
    from src.database import db
    from src.models import RecordingSession
    from src.utils.language import normalize_language_code

    @app.post("/upload/session/<uuid:sid>/captions")
    @login_required
    def captions(sid):
        if not app.config.get("LIVE_CAPTIONS"):
            abort(404)
        session = db.session.get(RecordingSession, str(sid))
        if not session or session.user_id != current_user.id or session.kind != "recorder":
            abort(404)
        if session.status != "recording" or session.mime_type not in ("audio/webm", "audio/mp4", "audio/ogg"):
            abort(409)
        language = normalize_language_code(request.args.get("language"))
        offset = request.args.get("offset", 0, type=int)
        key = (session.user_id, session.id)
        directory = Path(_session_dir(session.id))
        with LOCK:
            stream = STREAMS.get(key)
            if request.args.get("cancel") == "1":
                if stream:
                    STREAMS.pop(key).stop()
                return "", 204
            if not stream:
                if request.args.get("start") != "1" or offset or session.chunk_count > 2:
                    abort(409)
                if len(STREAMS) >= 16 or sum(not s.complete.is_set() for s in STREAMS.values()) >= 5:
                    abort(503)
                if any(owner == key[0] and not s.complete.is_set() for (owner, _), s in STREAMS.items()):
                    abort(429)
                stream = STREAMS[key] = Stream(language, session.mime_type)
                threading.Thread(target=stream.run, daemon=True).start()
        if not 0 <= offset <= len(stream.parts):
            abort(409)
        try:
            with stream.feed_lock:
                stream.append(directory, session.chunk_count, request.args.get("finish") == "1")
        except Exception:
            stream.stop()
        if stream.failed:
            abort(503)
        response = jsonify(parts=stream.parts[offset:], gap=stream.gap)
        response.headers["Cache-Control"] = "no-store"
        return response

    if app.config.get("LIVE_CAPTIONS"):
        threading.Thread(target=expire, daemon=True).start()
