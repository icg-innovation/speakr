"""Synthetic media, real session and job lookup, stubbed GPU inference."""

from src.app import app, db
from src.models import User
from flask import g
import uuid
from src.services import live_captions as captions
import io
import pytest
from types import SimpleNamespace
import time
import subprocess
from unittest.mock import patch
from src.models import ProcessingJob, Recording
from src.services.recording_stitch import stitch_recording_session
from src.services.transcription.base import TranscriptionRequest
from src.services.transcription.provider_tasks import provider_task_context
from src.services.transcription.connectors.asr_endpoint import ASREndpointConnector


def _setup_user(prefix):
    uid = prefix + uuid.uuid4().hex[:8]
    user = User(username=uid, email=uid + "@test.invalid", password="x")
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, user):
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    g.pop("_login_user", None)


def test_live(tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)
    monkeypatch.setenv("TRANSCRIPTION_CONNECTOR", "asr_endpoint")
    monkeypatch.setenv("ASR_BASE_URL", captions.ASR)
    parts = []

    def recognize(client, stream_id, data, lang):
        parts.append(len(data))
        word = "part" + str(len(parts))
        return {"text": word, "words": [{"text": word, "start": 0, "end": 0.01}]}

    monkeypatch.setattr(captions, "recognize", recognize)
    with app.app_context():
        monkeypatch.setitem(app.config, "LIVE_CAPTIONS", True)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        user = _setup_user("live")
        client = app.test_client()
        _login(client, user)
        sid = client.post("/upload/session", json={"mime_type": "audio/webm"}).json["session_id"]
        url = "/upload/session/" + sid
        _login(client, _setup_user("other"))
        assert client.post(url + "/captions").status_code == 404
        _login(client, user)
        assert client.post(url + "/captions?start=1").status_code == 200
        audio = subprocess.check_output(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=333:duration=12",
                "-c:a",
                "libopus",
                "-f",
                "webm",
                "-",
            ]
        )
        for i in range(6):
            r = client.post(
                url + "/chunks/" + str(i + 1),
                data=audio[len(audio) * i // 6 : len(audio) * (i + 1) // 6],
                content_type="application/octet-stream",
            )
            assert r.status_code == 204, r.data
            r = client.post(url + "/captions?poll=1")
            assert r.status_code == 200, r.data
        for _ in range(60):
            preview = client.post(url + "/captions?poll=1")
            if preview.json["parts"]:
                break
            time.sleep(0.05)
        assert preview.json["parts"][0]["text"] == "part1"
        assert preview.headers["Cache-Control"] == "no-store"
        assert client.post(url + "/captions?finish=1").status_code == 200
        with patch("src.services.job_queue.job_queue.enqueue"):
            rid = client.post(url + "/finalize", json={}).json["recording_id"]
        stitch_recording_session(sid)
        rec = db.session.get(Recording, rid)
        db.session.add(
            ProcessingJob(recording_id=rid, user_id=user.id, job_type="transcribe", status="processing")
        )
        db.session.commit()
        ctx = provider_task_context(rid, "asr_endpoint", rec.audio_path)
        connector = ASREndpointConnector({"base_url": captions.ASR})
        with (
            open(rec.audio_path, "rb") as audio,
            patch.object(connector, "_async_jobs_enabled", return_value=False),
            patch.object(connector, "_transcribe_sync", return_value="normal") as normal,
        ):
            req = TranscriptionRequest(
                audio_file=audio, filename="sample.webm", model="fast", task_key=ctx.key
            )
            req.model = "meeting"
            assert connector.transcribe(req) == "normal"
            normal.reset_mock()
            req.model = "fast"
            result = connector.transcribe(req)
            normal.assert_not_called()
            assert result.text == " ".join(f"part{i + 1}" for i in range(len(parts)))
            assert abs(sum(parts) - 12 * 32000) < 1000
            assert connector.transcribe(req) == "normal"


def test_pause_cut_and_exact_coverage():
    voiced = b"\xff\x0f" * captions.RATE
    pcm = voiced * 2 + bytes(16000) + voiced * 8
    clips = list(captions.windows(io.BytesIO(pcm)))
    assert b"".join(clips) == pcm
    assert len(clips[0]) == int(2.24 * 32000)
    assert max(map(len, clips)) <= 6 * 32000


@pytest.mark.parametrize(
    "problem", ["gap", "duration", "failed", "bytes", "language", "unsealed", "chunks", None]
)
def test_reuse_guard(problem):
    row = SimpleNamespace(chunk_count=4, bytes_received=987, audio_duration_seconds=12)
    stream = captions.Stream("en", "audio/webm")
    stream.count = 3 if problem == "chunks" else 4
    stream.total = 123 if problem == "bytes" else 987
    stream.samples = captions.RATE * (7 if problem == "duration" else 12)
    stream.sealed = problem != "unsealed"
    stream.failed = problem == "failed"
    stream.gap = problem == "gap"
    stream.parts = [{"text": "first"}, {"text": "third"}]
    stream.complete.set()
    assert stream.final_text(row, "fr" if problem == "language" else "en") == (
        None if problem else "first third"
    )


def test_timing_is_absolute_and_rejects_uncertain_results():
    result = {"text": "hello", "words": [{"text": "hello", "start": 0.1, "end": 0.4}]}
    assert captions.timed_part(result, 4, 1)["words"][0]["start"] == 4.1
    with pytest.raises(ValueError):
        captions.timed_part(result, 4, 0.05)
    with pytest.raises(ValueError):
        captions.timed_part({"text": "", "words": []}, 4, 1)


def test_repeated_poll_and_upload_deliver_each_chunk_once(tmp_path, monkeypatch):
    stream = captions.Stream("en", "audio/webm")
    session = SimpleNamespace(user_id=2, id="id")
    monkeypatch.setitem(captions.STREAMS, (2, "id"), stream)
    captions.accept_chunk(session, 1, b"one")
    captions.accept_chunk(session, 1, b"one")
    (tmp_path / "chunk-000002.bin").write_bytes(b"two")
    stream.append(tmp_path, 2, True)
    assert [stream.inbox.get_nowait() for _ in range(3)] == [b"one", b"two", None]
    assert stream.total == 6
