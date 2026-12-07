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
    oidc_sso.pseudonym_claim = preferred_username
    oidc_sso.adopt_by_email = false
    oidc_sso.require_verified_email = true
    oidc_sso.local_login = false
    oidc_sso.local_participation = false
    oidc_sso.recheck_after = 86400
    oidc_sso.verify_tls = true
    oidc_sso.timeout = 10

A setting that is not in this list, or that cannot be read (a typo in
``true``, a comment left after a value, an address that is not
https), stops the application at startup (``check_settings``): a gate
whose name is misspelt would otherwise stay open without a word.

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
stored on the Person and indexed on the site root.

**A pre-existing local account** becomes the account of an identity
when its holder asks for it: signed in with its password a moment
ago, they follow ``/oidcsso/login?link=1`` and prove the identity at
the provider, which is asked to authenticate them anew. The e-mail
address proves nothing by itself — it is what the provider says, and
with AlirPunkto a member can have any address recorded — so an
account is not handed over on it unless ``adopt_by_email`` says so,
and never when it holds more than a member's rights. Attached either
way, the account loses the password and the API token it had.

**One door.** A bound account is opened by the SSO (or by its API
token) and by nothing else: a browser session another door opened
for it is sent to the SSO at its next page load (``recheck_session``).

Two anonymous routes are registered:

``/oidcsso/login``
    stores ``state``/``nonce``/PKCE verifier in the session (one
    entry per round trip under way, a few at most) and redirects to
    the Keycloak authorization endpoint (discovered through
    ``<issuer>/.well-known/openid-configuration``, which must be the
    issuer's own document, over https). This is the SSO entry URL to
    declare in AlirPunkto's application catalogue;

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
so members keep the same public name across applications, unless
somebody here already answers to that name (``member_pseudonym``).
"""
import base64
import html
import datetime
import hashlib
import hmac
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
from pyramid.exceptions import ConfigurationError
from pyramid.httpexceptions import HTTPForbidden, HTTPFound
from pyramid.interfaces import IAuthenticationPolicy
from pyramid.security import forget, remember, NO_PERMISSION_REQUIRED
from pyramid.threadlocal import get_current_registry

from substanced.util import find_objectmap, find_service, get_oid
from substanced.event import LoggedIn
from substanced.interfaces import UserToPasswordReset
from substanced.principal import groupfinder

from dace.util import find_catalog, getSite, name_chooser
from dace.objectofcollaboration.principal.util import (
    grant_roles,
    has_role)

from novaideo import _, log, my_locale_negotiator, AVAILABLE_LANGUAGES
from novaideo.sessions import signed_in_at
from novaideo.content.interface import IPerson
from novaideo.content.person import Person


SETTINGS_PREFIX = 'oidc_sso.'
#: the round trips this browser session started, by ``state``
SESSION_PENDING = 'oidc_sso.pending'
#: at most this many at once (several tabs): the oldest gives way
PENDING_MAX = 3
#: the account this browser session was opened for THROUGH the SSO
#: (or by its API token): see ``recheck_session``
SESSION_ACCOUNT = 'oidc_sso.account'
DISCOVERY_ATTR = '_oidc_sso_discovery'
#: a post-login address longer than this is not kept: the round trips
#: live in the session cookie, which holds four kilobytes in all
CAME_FROM_MAX = 256
#: the local account whose holder just signed in with its password,
#: and when: for that long it may be attached to an identity
SESSION_LINK = 'oidc_sso.link'
LINK_TTL = 600
# where the answer of the provider is kept while the callback runs
ANSWER_KEY = 'novaideo.oidc_sso.answer'

#: A departure older than this is not resumed (seconds).
STATE_TTL = 600
#: Person attributes: the OpenID Connect subject the account is bound
#: to, and when the access gate last passed for it.
SUBJECT_ATTR = 'oidc_sso_sub'
CHECKED_ATTR = 'oidc_sso_checked_at'
#: Person attribute: did the last proof carry the right to contribute?
PARTICIPANT_ATTR = 'oidc_sso_participant'
#: Person attribute: False once Keycloak said the account is outside
#: the door — every session and token of the account is then closed.
ADMITTED_ATTR = 'oidc_sso_admitted'
SESSION_REAUTH_NONCE = 'oidc_sso.reauth_nonce'
#: Person attribute: ``(nonce, deadline)`` of the re-authentication
#: still to be spent. Kept in the database, not in the session cookie:
#: spending it is a write on the Person, in the transaction of the
#: step it vouches for, so two simultaneous requests cannot both use
#: it (the second one conflicts, is retried, and finds it spent).
REAUTH_ATTR = 'oidc_sso_reauth'
#: How long after the AUTHENTICATION ITSELF (``auth_time``) a forced
#: re-authentication vouches for a sensitive step, in seconds.
REAUTH_TTL = 300
#: Tolerated difference between the provider's clock and ours.
CLOCK_SKEW = 30
#: Person attribute: the generation of the binding, a random value
#: drawn each time the account is bound to an identity. A browser
#: session is marked for ONE binding: detached and bound again, the
#: account keeps its identifier, not the sessions of its earlier life.
BINDING_ATTR = 'oidc_sso_binding'
#: Person attribute: when the sessions of the account were closed for
#: good (it was detached from its identity). An authentication cookie
#: issued up to then names nobody any more — see ``session_groups``.
CLOSED_ATTR = 'oidc_sso_sessions_closed_at'
#: Person attribute: the address the provider gives for the member
#: and that waits for its holder to confirm it — ``(address, digest
#: of the token of the last message, when that message left, how many
#: messages left)``. Until then the address of the account is the one
#: it had: see ``_follow_address``.
ADDRESS_ATTR = 'oidc_sso_pending_address'
#: How long the link of a confirmation message is good for.
ADDRESS_TTL = 2 * 86400
#: The message is sent again when its holder asks: not before that
#: long …
ADDRESS_RESEND = 600
#: … and that many messages at most for one address: a mailbox that
#: is not the member's is not written to for ever.
ADDRESS_MESSAGES = 5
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


# A setting that cannot be read is an error, never a default: a typo
# in ``verify_tls`` or in ``require_verified_email`` must not switch
# the check off, a comment left at the end of a line must not become
# a group that opens the door. ``check_settings`` says so when the
# application starts; the readers below refuse at the latest.

_TRUE = ('true', 'yes', 'on', '1')
_FALSE = ('false', 'no', 'off', '0')


def _bool(value, default=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    raise ValueError('%r is neither true nor false' % (value,))


def _list(value):
    """A comma/space separated setting as a list of words."""
    words = [word for word in re.split(r'[,\s]+', str(value or ''))
             if word]
    for word in words:
        if word[0] in '#;':
            # ini files have no comment at the end of a line: what
            # follows the sign would be read as values
            raise ValueError(
                '%r carries a comment: put it on a line of its own'
                % (value,))
    return words


def _int(value, default):
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    number = int(str(value).strip())
    if number < 0:
        raise ValueError('%r is negative' % (value,))
    return number


#: every setting the plugin reads. An ``oidc_sso.*`` key that is not
#: here is a typo — and a typo in the name of a gate leaves it open.
KNOWN_SETTINGS = {
    'issuer': 'url', 'client_id': 'word', 'client_secret': 'text',
    'scope': 'text', 'timeout': 'seconds', 'verify_tls': 'bool',
    'button_title': 'text',
    'required_claim': 'word', 'required_values': 'list',
    'participant_values': 'list', 'denied_url': 'url',
    'provision': 'bool', 'pseudonym_claim': 'word',
    'adopt_by_email': 'bool', 'require_verified_email': 'bool',
    'local_login': 'bool', 'local_participation': 'bool',
    'recheck_after': 'int',
}

_LOOPBACK = ('localhost', '127.0.0.1', '::1')


def _is_url(value, secure=False):
    from urllib.parse import urlsplit
    try:
        target = urlsplit(str(value))
    except ValueError:
        return False
    if re.search(r'\s', str(value)) or not target.hostname:
        return False
    if target.scheme == 'https':
        return True
    # in clear, only for a provider on this very machine (tests)
    return target.scheme == 'http' and \
        (not secure or target.hostname in _LOOPBACK)


def check_settings(conf):
    """What is wrong with these settings: a list of sentences, empty
    when they can be relied upon."""
    problems = []
    for key in sorted(conf):
        if key not in KNOWN_SETTINGS:
            problems.append(
                'oidc_sso.%s is not a setting of the connector (known: '
                '%s)' % (key, ', '.join(sorted(KNOWN_SETTINGS))))
    core = ('issuer', 'client_id', 'client_secret')
    missing = [key for key in core if not str(conf.get(key) or '').strip()]
    if missing and len(missing) < len(core):
        problems.append('oidc_sso.%s missing: the connector needs the '
                        'three of %s' % (', '.join(missing), ', '.join(core)))
    elif missing:
        for key in ('required_values', 'participant_values'):
            if str(conf.get(key) or '').strip():
                # a gate nobody keeps: the site would run on local
                # accounts alone, everyone contributing
                problems.append(
                    'oidc_sso.%s is set but the connector is not '
                    '(oidc_sso.%s)' % (key, ', '.join(core)))
    for key, kind in sorted(KNOWN_SETTINGS.items()):
        value = conf.get(key)
        if value is None or not str(value).strip():
            continue
        try:
            if kind == 'bool':
                _bool(value)
            elif kind == 'int':
                _int(value, 0)
            elif kind == 'list':
                _list(value)
            elif kind == 'seconds':
                if not float(str(value).strip()) > 0:
                    raise ValueError('%r is not a duration' % (value,))
            elif kind == 'word':
                if re.search(r'[\s#;]', str(value).strip()):
                    raise ValueError(
                        '%r is not a single word (a comment goes on '
                        'a line of its own)' % (value,))
            elif kind == 'url':
                if not _is_url(str(value).strip(), secure=key == 'issuer'):
                    raise ValueError(
                        '%r is not an https address' % (value,))
        except (TypeError, ValueError) as error:
            problems.append('oidc_sso.%s: %s' % (key, error))
    return problems


def safe_came_from(request, url):
    """``url`` when it stays on this site, else the site root.

    Accepted: an absolute URL whose scheme and authority are exactly
    the request's, or a local path (``/...``, never ``//...``).
    Backslashes and control characters disqualify the whole value.
    """
    root_url = request.resource_url(request.root)
    if not url or not isinstance(url, str):
        return root_url
    # printable ASCII only: an address is sent back in a header,
    # which carries nothing else (a URL is percent-encoded anyway)
    if '\\' in url or any(not 32 < ord(char) < 127 for char in url):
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


def _timeout(conf):
    value = conf.get('timeout')
    if value is None or not str(value).strip():
        return 10.0
    return float(str(value).strip())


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
        timeout=_timeout(conf),
        verify=_bool(conf.get('verify_tls')))
    problem = _check_discovery(document, issuer)
    if problem:
        # never cached: the next sign-in asks again
        raise ValueError('OpenID Connect discovery: ' + problem)
    setattr(registry, DISCOVERY_ATTR, document)
    return document


def _check_discovery(document, issuer):
    """The identity of a member is read over these addresses, without
    any signature to check (see ``_decode_id_token``): they must be
    the issuer's own, and reached over TLS."""
    if not isinstance(document, dict):
        return 'not a JSON object'
    announced = document.get('issuer')
    if announced is not None and \
       str(announced).rstrip('/') != issuer.rstrip('/'):
        # OpenID Connect Discovery 4.3
        return 'the document is the one of another issuer'
    for name in ('authorization_endpoint', 'token_endpoint',
                 'userinfo_endpoint'):
        if not _is_url(document.get(name) or '', secure=True):
            return '%s is missing or not an https address' % name
    return None


def _login_url(request):
    return request.resource_url(request.root, '@@login')


def _callback_url(request):
    try:
        return request.route_url('oidc_sso_callback')
    except Exception:  # harness requests carry no route mapper
        return request.application_url.rstrip('/') + '/oidcsso/callback'


def login_button(request, came_from=None):
    """What the login page needs to offer SSO — or None when inert.
    ``came_from``: where the member was going when asked to sign in."""
    if not is_configured(request.registry):
        return None
    conf = get_settings(request.registry)
    return {'url': _entry_url(request, came_from=came_from),
            'title': conf.get('button_title', 'Keycloak')}


def _entry_url(request, **query):
    """The URL of the SSO entry, with what it is asked for."""
    query = dict((key, value) for key, value in query.items() if value)
    try:
        return request.route_url('oidc_sso_login', _query=query)
    except Exception:  # harness requests carry no route mapper
        from urllib.parse import urlencode
        return request.application_url.rstrip('/') + '/oidcsso/login' \
            + ('?' + urlencode(query) if query else '')


def _flash(request, message, queue):
    sdiapi = getattr(request, 'sdiapi', None)
    if sdiapi is not None:
        try:
            localizer = getattr(request, 'localizer', None)
            if localizer is not None:
                message = localizer.translate(message)
            # the pages print flash messages as markup: nothing that
            # comes from a request or from the provider is markup
            sdiapi.flash(html.escape(str(message), quote=False), queue)
        except Exception:  # pragma: no cover
            pass


def _fail(request, message, headers=None):
    """Flash (when the toolbar is there) and return to the login page."""
    log.warning('oidc_sso: %s', message)
    _flash(request, message, 'danger')
    return HTTPFound(location=_login_url(request), headers=headers)


def _pending(request):
    """The round trips this browser session started and that can
    still come back, by ``state``."""
    pending = request.session.get(SESSION_PENDING)
    if not isinstance(pending, dict):
        return {}
    now = time.time()
    kept = {}
    for state, entry in pending.items():
        try:
            fresh = 0 <= now - float(entry['at']) <= STATE_TTL
        except (KeyError, TypeError, ValueError):
            fresh = False
        if fresh:
            kept[state] = entry
    return kept


def _take_pending(request, state):
    """``(entry, expired)``: the round trip that comes back with this
    ``state`` — taken off the session, the others left alone — or
    None, and whether it is one this session started too long ago."""
    stored = request.session.get(SESSION_PENDING)
    stored = stored if isinstance(stored, dict) else {}
    pending = _pending(request)
    known = isinstance(state, str) and state in stored
    entry = pending.pop(state, None) if known else None
    if len(pending) != len(stored):
        request.session[SESSION_PENDING] = pending
    return entry, known and entry is None


def _link_target(request, fresh=False):
    """The local account, signed in with its password, that may be
    attached to an identity of the provider: a Person not bound yet.

    ``fresh``: and whose holder gave that password a moment ago (see
    ``offer_link``). Attaching an account hands it over for good: a
    session left open on a shared machine is not enough to do it, as
    it is not enough to change the password of the account.
    """
    person = getattr(request, 'user', None)
    if person is None or not IPerson.providedBy(person) or \
       is_sso_account(person):
        return None
    if fresh:
        try:
            oid, since = request.session.get(SESSION_LINK)
            recent = 0 <= time.time() - float(since) <= LINK_TTL
        except (TypeError, ValueError):
            return None
        if not recent or str(oid) != str(get_oid(person)):
            return None
    return person


def link_url(request):
    """Where the holder of a local account attaches it to their
    identity at the provider."""
    return _entry_url(request, link='1')


def begin_login(request):
    """Route ``oidc_sso_login``: send the browser to Keycloak."""
    if not is_configured(request.registry):
        return _fail(request, 'SSO is not configured')
    conf = get_settings(request.registry)
    try:
        document = discover(request.registry)
    except Exception as error:
        # the provider does not answer: said on the login page, where
        # the password form of the administrators still is
        log.warning('oidc_sso: discovery failed: %s', error)
        return _fail(request, 'SSO provider unreachable')
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    # PKCE (RFC 7636, S256): the code is only redeemable by the
    # browser session that started the round trip
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode('ascii')).digest()
    ).rstrip(b'=').decode('ascii')
    came_from = safe_came_from(request, request.params.get('came_from'))
    if len(came_from) > CAME_FROM_MAX:
        came_from = request.resource_url(request.root)
    reauth = bool(request.params.get('reauth'))
    entry = {'nonce': nonce, 'verifier': verifier, 'at': time.time(),
             'came_from': came_from, 'reauth': reauth}
    if request.params.get('link'):
        # the holder of a local account, who just signed in with its
        # password, asks to attach it to the identity they are going
        # to prove
        target = _link_target(request, fresh=True)
        if target is None:
            # never an ordinary sign-in instead: it would open — or
            # create — the other account of this identity
            return _fail(request, LINK_AGAIN)
        entry['link'] = str(get_oid(target))
    # one entry per round trip under way: a second tab does not undo
    # the first, a link somebody else built cannot undo any
    pending = _pending(request)
    while len(pending) >= PENDING_MAX:
        del pending[min(pending, key=lambda key: pending[key]['at'])]
    pending[state] = entry
    request.session[SESSION_PENDING] = pending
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
    if reauth or entry.get('link'):
        # the member proves the identity again, whatever the state of
        # the Keycloak session (OpenID Connect Core 3.1.2.1). For a
        # link too: the account is attached to the identity its holder
        # proves now, not to whichever one this browser has open
        query.extend([('prompt', 'login'), ('max_age', '0')])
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
        timeout=_timeout(conf),
        verify=_bool(conf.get('verify_tls')))


def _fetch_userinfo(request, access_token):
    conf = get_settings(request.registry)
    document = discover(request.registry)
    return _http_get_json(
        document['userinfo_endpoint'],
        headers={'Authorization': 'Bearer ' + access_token},
        timeout=_timeout(conf),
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

    The whole value is compared. A Keycloak group claim comes as a
    path when *Full group path* is on: a top-level group is then
    ``/name``, and is recognised as ``name``. A group lower in the
    tree is NOT recognised by its last segment — ``/guests/name``
    is another group than ``/name`` — and is to be written in full.
    """
    def top(value):
        value = str(value)
        return value[1:] if value.startswith('/') else value

    carried = set(top(value) for value in _claim_values(claims, claim))
    return bool(carried.intersection(top(value) for value in required))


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
    # another binding: the browser sessions marked for an earlier one
    # are not this identity's (see ``opened_through_sso``)
    setattr(person, BINDING_ATTR, secrets.token_urlsafe(12))
    # ... and an address that waited to be confirmed was the one of
    # the identity the account had
    _forget_address(person)
    _subjects(root, create=True)[subject] = get_oid(person)


def unbind_subject(root, person):
    """Make a bound account a local one again.

    The remedy when the identities of the provider were renumbered (a
    realm rebuilt, a directory federated anew): the subject the
    account answered to no longer exists, nobody can prove it, and the
    member is refused under the new one (the address is taken). For an
    administrator, from ``pshell``; the holder then asks for a
    password by e-mail, signs in and links the account to the identity
    they have now. The token and the password the account had open
    nothing any more — nor do the browser sessions it had: whoever
    held the identity the account is taken from may still hold one,
    and a session is not ended by ending what opened it.
    """
    subject = getattr(person, SUBJECT_ATTR, None)
    subjects = _subjects(root)
    if subject and subjects is not None and \
       subjects.get(subject) == get_oid(person):
        del subjects[subject]
    for name in (SUBJECT_ATTR, CHECKED_ATTR, PARTICIPANT_ATTR,
                 ADMITTED_ATTR, REAUTH_ATTR, BINDING_ATTR, ADDRESS_ATTR):
        if getattr(person, name, None) is not None:
            setattr(person, name, None)
    if getattr(person, 'api_token', None):
        person.api_token = None
    person.set_password(secrets.token_urlsafe(32))
    # a link to choose a password, sent before and never used, would
    # still choose one
    forget_password_resets(person)
    close_sessions(person)
    person.reindex()
    log.warning('oidc_sso: the account %s is no longer bound to an '
                'identity of the provider', get_oid(person))


def _verified(conf, claims):
    """Does the provider vouch for the address of these claims (or
    are we told not to ask)?"""
    return not _bool(conf.get('require_verified_email')) or \
        claims.get('email_verified') is True


# ------------------------------------------------ the address of the account

def forget_password_resets(person):
    """Remove the links to choose a password this account was sent
    and did not use. They never expire: one sent to a mailbox the
    account has left, or before the account changed hands, would
    still open it. Returns their number."""
    objectmap = find_objectmap(person)
    if objectmap is None:
        return 0
    resets = list(objectmap.targets(person, UserToPasswordReset))
    for reset in resets:
        reset.commit_suicide()
    if resets:
        log.info('oidc_sso: %s unused password link(s) of the account '
                 '%s removed', len(resets), get_oid(person, None))
    return len(resets)


def address_follows_identity(request, person):
    """Is the address of this account the one its identity gives —
    not one to be typed in the profile form, where nothing would
    prove that its holder reads it?"""
    return is_configured(request.registry) and is_sso_account(person)


def pending_address(person):
    """The change of address that waits for its confirmation —
    ``{'address', 'digest', 'sent_at', 'messages'}`` — or None."""
    try:
        address, digest, sent_at, messages = getattr(
            person, ADDRESS_ATTR, None)
        address = _normal_email(address)
        if not address:
            return None
        return {'address': address, 'digest': str(digest or ''),
                'sent_at': float(sent_at), 'messages': int(messages)}
    except (TypeError, ValueError):
        return None


def _forget_address(person):
    if getattr(person, ADDRESS_ATTR, None) is not None:
        setattr(person, ADDRESS_ATTR, None)


def _token_digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def holds_address_token(person, token):
    """Is ``token`` the one of the last confirmation message sent
    for this account, and is that message recent enough?"""
    pending = pending_address(person)
    if pending is None or not pending['digest'] or \
       not isinstance(token, str) or not token:
        return False
    if not 0 <= time.time() - pending['sent_at'] <= ADDRESS_TTL:
        return False
    return hmac.compare_digest(_token_digest(token), pending['digest'])


def confirm_address_url(request, token=None):
    """Where the holder of an account confirms the address that
    waits (see ``views.user_management.confirm_address``)."""
    return request.resource_url(
        request.root, '@@confirmaddress',
        query={'token': token} if token else None)


def _mail_address_confirmation(request, address, token):
    """The message sent to the address that waits. It names neither
    the account nor its holder: whoever reads that mailbox may be
    somebody else."""
    from novaideo.utilities.alerts_utility import alert
    root = request.root
    site = getattr(root, 'title', None) or 'KuneAgi'
    subject = _translated(request, _(
        '${site}: confirm your e-mail address', mapping={'site': site}))
    body = _translated(request, _(
        'Hello,\n\n'
        'This address was given as the new e-mail address of an '
        'account on ${site}.\n\n'
        'If it is yours, sign in on ${site}, then open this link to '
        'confirm it:\n\n'
        '${url}\n\n'
        'The link works for two days, once, and only while you are '
        'signed in to that account. Until then the address of the '
        'account does not change.\n\n'
        'If you asked for nothing, ignore this message: nothing '
        'changes.\n\n'
        '${site}',
        mapping={'site': site,
                 'url': confirm_address_url(request, token)}))
    alert('email', [root.get_site_sender()], [address],
          subject=subject, body=body)


def send_address_confirmation(request, person):
    """Send the message that lets the holder of this account confirm
    the address that waits — again, when they ask for it.

    Returns ``'sent'``; ``'wait'`` when one left a moment ago;
    ``'spent'`` when the address got as many as one address gets;
    None when nothing waits. Each message carries a new link: the
    one of the message before stops working.
    """
    pending = pending_address(person)
    if pending is None:
        return None
    now = time.time()
    if pending['messages'] >= ADDRESS_MESSAGES:
        return 'spent'
    if pending['messages'] and \
       0 <= now - pending['sent_at'] < ADDRESS_RESEND:
        return 'wait'
    token = secrets.token_urlsafe(32)
    # the digest only: what is read in the database confirms nothing
    setattr(person, ADDRESS_ATTR, (
        pending['address'], _token_digest(token), now,
        pending['messages'] + 1))
    _mail_address_confirmation(request, pending['address'], token)
    return 'sent'


ADDRESS_EXPIRED = _(
    'This confirmation link is no longer valid: only the link of the '
    'most recent message works, for two days.')
ADDRESS_TAKEN = _(
    'This address now belongs to another account here: the address '
    'of your account was not changed.')


def confirm_address(request, person, token):
    """The holder of the account, signed in, presents the token sent
    to the address that waits: they read that mailbox, the address
    becomes the one of the account. Returns the problem — None when
    the address was changed."""
    if not holds_address_token(person, token):
        return ADDRESS_EXPIRED
    address = pending_address(person)['address']
    _forget_address(person)
    if any(holder is not person
           for holder in find_persons_by_email(address)):
        return ADDRESS_TAKEN
    person.email = address
    # the links to choose a password went to the mailbox the account
    # leaves
    forget_password_resets(person)
    person.reindex()
    log.info('oidc_sso: the holder of the account %s confirmed its '
             'new address', get_oid(person, None))
    return None


def _address_notice(request, conf, pending):
    """Tell the member who signs in that an address waits for them."""
    sdiapi = getattr(request, 'sdiapi', None)
    if sdiapi is None:
        return
    text = _translated(request, _(
        'Your address at ${provider} is now ${address}. It becomes '
        'the address of your account here once you have confirmed it '
        'with the link sent to that address.',
        mapping={'provider': conf.get('button_title', 'Keycloak'),
                 'address': pending['address']}))
    label = _translated(request, _('Confirm my address'))
    try:
        # the pages print flash messages as markup: every part is
        # escaped, the link is ours
        sdiapi.flash('%s <a class="alert-link" href="%s">%s</a>' % (
            html.escape(text, quote=False),
            html.escape(confirm_address_url(request), quote=True),
            html.escape(label, quote=False)), 'info')
    except Exception:  # pragma: no cover
        pass


def _follow_address(request, person, email, conf, claims):
    """The provider gives the member another address than the one of
    the account.

    It is not taken on the provider's word, even vouched for: a
    directory can hold an address its member never proved to read
    (AlirPunkto confirms a change by a message to the address OF
    BEFORE). That address would then get the messages of the account
    and, where the account has a password door, the links that
    recover it. So the address of the account stays what it is; the
    new one WAITS, a message is sent to it, and it becomes the
    address of the account when its holder, signed in here, opens
    the link of that message (``confirm_address``).
    """
    if not email or email == _normal_email(getattr(person, 'email', None)):
        # nothing differs (any more): nothing waits
        _forget_address(person)
        return
    if not _verified(conf, claims):
        log.warning('oidc_sso: address change not proposed, the '
                    'provider does not vouch for the new address')
        _forget_address(person)
        return
    pending = pending_address(person)
    if pending is None or pending['address'] != email:
        # (the accounts are walked when an address is announced, not
        # at each sign-in while it waits: whether it is still free is
        # asked again when it is confirmed)
        if find_persons_by_email(email):
            log.warning('oidc_sso: address change not proposed, the '
                        'new address belongs to another account')
            _forget_address(person)
            return
        # the first message leaves by itself; the next ones when the
        # holder asks for them
        setattr(person, ADDRESS_ATTR, (email, '', 0, 0))
        send_address_confirmation(request, person)
        log.info('oidc_sso: the provider gives another address for '
                 'the account %s: kept as it is until its holder '
                 'confirms the new one', get_oid(person, None))
    _address_notice(request, conf, pending_address(person))


#: the roles that give more than a member's rights on the whole site
#: (an administrator holds them all)
PRIVILEGED_ROLES = ('SiteAdmin', 'PortalManager', 'Moderator',
                    'Examiner', 'Certifier')


def is_privileged(person):
    """Does this account hold more than a member's rights on the
    whole site (administrator, moderator, examiner…)?"""
    try:
        return any(has_role(user=person, role=(name,))
                   for name in PRIVILEGED_ROLES)
    except Exception:  # cannot tell: treated as if it did
        return True


def _attach(request, conf, person, subject, how):
    """A pre-existing local account becomes the account of this
    identity: from now on it is opened through the SSO, and by
    nothing that was handed out before."""
    bind_subject(getSite(), person, subject)
    if getattr(person, 'api_token', None):
        # a new one is issued after a confirmation at the provider
        person.api_token = None
    if not local_login_allowed(request, person):
        # the password door is closed for this account: nothing is
        # left behind it (substanced's own login form does not ask
        # the connector)
        person.set_password(secrets.token_urlsafe(32))
    # nor a link to choose another password, sent before and unused
    forget_password_resets(person)
    person.reindex()
    log.warning('oidc_sso: the local account %s is now bound to an '
                'identity of the provider (%s)', get_oid(person), how)


LINK_FIRST = _(
    'An account with this address already exists here. Sign in to it '
    'once with its password (the login form lets you reset it), then '
    'choose "Link my account" to attach it to your identity.')
LINK_AGAIN = _(
    'To link an account, sign in to it with its password, then choose '
    '"Link my account" within ten minutes.')
LINK_TAKEN = _(
    'Your identity already has an account here: the account you were '
    'signed in to was not attached to it.')
LINK_LOST = _(
    'The account to link is no longer the one signed in here: nothing '
    'was attached.')
LINK_UNPROVED = _(
    'The identity provider did not confirm your identity anew: '
    'nothing was attached.')


def _resolve_person(request, conf, claims, email, link=None):
    """``(person, problem)`` for an account that passed the gate.

    The subject decides. A pre-existing local account becomes the
    account of an identity in two ways only:

    - its holder, signed in with its password, asks for it
      (``link``): they hold both, nothing has to be believed;
    - or, when ``adopt_by_email`` allows it, on the address the
      provider gives — which is then BELIEVED: whoever can have any
      address recorded as verified at the provider takes the account
      that carries it here. Off by default for that reason, and
      never for an account that holds more than a member's rights.
    """
    root = getSite()
    subject = claims['sub']
    person = find_person_by_subject(root, subject)
    if person is not None:
        if link and str(get_oid(person)) != str(link):
            # two accounts are not merged: the member stays where
            # they are, and is told
            return None, LINK_TAKEN
        _follow_address(request, person, email, conf, claims)
        return person, None

    if link:
        current = _link_target(request)
        if current is None or str(get_oid(current)) != str(link):
            return None, LINK_LOST
        _attach(request, conf, current, subject, 'linked by its holder')
        request.session.pop(SESSION_LINK, None)
        _follow_address(request, current, email, conf, claims)
        return current, None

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
        if not _bool(conf.get('adopt_by_email'), False) or \
           is_privileged(person):
            log.warning('oidc_sso: the local account %s is not adopted '
                        'on its address: to be linked by its holder',
                        get_oid(person))
            return None, LINK_FIRST
        if not _verified(conf, claims):
            return None, ('SSO address not verified by the provider: '
                          'the existing account is not adopted')
        _attach(request, conf, person, subject, 'adopted on its address')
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


def other_door_may_create(registry):
    """May another sign-in door than the SSO — a social connector —
    create accounts? Not when the SSO keeps the door of the site: an
    account created beside it is one nobody admitted."""
    if not is_configured(registry):
        return True
    return not access_gate(get_settings(registry))[1]


def offer_link(request, person):
    """After a password sign-in: tell the holder of a local account
    where to attach it to their identity at the provider."""
    if not is_configured(request.registry) or \
       not IPerson.providedBy(person) or is_sso_account(person):
        return
    # the password was given a moment ago: for a while, the account
    # may be attached (see ``_link_target``)
    request.session[SESSION_LINK] = (str(get_oid(person)), time.time())
    sdiapi = getattr(request, 'sdiapi', None)
    if sdiapi is None:
        return
    conf = get_settings(request.registry)
    text = _translated(request, _(
        'This account is not attached to your ${provider} identity '
        'yet.', mapping={'provider': conf.get('button_title', 'Keycloak')}))
    label = _translated(request, _('Link my account'))
    try:
        # the pages print flash messages as markup: every part is
        # escaped, the link is ours
        sdiapi.flash('%s <a class="alert-link" href="%s">%s</a>' % (
            html.escape(text, quote=False),
            html.escape(link_url(request), quote=True),
            html.escape(label, quote=False)), 'info')
    except Exception:  # pragma: no cover
        pass


def member_locale(request, claims, root):
    """The language of a new account: one the site speaks.

    The provider's ``locale`` claim (``fr-FR`` is ``fr`` here), else
    what the browser asks for, else the language of the site. Never
    an unknown one, never none: the member's own profile form refuses
    to be saved with a language that is not in its list.
    """
    wanted = [str(claims.get('locale') or ''),
              str(my_locale_negotiator(request) or '')]
    for locale in wanted:
        for candidate in (locale, re.split(r'[-_]', locale)[0].lower()):
            if candidate and candidate in AVAILABLE_LANGUAGES:
                return candidate
    return getattr(root, 'locale', None) or 'en'


def member_pseudonym(request, claims):
    """The public name of a new account: the claim named by
    ``pseudonym_claim`` (``preferred_username`` unless told
    otherwise; ``none`` for no pseudonym at all) — when nobody here
    answers to it yet.

    A pseudonym is a name one signs in with: the login form looks it
    up in the index that also holds the addresses, and takes the
    first account found. A second account under a name already
    taken, or under the address of somebody else, would be mistaken
    for the first: the new account is then created without
    pseudonym, under the member's own name.
    """
    conf = get_settings(request.registry)
    claim = str(conf.get('pseudonym_claim') or 'preferred_username').strip()
    if claim.lower() == 'none':
        return ''
    values = _claim_values(claims, claim)
    wanted = values[0].strip() if values else ''
    if not wanted:
        return ''
    try:
        taken = find_catalog('novaideo')['identifier'].any(
            [wanted]).execute().all()
    except Exception:  # cannot tell: no pseudonym rather than a clash
        taken = [None]
    if list(taken):
        log.warning('oidc_sso: the pseudonym announced by the provider '
                    'is already in use here, the account is created '
                    'without it')
        return ''
    return wanted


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
        'pseudonym': member_pseudonym(request, claims),
        'locale': member_locale(request, claims, root),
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


class _ProviderAnswer(object):
    """What the provider answered for one authorization code.

    Kept on the WSGI environ for the time of the request (see
    ``finish_login``). Opaque on purpose: an error report that prints
    the environ prints no token."""

    __slots__ = ('code', 'tokens', 'userinfo')

    def __init__(self, code):
        self.code = code
        self.tokens = None
        self.userinfo = None

    def __repr__(self):
        return '<oidc_sso provider answer>'


def _provider_answer(request, code):
    answer = request.environ.get(ANSWER_KEY)
    if not isinstance(answer, _ProviderAnswer) or \
       str(answer.code) != str(code):
        answer = _ProviderAnswer(code)
    return answer


def finish_login(request):
    """Route ``oidc_sso_callback``: validate, gate, find or provision,
    log in.

    The request may be run more than once: ``pyramid_retry`` replays
    it after a write conflict (two Cooperators signing in at the same
    moment, both taking up the same held file). An authorization code
    is redeemed once, though — presenting it again is refused, and a
    provider may then revoke what the first exchange gave. So what
    the provider answered is kept for the time of the request, on the
    WSGI environ the attempts share: a replay proves the same
    identity again without going back to the provider.
    """
    if not is_configured(request.registry):
        return _fail(request, 'SSO is not configured')
    conf = get_settings(request.registry)
    # anybody can build a link to this address: only the round trip
    # this browser session started with that very ``state`` is taken
    # (and spent); the others, and an identity confirmation still to
    # be used, are none of its business
    entry, expired = _take_pending(request, request.params.get('state'))
    if request.params.get('error'):
        # what the link carries is logged as data, never shown
        log.warning('oidc_sso: refused by the provider: %r',
                    str(request.params.get('error'))[:200])
        return _fail(request, 'SSO refused by the provider')
    if entry is None:
        return _fail(request, 'SSO round trip expired' if expired
                     else 'SSO state mismatch')
    nonce = entry.get('nonce')
    verifier = entry.get('verifier')
    started_at = entry.get('at')
    reauth = bool(entry.get('reauth'))
    link = entry.get('link')
    request.session.pop(SESSION_REAUTH_NONCE, None)
    code = request.params.get('code')
    if not code:
        return _fail(request, 'SSO code missing')
    answer = _provider_answer(request, code)
    try:
        if answer.tokens is None:
            answer.tokens = _exchange_code(
                request, code, verifier=verifier)
            request.environ[ANSWER_KEY] = answer
        tokens = answer.tokens
        claims = _decode_id_token(tokens['id_token'])
    except Exception as error:
        return _fail(request, 'SSO token exchange failed: ' + str(error))
    problem = _validate_claims(claims, conf, nonce)
    if problem:
        return _fail(request, 'SSO ' + problem)
    try:
        if answer.userinfo is None:
            answer.userinfo = _fetch_userinfo(
                request, tokens.get('access_token', ''))
        userinfo = answer.userinfo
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

    # The status first, and on the account of record: whatever stops
    # this login further down (a missing address, a disabled account),
    # a right Keycloak no longer vouches for is withdrawn at once from
    # every session and token of the account.
    admitted = has_access(conf, merged)
    participant = admitted and may_contribute(conf, merged)
    known = find_person_by_subject(getSite(), merged['sub'])
    if known is not None:
        if not admitted:
            setattr(known, ADMITTED_ATTR, False)
        if not participant:
            setattr(known, PARTICIPANT_ATTR, False)
    if not admitted:
        # refused at the door: the session of this browser is closed
        log.warning('oidc_sso: account outside the required %s',
                    access_gate(conf)[0])
        return _fail(request, _denied(request, conf),
                     headers=forget(request))

    email = _normal_email(merged.get('email'))
    if not email and known is not None:
        # an account already bound is known by its subject: a provider
        # answer without address does not lock its holder out
        email = _normal_email(getattr(known, 'email', None))
    if not email:
        return _fail(request, 'SSO account has no e-mail address')
    merged['email'] = email
    auth_time = None
    if reauth or link:
        # asked to prove the identity again: the authentication must
        # have happened AFTER the request for it left (clock skew
        # aside), not be a session Keycloak remembered. Checked before
        # anything is attached or vouched for.
        try:
            auth_time = float(claims.get('auth_time'))
            fresh = float(started_at) - CLOCK_SKEW <= auth_time \
                <= time.time() + CLOCK_SKEW
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            return _fail(request, LINK_UNPROVED if link else
                         'SSO re-authentication not confirmed '
                         'by the provider')
    person, problem = _resolve_person(
        request, conf, merged, email, link=link)
    if person is None:
        return _fail(request, problem)
    if not (has_role(user=person, role=('SiteAdmin',))
            or 'active' in getattr(person, 'state', [])):
        return _fail(
            request,
            _('Disabled account! Contact the site administrator '
              'to activate your account.'))
    if reauth:
        # one deadline, counted from the authentication itself
        ticket = secrets.token_urlsafe(24)
        setattr(person, REAUTH_ATTR, (ticket, auth_time + REAUTH_TTL))
        request.session[SESSION_REAUTH_NONCE] = ticket
    now = datetime.datetime.now(tz=pytz.UTC)
    # the status of record, for every session of the account: a
    # Cooperator who is no longer one becomes a reader here, and the
    # other way round
    setattr(person, ADMITTED_ATTR, True)
    setattr(person, PARTICIPANT_ATTR, participant)
    setattr(person, CHECKED_ATTR, now)
    person.last_connection = now
    # as the login form does: the directory sorts on it
    person.reindex()
    if not participant:
        _flash(request, _reader_notice(request, conf), 'warning')
    else:
        # an elector more: the files that had nobody to decide them
        from novaideo.moderation_hold import release
        release(request)
    came_from = safe_came_from(request, entry.get('came_from'))
    # this browser session is the account's, opened through the SSO
    mark_session(request, person)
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


def access_revoked(person):
    """Did Keycloak say this SSO account is outside the door?

    Recorded on the account, so it closes every session and every
    token at the next request — whatever ``recheck_after`` says.
    """
    return is_sso_account(person) \
        and getattr(person, ADMITTED_ATTR, None) is False \
        and not has_role(user=person, role=('SiteAdmin',))


def holds_participation(person, registry=None, admins=True):
    """Does this account hold the right to contribute, proof freshness
    aside?

    A Cooperator who has not signed in today still holds the right
    (signing in renews the proof), a reader does not. True for whoever
    is not a Person. ``admins=False`` leaves out the exemption of the
    site administrators: the status itself is asked for.
    """
    if person is None or not IPerson.providedBy(person):
        return True
    if registry is None:
        registry = get_current_registry()
    if not is_configured(registry):
        return True
    conf = get_settings(registry)
    if not participation_gate(conf)[1]:
        return True
    if admins and has_role(user=person, role=('SiteAdmin',)):
        return True
    if not is_sso_account(person):
        return _bool(conf.get('local_participation'), False)
    return getattr(person, PARTICIPANT_ATTR, None) is True \
        and getattr(person, ADMITTED_ATTR, None) is not False


def may_be_drawn(person, registry=None):
    """May this account be drawn as an elector?

    Only the Cooperators decide. A site administrator keeps every
    power of administration without the status, but sits in a ballot
    only as a Cooperator, like anyone.
    """
    # an anonymous member sits under a mask: the member is asked
    person = getattr(person, 'member', None) or person
    return holds_participation(person, registry, admins=False)


def may_vote(person, registry=None):
    """May this account cast a vote now?

    The rule of the draw — a seat in a ballot is the Cooperators',
    whatever the ballot (drawn electors, members of a working group)
    and whatever else the account may do on the site — AND a proof
    that is not too old. Being drawn survives an old proof (signing
    in renews it); casting a vote does not. An ordinary session is
    sent back to Keycloak when its proof expires, but a site
    administrator's is not: without this, an administrator who lost
    the status at Keycloak would vote until their next SSO sign-in.
    """
    if not may_be_drawn(person, registry):
        return False
    person = getattr(person, 'member', None) or person
    if person is None or not IPerson.providedBy(person) or \
       not is_sso_account(person):
        return True
    if registry is None:
        registry = get_current_registry()
    if not is_configured(registry):
        return True
    # no delay applies when neither level is restricted
    return not proof_expired(person, registry)


def eligible_electors(electors, registry=None):
    """Those of these electors who may sit in a ballot. An anonymous
    member sits under a mask: it is the member behind it who is
    asked for the status."""
    return [elector for elector in electors
            if may_be_drawn(elector, registry)]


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
    if not holds_participation(person, registry):
        return True
    if not is_sso_account(person) or \
       has_role(user=person, role=('SiteAdmin',)):
        return False
    if not is_configured(registry):
        return False
    # the right is only as good as its last proof — whichever of the
    # two levels is restricted (a site with a door and no second
    # level: a member who left must not keep writing by form posts
    # for as long as no page load sends them back to Keycloak)
    return proof_expired(person, registry)


def api_access_allowed(person, registry):
    """May this account still be served through its API token?

    A token is never re-proved by a browser round trip: it stops
    working as soon as Keycloak said the account left, and once the
    last proof of an SSO account is twice too old, as a browser
    session does, until the member signs in again.
    """
    if not is_configured(registry) or not is_sso_account(person):
        return True
    if has_role(user=person, role=('SiteAdmin',)):
        return True
    if access_revoked(person):
        return False
    return not proof_expired(person, registry, factor=2)


def _session_mark(person):
    """What a browser session carries for the account it was opened
    for: the account, and the binding it was opened under."""
    oid = str(get_oid(person))
    binding = getattr(person, BINDING_ATTR, None)
    return oid + ':' + binding if binding else oid


def mark_session(request, person):
    """This browser session was opened for ``person`` by a door of
    the connector: the SSO itself, or the account's API token."""
    request.session[SESSION_ACCOUNT] = _session_mark(person)


def opened_through_sso(request, person):
    """Was this browser session opened by a door of the connector,
    for this account as it is bound NOW? The identifier of an account
    outlives its binding: a session opened under an earlier one (the
    account was detached, then bound to another identity) is not."""
    held = request.session.get(SESSION_ACCOUNT)
    return bool(held) and held == _session_mark(person)


# ----------------------------------------------- sessions closed for good

def close_sessions(person):
    """Close every browser session of this account, for good.

    A session is an authentication cookie in a browser: the site
    cannot take it back. What it can do is stop believing the cookies
    of the browsers that signed in up to now.
    """
    setattr(person, CLOSED_ATTR, int(time.time()))


def _signed_in_at(request):
    """When the browser of this request signed in, as its
    authentication cookie says (``sessions.SignedInPolicy``) — None
    when it does not say: no cookie, a cookie written before cookies
    said it, another policy."""
    policy = request.registry.queryUtility(IAuthenticationPolicy)
    identify = getattr(getattr(policy, 'cookie', None), 'identify', None)
    if identify is None:
        return None
    identity = identify(request)
    return signed_in_at(identity.get('tokens')) if identity else None


def session_closed(person, request):
    """Did the browser of this request sign in before the sessions of
    this account were closed?

    Asked of the moment of the SIGN-IN, which the cookie carries, and
    not of the date of the cookie: a cookie that has a lifetime is
    written again while it is used, and a request that was under way
    when the sessions were closed would bring one back dated of
    afterwards. A sign-in of the very second of the closing is closed
    too. So is a cookie that does not say when: it was written before
    cookies said it, hence before anything was closed.
    """
    closed_at = getattr(person, CLOSED_ATTR, None)
    if closed_at is None:
        return False
    since = _signed_in_at(request)
    return since is None or since <= closed_at


def session_groups(userid, request):
    """The callback of the authentication policy: the groups of the
    account an authentication cookie names — or None, nobody is
    signed in, when the sessions of that account were closed since
    its browser signed in.

    Asked where the cookie is believed, so it holds for every page,
    every call, and whether or not the connector is still configured.
    """
    context = getattr(request, 'context', None)
    if context is not None:
        # asked many times in a request, answered once (an attribute
        # of the request object: a replayed request asks again)
        verdicts = getattr(request, '_oidc_sso_closed', None)
        if verdicts is None:
            verdicts = request._oidc_sso_closed = {}
        closed = verdicts.get(userid)
        if closed is None:
            # no object map: a context outside the site, for which
            # nobody is signed in anyway (``groupfinder`` says so)
            objectmap = find_objectmap(context)
            person = objectmap.object_for(userid) \
                if objectmap is not None else None
            closed = person is not None and session_closed(person, request)
            verdicts[userid] = closed
        if closed:
            # nor is the cookie written again on the way (a policy
            # that renews its tickets): it would stay closed, and
            # last for nothing
            request._authtkt_reissue_revoked = True
            return None
    return groupfinder(userid, request)


def reauthenticated(request, person):
    """Has the holder of this SSO account just proved the identity
    again (``/oidcsso/login?reauth=1``), in THIS browser session, and
    is that proof still to be spent? Stands in for the password a
    bound account does not know."""
    record = getattr(person, REAUTH_ATTR, None)
    held = request.session.get(SESSION_REAUTH_NONCE)
    if not record or not held or not is_sso_account(person):
        return False
    ticket, deadline = record
    return time.time() <= deadline and secrets.compare_digest(
        str(held), str(ticket))


def consume_reauthentication(request, person):
    """Spend the proof — a write on the Person, to be made in the
    transaction of the step it vouches for."""
    request.session.pop(SESSION_REAUTH_NONCE, None)
    if getattr(person, REAUTH_ATTR, None) is not None:
        setattr(person, REAUTH_ATTR, None)


def confirms_through_sso(request, person):
    """Is this an account its holder can confirm at the provider?
    Every bound account, whether or not it may also use a password."""
    return is_configured(request.registry) and is_sso_account(person)


def reauth_url(request, came_from):
    return _entry_url(request, reauth='1', came_from=came_from)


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
    if not is_configured(request.registry):
        # the connector was taken off: its accounts are local ones
        return
    route = getattr(request, 'matched_route', None)
    if route is not None and (
            route.name in ('oidc_sso_login', 'oidc_sso_callback') or
            route.name.startswith('__')):
        # the round trip itself; a static resource (the routes
        # ``add_static_view`` makes): no account is asked for there,
        # no session read, and an image is not sent to the provider
        return
    person = getattr(request, 'user', None)
    if person is None or not is_sso_account(person):
        return
    if has_role(user=person, role=('SiteAdmin',)):
        return
    # Keycloak said the account left: no delay applies, every session
    # is closed at its next request
    revoked = access_revoked(person)
    delay = recheck_delay(request.registry)
    age = proof_age(person)
    # ONE door for a bound account: a session it did not open — a
    # password kept from before the binding, substanced's own login
    # form, a social connector — is not the member's, however fresh
    # the proof of the account is
    foreign = not opened_through_sso(request, person) and \
        not local_login_allowed(request, person)
    if not revoked and not foreign:
        if not delay or (age is not None and age <= delay):
            return
    redirectable = request.method == 'GET' and not request.is_xhr
    if redirectable:
        raise HTTPFound(
            location=_entry_url(request, came_from=request.url),
            headers=forget(request))
    if revoked or foreign or age is None or age > 2 * delay:
        raise HTTPForbidden(headers=forget(request))


def _guard_actions(event):
    from novaideo.participation import guard_actions
    guard_actions()


def includeme(config):
    """Register the SSO routes — only when the plugin is configured."""
    # the right to contribute is checked where actions are validated;
    # installed in every case, it costs nothing while unconfigured
    config.add_subscriber(_guard_actions, ApplicationCreated)
    conf = get_settings(config.registry)
    problems = check_settings(conf)
    if problems:
        # never started on settings that cannot be relied upon: a
        # gate that is misspelt is a gate that is open
        raise ConfigurationError('\n'.join(problems))
    if not is_configured(config.registry):
        if conf:
            log.warning('oidc_sso: settings present (%s) but the '
                        'connector is not configured: inert',
                        ', '.join(sorted(conf)))
        else:
            log.info('oidc_sso: not configured, plugin inert')
        return
    if requests is None:  # pragma: no cover
        raise ConfigurationError(
            'oidc_sso is configured but the requests library is missing')
    config.add_route('oidc_sso_login', '/oidcsso/login')
    config.add_route('oidc_sso_callback', '/oidcsso/callback')
    config.add_view(
        begin_login, route_name='oidc_sso_login',
        permission=NO_PERMISSION_REQUIRED)
    config.add_view(
        finish_login, route_name='oidc_sso_callback',
        permission=NO_PERMISSION_REQUIRED)
    config.add_subscriber(recheck_session, ContextFound)
    claim, required = access_gate(conf)
    participants = participation_gate(conf)[1]
    if required:
        log.info('oidc_sso: sign-in reserved to %s in %s',
                 ', '.join(required), claim)
    else:
        log.warning('oidc_sso: no oidc_sso.required_values — every '
                    'account of the realm may sign in')
    if _bool(conf.get('adopt_by_email'), False):
        if _bool(conf.get('require_verified_email')):
            log.warning('oidc_sso: adopt_by_email is on — a local '
                        'account is handed to whoever presents its '
                        'address as verified at the provider')
        else:
            log.warning('oidc_sso: adopt_by_email is on and '
                        'require_verified_email is off — a local '
                        'account is handed to whoever NAMES its '
                        'address at the provider; never in production')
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
        log.warning('oidc_sso: verify_tls is off — the identity of the '
                    'members is read over a channel nobody checks; '
                    'never in production')
    log.info('oidc_sso: routes registered for issuer %s',
             conf.get('issuer'))
