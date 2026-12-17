import json
import re
import uuid
from types import SimpleNamespace

import pytest

from src.services.meeting_bots import activity
from src.services.meeting_bots.vexa_activity import intervals


def test_active_speakers(tmp_path):
    # Synthetic Vexa output. Recording starts after admission.
    (tmp_path / 'sample.botlog.txt').write_text(
        '2026-01-01T00:00:00.000Z LOG [page] [record-chunker] MediaRecorder started (audio/webm)\n')
    tape = tmp_path / 'sample.captured-signal.jsonl'
    header = dict(type='captured_signal_header', v=1, platform='teams')
    edges = [('Alex', 0, False), ('Sam', 4, False), ('Alex', 5, True), ('Sam', 9, True)]
    rows = [header, dict(pcm='private')] + [
        dict(type='hint', name=n, t=1767225600000 + t * 1000, isEnd=e) for n, t, e in edges]
    tape.write_text(''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in rows))
    spans = intervals(tmp_path, 'Meeting bot')
    assert spans == [[0, 4, 'Alex'], [5, 9, 'Sam']]
    labels = ['SPEAKER_00', 'SPEAKER_01']
    segments = [dict(speaker=label, start_time=i*5, end_time=i*5+4, sentence='Hello.')
                for i, label in enumerate(labels)]
    assert activity.match(segments, spans) == dict(zip(labels, ['Alex', 'Sam']))
    for invalid in ([], [[0, 2, 'Alex']], [[0, 4, '<img>']], [[0, 2, 'Sam'], [2, 4, 'Alex']],
                    [[0, 4, 'Alex'], [3, 5, 'Sam']]):
        assert not activity.match(segments, invalid)
    recording = SimpleNamespace(id=1, user_id=2, created_at=3, transcription=json.dumps(segments))
    activity.remember(recording, SimpleNamespace(speaker_activity=lambda h: spans), 'opaque')
    assert not activity.apply(SimpleNamespace(id=1, user_id=3, created_at=3))
    assert activity.apply(recording)
    assert recording.participants == 'Alex, Sam'
    assert not activity.apply(recording)
    # Zoom can finish with a lit tile and no closing edge. Never fill
    # the gap to the end of the file, even if another event arrives late.
    rows = [dict(header, platform='zoom')] + [
        dict(type='hint', name='Alex', t=1767225600000 + t * 1000, isEnd=False)
        for t in (1, 3, 5, 50)]
    tape.write_text(''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in rows))
    assert intervals(tmp_path, 'Meeting bot') == [[1, 3, 'Alex'], [3, 5, 'Alex']]
    tape.write_text('bad')
    assert not intervals(tmp_path, 'Meeting bot')


@pytest.fixture
def accounts(monkeypatch):
    from src.app import app, db
    from src.models import User, Recording
    from src.models.sharing import TextShare
    monkeypatch.setitem(app.config, 'ENABLE_TEXT_SHARING', True)
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    for key, value in dict(ENABLE_SSO='true', SSO_PROVIDER_NAME='Test',
                           SSO_DISABLE_PASSWORD_LOGIN='true', SSO_ALLOWED_DOMAINS='example.test',
                           SSO_REQUIRE_VERIFIED_EMAIL='true').items():
        monkeypatch.setenv(key, value)
    with app.app_context():
        suffix = uuid.uuid4().hex[:8]
        users = [User(username=n+suffix, email=n+suffix+'@'+domain, password='x',
                      sso_subject=n+suffix, sso_provider='Test') for n, domain in
                 [('owner', 'example.test'), ('reader', 'example.test'), ('third', 'example.test'),
                  ('foreign', 'elsewhere.test')]]
        db.session.add_all(users)
        db.session.flush()
        rec = Recording(user_id=users[0].id, title='private-title', status='COMPLETED',
                        original_filename='private.wav', audio_path='local://private.wav',
                        transcription=json.dumps([dict(speaker='Alex', sentence='<script>hello</script>',
                                                        extra='private-field')]),
                        summary='minutes here', notes='private-note')
        db.session.add(rec)
        db.session.commit()
        rid = rec.id
        ids = [(u.id, u.get_id(), u.email) for u in users]
    try:
        yield app, rid, ids
    finally:
        with app.app_context():
            TextShare.query.filter_by(recording_id=rid).delete()
            db.session.delete(db.session.get(Recording, rid))
            for uid, _, _ in ids:
                db.session.delete(db.session.get(User, uid))
            db.session.commit()


def test_share_is_text_only(accounts):
    from src.models import InternalShare
    app, rid, users = accounts
    manage = f'/text-shares/manage/{rid}'
    view = f'/text-shares/view/{rid}'

    def login(index):
        c = app.test_client()
        with c.session_transaction() as session:
            session['_user_id'] = users[index][1]
            session['_fresh'] = True
        return c

    owner, reader, third, outsider = map(login, range(4))
    assert app.test_client().get(view).status_code in (302, 403)
    home = owner.get('/', environ_overrides={'SCRIPT_NAME': '/demo'})
    assert b'/demo/text-shares/manage/' in home.data and b'/demo/text-shares/' in home.data
    assert b'class=+style+' not in home.data
    assert reader.get(manage).status_code == 404
    assert outsider.get('/text-shares/').status_code == 403
    assert reader.get(view).status_code == 404
    assert owner.post(manage, data={'email': users[1][2], 'minutes': '1'}).status_code == 400
    form = owner.get(manage)
    assert form.status_code == 200
    token = re.search(rb'name="csrf_token" value="([^"]+)"', form.data)[1].decode()

    def change(**data):
        return owner.post(manage, data=dict(csrf_token=token, **data)).status_code

    for i in (0, 3):
        assert change(email=users[i][2], minutes='1') == 400
    assert change(email=users[1][2]) == 400
    assert change(email=users[1][2], transcript='1') == 303
    assert view.encode() in reader.get('/text-shares/').data
    assert third.get(view).status_code == 404
    page = reader.get(view)
    assert page.status_code == 200 and 'no-store' in page.headers['Cache-Control']
    assert b'Alex: &lt;script&gt;' in page.data
    assert not any(s in page.data for s in (b'minutes here', b'private-', b'private.wav', b'<audio', b'<script>'))
    for route in (f'/audio/{rid}', f'/audio/{rid}?download=true', f'/audio/{rid}/peaks',
                  f'/recording/{rid}/download/notes'):
        assert reader.get(route).status_code in (403, 404)
    with app.app_context():
        assert not InternalShare.query.filter_by(recording_id=rid).first()
    assert change(email=users[1][2], minutes='1') == 303
    page = reader.get(view)
    assert b'minutes here' in page.data and b'hello' not in page.data
    assert change(revoke=users[1][0]) == 303
    assert reader.get(view).status_code == 404


def test_text_mode_blocks_recording_sharing(monkeypatch):
    from src.utils import system_settings
    monkeypatch.setenv('ENABLE_TEXT_SHARING', 'true')
    monkeypatch.setattr(system_settings, 'saved_value', lambda k: True)
    assert not system_settings.get('enable_public_sharing')
    assert not system_settings.get('enable_internal_sharing')


@pytest.mark.parametrize("gap", [0, 360])
def test_shared_tile_never_collapses_independent_voices(gap):
    segments = [dict(speaker=f"SPEAKER_{i:02}", start_time=t, end_time=t+4, sentence="Hello")
                for i, t in enumerate([0, 4, 8+gap, 12+gap])]
    spans = [[seg["start_time"], seg["end_time"], name] for seg, name in
             zip(segments, ["Alex Smith", "Alex Smith", "ALEX  SMITH", "Sam"])]
    recording = SimpleNamespace(id=12, user_id=2, created_at=3, transcription=json.dumps(segments))
    activity.remember(recording, SimpleNamespace(speaker_activity=lambda _: spans), "room")
    assert activity.apply(recording)
    assert recording.speaker_label_map == {"SPEAKER_03": "Sam"}
    assert [s["speaker"] for s in json.loads(recording.transcription)] == [
        "SPEAKER_00", "SPEAKER_01", "SPEAKER_02", "Sam"]
    assert activity.match(segments[:3], spans[:3]) == {}


def test_public_text_links(accounts, monkeypatch):
    from datetime import datetime, timedelta
    from src.database import db
    from src.models import User, Recording
    from src.models.sharing import PublicTextLink

    app, rid, users = accounts
    owner, guest, other = (app.test_client() for _ in range(3))
    for i, client in enumerate((owner, other)):
        with client.session_transaction() as sess:
            sess['_user_id'] = users[i][1]
            sess['_fresh'] = True
    manage = f'/text-shares/manage/{rid}'
    root = 'https://localhost/speakr/'
    secure = dict(base_url=root)
    assert b'Create public link' not in owner.get(manage, **secure).data
    assert guest.get('/text-shares/open', **secure).status_code == 404
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_TEXT_LINKS', True)
    assert b'Create public link' not in owner.get(manage).data
    page = owner.get(manage, **secure)
    assert b'Create public link' in page.data
    csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()

    def post(**data):
        return owner.post(manage, data=dict(csrf_token=csrf, **data),
                          headers={'Referer': root}, **secure).status_code

    def read(token):
        return guest.get('/text-shares/content', headers={'X-Speakr-Text-Link': token}, **secure)

    assert owner.post(manage, data=dict(create_link='1', transcript='1'), **secure).status_code == 400
    assert post(create_link='1') == 400
    assert other.get(manage, **secure).status_code == 404
    assert guest.get(manage, **secure).status_code == 403
    shell = guest.get('/text-shares/open', **secure)
    assert shell.status_code == 200 and b'private-' not in shell.data
    assert b'/speakr/text-shares/content' in shell.data
    assert b'minutes here' not in shell.data and b'hello' not in shell.data
    assert read('').status_code == 404

    expected = {'minutes': 'minutes here', 'transcript': 'Alex: <script>hello</script>'}
    for sections in (['minutes'], ['transcript'], ['minutes', 'transcript']):
        assert post(create_link='1', **dict.fromkeys(sections, '1')) == 303
        page = owner.get(manage, **secure)
        token = re.search(rb'https://localhost/speakr/text-shares/open#([^"]+)', page.data)[1].decode()
        assert read(token).json == {k: expected[k] for k in sections}
        assert 'no-store' in read(token).headers['Cache-Control']
        assert read(token[:-1] + ('a' if token[-1] != 'a' else 'b')).status_code == 404
        key = token.split('.')[0]
        assert read(key).status_code == 404
        with app.app_context():
            link = db.session.get(PublicTextLink, key)
            assert timedelta(days=6, hours=23) < link.expires_at - datetime.utcnow() <= timedelta(days=7)
        if len(sections) == 1:
            assert post(revoke_link=key) == 303
            assert read(token).status_code == 404
    with app.app_context():
        user = db.session.get(User, users[0][0])
        user.can_share_publicly = False
        db.session.commit()
        assert read(token).status_code == 404
        assert post(create_link='1', minutes='1') == 403
        user.can_share_publicly = True
        rec = db.session.get(Recording, rid)
        rec.user_id = users[1][0]
        db.session.commit()
        assert read(token).status_code == 404
        rec.user_id = users[0][0]
        rec.summary = 'edited'
        db.session.commit()
        assert read(token).json['minutes'] == 'edited'
        db.session.get(PublicTextLink, key).expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        assert read(token).status_code == 404
        db.session.delete(db.session.get(PublicTextLink, key))
        db.session.commit()


def test_public_link_audio(accounts, monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from src.api import text_shares
    from src.database import db
    from src.models import Recording, User
    from src.models.sharing import PublicTextLink, PublicLinkAudio

    app, rid, users = accounts
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_TEXT_LINKS', True)
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_LINK_AUDIO', False)
    with app.app_context():
        db.session.get(Recording, rid).mime_type = 'audio/wav'
        db.session.commit()
    audio = tmp_path / 'private.wav'
    audio.write_bytes(b'0123456789')
    delivery = SimpleNamespace(mode='local_file', local_path=str(audio))
    monkeypatch.setattr(text_shares, 'get_storage_service', lambda: SimpleNamespace(
        get_audio_delivery=lambda *args, **kwargs: delivery))
    owner, guest = app.test_client(), app.test_client()
    with owner.session_transaction() as sess:
        sess['_user_id'] = users[0][1]
        sess['_fresh'] = True
    root = 'https://localhost/'
    manage = f'/text-shares/manage/{rid}'
    page = owner.get(manage, base_url=root)
    csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
    assert b'Include audio' not in page.data

    def post(**data):
        return owner.post(manage, data=dict(csrf_token=csrf, **data),
                          headers={'Referer': root}, base_url=root).status_code

    def latest():
        page = owner.get(manage, base_url=root)
        return re.search(rb'/text-shares/open#([^"]+)', page.data)[1].decode()

    def read(token):
        return guest.get('/text-shares/content', headers={'X-Speakr-Text-Link': token}, base_url=root)

    data = dict(create_link='1', minutes='1', transcript='1')
    assert post(**data, audio='1') == 400
    assert post(**data) == 303
    original = latest()
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_LINK_AUDIO', True)
    page = owner.get(manage, base_url=root)
    assert b'name="audio" value="1">' in page.data
    revision = re.search(rb'name="revision" value="([^"]+)"', page.data)[1].decode()
    assert post(**data, audio='1', revision='old') == 400
    assert post(**data, audio='1', revision=revision) == 303
    token = latest()
    key = token.split('.')[0]
    assert token != original
    assert set(read(original).json) == {'transcript', 'minutes'}
    result = read(token)
    assert set(result.json) == {'transcript', 'minutes', 'audio'}
    path = result.json['audio']
    assert key not in path and b'private' not in result.data
    cookie = result.headers['Set-Cookie']
    assert all(v in cookie for v in ('HttpOnly', 'Secure', 'SameSite=Strict', 'Path='+path))
    assert app.test_client().get(path, base_url=root).status_code == 404

    def play(**headers):
        return guest.get(path, base_url=root, headers=headers)

    assert play(**{'Sec-Fetch-Site': 'cross-site'}).status_code == 404
    part = play(Range='bytes=3-6')
    assert part.status_code == 206 and part.data == b'3456'
    assert 'no-store' in part.headers['Cache-Control']
    assert 'private.wav' not in part.headers.get('Content-Disposition', '')
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_LINK_AUDIO', False)
    assert play().status_code == 404 and 'audio' not in read(token).json
    monkeypatch.setitem(app.config, 'ENABLE_PUBLIC_LINK_AUDIO', True)
    with app.app_context():
        rec = db.session.get(Recording, rid)
        rec.audio_path = 'local://replacement.wav'
        db.session.commit()
        assert play().status_code == 404 and 'audio' not in read(token).json
        rec.audio_path = 'local://private.wav'
        user = db.session.get(User, users[0][0])
        user.can_share_publicly = False
        db.session.commit()
        assert play().status_code == 404
        user.can_share_publicly = True
        link = db.session.get(PublicTextLink, key)
        link.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        assert play().status_code == 404
        link.expires_at = datetime.utcnow() + timedelta(hours=1)
        db.session.commit()
    assert play().data == b'0123456789'
    assert post(revoke_link=key) == 303
    assert play().status_code == read(token).status_code == 404
    with app.app_context():
        assert db.session.get(PublicLinkAudio, key) is None
    assert post(revoke_link=original.split('.')[0]) == 303
