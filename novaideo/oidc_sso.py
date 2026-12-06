# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""Keycloak single sign-on for KuneAgi (OpenID Connect).

Members managed elsewhere — created by AlirPunkto, stored in the
cooperative's LDAP directory and federated by Keycloak — sign in to
KuneAgi through the standard OpenID Connect authorization-code flow
(with PKCE), and are auto-provisioned as Persons on first login
(mirroring, line for line, what ``ConfirmRegistration`` does for the
local registration path).

The plugin is inert unless configured. Add to the ``[app:main]``
section of the deployment ``.ini``::

    oidc_sso.issuer = https://keycloak.example.org/realms/myrealm
    oidc_sso.client_id = kuneagi
    oidc_sso.client_secret = ...
    # the claim both lists below are read from
    oidc_sso.required_claim = groups
    # who may sign in and READ (unset: every account of the realm)
    oidc_sso.required_values = communityMembersGroup
    # who may CONTRIBUTE (unset: everyone who signs in)
    oidc_sso.participant_values = cooperatorsGroup
    oidc_sso.denied_url = https://members.example.org/
    # optional:
    oidc_sso.button_title = Keycloak
    oidc_sso.scope = openid profile email
    oidc_sso.provision = true
    oidc_sso.require_verified_email = true
    oidc_sso.local_login = false
    oidc_sso.local_participation = false
    oidc_sso.recheck_after = 86400
    oidc_sso.verify_tls = true
    oidc_sso.timeout = 10

**Two levels.** Both lists (comma or space separated) are matched
against the values the ``required_claim`` of the account carries —
with AlirPunkto, the Keycloak group membership.

``required_values`` is the door: who may sign in at all, and read.
With AlirPunkto, ``communityMembersGroup`` — every active member.

``participant_values`` is the right to contribute. With AlirPunkto,
``cooperatorsGroup`` — the dynamic group of the Cooperators in good
standing (shares owned, yearly contribution valid, no sanction). An
account that signs in without it is a READER: it consults everything
a member may consult and can run none of the actions that write
(see ``novaideo.participation``, enforced where every action — web
form, AJAX call or GraphQL mutation — is validated).

Once ``participant_values`` is set the rule is the same for every
account: a local account never bound to the SSO is a reader too
(``local_participation = true`` lifts that during a transition);
site administrators are exempt.

Both levels are evaluated at EVERY SSO login and recorded on the
Person, so a change of status applies at once to all the sessions of
the account, cookie or API token. The right to contribute also
lapses when the last proof is older than ``recheck_after``; a page
load past that delay replays the SSO round trip (silently while the
Keycloak session lasts).

**The identity of record** is the OpenID Connect subject (``sub``),
stored on the Person and indexed on the site root. E-mail only serves
to adopt a pre-existing local account, once, and only when Keycloak
vouches for the address (``email_verified``).

Two anonymous routes are registered:

``/oidcsso/login``
    stores ``state``/``nonce``/PKCE verifier in the session and
    redirects to the Keycloak authorization endpoint (discovered
    through ``<issuer>/.well-known/openid-configuration``). This is
    the SSO entry URL to declare in AlirPunkto's application
    catalogue;

``/oidcsso/callback``
    the ``redirect_uri`` to declare in the Keycloak client — exchanges
    the code at the token endpoint, validates the ID token claims
    (``iss``, ``aud``, ``exp``, ``nonce``), cross-checks ``sub``
    against the UserInfo endpoint, applies the access gate, then
    finds the Person or provisions one, and logs it in exactly as the
    login form does.

Security notes. The ID token is received straight from the token
endpoint over server-validated TLS with client authentication, the
one flow where OpenID Connect Core (§3.1.3.7.6) allows the TLS channel
to stand in for a local signature check; its claims are still fully
validated and the ``sub`` is confirmed against UserInfo. The identity
claims of record are taken from UserInfo. Keycloak's
``preferred_username`` — the AlirPunkto pseudonym when Keycloak
federates the cooperative's LDAP — becomes the Person's pseudonym,
so members keep the same public name across applications.
"""
import base64
import datetime
import hashlib
import json
import re
import secrets
import time

import pytz
from BTrees.OOBTree import OOBTree

try:  # tolerate exotic deployments; the plugin then refuses to start
    import requests
except ImportError:  # pragma: no cover
    requests = None

from pyramid.events import ApplicationCreated, ContextFound
from pyramid.httpexceptions import HTTPForbidden, HTTPFound
from pyramid.security import forget, remember, NO_PERMISSION_REQUIRED
from pyramid.threadlocal import get_current_registry

from substanced.util import find_objectmap, find_service, get_oid
from substanced.event import LoggedIn

from dace.util import find_catalog, getSite, name_chooser
from dace.objectofcollaboration.principal.util import (
    grant_roles,
    has_role)

from novaideo import _, log, my_locale_negotiator
from novaideo.content.interface import IPerson
from novaideo.content.person import Person


SETTINGS_PREFIX = 'oidc_sso.'
SESSION_STATE = 'oidc_sso.state'
SESSION_NONCE = 'oidc_sso.nonce'
SESSION_CAME_FROM = 'oidc_sso.came_from'
SESSION_VERIFIER = 'oidc_sso.verifier'
SESSION_STARTED_AT = 'oidc_sso.started_at'
DISCOVERY_ATTR = '_oidc_sso_discovery'

#: A departure older than this is not resumed (seconds).
STATE_TTL = 600
#: Person attributes: the OpenID Connect subject the account is bound
#: to, and when the access gate last passed for it.
SUBJECT_ATTR = 'oidc_sso_sub'
CHECKED_ATTR = 'oidc_sso_checked_at'
#: Person attribute: did the last proof carry the right to contribute?
PARTICIPANT_ATTR = 'oidc_sso_participant'
#: Site-root attribute: ``sub`` -> oid of the Person.
SUBJECTS_ATTR = 'oidc_sso_subjects'
#: Open sessions are re-proved once a day unless configured otherwise.
DEFAULT_RECHECK = 86400


def get_settings(registry):
    """Return the plugin settings as a plain dict (empty if unset)."""
    settings = getattr(registry, 'settings', None) or {}
    result = {}
    for key, value in settings.items():
        if key.startswith(SETTINGS_PREFIX):
            result[key[len(SETTINGS_PREFIX):]] = value
    return result


def is_configured(registry):
    conf = get_settings(registry)
    return bool(conf.get('issuer') and conf.get('client_id')
                and conf.get('client_secret'))


def _bool(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() in ('true', 'yes', 'on', '1')


def _list(value):
    """A comma/space separated setting as a list of words."""
    return [word for word in re.split(r'[,\s]+', str(value or '')) if word]


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def safe_came_from(request, url):
    """``url`` when it stays on this site, else the site root.

    Accepted: an absolute URL whose scheme and authority are exactly
    the request's, or a local path (``/...``, never ``//...``).
    Backslashes and control characters disqualify the whole value.
    """
    root_url = request.resource_url(request.root)
    if not url or not isinstance(url, str):
        return root_url
    if '\\' in url or any(ord(char) < 32 for char in url):
        return root_url
    if url.startswith('/') and not url.startswith('//'):
        return url
    try:
        from urllib.parse import urlsplit
        target = urlsplit(url)
        home = urlsplit(request.application_url)
    except ValueError:
        return root_url
    if target.scheme in ('http', 'https') and \
       (target.scheme, target.netloc) == (home.scheme, home.netloc):
        return url
    return root_url


def _http_get_json(url, **kw):
    """GET a JSON document. Isolated for the tests to substitute."""
    response = requests.get(url, **kw)
    response.raise_for_status()
    return response.json()


def _http_post_json(url, data, **kw):
    """POST a form and read JSON back. Isolated for the tests."""
    response = requests.post(url, data=data, **kw)
    response.raise_for_status()
    return response.json()


def discover(registry):
    """Fetch and cache the issuer's OpenID Connect discovery document."""
    cached = getattr(registry, DISCOVERY_ATTR, None)
    if cached is not None:
        return cached
    conf = get_settings(registry)
    issuer = conf['issuer'].rstrip('/')
    url = issuer + '/.well-known/openid-configuration'
    document = _http_get_json(
        url,
        timeout=float(conf.get('timeout', 10)),
        verify=_bool(conf.get('verify_tls')))
    setattr(registry, DISCOVERY_ATTR, document)
    return document


def _login_url(request):
    return request.resource_url(request.root, '@@login')


def _callback_url(request):
    try:
        return request.route_url('oidc_sso_callback')
    except Exception:  # harness requests carry no route mapper
        return request.application_url.rstrip('/') + '/oidcsso/callback'


def login_button(request):
    """What the login page needs to offer SSO — or None when inert."""
    if not is_configured(request.registry):
        return None
    conf = get_settings(request.registry)
    try:
        url = request.route_url('oidc_sso_login')
    except Exception:
        url = request.application_url.rstrip('/') + '/oidcsso/login'
    return {'url': url,
            'title': conf.get('button_title', 'Keycloak')}


def _flash(request, message, queue):
    sdiapi = getattr(request, 'sdiapi', None)
    if sdiapi is not None:
        try:
            localizer = getattr(request, 'localizer', None)
            if localizer is not None:
                message = localizer.translate(message)
            sdiapi.flash(message, queue)
        except Exception:  # pragma: no cover
            pass


def _fail(request, message, headers=None):
    """Flash (when the toolbar is there) and return to the login page."""
    log.warning('oidc_sso: %s', message)
    _flash(request, message, 'danger')
    return HTTPFound(location=_login_url(request), headers=headers)


def begin_login(request):
    """Route ``oidc_sso_login``: send the browser to Keycloak."""
    if not is_configured(request.registry):
        return _fail(request, 'SSO is not configured')
    conf = get_settings(request.registry)
    document = discover(request.registry)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    # PKCE (RFC 7636, S256): the code is only redeemable by the
    # browser session that started the round trip
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode('ascii')).digest()
    ).rstrip(b'=').decode('ascii')
    request.session[SESSION_STATE] = state
    request.session[SESSION_NONCE] = nonce
    request.session[SESSION_VERIFIER] = verifier
    request.session[SESSION_STARTED_AT] = time.time()
    request.session[SESSION_CAME_FROM] = safe_came_from(
        request, request.params.get('came_from'))
    query = [
        ('response_type', 'code'),
        ('client_id', conf['client_id']),
        ('redirect_uri', _callback_url(request)),
        ('scope', conf.get('scope', 'openid profile email')),
        ('state', state),
        ('nonce', nonce),
        ('code_challenge', challenge),
        ('code_challenge_method', 'S256'),
    ]
    try:  # py3
        from urllib.parse import urlencode
    except ImportError:  # pragma: no cover
        from urllib import urlencode
    location = document['authorization_endpoint'] + '?' + urlencode(query)
    return HTTPFound(location=location)


def _decode_id_token(id_token):
    """Read the claims of a compact JWT (payload only, no signature).

    Acceptable here because the token comes straight from the token
    endpoint over verified TLS with client authentication (OpenID
    Connect Core §3.1.3.7.6); the claims themselves are then checked.
    """
    parts = id_token.split('.')
    if len(parts) != 3:
        raise ValueError('malformed ID token')
    payload = parts[1]
    padding = '=' * (-len(payload) % 4)
    decoded = base64.urlsafe_b64decode(payload + padding)
    return json.loads(decoded.decode('utf-8'))


def _validate_claims(claims, conf, nonce):
    issuer = conf['issuer'].rstrip('/')
    if str(claims.get('iss', '')).rstrip('/') != issuer:
        return 'issuer mismatch'
    audience = claims.get('aud')
    if isinstance(audience, (list, tuple)):
        if conf['client_id'] not in audience:
            return 'audience mismatch'
    elif audience != conf['client_id']:
        return 'audience mismatch'
    expires = claims.get('exp')
    if not expires or float(expires) < time.time() - 60:
        return 'expired ID token'
    if not nonce or claims.get('nonce') != nonce:
        return 'nonce mismatch'
    return None


def _exchange_code(request, code, verifier=None):
    """Trade the authorization code for tokens at the token endpoint."""
    conf = get_settings(request.registry)
    document = discover(request.registry)
    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': _callback_url(request),
        'client_id': conf['client_id'],
        'client_secret': conf['client_secret'],
    }
    if verifier:
        data['code_verifier'] = verifier
    return _http_post_json(
        document['token_endpoint'],
        data=data,
        timeout=float(conf.get('timeout', 10)),
        verify=_bool(conf.get('verify_tls')))


def _fetch_userinfo(request, access_token):
    conf = get_settings(request.registry)
    document = discover(request.registry)
    return _http_get_json(
        document['userinfo_endpoint'],
        headers={'Authorization': 'Bearer ' + access_token},
        timeout=float(conf.get('timeout', 10)),
        verify=_bool(conf.get('verify_tls')))


def _normal_email(value):
    return (value or '').strip().lower() if isinstance(value, str) else ''


def find_persons_by_email(email):
    """Every Person whose E-MAIL FIELD is this address, case ignored.

    The login form's ``identifier`` index is no use here: it is case
    sensitive and also holds the pseudonyms, so one member's pseudonym
    could answer for another member's address. The Persons are walked
    instead — only when a subject is met for the first time, or
    announces a new address.
    """
    email = _normal_email(email)
    if not email:
        return []
    object_provides_index = find_catalog('dace')['object_provides']
    query = object_provides_index.any([IPerson.__identifier__])
    return [person for person in query.execute().all()
            if _normal_email(getattr(person, 'email', None)) == email]


def find_person_by_email(email):
    """The one Person carrying this address — None when there is none
    or when several do."""
    persons = find_persons_by_email(email)
    return persons[0] if len(persons) == 1 else None


# ------------------------------------------------------------ access gate

def _claim_values(claims, path):
    """The values of a (possibly dotted) claim, as a list of strings.

    ``groups`` reads a top-level claim; ``realm_access.roles`` walks
    into Keycloak's nested role claims.
    """
    value = claims
    for part in str(path).split('.'):
        if not isinstance(value, dict):
            return []
        value = value.get(part)
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def access_gate(conf):
    """``(claim, values)`` of the door — values empty when it is open."""
    return (conf.get('required_claim') or 'groups',
            _list(conf.get('required_values')))


def participation_gate(conf):
    """``(claim, values)`` of the right to contribute — values empty
    when everyone who signs in contributes."""
    return (conf.get('required_claim') or 'groups',
            _list(conf.get('participant_values')))


def _carries(claims, claim, required):
    """Does the claim carry one of the required values?

    A Keycloak group claim may come as a full path (``/coop/name``):
    the last segment is compared as well as the whole value.
    """
    carried = set()
    for value in _claim_values(claims, claim):
        carried.add(value)
        carried.add(value.rstrip('/').rsplit('/', 1)[-1])
    return bool(carried.intersection(required))


def has_access(conf, claims):
    """May this account sign in (and read)?"""
    claim, required = access_gate(conf)
    return not required or _carries(claims, claim, required)


def may_contribute(conf, claims):
    """Do these claims carry the right to contribute?"""
    claim, required = participation_gate(conf)
    return not required or _carries(claims, claim, required)


def _translated(request, message):
    localizer = getattr(request, 'localizer', None)
    return localizer.translate(message) if localizer is not None \
        else str(message)


def _reader_notice(request, conf):
    """What a member signed in without the right to contribute reads."""
    text = _translated(request, _(
        'You are signed in as a reader: contributing here is reserved '
        'for the Cooperators of the cooperative.'))
    url = conf.get('denied_url')
    return text + ' ' + url if url else text


def _denied(request, conf):
    """The refusal an account outside the door reads."""
    text = _translated(request, _(
        'This site is reserved for the members of the cooperative. '
        'Your account is not, or no longer, among them.'))
    url = conf.get('denied_url')
    if url:
        text = text + ' ' + url
    return text


# ------------------------------------------------------- identity binding

def _subjects(root, create=False):
    subjects = getattr(root, SUBJECTS_ATTR, None)
    if subjects is None and create:
        subjects = OOBTree()
        setattr(root, SUBJECTS_ATTR, subjects)
    return subjects


def is_sso_account(person):
    return bool(getattr(person, SUBJECT_ATTR, None))


def find_person_by_subject(root, subject):
    """The Person bound to this OpenID Connect subject, or None."""
    subjects = _subjects(root)
    if not subject or subjects is None:
        return None
    oid = subjects.get(subject)
    if oid is None:
        return None
    person = find_objectmap(root).object_for(oid)
    if person is None or getattr(person, SUBJECT_ATTR, None) != subject:
        # the Person is gone, or was rebound: a stale entry
        del subjects[subject]
        return None
    return person


def bind_subject(root, person, subject):
    setattr(person, SUBJECT_ATTR, subject)
    _subjects(root, create=True)[subject] = get_oid(person)


def _resolve_person(request, conf, claims, email):
    """``(person, problem)`` for an account that passed the gate.

    The subject decides. E-mail is only used to adopt a pre-existing
    local account, once, and only when the provider vouches for the
    address: adopting on an unverified address would hand the account
    to whoever typed it at the provider.
    """
    root = getSite()
    subject = claims['sub']
    person = find_person_by_subject(root, subject)
    if person is not None:
        if email != _normal_email(getattr(person, 'email', None)):
            # the member changed address at the source: follow, unless
            # the new one already belongs to another account here
            if not find_persons_by_email(email):
                person.email = email
                person.reindex()
            else:
                log.warning('oidc_sso: address change not applied, the '
                            'new address belongs to another account')
        return person, None

    holders = find_persons_by_email(email)
    if len(holders) > 1:
        # nothing tells which one is this member: adopting either, or
        # provisioning one more, would be a guess
        return None, ('SSO address carried by several accounts here: '
                      'none is adopted, ask the site administrator')
    person = holders[0] if holders else None
    if person is not None:
        if is_sso_account(person):
            return None, 'SSO address already bound to another identity'
        if _bool(conf.get('require_verified_email')) and \
           claims.get('email_verified') is not True:
            return None, ('SSO address not verified by the provider: '
                          'the existing account is not adopted')
        bind_subject(root, person, subject)
        return person, None

    if not _bool(conf.get('provision')):
        return None, 'SSO account is not a member here'
    person = provision_person(request, claims)
    bind_subject(root, person, subject)
    return person, None


def local_login_allowed(request, person):
    """May this Person use the password form?

    An account bound to the SSO only comes in through it — otherwise a
    password reset by e-mail would walk around the access gate. Site
    administrators keep the form (no lock-out when Keycloak is down).
    """
    if not is_configured(request.registry) or not is_sso_account(person):
        return True
    if _bool(get_settings(request.registry).get('local_login'), False):
        return True
    return bool(has_role(user=person, role=('SiteAdmin',)))


def provision_person(request, claims):
    """Create the Person for a first SSO login.

    Mirrors ``ConfirmRegistration.start``: same container, same
    ``name_chooser`` naming (pseudonym first), same roles, same state.
    The local password is set to an unguessable random value — the
    account authenticates through Keycloak.
    """
    root = getSite()
    data = {
        'first_name': claims.get('given_name') or '',
        'last_name': claims.get('family_name') or '',
        'email': claims['email'],
        'pseudonym': claims.get('preferred_username') or '',
        'locale': claims.get('locale') or my_locale_negotiator(request),
    }
    person = Person(**data)
    # Person.password stores the *hash* (ConfirmRegistration pours an
    # already-encoded initial_password into it); hash through the
    # proper channel so the account has an unguessable local secret.
    person.set_password(secrets.token_urlsafe(32))
    principals = find_service(root, 'principals')
    name = data['pseudonym'] if data['pseudonym'] else \
        (data['first_name'] + ' ' + data['last_name']).strip()
    if not name:
        name = claims['email'].split('@', 1)[0]
    users = principals['users']
    name = name_chooser(users, name=name)
    users[name] = person
    grant_roles(person, roles=('Member',))
    grant_roles(person, (('Owner', person),))
    person.state.append('active')
    person.init_annotations()
    person.reindex()
    log.info('oidc_sso: provisioned member for a first SSO login')
    return person


def finish_login(request):
    """Route ``oidc_sso_callback``: validate, gate, find or provision,
    log in."""
    if not is_configured(request.registry):
        return _fail(request, 'SSO is not configured')
    conf = get_settings(request.registry)
    state = request.session.pop(SESSION_STATE, None)
    nonce = request.session.pop(SESSION_NONCE, None)
    verifier = request.session.pop(SESSION_VERIFIER, None)
    started_at = request.session.pop(SESSION_STARTED_AT, None)
    if request.params.get('error'):
        return _fail(request, 'SSO refused: '
                     + str(request.params.get('error')))
    if not state or not secrets.compare_digest(
            str(request.params.get('state') or ''), str(state)):
        return _fail(request, 'SSO state mismatch')
    if started_at is not None and \
       not 0 <= time.time() - float(started_at) <= STATE_TTL:
        return _fail(request, 'SSO round trip expired')
    code = request.params.get('code')
    if not code:
        return _fail(request, 'SSO code missing')
    try:
        tokens = _exchange_code(request, code, verifier=verifier)
        claims = _decode_id_token(tokens['id_token'])
    except Exception as error:
        return _fail(request, 'SSO token exchange failed: ' + str(error))
    problem = _validate_claims(claims, conf, nonce)
    if problem:
        return _fail(request, 'SSO ' + problem)
    try:
        userinfo = _fetch_userinfo(request, tokens.get('access_token', ''))
    except Exception as error:
        return _fail(request, 'SSO userinfo failed: ' + str(error))
    if not claims.get('sub') or userinfo.get('sub') != claims.get('sub'):
        return _fail(request, 'SSO subject mismatch')
    # Claims of record: UserInfo over the ID token, over what the
    # access token carries (Keycloak puts group and role claims in any
    # of the three, depending on the mapper's switches).
    merged = {}
    try:
        merged.update(_decode_id_token(tokens.get('access_token', '')))
    except Exception:
        pass  # an opaque access token carries nothing to read
    merged.update(claims)
    merged.update(userinfo)

    if not has_access(conf, merged):
        # refused at the door: the session of this browser is closed,
        # and the account, if there is one, stops contributing in
        # every other session at once
        known = find_person_by_subject(getSite(), merged['sub'])
        if known is not None:
            setattr(known, PARTICIPANT_ATTR, False)
        log.warning('oidc_sso: account outside the required %s',
                    access_gate(conf)[0])
        return _fail(request, _denied(request, conf),
                     headers=forget(request))

    email = (merged.get('email') or '').strip().lower()
    if not email:
        return _fail(request, 'SSO account has no e-mail address')
    merged['email'] = email
    person, problem = _resolve_person(request, conf, merged, email)
    if person is None:
        return _fail(request, problem)
    if not (has_role(user=person, role=('SiteAdmin',))
            or 'active' in getattr(person, 'state', [])):
        return _fail(
            request,
            _('Disabled account! Contact the site administrator '
              'to activate your account.'))
    now = datetime.datetime.now(tz=pytz.UTC)
    # the status of record, for every session of the account: a
    # Cooperator who is no longer one becomes a reader here, and the
    # other way round
    participant = may_contribute(conf, merged)
    setattr(person, PARTICIPANT_ATTR, participant)
    setattr(person, CHECKED_ATTR, now)
    person.last_connection = now
    if not participant:
        _flash(request, _reader_notice(request, conf), 'warning')
    came_from = safe_came_from(
        request, request.session.pop(SESSION_CAME_FROM, None))
    headers = remember(request, get_oid(person))
    request.registry.notify(
        LoggedIn(email, person, request.root, request))
    return HTTPFound(location=came_from, headers=headers)


# ------------------------------------------------- open sessions re-proved

def recheck_delay(registry):
    """Seconds a proof stays good (0: no limit). Only meaningful when
    one of the two levels is restricted."""
    conf = get_settings(registry)
    if not (access_gate(conf)[1] or participation_gate(conf)[1]):
        return 0
    return max(0, _int(conf.get('recheck_after'), DEFAULT_RECHECK))


def proof_age(person):
    """Seconds since the account last went through the SSO (None:
    never)."""
    checked = getattr(person, CHECKED_ATTR, None)
    if checked is None:
        return None
    return (datetime.datetime.now(tz=pytz.UTC) - checked).total_seconds()


def proof_expired(person, registry, factor=1):
    """Is the last proof of this SSO account older than ``factor``
    times the delay?"""
    delay = recheck_delay(registry)
    if not delay:
        return False
    age = proof_age(person)
    return age is None or age > factor * delay


def is_reader(person, registry=None):
    """Is this account limited to reading?

    THE rule of the right to contribute, shared by every path (web
    session, API token, local or SSO account). False for whoever is
    not a signed-in Person: an anonymous visitor keeps exactly what
    the site grants visitors.
    """
    if person is None or not IPerson.providedBy(person):
        return False
    if registry is None:
        registry = get_current_registry()
    if not is_configured(registry):
        return False
    conf = get_settings(registry)
    if not participation_gate(conf)[1]:
        return False
    if has_role(user=person, role=('SiteAdmin',)):
        return False
    if not is_sso_account(person):
        return not _bool(conf.get('local_participation'), False)
    if getattr(person, PARTICIPANT_ATTR, None) is not True:
        return True
    # the right is only as good as its last proof
    return proof_expired(person, registry)


def api_access_allowed(person, registry):
    """May this account still be served through its API token?

    A token is never re-proved by a browser round trip: once the last
    proof of an SSO account is twice too old the token stops working,
    as a browser session does, until the member signs in again.
    """
    if not is_configured(registry) or not is_sso_account(person):
        return True
    if has_role(user=person, role=('SiteAdmin',)):
        return True
    return not proof_expired(person, registry, factor=2)


def recheck_session(event):
    """``ContextFound`` subscriber: an SSO account whose last proof is
    too old goes through Keycloak again.

    The two levels are evaluated at login; without this, a session
    would outlive a change of status for as long as the browser stays
    open. A page load past the delay replays the SSO round trip
    (silent while the Keycloak session lasts). A form post or an AJAX
    call cannot be redirected: it is served as a reader's (the right
    to contribute lapsed with the proof, see ``is_reader``) until
    twice the delay, then refused.
    """
    request = event.request
    delay = recheck_delay(request.registry)
    if not delay:
        return
    route = getattr(request, 'matched_route', None)
    if route is not None and route.name in (
            'oidc_sso_login', 'oidc_sso_callback'):
        return
    person = getattr(request, 'user', None)
    if person is None or not is_sso_account(person):
        return
    if has_role(user=person, role=('SiteAdmin',)):
        return
    age = proof_age(person)
    if age is not None and age <= delay:
        return
    redirectable = request.method == 'GET' and not request.is_xhr
    if redirectable:
        try:
            location = request.route_url(
                'oidc_sso_login', _query={'came_from': request.url})
        except Exception:
            location = request.application_url.rstrip('/') \
                + '/oidcsso/login'
        raise HTTPFound(location=location, headers=forget(request))
    if age is None or age > 2 * delay:
        raise HTTPForbidden(headers=forget(request))


def _guard_actions(event):
    from novaideo.participation import guard_actions
    guard_actions()


def includeme(config):
    """Register the SSO routes — only when the plugin is configured."""
    # the right to contribute is checked where actions are validated;
    # installed in every case, it costs nothing while unconfigured
    config.add_subscriber(_guard_actions, ApplicationCreated)
    if not is_configured(config.registry):
        log.info('oidc_sso: not configured, plugin inert')
        return
    if requests is None:  # pragma: no cover
        log.error('oidc_sso: the requests library is missing')
        return
    config.add_route('oidc_sso_login', '/oidcsso/login')
    config.add_route('oidc_sso_callback', '/oidcsso/callback')
    config.add_view(
        begin_login, route_name='oidc_sso_login',
        permission=NO_PERMISSION_REQUIRED)
    config.add_view(
        finish_login, route_name='oidc_sso_callback',
        permission=NO_PERMISSION_REQUIRED)
    config.add_subscriber(recheck_session, ContextFound)
    conf = get_settings(config.registry)
    claim, required = access_gate(conf)
    participants = participation_gate(conf)[1]
    if required:
        log.info('oidc_sso: sign-in reserved to %s in %s',
                 ', '.join(required), claim)
    else:
        log.warning('oidc_sso: no oidc_sso.required_values — every '
                    'account of the realm may sign in')
    if participants:
        log.info('oidc_sso: contributing reserved to %s in %s, the '
                 'other accounts read; proofs good for %s s',
                 ', '.join(participants), claim,
                 recheck_delay(config.registry))
        if _bool(conf.get('local_participation'), False):
            log.warning('oidc_sso: local_participation is on — local '
                        'accounts contribute without any SSO proof')
    else:
        log.warning('oidc_sso: no oidc_sso.participant_values — '
                    'every account that signs in may contribute')
    if not _bool(conf.get('verify_tls')):
        log.warning('oidc_sso: verify_tls is off — the ID token is no '
                    'longer protected by the TLS channel; never in '
                    'production')
    log.info('oidc_sso: routes registered for issuer %s',
             conf.get('issuer'))
