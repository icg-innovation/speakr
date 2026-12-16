"""SSO-only text views. They do not participate in recording_access."""
import hashlib
import json

from flask import Blueprint, abort, current_app, redirect, render_template, request, session, url_for
from flask_login import current_user
from sqlalchemy import case

from src.auth.sso import get_sso_config
from src.database import db
from src.models import Recording, User
from src.models.sharing import TextShare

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


@bp.before_request
def require_session():
    if not current_app.config.get('ENABLE_TEXT_SHARING'):
        abort(404)
    if not current_user.is_authenticated or not session.get('_user_id') or not identity(current_user):
        abort(403)


@bp.after_request
def protect(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = (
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


@bp.route('/manage/<int:rid>', methods=['GET', 'POST'])
def manage(rid):
    recording = db.session.query(Recording.id, Recording.title, Recording.created_at).filter_by(
        id=rid, user_id=current_user.id).first_or_404()
    grants = TextShare.query.filter_by(recording_id=rid, owner_id=current_user.id)
    error = None
    if request.method == 'POST':
        if 'revoke' in request.form:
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
    return render_template('text-shares.html', page='manage', recording=recording, entries=entries,
                           error=error), 400 if error else 200
