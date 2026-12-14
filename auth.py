import hmac
import json
import re
import secrets
from datetime import timedelta
from functools import wraps
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash
from webauthn import (
    generate_authentication_options, generate_registration_options, options_to_json,
    verify_authentication_response, verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorAttachment, AuthenticatorSelectionCriteria, AuthenticatorTransport,
    PublicKeyCredentialDescriptor, ResidentKeyRequirement, UserVerificationRequirement,
)

from models import AUDIT_ACTOR, ChangeLog, RecoveryCode, UserAccount, WebAuthnCredential, db, utcnow


auth = Blueprint('auth', __name__)
_DUMMY_PASSWORD_HASH = generate_password_hash('invalid-password-placeholder-for-timing')
_PASSWORD_STAGE_ENDPOINTS = {
    'auth.second_factor', 'auth.recovery', 'auth.webauthn_options', 'auth.webauthn_verify',
    'auth.register_options', 'auth.register_verify', 'auth.continue_setup',
}


def current_user():
    user_id = session.get('user_id')
    if not user_id:
        return None
    user = db.session.get(UserAccount, user_id)
    return user if user and user.is_active else None


def generate_csrf_token():
    token = session.get('csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['csrf_token'] = token
    return token


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if current_app.config.get('AUTH_ENABLED', True) and (
            user is None or session.get('auth_level') != 'full'
        ):
            return redirect(url_for('auth.login', next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def holder_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or user.role != 'holder':
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _record_auth_event(user, action, summary):
    db.session.add(ChangeLog(
        table_name='auth', record_id=user.id if user else 0, action=action,
        field='Authentication', new_value=action, summary=summary,
        actor=user.display_name if user else 'system',
    ))


def _safe_next(value):
    if not value or not value.startswith('/') or value.startswith('//') or '\\' in value:
        return url_for('dashboard')
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return url_for('dashboard')
    return value


def _set_password_session(user, next_url=None, initial_enrollment=False):
    session.clear()
    session.permanent = True
    session['user_id'] = user.id
    session['auth_level'] = 'password'
    if next_url:
        session['next_url'] = _safe_next(next_url)
    if initial_enrollment:
        session['initial_enrollment'] = True


def _password_session(user, next_url=None, initial_enrollment=False):
    _set_password_session(user, next_url, initial_enrollment)
    return redirect('/login/second-factor')


def _render_recovery_codes(codes, *, continue_setup=False, display_name='', username=''):
    response = make_response(render_template(
        'recovery_codes.html', recovery_codes=codes,
        continue_setup=continue_setup, display_name=display_name, username=username,
    ))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    return response


def issue_recovery_codes(user, count=10):
    now = utcnow()
    db.session.execute(
        update(RecoveryCode).where(
            RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None),
        ).values(used_at=now, updated_at=now).execution_options(synchronize_session=False)
    )
    codes = []
    for _ in range(max(1, int(count))):
        raw_code = secrets.token_hex(16).upper()
        code = '-'.join(raw_code[index:index + 4] for index in range(0, len(raw_code), 4))
        codes.append(code)
        db.session.add(RecoveryCode(
            user_id=user.id, code_hash=generate_password_hash(raw_code),
        ))
    return codes


@auth.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('auth_level') == 'full' and current_user():
        return redirect(url_for('dashboard'))

    next_url = request.values.get('next') or session.get('next_url')
    error = ''
    if request.method == 'POST':
        username = str(request.form.get('username', '') or '').strip().casefold()
        password = str(request.form.get('password', '') or '')
        user = UserAccount.query.filter_by(username=username).first() if username else None
        password_matches = check_password_hash(user.password_hash if user else _DUMMY_PASSWORD_HASH, password)
        now = utcnow()

        if user and user.locked_until and user.locked_until > now:
            _record_auth_event(user, 'locked_attempt', 'Login refused while account is locked')
            db.session.commit()
            error = 'Login unavailable; check your credentials or try again later.'
        elif user and user.locked_until:
            user.locked_until = None
            user.failed_attempts = 0

        if not error and (not user or not user.is_active or not password_matches):
            if user:
                user.failed_attempts += 1
                _record_auth_event(user, 'login_failure', 'Password login failed')
                max_attempts = max(1, int(current_app.config['LOGIN_MAX_ATTEMPTS']))
                if user.failed_attempts >= max_attempts:
                    lockout_minutes = max(1, int(current_app.config['LOGIN_LOCKOUT_MINUTES']))
                    user.locked_until = now + timedelta(minutes=lockout_minutes)
                    _record_auth_event(user, 'lockout', 'Account locked after consecutive password failures')
            else:
                _record_auth_event(None, 'login_failure', 'Password login failed for unknown account')
            db.session.commit()
            error = 'Login unavailable; check your credentials or try again later.'
        elif not error and user:
            user.failed_attempts = 0
            user.locked_until = None
            user.last_login_at = now
            _record_auth_event(user, 'login_success', 'Password factor accepted')
            db.session.commit()
            return _password_session(user, next_url)

    return render_template('login.html', error=error, next_url=next_url or '')


@auth.route('/setup', methods=['GET', 'POST'])
def setup():
    if UserAccount.query.first() is not None:
        abort(404)

    error = ''
    if request.method == 'POST':
        username = str(request.form.get('username', '') or '').strip().casefold()
        display_name = str(request.form.get('display_name', '') or '').strip()
        password = str(request.form.get('password', '') or '')
        password_confirm = str(request.form.get('password_confirm', '') or '')

        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{2,79}', username):
            error = 'Use a username with 3–80 letters, numbers, dots, underscores, or hyphens.'
        elif not display_name or len(display_name) > 120:
            error = 'Enter a display name up to 120 characters.'
        elif len(password) < 12:
            error = 'Choose a password with at least 12 characters.'
        elif len(password) > 1024:
            error = 'Password must be 1024 characters or fewer.'
        elif password != password_confirm:
            error = 'The password confirmation does not match.'
        else:
            user = UserAccount(
                username=username, display_name=display_name,
                password_hash=generate_password_hash(password), role='holder',
            )
            db.session.add(user)
            try:
                db.session.flush()
                codes = issue_recovery_codes(user)
                _record_auth_event(user, 'setup', 'Holder account created during first-run setup')
                _record_auth_event(user, 'codes_issued', 'Initial recovery codes generated')
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                error = 'Setup has already been completed or that username is unavailable.'
            else:
                _set_password_session(user, initial_enrollment=True)
                session['setup_recovery_ack'] = True
                return _render_recovery_codes(
                    codes, continue_setup=True, display_name=display_name, username=username,
                )

    return render_template('setup.html', error=error)


@auth.route('/setup/continue', methods=['POST'])
def continue_setup():
    user = _password_user()
    if not session.pop('setup_recovery_ack', False) or not session.get('initial_enrollment'):
        abort(404)
    return redirect('/login/second-factor')


@auth.route('/logout', methods=['POST'])
def logout():
    user = current_user()
    if user:
        _record_auth_event(user, 'logout', 'User logged out')
        db.session.commit()
    session.clear()
    return redirect(url_for('auth.login'))


def _password_user():
    user = current_user()
    if not user or session.get('auth_level') != 'password':
        abort(401)
    return user


def _rp_id():
    return current_app.config['WEBAUTHN_RP_ID']


def _expected_origins():
    configured = current_app.config['WEBAUTHN_ORIGINS']
    origins = configured if isinstance(configured, (list, tuple)) else str(configured).split(',')
    result = [origin.strip().rstrip('/') for origin in origins if origin.strip()]
    if not result:
        raise ValueError('At least one WebAuthn origin must be configured.')
    return result


def _credentials_for_user(user, rp_id=None):
    query = WebAuthnCredential.query.filter_by(user_id=user.id)
    if rp_id is not None:
        query = query.filter_by(rp_id=rp_id)
    return query.order_by(WebAuthnCredential.id).all()


def _credential_descriptors(credentials):
    descriptors = []
    for credential in credentials:
        try:
            credential_id = base64url_to_bytes(credential.credential_id)
        except (TypeError, ValueError):
            continue
        transports = []
        try:
            for value in json.loads(credential.transports or '[]'):
                try:
                    transports.append(AuthenticatorTransport(value))
                except ValueError:
                    continue
        except (TypeError, json.JSONDecodeError):
            pass
        descriptors.append(PublicKeyCredentialDescriptor(id=credential_id, transports=transports or None))
    return descriptors


def _save_challenge(options, ceremony):
    session['webauthn_challenge'] = bytes_to_base64url(options.challenge)
    session['webauthn_ceremony'] = ceremony
    session['webauthn_expires_at'] = (utcnow() + timedelta(minutes=5)).timestamp()


def _take_challenge(ceremony):
    challenge = session.pop('webauthn_challenge', None)
    stored_ceremony = session.pop('webauthn_ceremony', None)
    expires_at = session.pop('webauthn_expires_at', 0)
    if not challenge or stored_ceremony != ceremony or utcnow().timestamp() > expires_at:
        raise ValueError('The WebAuthn challenge is missing, expired, or already used.')
    return base64url_to_bytes(challenge)


def _json_error(message, status=400):
    return jsonify(error=message), status


def _registration_allowed(user):
    if session.get('auth_level') == 'full':
        return True
    return bool(
        session.get('auth_level') == 'password'
        and session.get('initial_enrollment')
        and not WebAuthnCredential.query.filter_by(user_id=user.id).first()
    )


def _finish_full_session(user):
    next_url = session.get('next_url')
    session.clear()
    session.permanent = True
    session['user_id'] = user.id
    session['auth_level'] = 'full'
    session['auth_at'] = utcnow().isoformat()
    return _safe_next(next_url)


@auth.route('/login/second-factor')
def second_factor():
    user = _password_user()
    credentials = _credentials_for_user(user)
    valid_credentials = [credential for credential in credentials if credential.rp_id == _rp_id()]
    return render_template(
        'login_second_factor.html', initial_enrollment=bool(session.get('initial_enrollment')),
        has_valid_credentials=bool(valid_credentials), stale_credentials=bool(credentials and not valid_credentials),
        has_stale_credentials=any(credential.rp_id != _rp_id() for credential in credentials),
    )


@auth.route('/login/recovery', methods=['GET', 'POST'])
def recovery():
    user = _password_user()
    error = ''
    if request.method == 'POST':
        raw_code = str(request.form.get('code', '') or '').strip().upper()
        normalized_code = re.sub(r'[\s-]', '', raw_code)
        matched = None
        if re.fullmatch(r'[0-9A-F]{32}', normalized_code):
            unused_codes = RecoveryCode.query.filter_by(user_id=user.id, used_at=None).all()
            for candidate in unused_codes:
                if check_password_hash(candidate.code_hash, normalized_code):
                    matched = candidate

        if matched:
            now = utcnow()
            claim = db.session.execute(
                update(RecoveryCode).where(
                    RecoveryCode.id == matched.id, RecoveryCode.used_at.is_(None),
                ).values(used_at=now, updated_at=now).execution_options(synchronize_session=False)
            )
            if claim.rowcount == 1:
                user.failed_attempts = 0
                user.locked_until = None
                user.last_login_at = now
                _record_auth_event(user, 'recovery_success', 'Single-use recovery code accepted')
                db.session.commit()
                return redirect(_finish_full_session(user))
            db.session.rollback()

        _record_auth_event(user, 'recovery_failure', 'Recovery code was invalid or already used')
        db.session.commit()
        error = 'That recovery code is invalid or has already been used.'
    return render_template('login_recovery.html', error=error)


@auth.route('/login/webauthn/options', methods=['POST'])
def webauthn_options():
    user = _password_user()
    credentials = _credentials_for_user(user, _rp_id())
    if not credentials:
        return _json_error('No security key is enrolled for this domain. Use a recovery code to sign in and enrol a key.', 409)
    try:
        options = generate_authentication_options(
            rp_id=_rp_id(), allow_credentials=_credential_descriptors(credentials),
            user_verification=UserVerificationRequirement.REQUIRED,
        )
    except Exception:
        current_app.logger.exception('Could not generate WebAuthn authentication options')
        return _json_error('Could not start security-key verification.', 500)
    _save_challenge(options, 'authentication')
    return current_app.response_class(options_to_json(options), mimetype='application/json')


@auth.route('/login/webauthn/verify', methods=['POST'])
def webauthn_verify():
    user = _password_user()
    payload = request.get_json(silent=True) or {}
    try:
        expected_challenge = _take_challenge('authentication')
        credential_id = str(payload.get('rawId') or payload.get('id') or '')
        credential = WebAuthnCredential.query.filter_by(
            user_id=user.id, credential_id=credential_id, rp_id=_rp_id(),
        ).first()
        if not credential:
            raise ValueError('The security key is not enrolled for this account and domain.')
        verified = verify_authentication_response(
            credential=payload, expected_challenge=expected_challenge,
            expected_rp_id=_rp_id(), expected_origin=_expected_origins(),
            credential_public_key=base64url_to_bytes(credential.public_key),
            credential_current_sign_count=0, require_user_verification=True,
        )
        if not verified.user_verified:
            raise ValueError('The authenticator did not verify the user.')
    except Exception:
        current_app.logger.info('WebAuthn authentication failed for user %s', user.id, exc_info=True)
        _record_auth_event(user, 'webauthn_failure', 'WebAuthn second factor failed')
        db.session.commit()
        return _json_error('Security-key verification failed. Try again or use a recovery code.', 400)

    now = utcnow()
    if verified.new_sign_count > credential.sign_count:
        credential.sign_count = verified.new_sign_count
    else:
        _record_auth_event(
            user, 'counter_warning',
            f'Security-key counter did not increase ({credential.sign_count} → {verified.new_sign_count})',
        )
    credential.last_used_at = now
    user.failed_attempts = 0
    user.locked_until = None
    user.last_login_at = now
    _record_auth_event(user, 'webauthn_success', 'WebAuthn second factor accepted')
    db.session.commit()
    redirect_url = _finish_full_session(user)
    return jsonify(redirect=redirect_url)


@auth.route('/account/webauthn/register/options', methods=['POST'])
def register_options():
    user = current_user()
    if not user or not _registration_allowed(user):
        abort(403)

    payload = request.get_json(silent=True) or {}
    label = str(payload.get('label', '') or '').strip()[:120] or 'Security key'
    credentials = _credentials_for_user(user)
    try:
        options = generate_registration_options(
            rp_id=_rp_id(), rp_name=current_app.config['WEBAUTHN_RP_NAME'],
            user_id=str(user.id).encode('utf-8'), user_name=user.username,
            user_display_name=user.display_name,
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.CROSS_PLATFORM,
                resident_key=ResidentKeyRequirement.DISCOURAGED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=_credential_descriptors(credentials),
        )
    except Exception:
        current_app.logger.exception('Could not generate WebAuthn registration options')
        return _json_error('Could not start security-key registration.', 500)

    session['registration_label'] = label
    _save_challenge(options, 'registration')
    return current_app.response_class(options_to_json(options), mimetype='application/json')


@auth.route('/account/webauthn/register/verify', methods=['POST'])
def register_verify():
    user = current_user()
    if not user or not _registration_allowed(user):
        abort(403)
    payload = request.get_json(silent=True) or {}
    try:
        expected_challenge = _take_challenge('registration')
        verified = verify_registration_response(
            credential=payload, expected_challenge=expected_challenge,
            expected_rp_id=_rp_id(), expected_origin=_expected_origins(),
            require_user_verification=True,
        )
        if not verified.user_verified:
            raise ValueError('The authenticator did not verify the user.')
        credential_id = bytes_to_base64url(verified.credential_id)
        if WebAuthnCredential.query.filter_by(credential_id=credential_id).first():
            raise ValueError('This security key is already enrolled.')
        response_data = payload.get('response') or {}
        transports = response_data.get('transports') or []
        valid_transports = [value for value in transports if value in {item.value for item in AuthenticatorTransport}]
        credential = WebAuthnCredential(
            user_id=user.id, credential_id=credential_id,
            public_key=bytes_to_base64url(verified.credential_public_key),
            sign_count=verified.sign_count, transports=json.dumps(valid_transports),
            rp_id=_rp_id(), label=session.pop('registration_label', 'Security key'),
        )
        db.session.add(credential)
        db.session.flush()
        _record_auth_event(user, 'key_enrolled', f'Security key enrolled: {credential.label}')
        initial_enrollment = bool(session.get('initial_enrollment'))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _json_error('This security key is already enrolled.', 409)
    except Exception:
        db.session.rollback()
        current_app.logger.info('WebAuthn registration failed for user %s', user.id, exc_info=True)
        _record_auth_event(user, 'registration_failure', 'WebAuthn security-key registration failed')
        db.session.commit()
        return _json_error('Security-key registration failed. Check the key and try again.', 400)

    if initial_enrollment:
        redirect_url = _finish_full_session(user)
    else:
        redirect_url = url_for('auth.account')
    return jsonify(redirect=redirect_url)


@auth.route('/account')
@login_required
def account():
    user = current_user()
    recovery_codes_remaining = RecoveryCode.query.filter_by(user_id=user.id, used_at=None).count()
    delegates = UserAccount.query.filter_by(role='authorized').order_by(UserAccount.username).all()
    return render_template(
        'account.html', credentials=_credentials_for_user(user), rp_id=_rp_id(),
        recovery_codes_remaining=recovery_codes_remaining,
        delegates=delegates if user.role == 'holder' else [],
    )


@auth.route('/account/users', methods=['POST'])
@login_required
@holder_required
def create_delegate():
    holder = current_user()
    username = str(request.form.get('username', '') or '').strip().casefold()
    display_name = str(request.form.get('display_name', '') or '').strip()
    password = str(request.form.get('password', '') or '')
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{2,79}', username):
        flash('Use a username with 3–80 letters, numbers, dots, underscores, or hyphens.', 'error')
        return redirect(url_for('auth.account'))
    if not display_name or len(display_name) > 120:
        flash('Enter a display name up to 120 characters.', 'error')
        return redirect(url_for('auth.account'))
    if len(password) < 12 or len(password) > 1024:
        flash('Choose a password between 12 and 1024 characters.', 'error')
        return redirect(url_for('auth.account'))

    delegate = UserAccount(
        username=username, display_name=display_name,
        password_hash=generate_password_hash(password), role='authorized',
    )
    db.session.add(delegate)
    try:
        db.session.flush()
        codes = issue_recovery_codes(delegate)
        _record_auth_event(holder, 'delegate_created', f'Authorized account created: {username}')
        _record_auth_event(delegate, 'codes_issued', 'Initial recovery codes generated by holder')
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('That username is already in use.', 'error')
        return redirect(url_for('auth.account'))
    return _render_recovery_codes(codes, display_name=display_name, username=username)


@auth.route('/account/users/<int:user_id>/deactivate', methods=['POST'])
@login_required
@holder_required
def deactivate_delegate(user_id):
    holder = current_user()
    delegate = UserAccount.query.filter_by(id=user_id, role='authorized').first_or_404()
    if delegate.is_active:
        delegate.is_active = False
        _record_auth_event(holder, 'delegate_off', f'Authorized account deactivated: {delegate.username}')
        db.session.commit()
    flash('Authorized account deactivated.', 'success')
    return redirect(url_for('auth.account'))


@auth.route('/account/users/<int:user_id>/delete', methods=['POST'])
@login_required
@holder_required
def delete_delegate(user_id):
    holder = current_user()
    delegate = UserAccount.query.filter_by(id=user_id, role='authorized').first_or_404()
    for credential in WebAuthnCredential.query.filter_by(user_id=delegate.id).all():
        db.session.delete(credential)
    for recovery_code in RecoveryCode.query.filter_by(user_id=delegate.id).all():
        db.session.delete(recovery_code)
    _record_auth_event(holder, 'delegate_deleted', f'Authorized account deleted: {delegate.username}')
    db.session.delete(delegate)
    db.session.commit()
    flash('Authorized account deleted.', 'success')
    return redirect(url_for('auth.account'))


@auth.route('/account/recovery-codes/regenerate', methods=['POST'])
@login_required
def regenerate_recovery_codes():
    user = current_user()
    codes = issue_recovery_codes(user)
    _record_auth_event(user, 'codes_issued', 'Recovery codes regenerated')
    db.session.commit()
    return _render_recovery_codes(codes, display_name=user.display_name, username=user.username)


@auth.route('/account/webauthn/<int:credential_id>/remove', methods=['POST'])
@login_required
def remove_credential(credential_id):
    user = current_user()
    credential = WebAuthnCredential.query.filter_by(id=credential_id, user_id=user.id).first_or_404()
    if (
        WebAuthnCredential.query.filter_by(user_id=user.id).count() <= 1
        and RecoveryCode.query.filter_by(user_id=user.id, used_at=None).count() == 0
    ):
        flash('Enrol another security key or generate recovery codes before removing the last key.', 'error')
        return redirect(url_for('auth.account'))
    db.session.delete(credential)
    _record_auth_event(user, 'key_removed', f'Security key removed: {credential.label}')
    db.session.commit()
    flash('Security key removed.', 'success')
    return redirect(url_for('auth.account'))


def register_auth(app):
    app.register_blueprint(auth)

    @app.before_request
    def set_audit_actor():
        user = current_user()
        g.audit_actor_token = AUDIT_ACTOR.set(user.display_name if user else 'system')

    @app.before_request
    def require_authentication():
        if not current_app.config.get('AUTH_ENABLED', True):
            return None
        if request.endpoint == 'static':
            return None
        if request.endpoint == 'auth.setup':
            if UserAccount.query.first() is not None:
                abort(404)
            return None
        if UserAccount.query.first() is None:
            return redirect(url_for('auth.setup'))
        if request.endpoint in {'auth.login', 'auth.logout'}:
            return None

        user = current_user()
        if user and session.get('auth_level') == 'full':
            return None
        if user and session.get('auth_level') == 'password':
            if request.endpoint in _PASSWORD_STAGE_ENDPOINTS or request.path == '/login/second-factor':
                return None
            return redirect('/login/second-factor')

        csrf_token = session.get('csrf_token')
        session.clear()
        if csrf_token:
            session['csrf_token'] = csrf_token
        return redirect(url_for('auth.login', next=request.full_path))

    @app.teardown_request
    def reset_audit_actor(exception=None):
        token = g.pop('audit_actor_token', None)
        if token is not None:
            AUDIT_ACTOR.reset(token)

    @app.before_request
    def protect_csrf():
        if not current_app.config.get('AUTH_ENABLED', True) or request.method != 'POST':
            return None
        expected = session.get('csrf_token', '')
        provided = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token', '')
        if not expected or not provided or not hmac.compare_digest(str(expected), str(provided)):
            abort(400)
        return None

    @app.context_processor
    def inject_auth_context():
        return {'auth_user': current_user(), 'csrf_token': generate_csrf_token}