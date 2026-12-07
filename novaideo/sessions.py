# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""The two cookies of a browser: its session, and who it is.

What a session cookie holds, written as data
--------------------------------------------

Pyramid 1.x writes the session of a browser with ``pickle``, and
reading a pickle runs what it says: the cookie is then exactly as
safe as the secret that signs it — whoever learns ``novaideo.secret``
(an ini file kept in a repository, a backup) does not only forge a
session, they run code on the server.

``novaideo.session_serializer = json`` writes the same session as
JSON, which carries data and nothing else. What a session holds here
is small: texts, numbers, lists and mappings of them — and two things
JSON does not know, kept under a tag:

- tuples (the application compares and unpacks a few);
- translation strings (a message flashed for the next page is
  translated when that page is rendered: it keeps its domain and what
  it is filled with).

Anything else is not written: the key that carries it is left out,
and the fact is logged. Switching ends the sessions under way — a
cookie written the other way is not read — as changing the secret
does: forms are reloaded, accounts bound to the single sign-on go
through it again.

An authentication cookie that says since when
---------------------------------------------
See :class:`SignedInPolicy`.
"""
import json
import re
import time

from pyramid import authentication
from pyramid.authentication import AuthTktAuthenticationPolicy
from translationstring import TranslationString

from novaideo import log


TAG = '__type__'
SERIALIZERS = ('pickle', 'json')


class Unsupported(TypeError):
    """A value a session cannot carry as data."""


def _encode(value):
    if value is None or value is True or value is False:
        return value
    if isinstance(value, TranslationString):
        return {TAG: 'translation',
                'msgid': str(value),
                'domain': _encode(value.domain),
                'default': _encode(value.default),
                'mapping': _encode(value.mapping),
                'context': _encode(value.context)}
    if isinstance(value, str):
        # a subclass of text is written as the text it is
        return str(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            raise Unsupported('a number that is not one')
        return float(value)
    if isinstance(value, tuple):
        return {TAG: 'tuple', 'items': [_encode(item) for item in value]}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        encoded = {}
        for key, item in value.items():
            if not isinstance(key, str) or key == TAG:
                raise Unsupported('a mapping key that is not a plain '
                                  'text: %r' % (key,))
            encoded[str(key)] = _encode(item)
        return encoded
    raise Unsupported(type(value).__name__)


def _decode(value):
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if isinstance(value, dict):
        kind = value.get(TAG)
        if kind is None:
            return dict((key, _decode(item)) for key, item in value.items())
        if kind == 'tuple':
            return tuple(_decode(item) for item in value['items'])
        if kind == 'translation':
            return TranslationString(
                value['msgid'],
                domain=_decode(value.get('domain')),
                default=_decode(value.get('default')),
                mapping=_decode(value.get('mapping')),
                context=_decode(value.get('context')))
        raise ValueError('unknown kind of value in a session')
    return value


class JSONSessionSerializer(object):
    """The ``serializer`` of a cookie session factory: bytes of JSON,
    which Pyramid then signs."""

    def dumps(self, appstruct):
        accessed, created, state = appstruct
        kept = {}
        for key, value in state.items():
            try:
                if not isinstance(key, str):
                    raise Unsupported('a key that is not a text')
                kept[key] = _encode(value)
            except Unsupported as error:
                # never the value itself: a session can hold anything
                log.error(
                    'session: the key %r is not kept from one request '
                    'to the next, it holds what JSON cannot carry (%s)',
                    key, error)
        return json.dumps(
            [float(accessed), float(created), kept],
            separators=(',', ':'), allow_nan=False).encode('utf-8')

    def loads(self, bstruct):
        """The session a cookie holds. ``ValueError`` — the cookie is
        then dropped by Pyramid — for anything that is not one: a
        pickle from before the switch, to begin with."""
        try:
            accessed, created, state = json.loads(bstruct.decode('utf-8'))
            state = _decode(state)
            if not isinstance(state, dict):
                raise ValueError('not a session')
            return float(accessed), float(created), state
        except (KeyError, TypeError) as error:
            raise ValueError(str(error))


def session_serializer(settings):
    """The serializer ``novaideo.session_serializer`` names — None for
    Pyramid's own (pickle). ``ValueError`` on any other word: a typo
    must not leave pickle in place without a word."""
    name = str(settings.get(
        'novaideo.session_serializer', 'pickle')).strip().lower()
    if name not in SERIALIZERS:
        raise ValueError(
            'novaideo.session_serializer must be one of %s, not %r'
            % (', '.join(SERIALIZERS),
               settings.get('novaideo.session_serializer')))
    return JSONSessionSerializer() if name == 'json' else None


def auth_timeout(settings):
    """``novaideo.auth_timeout``: how long, in seconds, an
    authentication cookie that is not used stays good — None when the
    setting is absent (no limit, as it always was)."""
    raw = settings.get('novaideo.auth_timeout')
    if raw is None:
        return None
    try:
        seconds = int(str(raw).strip())
    except ValueError:
        seconds = 0
    # the cookie is renewed after a tenth of that time: under a
    # minute, nothing is left to renew it in
    if seconds < 60:
        raise ValueError(
            'novaideo.auth_timeout must be a number of seconds, sixty '
            'at least, not %r' % (raw,))
    return seconds


# ------------------------------------------ since when a browser is signed in

#: the token of an authentication ticket that carries the moment of
#: the sign-in, in seconds: ``since1765100000``
SIGNED_IN = 'since'
_SIGNED_IN = re.compile('^' + SIGNED_IN + '([0-9]{1,12})$')


def signed_in_at(tokens):
    """When the holder of an authentication ticket signed in, as its
    tokens say — None for a ticket that does not say (one written
    before tickets did)."""
    for token in tokens or ():
        match = _SIGNED_IN.match(str(token))
        if match:
            return int(match.group(1))
    return None


class SignedInPolicy(AuthTktAuthenticationPolicy):
    """Authentication tickets that say when their holder signed in.

    The date of a ticket is the date it was WRITTEN, and a ticket
    that has a lifetime is written again while it is used: its date
    then says nothing of when the browser signed in. What closes the
    sessions of an account opened up to a given moment
    (``oidc_sso.close_sessions``) needs that moment, and must find it
    unchanged in a ticket written since — by a request that was
    under way at that moment, for one. It is kept in the ticket
    itself, as a token: a renewal carries the tokens over, and the
    ticket is signed with them.
    """

    def remember(self, request, userid, **kw):
        # a sign-in, of now: whatever moment came along is not it
        tokens = [token for token in kw.pop('tokens', None) or ()
                  if signed_in_at((token,)) is None]
        clock = getattr(authentication, 'time_mod', time)
        tokens.append('%s%d' % (SIGNED_IN, int(clock.time())))
        return super(SignedInPolicy, self).remember(
            request, userid, tokens=tokens, **kw)
