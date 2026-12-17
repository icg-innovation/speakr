"""Account grants and optional public links to selected text. They do not participate in recording_access."""
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user
from itsdangerous import Signer
from sqlalchemy import case

from src.auth.sso import get_sso_config
from src.database import db
from src.models import Recording, User
from src.models.sharing import PublicTextLink, TextShare

bp = Blueprint('text_shares', __name__, url_prefix='/text-shares')


def identity(user):
    """Tie grants to a verified identity even across address changes or account relinking."""
    cfg = get_sso_config()
    if not (cfg['enabled'] and cfg['require_verified_email'] and cfg['disable_password_login']
            and user and user.sso_provider == cfg['provider_name'] and user.sso_subject):
        return None
    address = (user.email or '').strip().lower()
    domains = {part.strip().lower() for part in (cfg['allowed_domains'] or '').split(',')}
    local, _, domain = address.partition('@')
    if not local or not domain or domain not in domains:
        return None
    return hashlib.sha256(json.dumps([user.sso_provider, user.sso_subject, address]).encode()).hexdigest()


def public_links_enabled():
    return current_app.config.get('ENABLE_PUBLIC_TEXT_LINKS') and request.is_secure


@bp.before_request
def require_session():
    if not current_app.config.get('ENABLE_TEXT_SHARING'):
        abort(404)
    g.text_nonce = secrets.token_urlsafe(24)
    if request.endpoint in ('text_shares.open_link', 'text_shares.read_link'):
        if not public_links_enabled():
            abort(404)
        return
    if not current_user.is_authenticated or not session.get('_user_id') or not identity(current_user):
        abort(403)


@bp.after_request
def protect(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response.headers['Referrer-Policy'] = 'same-origin'
    nonce = getattr(g, 'text_nonce', '')
    response.headers['Content-Security-Policy'] = (
        f"script-src 'nonce-{nonce}'; connect-src 'self'; "
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    return response


def transcript_text(value):
    if not value:
        return ''
    try:
        segments = json.loads(value)
    except ValueError:
        return value
    if isinstance(segments, str):
        return segments
    if not isinstance(segments, list):
        return ''
    return '\n\n'.join(
        ((s.get('speaker') or '') + ': ' if s.get('speaker') else '') + s['sentence']
        for s in segments if isinstance(s, dict) and isinstance(s.get('sentence'), str)
        and isinstance(s.get('speaker') or '', str))


def received():
    return db.session.query(TextShare, Recording.created_at, User).join(
        Recording, Recording.id == TextShare.recording_id).join(User, User.id == TextShare.owner_id).filter(
        Recording.user_id == TextShare.owner_id, TextShare.recipient_id == current_user.id,
        TextShare.recipient_key == identity(current_user))


@bp.get('/')
def inbox():
    entries = [(share, date, owner.email) for share, date, owner in received().order_by(Recording.created_at.desc())
               if identity(owner) == share.owner_key]
    return render_template('text-shares.html', page='inbox', entries=entries)


@bp.get('/view/<int:rid>')
def view(rid):
    row = received().filter(TextShare.recording_id == rid).add_columns(
        case((TextShare.transcript, Recording.transcription)),
        case((TextShare.minutes, Recording.summary))).one_or_none()
    if not row or identity(row[2]) != row[0].owner_key:
        abort(404)
    share, date, owner, transcript, minutes = row
    return render_template('text-shares.html', page='view', date=date, email=owner.email,
                           share=share, transcript=transcript_text(transcript), minutes=minutes)


def link_signer():
    # A database key alone cannot be used as a public link.
    return Signer(current_app.secret_key, salt='speakr.public-text.v1', digest_method=hashlib.sha256)


@bp.get('/open')
def open_link():
    # The browser receives the credential in the fragment. Keep it out of
    # access logs, redirects, query parameters and link preview requests.
    return render_template('text-shares.html', page='public')


@bp.get('/content')
def read_link():
    token = request.headers.get('X-Speakr-Text-Link', '')
    if not re.fullmatch(r'[a-f0-9]{32}\.[A-Za-z0-9_-]{43}', token):
        abort(404)
    key = token.split('.')[0]
    if not secrets.compare_digest(link_signer().sign(key), token.encode('ascii')):
        abort(404)
    row = db.session.query(PublicTextLink, User,
                           case((PublicTextLink.transcript, Recording.transcription)),
                           case((PublicTextLink.minutes, Recording.summary))).join(
        Recording, Recording.id == PublicTextLink.recording_id).join(
        User, User.id == PublicTextLink.owner_id).filter(
        PublicTextLink.id == key, PublicTextLink.expires_at > datetime.utcnow(),
        Recording.user_id == PublicTextLink.owner_id, User.can_share_publicly.is_(True)).one_or_none()
    if not row or identity(row[1]) != row[0].owner_key:
        abort(404)
    link, _, transcript, minutes = row
    content = {}
    if link.transcript:
        content['transcript'] = transcript_text(transcript)
    if link.minutes:
        content['minutes'] = minutes or ''
    return jsonify(content)


@bp.route('/manage/<int:rid>', methods=['GET', 'POST'])
def manage(rid):
    recording = db.session.query(Recording.id, Recording.title, Recording.created_at).filter_by(
        id=rid, user_id=current_user.id).first_or_404()
    grants = TextShare.query.filter_by(recording_id=rid, owner_id=current_user.id)
    links = PublicTextLink.query.filter_by(recording_id=rid, owner_id=current_user.id)
    can_publish = public_links_enabled() and current_user.can_share_publicly
    error = None
    if request.method == 'POST':
        if 'revoke_link' in request.form:
            db.session.delete(links.filter_by(id=request.form['revoke_link']).first_or_404())
        elif 'create_link' in request.form:
            if not can_publish:
                abort(403)
            transcript = request.form.get('transcript') == '1'
            minutes = request.form.get('minutes') == '1'
            if not (transcript or minutes):
                error = 'Choose at least one section.'
            else:
                now = datetime.utcnow()
                links.filter(PublicTextLink.expires_at <= now).delete(synchronize_session=False)
                db.session.add(PublicTextLink(
                    recording_id=rid, owner_id=current_user.id, owner_key=identity(current_user),
                    transcript=transcript, minutes=minutes, expires_at=now + timedelta(days=7)))
        elif 'revoke' in request.form:
            grant = grants.filter_by(recipient_id=request.form.get('revoke', type=int)).first_or_404()
            db.session.delete(grant)
        else:
            address = request.form.get('email', '').strip().lower()
            recipient = User.find_by_email(address) if len(address) <= 254 else None
            transcript = request.form.get('transcript') == '1'
            minutes = request.form.get('minutes') == '1'
            if not identity(recipient) or recipient.id == current_user.id:
                error = 'Enter another member’s email. They must have signed in to Speakr first.'
            elif not (transcript or minutes):
                error = 'Choose at least one section.'
            else:
                grant = grants.filter_by(recipient_id=recipient.id).first() or TextShare(
                    recording_id=rid, owner_id=current_user.id, recipient_id=recipient.id)
                grant.owner_key, grant.recipient_key = identity(current_user), identity(recipient)
                grant.transcript, grant.minutes = transcript, minutes
                db.session.add(grant)
        if not error:
            db.session.commit()
            return redirect(url_for('.manage', rid=rid), code=303)
    entries = grants.add_columns(User.email).join(User, User.id == TextShare.recipient_id).all()
    active = []
    if public_links_enabled():
        for link in links.filter(PublicTextLink.expires_at > datetime.utcnow()).order_by(
                PublicTextLink.expires_at.desc()):
            address = None
            if can_publish and link.owner_key == identity(current_user):
                token = link_signer().sign(link.id).decode('ascii')
                address = url_for('.open_link', _external=True, _anchor=token)
            active.append((link, address))
    return render_template('text-shares.html', page='manage', recording=recording, entries=entries,
                           can_publish=can_publish, links=active, error=error), 400 if error else 200
