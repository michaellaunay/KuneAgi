# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""Characterisation of the Keycloak / OpenID Connect SSO plugin.

The network is never touched: discovery, the token exchange and the
UserInfo call are substituted at module level, exactly where
``novaideo.oidc_sso`` isolates them. What is pinned here is the
contract of the plugin itself: an inert module when unconfigured, the
authorization redirect carrying ``state``/``nonce``, the callback
refusing a forged ``state``, a wrong ``nonce`` or an account without
e-mail, first-login provisioning that mirrors ``ConfirmRegistration``
(container, pseudonym-first naming, Member+Owner roles, active state),
the login of an existing member, and the refusal of a deactivated one.

The Cooperator connector (2026-12) adds: the access gate on a group
claim, evaluated at every login; the identity bound to the OpenID
Connect subject rather than to the e-mail address; the adoption of a
pre-existing account only on a verified address; the password form
closed to bound accounts; open sessions re-proved after a delay; PKCE
and a post-login redirect that never leaves the site.

The two levels (2026-12, after the counter-audit): signing in and
reading is one thing, contributing another. A member outside the
participant group is a READER — every action that writes is refused
where actions are validated, on the web as through the API; the
status follows the member at each proof, for all the sessions of the
account; local accounts obey the same rule; a pre-existing account is
adopted on a unique match of its e-mail field, case ignored.
"""
import base64
import contextlib
import datetime
import json
import re
import time

import pytz
import transaction
from pyramid.httpexceptions import HTTPForbidden, HTTPFound
from persistent.list import PersistentList

from dace.processinstance.activity import BusinessAction
from dace.util import getAllBusinessAction

from dace.objectofcollaboration.principal.util import (
    grant_roles,
    has_role)
from substanced.util import find_service
from dace.util import name_chooser

from novaideo.testing import FunctionalTests
from novaideo.content.person import Person
from novaideo.content.idea import Idea
from novaideo import oidc_sso
from novaideo import participation

ISSUER = 'https://keycloak.example.org/realms/coop'
DISCOVERY = {
    'authorization_endpoint': ISSUER + '/protocol/openid-connect/auth',
    'token_endpoint': ISSUER + '/protocol/openid-connect/token',
    'userinfo_endpoint': ISSUER + '/protocol/openid-connect/userinfo',
}


def _all_subclasses(cls):
    found = []
    for sub in cls.__subclasses__():
        found.append(sub)
        found.extend(_all_subclasses(sub))
    return found


def _jwt(payload):
    """A compact, unsigned JWT — the plugin reads the payload only."""
    def _part(data):
        raw = json.dumps(data).encode('utf-8')
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')
    return _part({'alg': 'none'}) + '.' + _part(payload) + '.sig'


class TestOidcSso(FunctionalTests):

    def setUp(self):
        super(TestOidcSso, self).setUp()
        self.default_novaideo_config()
        self.root = self.request.root
        self.admin = self.request.user
        # substanced's audit subscriber (LoggedIn) reads request.context
        self.request.context = self.root
        self._saved = (oidc_sso.discover, oidc_sso._exchange_code,
                       oidc_sso._fetch_userinfo)

    def tearDown(self):
        (oidc_sso.discover, oidc_sso._exchange_code,
         oidc_sso._fetch_userinfo) = self._saved
        settings = self.request.registry.settings
        for key in list(settings):
            if key.startswith(oidc_sso.SETTINGS_PREFIX):
                del settings[key]
        super(TestOidcSso, self).tearDown()

    def _configure(self, **extra):
        settings = self.request.registry.settings
        settings['oidc_sso.issuer'] = ISSUER
        settings['oidc_sso.client_id'] = 'kuneagi'
        settings['oidc_sso.client_secret'] = 'sekrit'
        # most of what follows was written when a pre-existing
        # account was adopted on its address: switched on here, the
        # default (off) is pinned by the tests of the linking
        settings['oidc_sso.adopt_by_email'] = 'true'
        for key, value in extra.items():
            settings['oidc_sso.' + key] = value
        self.assertEqual(oidc_sso.check_settings(
            oidc_sso.get_settings(self.request.registry)), [])
        oidc_sso.discover = lambda registry: DISCOVERY

    def _wire_provider(self, claims, userinfo=None, access_token=None):
        """Substitute the two network legs of the callback."""
        tokens = {'access_token': access_token or 'at-123',
                  'id_token': _jwt(claims)}
        self.exchanged = []

        def exchange(request, code, verifier=None):
            self.exchanged.append((code, verifier))
            return tokens
        oidc_sso._exchange_code = exchange
        if userinfo is None:
            userinfo = {'sub': claims.get('sub'),
                        'email': claims.get('email')}
            for name in ('email_verified', 'groups'):
                if name in claims:
                    userinfo[name] = claims[name]
        oidc_sso._fetch_userinfo = lambda request, token: userinfo

    def _prime_session(self, state='st-1', nonce='no-1',
                       came_from='http://example.com/after', **entry):
        """A round trip under way, as ``begin_login`` leaves it."""
        import time
        pending = dict(
            self.request.session.get(oidc_sso.SESSION_PENDING) or {})
        pending[state] = dict(
            {'nonce': nonce, 'verifier': None, 'at': time.time(),
             'came_from': came_from, 'reauth': False}, **entry)
        self.request.session[oidc_sso.SESSION_PENDING] = pending

    def _round_trips(self):
        return self.request.session.get(oidc_sso.SESSION_PENDING) or {}

    def _begun(self, state='st-1', nonce='no-1', began_ago=0):
        """The round trip ``begin_login`` just started, put under the
        state and the nonce the substituted provider answers with."""
        pending = dict(self._round_trips())
        key = max(pending, key=lambda name: pending[name]['at'])
        entry = dict(pending.pop(key))
        entry['nonce'] = nonce
        entry['at'] -= began_ago
        pending[state] = entry
        self.request.session[oidc_sso.SESSION_PENDING] = pending
        return entry

    def _claims(self, email, nonce='no-1', **extra):
        claims = {
            'iss': ISSUER,
            'aud': 'kuneagi',
            'exp': 4102444800,  # 2100-01-01: never expires in tests
            'nonce': nonce,
            'sub': 'sub-' + email,
            'email': email,
        }
        claims.update(extra)
        return claims

    def _callback(self, state='st-1', code='code-1', replay=False,
                  signed_in=None):
        if not replay:
            # another request: another WSGI environ
            self.request.environ.pop(oidc_sso.ANSWER_KEY, None)
        self.request.GET.clear()
        self.request.GET['state'] = state
        self.request.GET['code'] = code
        # the callback is an anonymous request: whatever it does (the
        # held files it takes up), it does with nobody signed in —
        # unless the browser carries the session of ``signed_in``
        user = self.request.user
        self.request.user = signed_in
        try:
            return oidc_sso.finish_login(self.request)
        finally:
            self.request.user = user

    def _make_member(self, email, pseudonym=''):
        """A member built with the very primitives provisioning uses."""
        person = Person(first_name='Ada', last_name='L',
                        email=email, pseudonym=pseudonym)
        person.set_password('adapass')
        principals = find_service(self.root, 'principals')
        users = principals['users']
        name = name_chooser(users, name=pseudonym or 'Ada L')
        users[name] = person
        grant_roles(person, roles=('Member',))
        grant_roles(person, (('Owner', person),))
        person.state.append('active')
        person.init_annotations()
        person.reindex()
        return person

    def test_unconfigured_plugin_is_inert(self):
        self.assertFalse(oidc_sso.is_configured(self.request.registry))
        self.assertIsNone(oidc_sso.login_button(self.request))
        response = oidc_sso.begin_login(self.request)
        self.assertIsInstance(response, HTTPFound)
        self.assertIn('@@login', response.location)

    def test_begin_login_redirects_to_keycloak_with_state_and_nonce(self):
        self._configure()
        self.request.GET['came_from'] = 'http://example.com/idea'
        response = oidc_sso.begin_login(self.request)
        self.assertIsInstance(response, HTTPFound)
        self.assertTrue(response.location.startswith(
            DISCOVERY['authorization_endpoint'] + '?'))
        (state, entry), = self._round_trips().items()
        self.assertIn('state=' + state, response.location)
        self.assertIn('nonce=' + entry['nonce'], response.location)
        self.assertIn('client_id=kuneagi', response.location)
        self.assertIn('response_type=code', response.location)
        self.assertEqual(entry['came_from'], 'http://example.com/idea')
        button = oidc_sso.login_button(self.request)
        self.assertTrue(button['url'].endswith('/oidcsso/login'))
        self.assertEqual(button['title'], 'Keycloak')
        # the button takes the member where they were going
        button = oidc_sso.login_button(
            self.request, came_from='http://example.com/idea?a=1&b=2')
        self.assertTrue(button['url'].endswith(
            '/oidcsso/login?came_from='
            'http%3A%2F%2Fexample.com%2Fidea%3Fa%3D1%26b%3D2'),
            button['url'])

    def test_callback_rejects_a_forged_state(self):
        self._configure()
        self._prime_session(state='st-good')
        self._wire_provider(self._claims('mallory@example.com'))
        response = self._callback(state='st-forged')
        self.assertIn('@@login', response.location)
        self.assertIsNone(
            oidc_sso.find_person_by_email('mallory@example.com'))
        # a link somebody else built undoes nothing: the round trip
        # this browser started can still come back
        self.assertEqual(list(self._round_trips()), ['st-good'])
        response = self._callback(state='st-good')
        self.assertEqual(response.location, 'http://example.com/after')
        # ... once
        self.assertEqual(self._round_trips(), {})
        self.assertIn('@@login', self._callback(state='st-good').location)

    def test_the_callback_shows_no_markup_of_the_request(self):
        self._configure()
        flashed = []

        class Api(object):
            def flash(self, message, queue='info'):
                flashed.append(message)

        self.request.sdiapi = Api()
        try:
            # anybody can send this link: no state is needed
            self.request.GET.clear()
            self.request.GET['error'] = '<img src=x onerror=alert(1)>'
            response = oidc_sso.finish_login(self.request)
            self.assertIn('@@login', response.location)
            self.assertEqual(len(flashed), 1)
            self.assertNotIn('<', flashed[0])
            self.assertNotIn('onerror', flashed[0])
            # whatever is flashed is text, never markup
            oidc_sso._flash(self.request, 'a <b> & c', 'danger')
            self.assertEqual(flashed[-1], 'a &lt;b&gt; &amp; c')
        finally:
            del self.request.sdiapi

    def test_callback_rejects_a_wrong_nonce(self):
        self._configure()
        self._prime_session(nonce='no-expected')
        self._wire_provider(self._claims('eve@example.com',
                                         nonce='no-other'))
        response = self._callback()
        self.assertIn('@@login', response.location)

    def test_callback_logs_in_an_existing_member(self):
        self._configure()
        person = self._make_member('ada@example.com')
        self._prime_session()
        self._wire_provider(self._claims('ada@example.com',
                                         email_verified=True))
        response = self._callback()
        self.assertIsInstance(response, HTTPFound)
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(self._round_trips(), {})
        self.assertIs(
            oidc_sso.find_person_by_email('ada@example.com'), person)

    def test_callback_provisions_a_first_login(self):
        self._configure()
        claims = self._claims('zora@example.com',
                              given_name='Zora',
                              family_name='Neale',
                              preferred_username='zora')
        self._prime_session()
        self._wire_provider(claims)
        response = self._callback()
        self.assertIsInstance(response, HTTPFound)
        self.assertEqual(response.location, 'http://example.com/after')
        person = oidc_sso.find_person_by_email('zora@example.com')
        self.assertIsNotNone(person)
        self.assertEqual(person.pseudonym, 'zora')
        self.assertIn('active', person.state)
        self.assertTrue(has_role(user=person, role=('Member',)))
        users = find_service(self.root, 'principals')['users']
        self.assertIn(person, list(users.values()))
        # the local password is unusable: SSO is the way in
        self.assertFalse(person.check_password('zora'))

    def test_provisioning_can_be_disabled(self):
        self._configure(provision='false')
        self._prime_session()
        self._wire_provider(self._claims('ghost@example.com'))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertIsNone(
            oidc_sso.find_person_by_email('ghost@example.com'))

    def test_callback_requires_an_email(self):
        self._configure()
        claims = self._claims('noone@example.com')
        del claims['email']
        self._prime_session()
        self._wire_provider(claims, userinfo={'sub': claims['sub']})
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertIsNone(
            oidc_sso.find_person_by_email('noone@example.com'))

    def test_a_deactivated_member_is_refused(self):
        self._configure()
        person = self._make_member('dora@example.com')
        person.state = ['deactivated']
        person.reindex()
        self._prime_session()
        self._wire_provider(self._claims('dora@example.com',
                                         email_verified=True))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertNotEqual(response.location, 'http://example.com/after')

    # ---------------------------------------------- round trip hardening

    def test_begin_login_arms_pkce_and_the_callback_redeems_it(self):
        self._configure()
        response = oidc_sso.begin_login(self.request)
        self.assertIn('code_challenge_method=S256', response.location)
        self.assertIn('code_challenge=', response.location)
        (state, entry), = self._round_trips().items()
        verifier = entry['verifier']
        # RFC 7636: 43 to 128 characters
        self.assertGreaterEqual(len(verifier), 43)
        claims = self._claims('pk@example.com', nonce=entry['nonce'])
        self._wire_provider(claims)
        self._callback(state=state)
        self.assertEqual(self.exchanged, [('code-1', verifier)])
        self.assertEqual(self._round_trips(), {})

    def test_a_stale_round_trip_is_refused(self):
        self._configure()
        self._prime_session(at=1.0)
        self._wire_provider(self._claims('late@example.com'))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertIsNone(
            oidc_sso.find_person_by_email('late@example.com'))

    def test_the_post_login_redirect_never_leaves_the_site(self):
        safe = oidc_sso.safe_came_from
        root = self.request.resource_url(self.root)
        self.assertEqual(safe(self.request, 'http://example.com/idea'),
                         'http://example.com/idea')
        self.assertEqual(safe(self.request, '/idea?x=1'), '/idea?x=1')
        for hostile in ('https://evil.example.org/', '//evil.example.org/',
                        'http://example.com@evil.example.org/',
                        'http://example.com.evil.example.org/',
                        '/\\evil.example.org', 'javascript:alert(1)',
                        '', None):
            self.assertEqual(safe(self.request, hostile), root, hostile)
        self._configure()
        self.request.GET['came_from'] = 'https://evil.example.org/'
        oidc_sso.begin_login(self.request)
        (entry,) = self._round_trips().values()
        self.assertEqual(entry['came_from'], root)

    # ------------------------------------------------- the Cooperator gate

    COOP = {'required_claim': 'groups',
            'required_values': 'cooperatorsGroup'}

    def test_a_cooperator_is_admitted_and_provisioned(self):
        self._configure(**self.COOP)
        self._prime_session()
        self._wire_provider(self._claims(
            'coop@example.com', preferred_username='coop',
            groups=['/communityMembersGroup', '/cooperatorsGroup']))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        person = oidc_sso.find_person_by_email('coop@example.com')
        self.assertTrue(has_role(user=person, role=('Member',)))
        self.assertEqual(person.oidc_sso_sub, 'sub-coop@example.com')
        self.assertIsNotNone(person.oidc_sso_checked_at)
        self.assertIs(oidc_sso.find_person_by_subject(
            self.root, 'sub-coop@example.com'), person)

    def test_a_member_outside_the_group_is_refused(self):
        self._configure(**self.COOP)
        for groups in (['communityMembersGroup',
                        'candidatesMissingYearContribGroup'],
                       ['sanctionedGroup'], [], None,
                       ['/cooperatorsGroupies']):
            self._prime_session()
            extra = {} if groups is None else {'groups': groups}
            self._wire_provider(
                self._claims('ord@example.com', **extra))
            response = self._callback()
            self.assertIn('@@login', response.location, groups)
            self.assertIsNone(
                oidc_sso.find_person_by_email('ord@example.com'))

    def test_the_gate_reads_the_access_token_and_dotted_claims(self):
        self._configure(required_claim='realm_access.roles',
                        required_values='cooperator, board')
        self._prime_session()
        claims = self._claims('role@example.com')
        self._wire_provider(claims, access_token=_jwt(
            {'sub': claims['sub'],
             'realm_access': {'roles': ['offline_access', 'board']}}))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertFalse(oidc_sso.has_access(
            {'required_claim': 'realm_access.roles',
             'required_values': 'cooperator'},
            {'realm_access': 'not-a-mapping'}))

    def test_a_cooperator_who_lost_the_status_is_refused(self):
        self._configure(**self.COOP)
        self._prime_session()
        self._wire_provider(self._claims(
            'was@example.com', groups=['cooperatorsGroup']))
        self._callback()
        person = oidc_sso.find_person_by_email('was@example.com')
        self.assertIsNotNone(person)
        first_proof = person.oidc_sso_checked_at
        # the yearly contribution lapsed: AlirPunkto moved the member
        self._prime_session()
        self._wire_provider(self._claims(
            'was@example.com',
            groups=['candidatesMissingYearContribGroup']))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertEqual(person.oidc_sso_checked_at, first_proof)
        # ... and stops contributing in every other session at once
        self.assertIs(person.oidc_sso_participant, False)
        # the account itself is left untouched: the status may return
        self.assertIn('active', person.state)

    # -------------------------------------------------- identity binding

    def test_an_unverified_address_does_not_adopt_an_account(self):
        self._configure()
        person = self._make_member('target@example.com')
        for verified in (None, False, 'true'):
            self._prime_session()
            extra = {} if verified is None else \
                {'email_verified': verified}
            self._wire_provider(
                self._claims('target@example.com', **extra))
            response = self._callback()
            self.assertIn('@@login', response.location, verified)
            self.assertFalse(oidc_sso.is_sso_account(person))

    def test_a_verified_address_adopts_the_account_once(self):
        self._configure()
        person = self._make_member('own@example.com')
        self._prime_session()
        self._wire_provider(self._claims('own@example.com',
                                         email_verified=True))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(person.oidc_sso_sub, 'sub-own@example.com')
        # another identity presenting the same address is refused
        self._prime_session()
        self._wire_provider(self._claims(
            'own@example.com', sub='sub-impostor', email_verified=True))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertEqual(person.oidc_sso_sub, 'sub-own@example.com')

    def test_the_subject_survives_a_change_of_address(self):
        self._configure()
        self._prime_session()
        self._wire_provider(self._claims('old@example.com', sub='sub-7'))
        self._callback()
        person = oidc_sso.find_person_by_email('old@example.com')
        users = find_service(self.root, 'principals')['users']
        before = len(users)
        # an address the provider does not vouch for is not taken
        # over: the member signs in, under the address of before
        self._prime_session()
        self._wire_provider(self._claims('new@example.com', sub='sub-7'))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(person.email, 'old@example.com')
        self.assertIsNone(oidc_sso.pending_address(person))
        # vouched for, it is still what the provider SAYS: the member
        # signs in, the account keeps its address until its holder
        # has shown they read the new one
        self._prime_session()
        self._wire_provider(self._claims(
            'new@example.com', sub='sub-7', email_verified=True))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(users), before)
        self.assertEqual(person.email, 'old@example.com')
        self.assertEqual(
            oidc_sso.pending_address(person)['address'], 'new@example.com')
        self.assertIs(
            oidc_sso.find_person_by_subject(self.root, 'sub-7'), person)
        token = self._address_token(self._outbox()[-1])
        self.assertIsNone(
            oidc_sso.confirm_address(self.request, person, token))
        self.assertEqual(person.email, 'new@example.com')
        self.assertIs(
            oidc_sso.find_person_by_email('new@example.com'), person)

    def test_the_password_form_is_closed_to_bound_accounts(self):
        allowed = oidc_sso.local_login_allowed
        person = self._make_member('form@example.com')
        self.assertTrue(allowed(self.request, person))
        self._configure()
        self.assertTrue(allowed(self.request, person))
        oidc_sso.bind_subject(self.root, person, 'sub-form')
        self.assertFalse(allowed(self.request, person))
        grant_roles(person, roles=('SiteAdmin',))
        self.assertTrue(allowed(self.request, person))
        other = self._make_member('form2@example.com')
        oidc_sso.bind_subject(self.root, other, 'sub-form2')
        self.request.registry.settings['oidc_sso.local_login'] = 'true'
        self.assertTrue(allowed(self.request, other))

    # --------------------------------------------- open sessions re-proved

    def _event(self, person, method='GET', xhr=False, opened=True):
        """A request of ``person``; ``opened``: in a browser session
        the connector opened for that account."""
        class Event(object):
            pass
        event = Event()
        event.request = self.request
        self.request.user = person
        self.request.method = method
        self.request.is_xhr = xhr
        self.request.matched_route = None
        self.request.session.pop(oidc_sso.SESSION_ACCOUNT, None)
        if opened and person is not None:
            oidc_sso.mark_session(self.request, person)
        return event

    def _bound(self, email, age):
        person = self._make_member(email)
        oidc_sso.bind_subject(self.root, person, 'sub-' + email)
        person.oidc_sso_checked_at = datetime.datetime.now(
            tz=pytz.UTC) - datetime.timedelta(seconds=age)
        return person

    def test_a_fresh_session_is_left_alone(self):
        self._configure(recheck_after='3600', **self.COOP)
        person = self._bound('fresh@example.com', 60)
        self.assertIsNone(oidc_sso.recheck_session(self._event(person)))

    def test_a_stale_page_load_goes_back_through_keycloak(self):
        self._configure(recheck_after='3600', **self.COOP)
        person = self._bound('stale@example.com', 4000)
        with self.assertRaises(HTTPFound) as caught:
            oidc_sso.recheck_session(self._event(person))
        self.assertIn('/oidcsso/login', caught.exception.location)

    def test_a_stale_post_is_let_through_then_refused(self):
        self._configure(recheck_after='3600', **self.COOP)
        person = self._bound('post@example.com', 4000)
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, method='POST')))
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, xhr=True)))
        person.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        with self.assertRaises(HTTPForbidden):
            oidc_sso.recheck_session(self._event(person, method='POST'))

    def test_the_recheck_spares_local_accounts_and_open_gates(self):
        self._configure(recheck_after='3600', **self.COOP)
        local = self._make_member('local@example.com')
        self.assertIsNone(oidc_sso.recheck_session(self._event(local)))
        self.assertIsNone(oidc_sso.recheck_session(self._event(None)))
        admin = self._bound('boss@example.com', 99999)
        grant_roles(admin, roles=('SiteAdmin',))
        self.assertIsNone(oidc_sso.recheck_session(self._event(admin)))
        # no gate, nothing to re-prove
        del self.request.registry.settings['oidc_sso.required_values']
        person = self._bound('nogate@example.com', 99999)
        self.assertEqual(oidc_sso.recheck_delay(self.request.registry), 0)
        self.assertIsNone(oidc_sso.recheck_session(self._event(person)))

    # ---------------------------------------- reading is not contributing

    LEVELS = {'required_claim': 'groups',
              'required_values': 'communityMembersGroup',
              'participant_values': 'cooperatorsGroup'}
    ORDINARY = ['/communityMembersGroup']
    COOPERATOR = ['/communityMembersGroup', '/cooperatorsGroup']

    def _sign_in(self, email, groups, **extra):
        self._prime_session()
        self._wire_provider(self._claims(
            email, groups=groups, email_verified=True, **extra))
        response = self._callback()
        person = oidc_sso.find_person_by_email(email)
        if person is not None and '@@login' not in response.location:
            self.request.user = person
        return response, person

    def _uids(self, context):
        return set(action.process_id + '.' + action.node_id
                   for action in getAllBusinessAction(
                       context, self.request))

    def _create_idea(self, title):
        actions = getAllBusinessAction(
            self.root, self.request, process_id='ideamanagement',
            node_id='creatandpublish')
        self.assertTrue(actions, 'the account cannot create an idea')
        actions[0].execute(self.root, self.request, {
            '_object_data': Idea(title=title, text='Text',
                                 keywords=['k1'])})
        return self.root.ideas[-1]

    def test_an_ordinary_member_signs_in_as_a_reader(self):
        self._configure(**self.LEVELS)
        response, person = self._sign_in('ord@example.com', self.ORDINARY)
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertIs(person.oidc_sso_participant, False)
        self.assertTrue(oidc_sso.is_reader(person))
        self.assertFalse(participation.can_participate())
        # the account exists and is active: it is the right to write
        # that is missing, not the account
        self.assertIn('active', person.state)

    def test_a_reader_reads_and_writes_nothing(self):
        self._configure(**self.LEVELS)
        self.request.user = self.admin
        idea = self._create_idea('Published by someone else')
        _, person = self._sign_in('ord@example.com', self.ORDINARY)
        on_root = self._uids(self.root)
        on_idea = self._uids(idea)
        self.assertIn('ideamanagement.see', on_idea)
        for uid in ('ideamanagement.creat',
                    'ideamanagement.creatandpublish',
                    'questionmanagement.creat',
                    'proposalmanagement.creat'):
            self.assertNotIn(uid, on_root)
        for uid in ('ideamanagement.comment', 'ideamanagement.support',
                    'ideamanagement.oppose', 'ideamanagement.duplicate',
                    'novaideoabstractprocess.select',
                    'reportsmanagement.report'):
            self.assertNotIn(uid, on_idea)
        # nothing a reader is offered is outside the reader's list
        for context in (self.root, idea, person):
            for action in getAllBusinessAction(context, self.request):
                self.assertTrue(
                    participation.reader_may_run(action._class_),
                    action._class_.__name__)

    def test_a_cooperator_contributes(self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('coop@example.com', self.COOPERATOR)
        self.assertIs(person.oidc_sso_participant, True)
        self.assertFalse(oidc_sso.is_reader(person))
        idea = self._create_idea('A Cooperator idea')
        self.assertIs(idea.author, person)
        self.assertIn('ideamanagement.comment', self._uids(idea))

    def test_the_right_follows_the_status_on_the_same_account(self):
        """Ordinary -> Cooperator -> ordinary: one account, reading
        never lost, contributions kept, writing follows the status."""
        self._configure(**self.LEVELS)
        _, person = self._sign_in('path@example.com', self.ORDINARY)
        self.assertNotIn('ideamanagement.creatandpublish',
                         self._uids(self.root))
        # the member buys a share and pays the yearly contribution
        _, again = self._sign_in('path@example.com', self.COOPERATOR)
        self.assertIs(again, person)
        idea = self._create_idea('Written while a Cooperator')
        # the contribution lapses
        _, again = self._sign_in('path@example.com', self.ORDINARY)
        self.assertIs(again, person)
        self.assertNotIn('ideamanagement.creatandpublish',
                         self._uids(self.root))
        on_idea = self._uids(idea)
        self.assertIn('ideamanagement.see', on_idea)
        # not even on the member's own idea
        self.assertNotIn('ideamanagement.comment', on_idea)
        self.assertNotIn('ideamanagement.edit', on_idea)
        # what was contributed stays, under the same name
        self.assertIn(idea, self.root.ideas)
        self.assertIs(idea.author, person)
        self.assertTrue(has_role(user=person, role=('Owner', idea)))
        self.assertEqual(len(oidc_sso.find_persons_by_email(
            'path@example.com')), 1)

    def test_the_api_obeys_the_same_rule(self):
        from novaideo.graphql.util import get_action
        from novaideo.graphql.views import auth_user
        self._configure(recheck_after='3600', **self.LEVELS)
        _, person = self._sign_in('api@example.com', self.ORDINARY)
        person.api_token = 'tok-api'
        person.reindex()
        # the token authenticates the account ...
        self.request.user = None
        self.assertIs(auth_user('tok-api', self.request), person)
        # ... and the mutations find no action to run for a reader
        for action_id in ('ideamanagement.creat',
                          'ideamanagement.creatandpublish'):
            self.assertIsNone(
                get_action(action_id, self.root, self.request))
        self._sign_in('api@example.com', self.COOPERATOR)
        self.assertIsNotNone(get_action(
            'ideamanagement.creatandpublish', self.root, self.request))
        # a token is never re-proved: it dies with the proof
        person.oidc_sso_checked_at -= datetime.timedelta(seconds=8000)
        self.request.user = None
        self.assertIsNone(auth_user('tok-api', self.request))

    def test_the_json_login_is_closed_to_bound_accounts(self):
        from novaideo.graphql.views import login

        def json_login(identifier):
            self.request.user = None
            self.request.body = json.dumps(
                {'login': identifier, 'password': 'adapass'}
            ).encode('utf-8')
            return login(self.root, self.request)

        self._configure(**self.LEVELS)
        local = self._make_member('jsonlocal@example.com')
        bound = self._make_member('jsonbound@example.com')
        oidc_sso.bind_subject(self.root, bound, 'sub-jsonbound')
        self.assertTrue(json_login('jsonlocal@example.com')['status'])
        self.assertFalse(json_login('jsonbound@example.com')['status'])
        self.assertIsNone(getattr(bound, 'api_token', None))
        # the local account came in, as a reader
        self.assertTrue(oidc_sso.is_reader(local))

    def test_local_accounts_obey_the_same_rule(self):
        local = self._make_member('hist@example.com')
        self.assertFalse(oidc_sso.is_reader(local))  # plugin inert
        self._configure(required_values='communityMembersGroup')
        self.assertFalse(oidc_sso.is_reader(local))  # no second level
        self._configure(**self.LEVELS)
        self.assertTrue(oidc_sso.is_reader(local))
        self.request.user = local
        self.assertNotIn('ideamanagement.creatandpublish',
                         self._uids(self.root))
        # neither a visitor nor the site administrator is a reader
        self.assertFalse(oidc_sso.is_reader(None))
        self.assertFalse(oidc_sso.is_reader(self.admin))
        boss = self._make_member('boss2@example.com')
        grant_roles(boss, roles=('SiteAdmin',))
        self.assertFalse(oidc_sso.is_reader(boss))
        # a transition switch, off by default
        self.request.registry.settings[
            'oidc_sso.local_participation'] = 'true'
        self.assertFalse(oidc_sso.is_reader(local))
        self.request.invalidate_cache = True
        self.assertIn('ideamanagement.creatandpublish',
                      self._uids(self.root))

    def test_the_right_lapses_with_the_proof(self):
        self._configure(recheck_after='3600', **self.LEVELS)
        person = self._bound('lapse@example.com', 60)
        person.oidc_sso_participant = True
        self.assertFalse(oidc_sso.is_reader(person))
        person.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        self.assertTrue(oidc_sso.is_reader(person))
        # a post is served as a reader's, not turned away, until twice
        # the delay
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, method='POST')))

    def test_every_action_is_guarded_unless_listed(self):
        """Refusing is the default: an action is open to readers only
        when its name says so."""
        participation.guard_actions()
        classes = [cls for cls in participation._all_subclasses(
            BusinessAction) if cls.__module__.startswith('novaideo.')]
        self.assertGreater(len(classes), 200)
        opened = set()
        for cls in classes:
            check = cls.processsecurity_validation
            guarded = hasattr(check, participation.GUARD_MARK)
            self.assertEqual(
                guarded, not participation.reader_may_run(cls),
                cls.__module__ + '.' + cls.__name__)
            # ... and where the action is run, the same way
            self.assertEqual(
                hasattr(cls.execute, participation.EXECUTE_MARK), guarded,
                cls.__module__ + '.' + cls.__name__)
            if not guarded:
                opened.add(cls.__name__)
        self.assertEqual(
            set(name for name in opened if not name.startswith('See')),
            set(participation.READER_ACTIONS))
        self.assertEqual(participation.guard_actions(), 0)  # idempotent

    def test_a_reader_is_refused_where_actions_are_run(self):
        """The form library hands a view its actions unvalidated and
        runs them without a second look: a view that forgets to
        validate must not open an action to a reader."""
        from novaideo.content.processes.idea_management.behaviors import (
            CreateIdea)
        self._configure(**self.LEVELS)
        _, reader = self._sign_in('ord@example.com', self.ORDINARY)
        count = len(self.root.ideas)
        action = CreateIdea.get_instance(
            self.root, self.request, validate=False)
        self.assertIsNotNone(action)
        with self.assertRaises(participation.ReadOnlyAccount):
            action.execute(self.root, self.request, {
                '_object_data': Idea(title='Smuggled', text='Text',
                                     keywords=['k1'])})
        self.assertEqual(len(self.root.ideas), count)
        # what the site does by itself is not the reader's action
        with participation.site_acts():
            action.execute(self.root, self.request, {
                '_object_data': Idea(title='By the site', text='Text',
                                     keywords=['k1'])})
        self.assertEqual(len(self.root.ideas), count + 1)
        # and a contributor is not concerned
        _, coop = self._sign_in('coop@example.com', self.COOPERATOR)
        action.execute(self.root, self.request, {
            '_object_data': Idea(title='Welcome', text='Text',
                                 keywords=['k1'])})
        self.assertEqual(len(self.root.ideas), count + 2)

    def _json_idea(self, **params):
        from novaideo.views.idea_management.create_idea import (
            CreateIdeaView_Json)
        self.request.invalidate_cache = True
        own, self.request.params = self.request.params, dict(params)
        try:
            return CreateIdeaView_Json(self.root, self.request)()
        finally:
            self.request.params = own

    def test_the_json_creation_of_an_idea_is_validated(self):
        # @@ideasmanagement?op=creat_idea ran its action unvalidated
        self._configure(**self.LEVELS)
        _, reader = self._sign_in('ord@example.com', self.ORDINARY)
        count = len(self.root.ideas)
        self.assertEqual(self._json_idea(
            op='creat_idea', title='Smuggled', text='Text'), {})
        self.assertEqual(len(self.root.ideas), count)
        # nor by a visitor
        self.request.user = None
        self.assertEqual(self._json_idea(
            op='creat_idea', title='Smuggled', text='Text'), {})
        self.assertEqual(len(self.root.ideas), count)
        # a Cooperator creates one, as the proposal form expects
        _, coop = self._sign_in('coop@example.com', self.COOPERATOR)
        answer = self._json_idea(
            op='creat_idea', title='Wanted', text='Text')
        self.assertEqual(answer.get('title'), 'Wanted')
        self.assertEqual(len(self.root.ideas), count + 1)
        self.assertIs(self.root.ideas[-1].author, coop)

    def test_the_json_view_serves_no_idea_one_may_not_see(self):
        # @@ideasmanagement?op=get_idea served the text of any object
        from substanced.util import get_oid
        self._configure(**self.LEVELS)
        _, author = self._sign_in('coop@example.com', self.COOPERATOR)
        draft = self._create_draft('Not ready')
        draft.text = 'For my eyes only'
        answer = self._json_idea(op='get_idea', oid=str(get_oid(draft)))
        self.assertIn('For my eyes only', answer.get('body', ''))
        for groups in (self.ORDINARY, self.COOPERATOR):
            self._sign_in('other@example.com', groups)
            self.assertEqual(self._json_idea(
                op='get_idea', oid=str(get_oid(draft))), {})
        self.request.user = None
        self.assertEqual(self._json_idea(
            op='get_idea', oid=str(get_oid(draft))), {})
        # not an idea at all: the account of somebody
        self.request.user = author
        self.assertEqual(self._json_idea(
            op='get_idea', oid=str(get_oid(author))), {})

    def _correction(self, proposal, text):
        """A correction of ``proposal`` under vote, made by the
        current account through the action itself."""
        from dace.util import find_service as dace_service
        from novaideo.content.correction import Correction
        from novaideo.content.processes.work_mode_processes.\
            correction_work_mode_process.behaviors import CorrectProposal
        group = proposal.working_group
        group.state = PersistentList(['active'])
        group.first_improvement_cycle = False
        if 'amendable' not in proposal.state:
            proposal.state.append('amendable')
        definition = dace_service(
            'process_definition_container').get_definition(
                'correctionworkmodeprocess')
        process = definition()
        process.__name__ = process.id
        dace_service('runtime').addtoproperty('processes', process)
        process.defineGraph(definition)
        process.execution_context.add_created_entity('proposal', proposal)
        process.execute()
        self.request.invalidate_cache = True
        action = CorrectProposal.get_instance(proposal, self.request)
        self.assertIsNotNone(action, 'the member cannot correct')
        action.execute(proposal, self.request, {
            '_object_data': Correction(
                title=proposal.title, text=text,
                description=getattr(proposal, 'description', ''))})
        correction = proposal.corrections[-1]
        self.assertIn('in process', correction.state)
        self.assertTrue(correction.corrections)
        return correction

    def _correct_all(self, correction, vote='false'):
        from novaideo.views.work_mode_processes.\
            correction_work_mode_process.correct_item import (
                CorrectAllItemsView)
        self.request.invalidate_cache = True
        own, self.request.params = self.request.params, {'vote': vote}
        try:
            return CorrectAllItemsView(correction, self.request)()
        finally:
            self.request.params = own

    def test_voting_on_all_the_corrections_is_validated(self):
        """@@correctallitems has its own __call__ and never validated
        its action: a member of the working group voted on every item
        whatever their right to contribute and the state of the
        proposal."""
        from substanced.util import get_oid
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        _, author = self._sign_in('wg-author@example.com', self.COOPERATOR)
        grant_roles(author, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('To be corrected')
        group = proposal.working_group
        _, member = self._sign_in('wg-member@example.com', self.COOPERATOR)
        group.addtoproperty('members', member)
        grant_roles(member, (('Participant', proposal),))
        self.request.user = author
        proposal.description = 'What it is about'
        correction = self._correction(
            proposal, '<p>text with one more word</p>')
        votes = lambda: sorted(
            (item, list(data['favour']), list(data['against']))
            for item, data in correction.corrections.items())
        before, text = votes(), proposal.text
        self.assertTrue(all(
            against == [] and favour == [get_oid(author)]
            for _, favour, against in before))
        # the member is no longer a Cooperator: still in the group,
        # still a Participant, but a reader
        self._sign_in('wg-member@example.com', self.ORDINARY)
        self.assertTrue(has_role(
            user=member, role=('Participant', proposal)))
        self.assertRaises(HTTPForbidden, self._correct_all, correction)
        self.assertEqual(votes(), before)
        # a Cooperator again, but the proposal is no longer amendable
        self._sign_in('wg-member@example.com', self.COOPERATOR)
        proposal.state.remove('amendable')
        self.assertRaises(HTTPForbidden, self._correct_all, correction)
        self.assertEqual(votes(), before)
        self.assertEqual(proposal.text, text)
        # ... and when everything allows it, the vote is taken
        proposal.state.append('amendable')
        answer = self._correct_all(correction)
        self.assertIn('body', answer)
        self.assertTrue(all(
            against == [get_oid(member)] for _, _, against in votes()))
        # accepting or rejecting a correction is a vote: a site
        # administrator who is no Cooperator administers the site,
        # and does not vote
        from dace.relations import invalidate_cache
        self._sign_in('wg-member@example.com', self.ORDINARY)
        grant_roles(member, roles=('SiteAdmin',))
        invalidate_cache()
        self.assertFalse(oidc_sso.is_reader(member))
        self.assertFalse(oidc_sso.may_vote(member))
        self.assertRaises(HTTPForbidden, self._correct_all, correction)
        self._sign_in('wg-member@example.com', self.COOPERATOR)
        invalidate_cache()
        self.assertIn('body', self._correct_all(correction))

    # ------------------------------------- adopting a pre-existing account

    def test_adoption_ignores_the_case_of_the_address(self):
        self._configure(**self.LEVELS)
        legacy = self._make_member('Ada.Lovelace@Example.COM')
        _, person = self._sign_in(
            'ada.lovelace@example.com', self.COOPERATOR)
        self.assertIs(person, legacy)
        self.assertEqual(legacy.oidc_sso_sub,
                         'sub-ada.lovelace@example.com')
        self.assertEqual(len(oidc_sso.find_persons_by_email(
            'ADA.lovelace@example.com')), 1)

    def test_a_pseudonym_never_answers_for_an_address(self):
        self._configure(**self.LEVELS)
        squatter = self._make_member(
            'squatter@example.com', pseudonym='victim@example.com')
        self.assertEqual(
            oidc_sso.find_persons_by_email('victim@example.com'), [])
        _, person = self._sign_in('victim@example.com', self.COOPERATOR)
        self.assertIsNot(person, squatter)
        self.assertFalse(oidc_sso.is_sso_account(squatter))

    def test_an_address_carried_twice_adopts_nothing(self):
        self._configure(**self.LEVELS)
        first = self._make_member('twin@example.com')
        second = self._make_member('Twin@Example.com')
        response, person = self._sign_in(
            'twin@example.com', self.COOPERATOR)
        self.assertIn('@@login', response.location)
        self.assertIsNone(person)
        self.assertFalse(oidc_sso.is_sso_account(first))
        self.assertFalse(oidc_sso.is_sso_account(second))
        self.assertEqual(len(oidc_sso.find_persons_by_email(
            'twin@example.com')), 2)

    # ------------------------------------------------ rights withdrawn

    def test_leaving_the_community_closes_every_session_and_token(self):
        from novaideo.graphql.views import auth_user
        # no delay at all: a recorded departure does not wait for one
        self._configure(recheck_after='0', **self.LEVELS)
        _, person = self._sign_in('gone@example.com', self.COOPERATOR)
        person.api_token = 'tok-gone'
        person.reindex()
        self.assertFalse(oidc_sso.access_revoked(person))
        self.assertIsNone(oidc_sso.recheck_session(self._event(person)))
        # Keycloak now says the member left — seen from another browser
        response, _ = self._sign_in('gone@example.com', ['/someGroup'])
        self.assertIn('@@login', response.location)
        self.assertTrue(oidc_sso.access_revoked(person))
        self.assertTrue(oidc_sso.is_reader(person))
        # the sessions left open are closed at their next request
        with self.assertRaises(HTTPFound) as caught:
            oidc_sso.recheck_session(self._event(person))
        self.assertIn('/oidcsso/login', caught.exception.location)
        with self.assertRaises(HTTPForbidden):
            oidc_sso.recheck_session(self._event(person, method='POST'))
        with self.assertRaises(HTTPForbidden):
            oidc_sso.recheck_session(self._event(person, xhr=True))
        # ... and so is the token
        self.request.user = None
        self.assertIsNone(auth_user('tok-gone', self.request))
        self.assertIsNone(self.request.user)
        # the member comes back: same account, everything reopens
        _, again = self._sign_in('gone@example.com', self.ORDINARY)
        self.assertIs(again, person)
        self.assertFalse(oidc_sso.access_revoked(person))
        self.assertIsNone(oidc_sso.recheck_session(self._event(person)))
        self.request.user = None
        self.assertIs(auth_user('tok-gone', self.request), person)

    def test_a_demotion_is_recorded_before_anything_can_stop_the_login(
            self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('noaddr@example.com', self.COOPERATOR)
        self.assertFalse(oidc_sso.is_reader(person))
        # ordinary member now, and the provider sends no address
        self._prime_session()
        claims = self._claims('noaddr@example.com', groups=self.ORDINARY)
        del claims['email']
        self._wire_provider(claims, userinfo={
            'sub': claims['sub'], 'groups': self.ORDINARY})
        response = self._callback()
        self.assertIs(person.oidc_sso_participant, False)
        self.assertTrue(oidc_sso.is_reader(person))
        # a bound account is known by its subject: its holder comes in
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(person.email, 'noaddr@example.com')
        # a disabled account is demoted all the same
        _, person = self._sign_in('off@example.com', self.COOPERATOR)
        person.state.remove('active')
        response, _ = self._sign_in('off@example.com', self.ORDINARY)
        self.assertIn('@@login', response.location)
        self.assertIs(person.oidc_sso_participant, False)

    def test_readers_are_not_drawn_as_electors(self):
        from novaideo.views.filter import get_random_users
        self._configure(**self.LEVELS)
        _, coop = self._sign_in('draw-c@example.com', self.COOPERATOR)
        _, reader = self._sign_in('draw-r@example.com', self.ORDINARY)
        local = self._make_member('draw-l@example.com')
        # a proof of last month still holds the right: voting renews it
        coop.oidc_sso_checked_at -= datetime.timedelta(days=30)
        self.assertTrue(oidc_sso.is_reader(coop))
        self.assertTrue(oidc_sso.holds_participation(coop))
        for _ in range(5):
            drawn = get_random_users(50)
            self.assertIn(coop, drawn)
            self.assertNotIn(reader, drawn)
            self.assertNotIn(local, drawn)
        # without the second level, everyone active is in the pool
        del self.request.registry.settings['oidc_sso.participant_values']
        drawn = get_random_users(50)
        self.assertIn(reader, drawn)
        self.assertIn(local, drawn)

    # --------------------------------------- the API token of an SSO account

    def _token_action(self, person):
        self.request.user = person
        actions = getAllBusinessAction(
            person, self.request, process_id='usermanagement',
            node_id='get_api_token')
        self.assertTrue(actions, 'the token action is not offered')
        return actions[0]

    def test_an_sso_account_gets_its_token_after_reauthentication(self):
        self._configure(**self.LEVELS)
        # an ordinary member: reading through the API is theirs too
        _, person = self._sign_in('tok@example.com', self.ORDINARY)
        action = self._token_action(person)
        # no password works, the local one is random
        action.execute(person, self.request, {'password': 'guess'})
        self.assertIsNone(getattr(person, 'api_token', None))
        action.execute(person, self.request, {})
        self.assertIsNone(getattr(person, 'api_token', None))
        # the re-authentication is asked for ...
        self.request.GET.clear()
        self.request.GET['reauth'] = '1'
        location = oidc_sso.begin_login(self.request).location
        self.assertIn('prompt=login', location)
        self.assertIn('max_age=0', location)
        # ... a session Keycloak merely remembered does not count ...
        import time
        self._begun()
        self._wire_provider(self._claims(
            'tok@example.com', groups=self.ORDINARY,
            auth_time=time.time() - 3600))
        self.assertIn('@@login', self._callback().location)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))
        # ... one of this very moment does, once
        self.request.GET['reauth'] = '1'
        oidc_sso.begin_login(self.request)
        self._begun()
        self._wire_provider(self._claims(
            'tok@example.com', groups=self.ORDINARY,
            auth_time=time.time()))
        self._callback()
        self.assertTrue(oidc_sso.reauthenticated(self.request, person))
        other = self._make_member('tok2@example.com')
        oidc_sso.bind_subject(self.root, other, 'sub-tok2')
        self.assertFalse(oidc_sso.reauthenticated(self.request, other))
        self.request.invalidate_cache = True
        # the proof lives on the account, not in the cookie: a second
        # request that still carries the cookie of before the first
        # one finds it spent
        replayed = dict(self.request.session)
        self._token_action(person).execute(person, self.request, {})
        first = person.api_token
        self.assertTrue(first)
        self.assertIsNone(person.oidc_sso_reauth)
        self.request.session.update(replayed)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))
        self._token_action(person).execute(person, self.request, {})
        self.assertEqual(person.api_token, first)
        # an ordinary login round trip is not a re-authentication
        self._sign_in('tok@example.com', self.ORDINARY)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))

    def _reauthenticate(self, email, groups, auth_age=0, began_ago=0):
        import time
        self.request.GET.clear()
        self.request.GET['reauth'] = '1'
        oidc_sso.begin_login(self.request)
        self._begun(began_ago=began_ago)
        self._wire_provider(self._claims(
            email, groups=groups, email_verified=True,
            auth_time=time.time() - auth_age))
        return self._callback()

    def test_one_deadline_counted_from_the_authentication(self):
        import time
        self._configure(**self.LEVELS)
        _, person = self._sign_in('clock@example.com', self.ORDINARY)
        # authenticated two minutes BEFORE the request for it left:
        # that is the remembered session, however recent
        response = self._reauthenticate(
            'clock@example.com', self.ORDINARY, auth_age=120)
        self.assertIn('@@login', response.location)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))
        # a provider clock a few seconds behind is tolerated
        self._reauthenticate('clock@example.com', self.ORDINARY,
                             auth_age=oidc_sso.CLOCK_SKEW - 10)
        self.assertTrue(oidc_sso.reauthenticated(self.request, person))
        # the member took four minutes at the provider: one minute is
        # left here, not five more
        self._reauthenticate('clock@example.com', self.ORDINARY,
                             auth_age=240, began_ago=250)
        deadline = person.oidc_sso_reauth[1]
        self.assertLess(deadline - time.time(), 61)
        self.assertGreater(deadline - time.time(), 50)
        # ... and past the deadline nothing is left
        person.oidc_sso_reauth = (person.oidc_sso_reauth[0],
                                  time.time() - 1)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))
        self._token_action(person).execute(person, self.request, {})
        self.assertIsNone(getattr(person, 'api_token', None))

    def test_every_bound_account_may_confirm_through_the_sso(self):
        self._configure(**self.LEVELS)
        _, boss = self._sign_in('root@example.com', self.COOPERATOR)
        grant_roles(boss, roles=('SiteAdmin',))
        # the administrator keeps the password door ...
        self.assertTrue(oidc_sso.local_login_allowed(self.request, boss))
        # ... and does not know the random password behind it
        self.assertTrue(oidc_sso.confirms_through_sso(self.request, boss))
        self.request.invalidate_cache = True
        self._token_action(boss).execute(boss, self.request, {})
        self.assertIsNone(getattr(boss, 'api_token', None))
        self._reauthenticate('root@example.com', self.COOPERATOR)
        self._token_action(boss).execute(boss, self.request, {})
        first = boss.api_token
        self.assertTrue(first)
        # a password, where one was set, still works for them
        boss.set_password('known-pass')
        self._token_action(boss).execute(
            boss, self.request, {'password': 'known-pass'})
        self.assertNotEqual(boss.api_token, first)
        # same thing for any bound account once local_login is on
        self.request.registry.settings['oidc_sso.local_login'] = 'true'
        _, person = self._sign_in('both@example.com', self.ORDINARY)
        self.assertTrue(
            oidc_sso.confirms_through_sso(self.request, person))
        self._reauthenticate('both@example.com', self.ORDINARY)
        self.request.invalidate_cache = True
        self._token_action(person).execute(person, self.request, {})
        self.assertTrue(person.api_token)

    def test_a_local_account_still_gets_its_token_with_its_password(self):
        self._configure(**self.LEVELS)
        local = self._make_member('toklocal@example.com')
        action = self._token_action(local)
        action.execute(local, self.request, {'password': 'wrong'})
        self.assertIsNone(getattr(local, 'api_token', None))
        action.execute(local, self.request, {'password': 'adapass'})
        self.assertTrue(local.api_token)

    def test_a_stale_form_does_not_cancel_the_confirmation(self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('two@example.com', self.ORDINARY)
        self._reauthenticate('two@example.com', self.ORDINARY)
        confirmed = dict(self.request.session)
        record = person.oidc_sso_reauth
        # another browser of the same member posts an old form: it
        # does not carry the confirmation, or carries a former one
        for stale in (None, 'ticket-of-yesterday'):
            self.request.session.pop(oidc_sso.SESSION_REAUTH_NONCE, None)
            if stale:
                self.request.session[oidc_sso.SESSION_REAUTH_NONCE] = stale
            self._token_action(person).execute(person, self.request, {})
            self.assertIsNone(getattr(person, 'api_token', None))
            self.assertEqual(person.oidc_sso_reauth, record)
        # the browser that confirmed still gets its token, once
        self.request.session.update(confirmed)
        self._token_action(person).execute(person, self.request, {})
        self.assertTrue(person.api_token)
        self.assertIsNone(person.oidc_sso_reauth)

    # ------------------------------------------- no elector, no decision

    def _create_draft(self, title):
        actions = getAllBusinessAction(
            self.root, self.request, process_id='ideamanagement',
            node_id='creat')
        actions[0].execute(self.root, self.request, {
            '_object_data': Idea(title=title, text='Text',
                                 keywords=['k1'])})
        return self.root.ideas[-1]

    def _submit(self, idea):
        submit = getAllBusinessAction(
            idea, self.request, process_id='ideamanagement',
            node_id='submit')
        self.assertTrue(submit, 'the idea cannot be submitted')
        submit[0].execute(idea, self.request, {})

    def _submit_idea(self, title):
        idea = self._create_draft(title)
        self._submit(idea)
        return idea

    def test_without_elector_the_file_waits_for_one(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']
        _, author = self._sign_in('hold-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Held')
        # nobody to vote: neither published nor refused, it waits
        self.assertEqual(list(idea.state), ['submitted'])
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root),
                         [('idea', get_oid(idea))])
        # a reader is no elector, the author is not their own
        self._sign_in('hold-r@example.com', self.ORDINARY)
        self._sign_in('hold-a@example.com', self.COOPERATOR)
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        # a Cooperator signs in: the ballot starts, with them in it
        _, elector = self._sign_in('hold-c@example.com', self.COOPERATOR)
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(list(idea.state), ['submitted'])
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertTrue(has_role(
            user=elector, role=('LocalModerator', idea),
            ignore_superiors=True))

    def test_a_held_file_decided_meanwhile_is_dropped(self):
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']
        self._sign_in('gone-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Archived meanwhile')
        idea.state = PersistentList(['archived'])
        self._sign_in('gone-c@example.com', self.COOPERATOR)
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root), [])

    def test_a_ballot_that_cannot_start_leaves_the_sign_in_alone(self):
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']
        self._sign_in('boom-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Boom')

        def boom(context, request, root):
            context.state = PersistentList(['published'])
            raise RuntimeError('boom')

        saved = dict(moderation_hold.STARTERS)
        moderation_hold.STARTERS['idea'] = (__name__, '_boom')
        globals()['_boom'] = boom
        try:
            response, _ = self._sign_in(
                'boom-c@example.com', self.COOPERATOR)
        finally:
            moderation_hold.STARTERS.update(saved)
            del globals()['_boom']
        self.assertEqual(response.location, 'http://example.com/after')
        # rolled back, and still waiting
        self.assertEqual(list(idea.state), ['submitted'])
        self.assertEqual(len(moderation_hold.held(self.root)), 1)

    def test_another_ballot_does_not_stand_for_the_awaited_one(self):
        from novaideo import moderation_hold

        class Votes(object):
            def get_involved_collection(self, name):
                return ['the process an elector votes in']

        class Started(object):
            execution_context = Votes()
            ballots = ()

        class Node(object):
            def __init__(self, sub_processes=()):
                self.sub_processes = list(sub_processes)

        class Ballot(object):
            """A ballot process, as far as it is read here: its
            nodes, one of which carries what was started."""
            def __init__(self, id, started=True):
                self.id = id
                self.nodes = [
                    Node(), Node([Started()] if started else [])]

        class Content(object):
            __parent__ = object()
            state = ['published', 'reported']
            ballot_processes = [Ballot('workinggroupadmission')]

        content = Content()
        # a reported proposal under a vote of its working group still
        # waits for the ballot on its report
        self.assertTrue(moderation_hold.still_waiting(content, 'report'))
        content.ballot_processes = [Ballot('contentreportdecision')]
        self.assertFalse(moderation_hold.still_waiting(content, 'report'))
        # ... and so it does behind the shell of that ballot, which
        # an interrupted start left without anything to vote in
        content.ballot_processes = [
            Ballot('contentreportdecision', started=False)]
        self.assertTrue(moderation_hold.still_waiting(content, 'report'))
        content.ballot_processes = []
        content.state = ['published']
        self.assertFalse(moderation_hold.still_waiting(content, 'report'))

    def test_an_anonymous_author_is_not_their_own_elector(self):
        from novaideo.views.filter import get_random_users
        self._configure(**self.LEVELS)
        _, author = self._sign_in('mask-a@example.com', self.COOPERATOR)
        _, other = self._sign_in('mask-o@example.com', self.COOPERATOR)
        self.root.anonymisation = True
        mask = author.get_mask(self.root)
        self.assertIsNot(mask, author)
        for _ in range(5):
            drawn = get_random_users(50, [mask])
            self.assertNotIn(author, drawn)
            self.assertIn(other, drawn)

    def test_an_administrator_is_drawn_only_as_a_cooperator(self):
        from novaideo.views.filter import get_random_users
        self._configure(**self.LEVELS)
        boss = self._make_member('draw-boss@example.com')
        grant_roles(boss, roles=('SiteAdmin',))
        # every power of administration, and the right to contribute
        self.assertFalse(oidc_sso.is_reader(boss))
        self.assertTrue(oidc_sso.holds_participation(boss))
        # ... but no seat in a ballot without the status
        self.assertFalse(oidc_sso.may_be_drawn(boss))
        self.assertNotIn(boss, get_random_users(50))
        _, chief = self._sign_in('draw-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        self.assertIn(chief, get_random_users(50))
        _, chief = self._sign_in('draw-chief@example.com', self.ORDINARY)
        self.assertNotIn(chief, get_random_users(50))

    def test_the_text_of_a_proposal_can_be_normalized(self):
        # HTMLParser.unescape left Python in 3.9: creating a proposal
        # died in html_diff_wrapper.normalize_text
        import html_diff_wrapper
        self.assertEqual(
            html_diff_wrapper.normalize_text('<p>a &amp; b &eacute;</p>'),
            html_diff_wrapper.normalize_text('<p>a &amp; b \xe9</p>'))
        _, diff = html_diff_wrapper.render_html_diff(
            '<p>one</p>', '<p>one two</p>', 'x')
        self.assertIn('two', diff)

    def test_a_proposal_can_be_created_directly(self):
        from novaideo.content.proposal import Proposal
        self._configure(**self.LEVELS)
        # direct creation is the site administrators' (the others
        # start from an idea)
        _, boss = self._sign_in('prop@example.com', self.COOPERATOR)
        grant_roles(boss, roles=('SiteAdmin',))
        self.request.invalidate_cache = True
        actions = getAllBusinessAction(
            self.root, self.request, process_id='proposalmanagement',
            node_id='creat')
        self.assertTrue(actions, 'the account cannot create a proposal')
        actions[0].execute(self.root, self.request, {
            '_object_data': Proposal(
                title='P', text='<p>caf&eacute; &amp; th&eacute;</p>',
                keywords=['k1']),
            'related_ideas': []})
        proposal = self.root.proposals[-1]
        self.assertIn('draft', proposal.state)
        self.assertIn('caf\xe9 & th\xe9'.replace('&', '&amp;'),
                      proposal.text)

    def test_a_seat_in_any_ballot_is_a_cooperators(self):
        from novaideo.content.ballot import Ballot
        from novaideo.content.processes.ballot_processes import (
            vote_processsecurity_validation)
        self._configure(**self.LEVELS)
        _, coop = self._sign_in('seat-c@example.com', self.COOPERATOR)
        _, masked = self._sign_in('seat-m@example.com', self.COOPERATOR)
        # an administrator signed in as an ordinary member, and a
        # member of a working group who lost the status meanwhile
        _, boss = self._sign_in('seat-b@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        _, former = self._sign_in('seat-f@example.com', self.ORDINARY)
        self.root.anonymisation = True
        mask = masked.get_mask(self.root)
        former_mask = former.get_mask(self.root)
        self.assertFalse(oidc_sso.is_reader(boss))
        self.assertFalse(oidc_sso.may_vote(boss))
        # the college of a working group is its members: composed
        # here as the working-group ballots compose it
        members = [coop, boss, former, mask, former_mask]
        self.assertEqual(oidc_sso.eligible_electors(members),
                         [coop, mask])
        self.request.user = coop
        idea = self._create_idea('Subject of the ballot')
        ballot = Ballot('Referendum', members, [idea],
                        datetime.timedelta(days=1))
        idea.addtoproperty('ballots', ballot)
        self.assertEqual(list(ballot.report.electors), [coop, mask])

        # ... and a seat held from before does not vote
        ballot.report.addtoproperty('electors', boss)

        class Process(object):
            pass

        process = Process()
        process.ballot = ballot
        self.request.user = boss
        self.request.invalidate_cache = True
        self.assertFalse(
            vote_processsecurity_validation(process, idea))
        self.request.user = coop
        self.assertTrue(
            vote_processsecurity_validation(process, idea))

    def test_without_the_connector_nothing_is_held(self):
        from novaideo import moderation_hold
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']
        self.request.user = self._make_member('legacy@example.com')
        idea = self._submit_idea('Historical')
        # the first member of a site: published, as it always was
        self.assertIn('published', idea.state)
        self.assertEqual(moderation_hold.held(self.root), [])

    def _publish_own_proposal(self, title):
        from novaideo.content.proposal import Proposal
        self.request.invalidate_cache = True
        actions = getAllBusinessAction(
            self.root, self.request, process_id='proposalmanagement',
            node_id='creat')
        actions[0].execute(self.root, self.request, {
            '_object_data': Proposal(
                title=title, text='<p>text</p>', keywords=['k1']),
            'related_ideas': []})
        proposal = self.root.proposals[-1]
        publish = getAllBusinessAction(
            proposal, self.request, process_id='proposalmanagement',
            node_id='publish')
        self.assertTrue(publish, 'the author cannot publish')
        publish[0].execute(proposal, self.request, {
            'vote': False, 'elected': 'One week'})
        return proposal

    def test_publishing_is_not_voting(self):
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        # an administrator without the status publishes their
        # proposal, and their two first votes stay out of the ballots
        _, boss = self._sign_in('pub-boss@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('No seat')
        self.assertIn('published', proposal.state)
        group = proposal.working_group
        for ballot in (group.vp_ballot, group.duration_configuration_ballot):
            self.assertEqual(list(ballot.report.voters), [])
            self.assertEqual(list(ballot.ballot_box.votes), [])
        # a Cooperator's are written, as they always were
        _, chief = self._sign_in('pub-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('A seat')
        group = proposal.working_group
        for ballot in (group.vp_ballot, group.duration_configuration_ballot):
            self.assertEqual(list(ballot.report.voters), [chief])
            self.assertEqual(len(ballot.ballot_box.votes), 1)

    def test_votes_given_at_the_submission_follow_the_right_of_then(self):
        from novaideo.content.processes.proposal_management.behaviors \
            import author_may_vote, VOTE_RIGHT_KEY
        self._configure(**self.LEVELS)
        _, coop = self._sign_in('then-c@example.com', self.COOPERATOR)
        _, boss = self._sign_in('then-b@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        self.assertTrue(author_may_vote(coop, {VOTE_RIGHT_KEY: True}))
        self.assertFalse(author_may_vote(coop, {VOTE_RIGHT_KEY: False}))
        self.assertFalse(author_may_vote(boss, {VOTE_RIGHT_KEY: True}))
        # the status was lost during the moderation
        self._sign_in('then-c@example.com', self.ORDINARY)
        self.assertFalse(author_may_vote(coop, {VOTE_RIGHT_KEY: True}))

    def test_an_old_proof_is_drawn_but_does_not_vote(self):
        self._configure(recheck_after='3600', **self.LEVELS)
        _, chief = self._sign_in('old-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        self.assertTrue(oidc_sso.may_vote(chief))
        # the session of an administrator is never sent back to
        # Keycloak: the proof ages, and with it the right to vote
        chief.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        self.assertIsNone(oidc_sso.recheck_session(self._event(chief)))
        self.assertTrue(oidc_sso.may_be_drawn(chief))
        self.assertFalse(oidc_sso.may_vote(chief))
        mask = chief.get_mask(self.root)
        self.assertFalse(oidc_sso.may_vote(mask))
        # signing in again renews it
        self._sign_in('old-chief@example.com', self.COOPERATOR)
        self.assertTrue(oidc_sso.may_vote(chief))
        # a local account has no proof to renew
        self.request.registry.settings[
            'oidc_sso.local_participation'] = 'true'
        local = self._make_member('old-local@example.com')
        self.assertTrue(oidc_sso.may_vote(local))

    def _moderated(self):
        self._configure(**self.LEVELS)
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']

    @contextlib.contextmanager
    def _engine(self, fails_at, error=RuntimeError):
        """The voting engine fails while a ballot is built: before
        anything (``'process'``), once the ballot box is there
        (``'box'``), once the electors can vote, when they are told
        (``'electors'``), or once they were (``'told'``)."""
        from novaideo.content.ballot import Ballot
        from novaideo.content.processes import content_ballot_management
        from novaideo.content.processes.content_ballot_management import (
            behaviors as ballot_behaviors)
        run_ballot = Ballot.run_ballot
        start_proc = content_ballot_management.start_ballot_proc
        start = ballot_behaviors.StartBallot.start
        subclasses = {}

        def boom(*args, **kw):
            raise error('the engine is down (%s)' % fails_at)

        def box_then_boom(ballot, context=None):
            run_ballot(ballot, context)
            boom()

        def failing(method):
            if fails_at != 'told':
                return boom

            def told_then_boom(*args, **kw):
                method(*args, **kw)
                boom()

            return told_then_boom

        if fails_at == 'process':
            content_ballot_management.start_ballot_proc = boom
        elif fails_at == 'box':
            Ballot.run_ballot = box_then_boom
        else:
            # every ballot has its own first action: all of them
            for cls in _all_subclasses(ballot_behaviors.StartBallot):
                if 'start' in cls.__dict__:
                    subclasses[cls] = cls.__dict__['start']
                    cls.start = failing(subclasses[cls])
            ballot_behaviors.StartBallot.start = failing(start)
        try:
            yield
        finally:
            Ballot.run_ballot = run_ballot
            content_ballot_management.start_ballot_proc = start_proc
            ballot_behaviors.StartBallot.start = start
            for cls, method in subclasses.items():
                cls.start = method

    def _lose_the_request(self):
        """The request is thrown away, as after a write conflict or
        when its worker dies: its transaction, and what it had
        remembered of the roles (a replay is another request)."""
        from dace.relations import invalidate_cache
        transaction.abort()
        invalidate_cache()

    def _footprint(self, content):
        """What a ballot writes: on the content, in the engine, in
        the roles, and the timers armed for the commit."""
        from dace.util import find_service
        runtime = find_service('runtime')
        electors = [person for person in self.root['principals']['users'].values()
                    if has_role(user=person,
                                role=('LocalModerator', content),
                                ignore_superiors=True)] \
            if content is not None else []
        return (len(runtime.processes),
                len(getattr(content, 'ballots', ())),
                len(getattr(content, 'ballot_processes', ())),
                sorted(person.__name__ for person in electors),
                len(transaction.get()._after_commit))

    def test_a_ballot_is_started_in_one_transaction(self):
        self._moderated()
        self._sign_in('one-c@example.com', self.COOPERATOR)
        self._sign_in('one-a@example.com', self.COOPERATOR)
        idea = self._create_draft('One transaction')
        transaction.commit()
        before = self._footprint(idea)
        self._submit(idea)
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertNotEqual(self._footprint(idea), before)
        # nothing was committed on the way: the request that fails
        # or is replayed after a write conflict leaves no first half
        self._lose_the_request()
        self.assertEqual(list(idea.state), ['to work'])
        self.assertEqual(self._footprint(idea), before)
        # the replay starts from scratch, and ends with ONE ballot
        self._submit(idea)
        transaction.commit()
        self.assertEqual(list(idea.state), ['submitted'])
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)

    def test_a_replayed_creation_creates_one_idea(self):
        self._moderated()
        self._sign_in('replay-c@example.com', self.COOPERATOR)
        self._sign_in('replay-a@example.com', self.COOPERATOR)
        transaction.commit()
        ideas = len(self.root.ideas)
        # created, submitted, its ballot started... and the commit
        # of the request hits a write conflict: all of it is replayed
        self._create_idea('Replayed')
        self._lose_the_request()
        self.assertEqual(len(self.root.ideas), ideas)
        idea = self._create_idea('Replayed')
        transaction.commit()
        self.assertEqual(len(self.root.ideas), ideas + 1)
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)

    def test_a_replayed_sign_in_presents_its_code_once(self):
        self._moderated()
        transaction.commit()
        self._prime_session()
        self._wire_provider(self._claims(
            'twice@example.com', groups=self.COOPERATOR,
            email_verified=True))
        exchange = oidc_sso._exchange_code
        fetched = []

        def once(request, code, verifier=None):
            # an authorization code is redeemed once
            if self.exchanged:
                raise ValueError('invalid_grant: code not valid')
            return exchange(request, code, verifier=verifier)

        userinfo = oidc_sso._fetch_userinfo

        def counted(request, token):
            fetched.append(token)
            return userinfo(request, token)

        oidc_sso._exchange_code = once
        oidc_sso._fetch_userinfo = counted
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        # the commit of the request hits a write conflict (another
        # sign-in took up the same held file): pyramid_retry runs it
        # again — nothing is written, the session is the cookie's
        # again, the WSGI environ is the same
        self._lose_the_request()
        self.assertIsNone(
            oidc_sso.find_person_by_email('twice@example.com'))
        self._prime_session()
        response = self._callback(replay=True)
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(self.exchanged), 1)
        self.assertEqual(len(fetched), 1)
        person = oidc_sso.find_person_by_email('twice@example.com')
        self.assertTrue(oidc_sso.holds_participation(person))
        # nothing of the tokens shows when the environ is printed
        self.assertNotIn('at-123', repr(self.request.environ))
        # another request cannot ride on it: the code is spent
        self._prime_session()
        response = self._callback()
        self.assertIn('@@login', response.location)
        # nor can another code, in the same request, reuse the answer
        self._prime_session()
        self.exchanged[:] = []
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self._prime_session()
        response = self._callback(code='code-2', replay=True)
        self.assertIn('@@login', response.location)

    def test_a_start_under_way_is_not_seen_by_the_others(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('seen-c@example.com', self.COOPERATOR)
        self._sign_in('seen-a@example.com', self.COOPERATOR)
        idea = self._create_draft('Under way')
        transaction.commit()
        self._submit(idea)
        self.assertEqual(len(idea.ballot_processes), 1)
        # another request, at this very moment (a Cooperator signing
        # in, say): for it the idea is not even submitted — there is
        # no attempt to take up, to finish or to clean
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            manager.begin()
            other_root = connection.root()['app_root']
            other = connection.get(idea._p_oid)
            self.assertEqual(list(other.state), ['to work'])
            self.assertEqual(len(other.ballot_processes), 0)
            self.assertEqual(moderation_hold.held(other_root), [])
            transaction.commit()
            manager.begin()
            self.assertEqual(list(other.state), ['submitted'])
            self.assertEqual(len(other.ballot_processes), 1)
            self.assertEqual(moderation_hold.held(other_root), [])
        finally:
            manager.abort()
            connection.close()
        self.assertEqual(get_oid(other), get_oid(idea))

    def test_a_start_that_fails_is_taken_back_whole(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._moderated()
        _, elector = self._sign_in('fail-c@example.com', self.COOPERATOR)
        self._sign_in('fail-a@example.com', self.COOPERATOR)
        for fails_at in ('process', 'box', 'electors'):
            idea = self._create_draft('Engine down at ' + fails_at)
            before = self._footprint(idea)
            # an elector is there, and the engine fails
            with self._engine(fails_at):
                self._submit(idea)
            # the submission went through and the file waits: no
            # ballot, no ballot box, no role, no timer
            self.assertEqual(list(idea.state), ['submitted'], fails_at)
            self.assertEqual(self._footprint(idea), before, fails_at)
            self.assertIn(('idea', get_oid(idea)),
                          moderation_hold.held(self.root), fails_at)
        self.assertEqual(len(moderation_hold.held(self.root)), 3)
        transaction.commit()
        # still down at the next sign-in: it goes through all the same
        with self._engine('box'):
            response, _ = self._sign_in(
                'fail-c@example.com', self.COOPERATOR)
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(moderation_hold.held(self.root)), 3)
        self.assertEqual(self._footprint(idea), before)
        # the engine is back: every file gets its ballot, once
        self._sign_in('fail-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        for oid in (get_oid(i) for i in self.root.ideas[-3:]):
            waiting = [i for i in self.root.ideas if get_oid(i) == oid][0]
            self.assertEqual(len(waiting.ballot_processes), 1)
            self.assertEqual(len(waiting.ballots), 1)
        self.assertTrue(has_role(
            user=elector, role=('LocalModerator', idea),
            ignore_superiors=True))

    @contextlib.contextmanager
    def _push_service(self):
        """Push notifications switched on, the service replaced by
        the list of what it receives."""
        from novaideo.utilities import alerts_utility
        received = []

        class Service(object):
            @staticmethod
            def post(url, headers=None, data=None, timeout=None):
                received.append(json.loads(data))

        requests = alerts_utility.requests
        alerts_utility.requests = Service
        self.root.activate_push_notification = True
        self.root.app_id = 'app'
        self.root.app_key = 'key'
        try:
            yield received
        finally:
            alerts_utility.requests = requests

    def test_a_notification_waits_for_the_commit(self):
        """A push notification left at once, where a mail waits for
        the transaction: the elector drawn by a request that lost a
        race was called to a ballot they have no seat in."""
        self._moderated()
        _, elector = self._sign_in('push-c@example.com', self.COOPERATOR)
        elector.notification_ids = PersistentList(['device of the elector'])
        self._sign_in('push-a@example.com', self.COOPERATOR)
        idea = self._create_draft('Pushed')
        with self._push_service() as received:
            transaction.commit()
            # the ballot is started and its electors are told... by
            # a request that is then thrown away
            self._submit(idea)
            self.assertEqual(len(idea.ballot_processes), 1)
            self.assertEqual(received, [])
            self._lose_the_request()
            transaction.commit()
            self.assertEqual(received, [])
            # a start that fails once the electors were told is
            # taken back: what was to tell them is taken back too
            with self._engine('told'):
                self._submit(idea)
            self.assertEqual(list(idea.state), ['submitted'])
            self.assertEqual(len(idea.ballot_processes), 0)
            transaction.commit()
            self.assertEqual(received, [])
            # the file is taken up and its ballot recorded: told, once
            self._sign_in('push-c@example.com', self.COOPERATOR)
            self.assertEqual(len(idea.ballot_processes), 1)
            self.assertEqual(received, [])
            transaction.commit()
            self.assertEqual(
                [notification.get('include_player_ids')
                 for notification in received],
                [['device of the elector']])
            transaction.commit()
            self.assertEqual(len(received), 1)

    def test_a_failed_start_keeps_the_other_ballots_as_they_are(self):
        from novaideo.content.processes.content_ballot_management import (
            start_ballot, BallotNotStarted)
        self._moderated()
        _, old = self._sign_in('role-o@example.com', self.COOPERATOR)
        _, author = self._sign_in('role-a@example.com', self.COOPERATOR)
        # a first ballot is under way: its elector holds the role
        idea = self._create_idea('Two ballots')
        self.assertEqual(len(idea.ballot_processes), 1)
        _, new = self._sign_in('role-n@example.com', self.COOPERATOR)
        self.request.user = author
        before = self._footprint(idea)
        self.assertEqual(before[3], ['role-o'])
        # a second ballot on the same content fails to start
        with self._engine('electors'):
            self.assertRaises(
                BallotNotStarted, start_ballot, idea, author,
                self.request, self.root, [old, new],
                'contentreportdecision')
        # the first ballot keeps its elector, its box, its timers;
        # the newcomer gets nothing
        self.assertEqual(self._footprint(idea), before)

    def test_a_server_stopped_half_way_leaves_nothing(self):
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('kill-c@example.com', self.COOPERATOR)
        self._sign_in('kill-a@example.com', self.COOPERATOR)
        idea = self._create_draft('Stopped half way')
        transaction.commit()
        before = self._footprint(idea)

        class Killed(BaseException):
            """The process dies: no handler cleans anything."""

        with self._engine('box', error=Killed):
            self.assertRaises(Killed, self._submit, idea)
        # what a dead process leaves is what it had committed
        self._lose_the_request()
        self.assertEqual(list(idea.state), ['to work'])
        self.assertEqual(self._footprint(idea), before)
        self.assertEqual(moderation_hold.held(self.root), [])
        # and the member simply submits again
        self._submit(idea)
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)

    def test_a_failing_graph_leaves_no_process(self):
        from dace.processinstance.process import Process
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('graph-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Graph down')
        before = self._footprint(idea)
        original = Process.defineGraph
        # the ballot process, its sub-process, the vote process
        for level in (1, 2, 3):
            calls = []

            def failing(process, definition):
                calls.append(process)
                if len(calls) == level:
                    raise RuntimeError('graph %s' % level)
                return original(process, definition)

            Process.defineGraph = failing
            try:
                response, elector = self._sign_in(
                    'graph-c@example.com', self.COOPERATOR)
            finally:
                Process.defineGraph = original
            self.assertEqual(len(calls), level)
            self.assertEqual(response.location, 'http://example.com/after')
            self.assertEqual(len(moderation_hold.held(self.root)), 1)
            self.assertEqual(self._footprint(idea), before, level)
        self._sign_in('graph-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(self._footprint(idea)[:3],
                         (before[0] + 3, 1, 1))

    def test_a_write_conflict_is_never_half_committed(self):
        from ZODB.POSException import ConflictError
        from transaction.interfaces import DoomedTransaction
        self._moderated()
        self._sign_in('wc-c@example.com', self.COOPERATOR)
        self._sign_in('wc-a@example.com', self.COOPERATOR)
        idea = self._create_draft('Conflict')
        transaction.commit()
        before = self._footprint(idea)
        with self._engine('box', error=ConflictError):
            self.assertRaises(ConflictError, self._submit, idea)
        # the web stack replays the request. Whoever swallows the
        # error on its way up (the GraphQL executor does) commits
        # nothing of the half that was written: it is doomed
        self.assertTrue(transaction.isDoomed())
        self.assertRaises(DoomedTransaction, transaction.commit)
        self._lose_the_request()
        self.assertEqual(list(idea.state), ['to work'])
        self.assertEqual(self._footprint(idea), before)
        # the same when a held file is taken up at a sign-in
        self.request.user = None
        with self._engine('process'):
            self._sign_in('wc-a@example.com', self.COOPERATOR)
            self._submit(idea)
        transaction.commit()
        with self._engine('box', error=ConflictError):
            self.assertRaises(
                ConflictError, self._sign_in, 'wc-c@example.com',
                self.COOPERATOR)
        self.assertTrue(transaction.isDoomed())
        self._lose_the_request()
        self.assertEqual(self._footprint(idea), before)

    def test_a_decision_and_a_release_cannot_both_win(self):
        from ZODB.POSException import ConflictError
        from novaideo import moderation_hold

        def decided_meanwhile(title, decide):
            # nobody to vote yet: the idea is held
            self._sign_in('race-c@example.com', self.ORDINARY)
            self._sign_in('race-a@example.com', self.COOPERATOR)
            idea = self._submit_idea(title)
            self.assertEqual(len(moderation_hold.held(self.root)), 1)
            # the idea carried a ballot before: starting one writes
            # nothing of the idea itself, only new objects
            type(idea).ballot_processes.init(idea)
            transaction.commit()
            manager = transaction.TransactionManager()
            connection = self.db.open(transaction_manager=manager)
            try:
                # a moderator decides the idea in another request...
                manager.begin()
                decide(connection.get(idea._p_oid))
                # ... while a Cooperator signs in: the ballot starts
                self._sign_in('race-c@example.com', self.COOPERATOR)
                self.assertEqual(len(idea.ballot_processes), 1)
                manager.commit()
            finally:
                manager.abort()
                connection.close()
            # a ballot on a decided idea would decide it again when
            # it ends: the storage refuses the second of the two
            self.assertRaises(ConflictError, transaction.commit)
            self._lose_the_request()
            self.assertEqual(list(idea.state), ['archived'])
            # run again, the sign-in finds the idea decided
            self._sign_in('race-c@example.com', self.COOPERATOR)
            self.assertEqual(len(idea.ballot_processes), 0)
            self.assertEqual(moderation_hold.held(self.root), [])
            transaction.commit()

        self._moderated()

        def replaced(idea):
            idea.state = PersistentList(['archived'])

        def changed_in_place(idea):
            idea.state.remove('submitted')
            idea.state.append('archived')

        decided_meanwhile('State replaced', replaced)
        decided_meanwhile('State changed in place', changed_in_place)

    def test_two_sign_ins_start_one_ballot(self):
        from ZODB.POSException import ConflictError
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('two-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Taken up twice')
        _, first = self._sign_in('two-1@example.com', self.ORDINARY)
        _, second = self._sign_in('two-2@example.com', self.ORDINARY)
        transaction.commit()
        oid = idea._p_oid
        # two Cooperators sign in at the same moment: each request
        # sees the idea waiting, and starts its ballot
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            manager.begin()
            other_root = connection.root()['app_root']
            other = connection.get(oid)
            other._ballot_processes_value = PersistentList(['a ballot'])
            other_root.moderation_held.remove(('idea', other.__oid__))
            self._sign_in('two-1@example.com', self.COOPERATOR)
            self.assertEqual(len(idea.ballot_processes), 1)
            manager.commit()
        finally:
            manager.abort()
            connection.close()
        # ... one of the two is refused, and run again
        self.assertRaises(ConflictError, transaction.commit)
        self._lose_the_request()
        self.assertEqual(moderation_hold.held(self.root), [])

    def _shell(self, content, process_id, electors, **attributes):
        """What a start interrupted half way left on ``content``
        when a ballot was written in three instalments: its process,
        its electors and their role — and no ballot box."""
        from novaideo.content.processes.content_ballot_management import (
            start_ballot_proc)
        for elector in electors:
            grant_roles(user=elector, roles=(('LocalModerator', content),))
        shell = start_ballot_proc(content, process_id)
        shell.execution_context.add_involved_collection(
            'electors', electors)
        content.addtoproperty('ballot_processes', shell)
        for name, value in attributes.items():
            setattr(shell, name, value)
        return shell

    def _moderator_of(self, person, content):
        return has_role(user=person, role=('LocalModerator', content),
                        ignore_superiors=True)

    def test_a_ballot_nobody_can_vote_in_is_not_a_ballot(self):
        """A ballot process without a ballot box (a start interrupted
        before ballots were started in one transaction) counted as
        the ballot of its file: the file left the queue, and nobody
        was ever asked."""
        from dace.util import find_service as find_dace_service
        from substanced.util import get_oid
        from novaideo import moderation_hold
        from novaideo.content.processes.content_ballot_management import (
            ballot_is_void)
        self._moderated()
        _, author = self._sign_in('void-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Interrupted')
        entry = ('idea', get_oid(idea))
        self.assertEqual(moderation_hold.held(self.root), [entry])
        # the elector of the interrupted start has left since
        _, gone = self._sign_in('void-g@example.com', self.ORDINARY)
        shell = self._shell(idea, 'ideamoderation', [gone])
        runtime = find_dace_service('runtime')
        self.assertIn(shell, runtime.processes)
        self.assertTrue(ballot_is_void(shell))
        self.assertFalse(moderation_hold.has_ballot(idea, 'idea'))
        self.assertTrue(moderation_hold.still_waiting(idea, 'idea'))
        # a member who only reads signs in: the file still waits
        self._sign_in('void-r@example.com', self.ORDINARY)
        self.assertEqual(moderation_hold.held(self.root), [entry])
        self.assertEqual(list(idea.ballot_processes), [shell])
        # what cannot be read is not void: nothing is removed
        from novaideo.content.processes import content_ballot_management
        read = content_ballot_management.ballot_sub_processes

        def unreadable(ballot_proc):
            raise RuntimeError('the storage does not answer')

        content_ballot_management.ballot_sub_processes = unreadable
        try:
            self.assertRaises(RuntimeError, ballot_is_void, shell)
            response, _ = self._sign_in(
                'void-c@example.com', self.COOPERATOR)
        finally:
            content_ballot_management.ballot_sub_processes = read
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(moderation_hold.held(self.root), [entry])
        self.assertEqual(list(idea.ballot_processes), [shell])
        self.assertTrue(self._moderator_of(gone, idea))
        # a Cooperator signs in: the shell goes, with the role it
        # gave, and the file gets a ballot in which one can vote
        _, elector = self._sign_in('void-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        ballots = list(idea.ballot_processes)
        self.assertEqual(len(ballots), 1)
        self.assertIsNot(ballots[0], shell)
        self.assertNotIn(shell, runtime.processes)
        self.assertFalse(ballot_is_void(ballots[0]))
        self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(list(idea.ballots[0].report.electors), [elector])
        self.assertFalse(self._moderator_of(gone, idea))
        self.assertTrue(self._moderator_of(elector, idea))

    def test_a_ballot_is_never_taken_for_a_shell(self):
        """Removing is for what holds nothing: a ballot in which one
        can vote, or in which one did, is left alone whatever else is
        missing around it."""
        from dace.util import find_service as find_dace_service
        from novaideo import moderation_hold
        from novaideo.content.ballot import ReferendumVote
        from novaideo.content.processes.content_ballot_management import (
            ballot_is_void, ballot_sub_processes)
        self._moderated()
        _, elector = self._sign_in('live-c@example.com', self.COOPERATOR)
        self._sign_in('live-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Under vote')
        ballot_proc = idea.ballot_processes[0]
        sub_process = ballot_sub_processes(ballot_proc)[0]
        box = sub_process.ballots[0]
        votes = sub_process.execution_context.get_involved_collection(
            'vote_processes')
        self.assertEqual(len(votes), 1)
        # under way, nobody has voted yet
        self.assertFalse(ballot_is_void(ballot_proc))
        self.assertEqual(moderation_hold.clear_shells(idea, 'idea'), 0)
        # the list of its vote processes was never written, the
        # engine holds the process all the same: one can vote
        sub_process.execution_context.remove_collection(
            'vote_processes', votes)
        self.assertFalse(sub_process.execution_context.
                         get_involved_collection('vote_processes'))
        self.assertFalse(ballot_is_void(ballot_proc))
        # everybody voted and the vote process is gone: one did vote
        runtime = find_dace_service('runtime')
        for process in votes:
            runtime.delfromproperty('processes', process)
        box.ballot_box.addtoproperty('votes', ReferendumVote(True))
        self.assertFalse(ballot_is_void(ballot_proc))
        box.ballot_box.delfromproperty('votes', box.ballot_box.votes[0])
        box.report.addtoproperty('voters', elector)
        self.assertFalse(ballot_is_void(ballot_proc))
        self.assertEqual(moderation_hold.clear_shells(idea, 'idea'), 0)
        self.assertEqual(list(idea.ballot_processes), [ballot_proc])
        # no vote process, no vote, no voter: a box nobody can put
        # anything in goes with its shell
        box.report.delfromproperty('voters', elector)
        self.assertTrue(ballot_is_void(ballot_proc))
        self.assertEqual(moderation_hold.clear_shells(idea, 'idea'), 1)
        self.assertEqual(list(idea.ballot_processes), [])
        self.assertEqual(list(idea.ballots), [])
        self.assertFalse(self._moderator_of(elector, idea))

    def test_a_stranded_file_is_put_back_in_the_queue(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._moderated()
        _, author = self._sign_in('lost-a@example.com', self.COOPERATOR)
        waiting = self._submit_idea('Waits in the queue')
        lost = self._submit_idea('Left the queue')
        # what the shell did before it was told from a ballot
        self._shell(lost, 'ideamoderation', [])
        self.root.moderation_held.remove(('idea', get_oid(lost)))
        draft = self._create_draft('Not submitted')
        self.assertEqual(
            moderation_hold.stranded(self.root), [('idea', lost)])
        self.assertEqual(moderation_hold.requeue_stranded(self.root), 1)
        self.assertEqual(
            sorted(moderation_hold.held(self.root)),
            sorted([('idea', get_oid(waiting)), ('idea', get_oid(lost))]))
        self.assertEqual(moderation_hold.requeue_stranded(self.root), 0)
        self.assertEqual(list(draft.state), ['to work'])
        # both get their ballot at the next sign-in of a Cooperator
        self._sign_in('lost-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        for idea in (waiting, lost):
            self.assertEqual(len(idea.ballot_processes), 1)
            self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(moderation_hold.stranded(self.root), [])
        # a site that does not hold decides by default: nothing to do
        settings = self.request.registry.settings
        for key in list(settings):
            if key.startswith(oidc_sso.SETTINGS_PREFIX):
                del settings[key]
        self.assertEqual(moderation_hold.stranded(self.root), [])

    def _participate(self, proposal):
        self.request.invalidate_cache = True
        return getAllBusinessAction(
            proposal, self.request, process_id='proposalmanagement',
            node_id='participate')

    def test_an_application_that_fails_can_be_made_again(self):
        from novaideo.content.processes.content_ballot_management import (
            BallotNotStarted)
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        self.root.working_group_composition_control = True
        _, chief = self._sign_in('wg-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('A group to join')
        group = proposal.working_group
        self.assertEqual(list(group.members), [chief])
        _, candidate = self._sign_in('wg-new@example.com', self.COOPERATOR)
        before = self._footprint(proposal)
        actions = self._participate(proposal)
        self.assertTrue(actions, 'the candidate cannot apply')
        # the ballot of the members does not start
        with self._engine('box'):
            self.assertRaises(
                BallotNotStarted, actions[0].execute,
                proposal, self.request, {})
        # nothing is left of the application: no ballot, no seat on
        # the list of those whose admission is voted
        self.assertEqual(self._footprint(proposal), before)
        self.assertEqual(list(group.wating_list_participation), [])
        # ... so the candidate applies again, and is voted on
        actions = self._participate(proposal)
        self.assertTrue(actions, 'the candidate cannot apply again')
        actions[0].execute(proposal, self.request, {})
        self.assertEqual(list(group.wating_list_participation), [candidate])
        ballots = [b for b in proposal.ballot_processes
                   if b.id == 'proposalparticipation']
        self.assertEqual(len(ballots), 1)
        self.assertIs(ballots[0].participant, candidate)
        # while the members vote, there is nothing to apply for
        self.assertFalse(self._participate(proposal))

    def test_an_application_left_without_ballot_can_be_made_again(self):
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        self.root.working_group_composition_control = True
        self.root.anonymisation = True
        _, chief = self._sign_in('wl-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('A group with a leftover')
        group = proposal.working_group
        _, candidate = self._sign_in('wl-new@example.com', self.COOPERATOR)
        # what an earlier failure left: on the list, and no ballot
        group.addtoproperty('wating_list_participation', candidate)
        self.assertFalse(proposal.ballot_processes)
        actions = self._participate(proposal)
        self.assertTrue(actions, 'the candidate is stuck on the list')
        # this time under a mask: the application replaces the other
        actions[0].execute(proposal, self.request, {'anonymous': True})
        mask = candidate.get_mask(self.root)
        self.assertEqual(list(group.wating_list_participation), [mask])
        ballots = [b for b in proposal.ballot_processes
                   if b.id == 'proposalparticipation']
        self.assertEqual(len(ballots), 1)
        self.assertIs(ballots[0].participant, mask)
        self.assertFalse(self._participate(proposal))

    def test_an_application_stuck_behind_a_shell_can_be_made_again(self):
        """An admission ballot that never got its ballot box named
        the applicant as being voted on, for ever; and at the cap of
        the groups a member may join, the application left on the
        list counted against itself."""
        from novaideo.content.processes.content_ballot_management import (
            ballot_is_void)
        from novaideo.content.processes.proposal_management.behaviors \
            import participation_under_vote
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        self.root.working_group_composition_control = True
        _, chief = self._sign_in('sh-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('A group behind a shell')
        group = proposal.working_group
        _, candidate = self._sign_in('sh-new@example.com', self.COOPERATOR)
        # what the interrupted start left: the applicant on the list,
        # an admission ballot nobody can vote in
        group.addtoproperty('wating_list_participation', candidate)
        shell = self._shell(proposal, 'proposalparticipation', [chief],
                            participant=candidate)
        self.assertTrue(ballot_is_void(shell))
        self.assertFalse(participation_under_vote(proposal, candidate))
        # at the cap: this very application is the only one counted
        self.root.participations_maxi = 1
        self.assertEqual(list(candidate.wg_participations), [group])
        actions = self._participate(proposal)
        self.assertTrue(actions, 'the candidate is stuck behind the shell')
        actions[0].execute(proposal, self.request, {})
        ballots = [b for b in proposal.ballot_processes
                   if b.id == 'proposalparticipation']
        self.assertEqual(len(ballots), 1)
        self.assertIsNot(ballots[0], shell)
        self.assertFalse(ballot_is_void(ballots[0]))
        self.assertIs(ballots[0].participant, candidate)
        self.assertEqual(list(group.wating_list_participation), [candidate])
        self.assertTrue(self._moderator_of(chief, proposal))
        # under vote for good this time: nothing to apply for
        self.assertTrue(participation_under_vote(proposal, candidate))
        self.assertFalse(self._participate(proposal))
        # an application to another group does count
        self.root.participations_maxi = 5
        self.request.user = chief
        other = self._publish_own_proposal('Another group')
        self.request.user = candidate
        self.root.participations_maxi = 1
        self.assertFalse(self._participate(other))
        self.root.participations_maxi = 2
        self.assertTrue(self._participate(other))

    def test_an_exclusion_nobody_can_vote_is_not_opened(self):
        from novaideo.content.processes.proposal_management.behaviors \
            import exclude_processsecurity_validation
        self._configure(**self.LEVELS)
        self.request.moderate_proposals = False
        self.root.working_group_composition_control = True
        # a group of an administrator without the status and of a
        # member who lost it: nobody in it may vote
        _, boss = self._sign_in('ex-boss@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        proposal = self._publish_own_proposal('Nobody to vote')
        group = proposal.working_group
        _, former = self._sign_in('ex-former@example.com', self.ORDINARY)
        group.addtoproperty('members', former)
        self.request.user = boss
        self.request.invalidate_cache = True
        self.assertEqual(oidc_sso.eligible_electors(group.members), [])
        self.assertFalse(
            exclude_processsecurity_validation(None, proposal))
        # one of them is a Cooperator again: the vote can be held
        self._sign_in('ex-former@example.com', self.COOPERATOR)
        self.request.user = boss
        self.request.invalidate_cache = True
        self.assertTrue(
            exclude_processsecurity_validation(None, proposal))

    def _register(self, email='bob@example.com'):
        from novaideo.content.person import Preregistration
        self.request.user = None
        self.request.invalidate_cache = True
        actions = [action for action in getAllBusinessAction(
                       self.root, self.request)
                   if action.node_id == 'registration']
        self.assertTrue(actions, 'nobody can register')
        actions[0].execute(self.root, self.request, {
            '_object_data': Preregistration(
                first_name='Bob', last_name='B', email=email,
                password='pass')})
        return self.root.preregistrations[-1]

    def _reminders(self):
        from dace.util import find_service
        return [process for process in find_service('runtime').processes
                if process.id == 'registrationalert']

    def test_a_registration_waits_for_a_cooperator(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self.root.moderate_registration = True
        # nobody to vote yet: the candidacy is neither accepted by
        # default nor lost
        candidacy = self._register()
        self.assertEqual(list(candidacy.state), ['pending'])
        self.assertFalse(candidacy.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root),
                         [('registration', get_oid(candidacy))])
        # a member who only reads changes nothing
        self._sign_in('reg-r@example.com', self.ORDINARY)
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertFalse(candidacy.ballot_processes)
        # a Cooperator signs in: the ballot starts, with its reminder
        _, elector = self._sign_in('reg-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual([ballot.id for ballot in candidacy.ballot_processes],
                         ['registrationmoderation'])
        self.assertEqual(list(candidacy.ballots[0].report.electors),
                         [elector])
        self.assertEqual(len(self._reminders()), 1)
        self.assertEqual(list(candidacy.state), ['pending'])

    def _report(self, content):
        from novaideo.content.report import Report
        self.request.invalidate_cache = True
        actions = [action for action in getAllBusinessAction(
                       content, self.request)
                   if action.node_id == 'report']
        self.assertTrue(actions, 'the account cannot report')
        actions[0].execute(content, self.request, {
            '_object_data': Report(reporting_reasons=['other'],
                                   details='The details')})
        return content.reports[-1]

    def test_a_report_waits_for_a_cooperator(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        _, author = self._sign_in('rep-a@example.com', self.COOPERATOR)
        idea = self._create_idea('Reported')
        self.assertIn('published', idea.state)
        # reported by an administrator who is no Cooperator: the
        # author aside, nobody may sit in the ballot
        _, boss = self._sign_in('rep-boss@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        self.request.user = boss
        report = self._report(idea)
        self.assertEqual(list(report.state), ['pending'])
        self.assertIn('reported', idea.state)
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root),
                         [('report', get_oid(idea))])
        # the author signing in again is no elector of their own file
        self._sign_in('rep-a@example.com', self.COOPERATOR)
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        # another Cooperator signs in: the ballot starts, in the name
        # of the one who reported
        _, elector = self._sign_in('rep-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        ballots = list(idea.ballot_processes)
        self.assertEqual([ballot.id for ballot in ballots],
                         ['contentreportdecision'])
        self.assertIs(ballots[0].initiator, boss)
        self.assertEqual(list(idea.ballots[0].report.electors), [elector])
        self.assertIn('reported', idea.state)

    def test_a_held_report_starts_with_the_next_report(self):
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self._sign_in('rep2-a@example.com', self.COOPERATOR)
        idea = self._create_idea('Reported twice')
        _, boss = self._sign_in('rep2-boss@example.com', self.ORDINARY)
        grant_roles(boss, roles=('SiteAdmin',))
        self.request.user = boss
        self._report(idea)
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        # a Cooperator signs in while the engine is down: still held
        with self._engine('box'):
            _, coop = self._sign_in('rep2-r@example.com', self.COOPERATOR)
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertFalse(idea.ballot_processes)
        # ... then reports the same content: this report starts the
        # ballot, and the file leaves the queue
        self.request.user = coop
        self._report(idea)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(idea.state.count('reported'), 1)

    def test_a_proposal_waits_for_a_cooperator(self):
        from substanced.util import get_oid
        from novaideo import moderation_hold
        from novaideo.content.proposal import Proposal
        self._moderated()
        self.request.moderate_proposals = True
        _, chief = self._sign_in('prop-a@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))
        self.request.invalidate_cache = True
        actions = getAllBusinessAction(
            self.root, self.request, process_id='proposalmanagement',
            node_id='creat')
        actions[0].execute(self.root, self.request, {
            '_object_data': Proposal(
                title='Held', text='<p>text</p>', keywords=['k1']),
            'related_ideas': []})
        proposal = self.root.proposals[-1]
        submit = getAllBusinessAction(
            proposal, self.request, process_id='proposalmanagement',
            node_id='submit')
        self.assertTrue(submit, 'the author cannot submit')
        transaction.commit()
        submit[0].execute(proposal, self.request, {
            'vote': False, 'elected': 'One week'})
        # nobody but the author: neither published by default nor lost
        self.assertEqual(list(proposal.state), ['submitted'])
        self.assertFalse(proposal.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root),
                         [('proposal', get_oid(proposal))])
        # the request is run again after a write conflict: one file
        self._lose_the_request()
        self.assertEqual(list(proposal.state), ['draft'])
        self.assertEqual(moderation_hold.held(self.root), [])
        self.request.user = chief
        submit[0].execute(proposal, self.request, {
            'vote': False, 'elected': 'One week'})
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        transaction.commit()
        # a Cooperator signs in: the ballot starts
        _, elector = self._sign_in('prop-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual([ballot.id for ballot in proposal.ballot_processes],
                         ['proposalmoderation'])
        self.assertEqual(list(proposal.ballots[0].report.electors),
                         [elector])
        self.assertEqual(list(proposal.state), ['submitted'])

    def test_a_reminder_that_fails_leaves_the_ballot_whole(self):
        from pyramid_mailer import get_mailer
        from novaideo import moderation_hold
        from novaideo.content.processes.user_management import behaviors
        self._configure(**self.LEVELS)
        self.root.moderate_registration = True
        self._sign_in('rem-c@example.com', self.COOPERATOR)

        def timers():
            # armed when the transaction commits
            return len(transaction.get()._after_commit)

        transaction.commit()
        self._register('whole@example.com')
        whole = timers()
        self.assertGreater(whole, 1)
        self.assertEqual(len(self._reminders()), 1)
        # the reminder of the next one breaks once it is built
        original = behaviors.start_registration_alert

        def broken(*args, **kw):
            original(*args, **kw)
            raise RuntimeError('the reminder is down')

        transaction.commit()
        outbox = get_mailer(self.request).outbox
        sent = len(outbox)
        behaviors.start_registration_alert = broken
        try:
            candidacy = self._register('broken@example.com')
        finally:
            behaviors.start_registration_alert = original
        # the ballot is whole and the electors can vote; of the
        # reminder nothing is left, not even its timer
        self.assertEqual([ballot.id for ballot in candidacy.ballot_processes],
                         ['registrationmoderation'])
        self.assertEqual(len(candidacy.ballots), 1)
        self.assertEqual(len(self._reminders()), 1)
        self.assertEqual(timers(), whole - 1)
        self.assertEqual(moderation_hold.held(self.root), [])
        # ... and the candidate is told that the candidacy is examined
        self.assertIn('broken@example.com', [
            recipient for message in outbox[sent:]
            for recipient in message.recipients])

    def test_a_ballot_started_is_kept_whatever_follows(self):
        from novaideo import moderation_hold
        from novaideo.content.processes.idea_management import behaviors
        self._moderated()
        self._sign_in('late-c@example.com', self.COOPERATOR)
        self._sign_in('late-a@example.com', self.COOPERATOR)
        idea = self._create_draft('Message lost')
        # the electors can vote; the message to the author fails
        original = behaviors.get_ballot_alert_data

        def boom(*args, **kw):
            raise RuntimeError('no message')

        behaviors.get_ballot_alert_data = boom
        try:
            self._submit(idea)
        finally:
            behaviors.get_ballot_alert_data = original
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(moderation_hold.held(self.root), [])

    def test_the_release_never_removes_a_ballot(self):
        from ZODB.POSException import ReadConflictError
        from substanced.util import get_oid
        from novaideo import moderation_hold
        self._moderated()
        _, elector = self._sign_in('keep-c@example.com', self.COOPERATOR)
        self._sign_in('keep-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Voted already')
        ballot = idea.ballots[0]
        ballot.report.addtoproperty('voters', elector)
        # the file is (wrongly) in the queue with its ballot under way
        self.root.moderation_held = PersistentList(
            [('idea', get_oid(idea))])
        process = idea.ballot_processes[0]
        # a read that fails for a moment is no proof of anything: it
        # goes up, for the request to be retried
        original = moderation_hold._own_ballots

        def unreadable(context, kind):
            raise ReadConflictError()

        moderation_hold._own_ballots = unreadable
        try:
            self.assertRaises(
                ReadConflictError, moderation_hold.release, self.request)
        finally:
            moderation_hold._own_ballots = original
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertEqual(list(idea.ballots), [ballot])
        # read again: the file has its ballot, it leaves the queue,
        # and the ballot keeps its box and its vote
        self.assertEqual(moderation_hold.release(self.request), 0)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(list(idea.ballot_processes), [process])
        self.assertEqual(list(idea.ballots), [ballot])
        self.assertEqual(list(ballot.report.voters), [elector])

    def test_an_entry_nobody_can_read_does_not_close_the_door(self):
        from substanced.util import get_oid
        self._moderated()
        self._sign_in('odd-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Behind an odd entry')
        odd = [('unknown kind', get_oid(idea)), 'not an entry']
        for entry in odd:
            self.root.moderation_held.insert(0, entry)
        # ... and one whose content is gone
        self.root.moderation_held.insert(0, ('idea', 42))
        response, _ = self._sign_in('odd-c@example.com', self.COOPERATOR)
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(sorted(map(repr, self.root.moderation_held)),
                         sorted(map(repr, odd)))

    def test_a_mark_is_a_vote(self):
        from novaideo.content.processes.member_notation_management \
            .behaviors import note_processsecurity_validation
        self._configure(recheck_after='3600', **self.LEVELS)
        _, chief = self._sign_in('note-chief@example.com', self.COOPERATOR)
        grant_roles(chief, roles=('SiteAdmin',))

        class Report(object):
            def get_elector(self, user):
                return user

            def he_voted(self, user):
                return False

        class Holder(object):
            pass

        process = Holder()
        process.ballot = Holder()
        process.ballot.report = Report()
        self.request.user = chief
        self.assertTrue(note_processsecurity_validation(process, None))
        # a seat in the college from before, and a proof too old
        chief.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        self.assertFalse(note_processsecurity_validation(process, None))
        # ... or a status that Keycloak took back
        self._sign_in('note-chief@example.com', self.ORDINARY)
        self.assertFalse(note_processsecurity_validation(process, None))

    def test_an_old_submission_gets_no_vote_of_today(self):
        from novaideo.content.processes.proposal_management import (
            behaviors)
        self._configure(**self.LEVELS)
        _, coop = self._sign_in('legacy-c@example.com', self.COOPERATOR)
        seen = []

        class Proposal(object):
            author = coop
            title = 'Old'

            def __init__(self):
                self.state = ['submitted']

            # submitted before the right to vote was written down
            submitted_appstruct = {'vote': False}

        original = behaviors.confirm_proposal
        behaviors.confirm_proposal = \
            lambda context, request, user, appstruct, root: seen.append(
                behaviors.author_may_vote(user, appstruct)) or []
        alert, behaviors.alert = behaviors.alert, lambda *a, **kw: None
        notify = self.request.registry.notify
        self.request.registry.notify = lambda *a, **kw: None
        try:
            coop.email = ''
            behaviors.publish_proposal_moderation(
                Proposal(), self.request, self.root)
            # without the connector: as it always was
            del self.request.registry.settings['oidc_sso.issuer']
            behaviors.publish_proposal_moderation(
                Proposal(), self.request, self.root)
        finally:
            behaviors.confirm_proposal = original
            behaviors.alert = alert
            self.request.registry.notify = notify
        self.assertEqual(seen, [False, True])

    def test_an_empty_key_is_a_key(self):
        from pyramid.httpexceptions import HTTPUnauthorized
        from novaideo.graphql.views import graphqlview
        self.root.only_for_members = False
        self.request.user = self._make_member('cookie@example.com')
        self.request.method = 'POST'
        self.request.headers['X-Api-Key'] = ''
        response = graphqlview(self.root, self.request)
        self.assertIsInstance(response, HTTPUnauthorized)

    def test_a_presented_key_is_always_checked(self):
        from pyramid.httpexceptions import HTTPUnauthorized
        from novaideo.graphql.views import graphqlview
        self.root.only_for_members = False
        self.request.user = None
        self.request.method = 'POST'
        self.request.headers['X-Api-Key'] = 'no-such-key'
        response = graphqlview(self.root, self.request)
        self.assertIsInstance(response, HTTPUnauthorized)

    def test_the_preflight_is_answered_before_any_key(self):
        from novaideo.graphql.views import cors_headers, graphqlview
        settings = self.request.registry.settings
        self.request.user = None
        self.request.method = 'OPTIONS'
        for private in (False, True):
            self.root.only_for_members = private
            response = graphqlview(self.root, self.request)
            self.assertEqual(response.status_int, 200)
            headers = dict(response.headerlist)
            self.assertEqual(headers['Access-Control-Allow-Origin'], '*')
            self.assertIn('X-Api-Key',
                          headers['Access-Control-Allow-Headers'])
        self.root.only_for_members = False
        # ... and it is this view the route serves
        views = [item['callable'] for item in
                 self.request.registry.introspector.get_category('views')
                 for item in [item['introspectable']]
                 if item.get('route_name') == 'graphql']
        self.assertEqual(len(views), 2)
        self.assertEqual(set(views), {graphqlview})
        # a list of origins: only those are answered
        settings['graphql.cors_origins'] = \
            'https://app.example.org https://m.example.org'
        try:
            self.request.headers['Origin'] = 'https://m.example.org'
            headers = dict(cors_headers(self.request))
            self.assertEqual(headers['Access-Control-Allow-Origin'],
                             'https://m.example.org')
            self.assertEqual(headers['Vary'], 'Origin')
            self.request.headers['Origin'] = 'https://evil.example.org'
            headers = dict(cors_headers(self.request))
            self.assertNotIn('Access-Control-Allow-Origin', headers)
            self.assertNotIn('Access-Control-Allow-Headers', headers)
        finally:
            del settings['graphql.cors_origins']

    # ====================================== the audit of December 2026

    # --------------------------------- settings that cannot be read

    GOOD = {'issuer': ISSUER, 'client_id': 'kuneagi',
            'client_secret': 'sekrit',
            'required_values': 'communityMembersGroup',
            'participant_values': 'cooperatorsGroup, boardGroup',
            'denied_url': 'https://members.example.org/',
            'verify_tls': 'true', 'recheck_after': '3600',
            'timeout': '10'}

    def test_settings_that_cannot_be_read_are_refused(self):
        """A typo must not switch a check off, a comment left at the
        end of a line must not become a group that opens the door, a
        gate whose name is misspelt must not stay open."""
        check = oidc_sso.check_settings
        self.assertEqual(check(self.GOOD), [])
        self.assertEqual(check({}), [])
        for key, value in (
                ('participants_values', 'cooperatorsGroup'),
                ('verify_tls', 'ture'),
                ('require_verified_email', 'true # of course'),
                ('adopt_by_email', 'flase'),
                ('required_values', 'communityMembersGroup # members'),
                ('participant_values', 'cooperatorsGroup ; in good order'),
                ('recheck_after', '3600 # one hour'),
                ('recheck_after', '-1'),
                ('timeout', 'soon'),
                ('timeout', '0'),
                ('issuer', 'http://keycloak.example.org/realms/coop'),
                ('issuer', 'keycloak.example.org/realms/coop'),
                ('denied_url', 'members.example.org'),
                ('required_claim', 'groups # the claim')):
            problems = check(dict(self.GOOD, **{key: value}))
            self.assertEqual(len(problems), 1, (key, value, problems))
            self.assertIn('oidc_sso.' + key, problems[0])
        # half a configuration, and a gate nobody keeps
        self.assertEqual(len(check(
            {'issuer': ISSUER, 'client_id': 'kuneagi'})), 1)
        self.assertEqual(len(check(
            {'participant_values': 'cooperatorsGroup'})), 1)
        # a provider on this very machine may be reached in clear
        self.assertEqual(check(dict(
            self.GOOD, issuer='http://127.0.0.1:8080/realms/coop')), [])
        # the readers refuse at the latest
        self.assertRaises(ValueError, oidc_sso._bool, 'ture')
        self.assertRaises(ValueError, oidc_sso._int, '1h', 5)
        self.assertRaises(ValueError, oidc_sso._list, 'a # b')
        self.assertTrue(oidc_sso._bool(None))
        self.assertTrue(oidc_sso._bool(' ', True))
        self.assertFalse(oidc_sso._bool(None, False))
        self.assertFalse(oidc_sso._bool(' No '))
        self.assertEqual(oidc_sso._int(None, 5), 5)
        self.assertEqual(oidc_sso._list('a, b  c'), ['a', 'b', 'c'])

    def test_the_application_does_not_start_on_doubtful_settings(self):
        from pyramid.exceptions import ConfigurationError

        class Config(object):
            def __init__(self, settings):
                self.registry = type('Registry', (), {})()
                self.registry.settings = dict(
                    ('oidc_sso.' + key, value)
                    for key, value in settings.items())
                self.routes = []

            def add_subscriber(self, *args):
                pass

            def add_view(self, *args, **kw):
                pass

            def add_route(self, name, pattern):
                self.routes.append(name)

        doubtful = Config(dict(
            self.GOOD, participants_values='cooperatorsGroup'))
        with self.assertRaises(ConfigurationError) as raised:
            oidc_sso.includeme(doubtful)
        self.assertIn('participants_values', str(raised.exception))
        self.assertEqual(doubtful.routes, [])
        sound = Config(self.GOOD)
        oidc_sso.includeme(sound)
        self.assertEqual(
            sound.routes, ['oidc_sso_login', 'oidc_sso_callback'])
        inert = Config({})
        oidc_sso.includeme(inert)
        self.assertEqual(inert.routes, [])

    # ------------------------------------------------ the two groups

    def test_a_group_is_matched_whole(self):
        def has(groups, required):
            return oidc_sso._carries(
                {'groups': groups}, 'groups', required)

        self.assertTrue(has(['cooperatorsGroup'], ['cooperatorsGroup']))
        # *Full group path* on: a top-level group
        self.assertTrue(has(['/cooperatorsGroup'], ['cooperatorsGroup']))
        self.assertTrue(has(['cooperatorsGroup'], ['/cooperatorsGroup']))
        # a group lower in the tree is another group
        self.assertFalse(has(
            ['/guests/cooperatorsGroup'], ['cooperatorsGroup']))
        self.assertFalse(has(
            ['/cooperatorsGroup/former'], ['cooperatorsGroup']))
        self.assertFalse(has(
            ['/coop/cooperatorsGroup'], ['cooperatorsGroup']))
        # ... which is named in full
        self.assertTrue(has(
            ['/coop/cooperatorsGroup'], ['/coop/cooperatorsGroup']))
        self.assertTrue(has(
            ['/coop/cooperatorsGroup'], ['coop/cooperatorsGroup']))
        self._configure(**self.LEVELS)
        _, person = self._sign_in('nested@example.com', [
            '/communityMembersGroup', '/guests/cooperatorsGroup'])
        self.assertIs(person.oidc_sso_participant, False)
        self.assertTrue(oidc_sso.is_reader(person))

    # -------------------------------------------------- the provider

    def test_the_discovery_document_must_be_the_issuers(self):
        check = oidc_sso._check_discovery
        self.assertIsNone(check(DISCOVERY, ISSUER))
        self.assertIsNone(check(dict(DISCOVERY, issuer=ISSUER + '/'), ISSUER))
        self.assertIsNotNone(check(dict(
            DISCOVERY, issuer='https://evil.example.org/realms/coop'),
            ISSUER))
        for name in ('authorization_endpoint', 'token_endpoint',
                     'userinfo_endpoint'):
            self.assertIsNotNone(check(dict(DISCOVERY, **{
                name: 'http://keycloak.example.org/in-clear'}), ISSUER))
            self.assertIsNotNone(check(dict(
                (key, value) for key, value in DISCOVERY.items()
                if key != name), ISSUER))
        self.assertIsNotNone(check(['not', 'a', 'document'], ISSUER))
        # a document that is not the issuer's is neither used nor kept
        self._configure()
        discover = self._saved[0]
        get, oidc_sso._http_get_json = oidc_sso._http_get_json, \
            lambda url, **kw: dict(DISCOVERY, issuer='https://evil.example.org')
        try:
            self.assertRaises(ValueError, discover, self.request.registry)
            self.assertIsNone(getattr(
                self.request.registry, oidc_sso.DISCOVERY_ATTR, None))
            oidc_sso._http_get_json = lambda url, **kw: dict(DISCOVERY)
            self.assertEqual(discover(self.request.registry), DISCOVERY)
        finally:
            oidc_sso._http_get_json = get
            if hasattr(self.request.registry, oidc_sso.DISCOVERY_ATTR):
                delattr(self.request.registry, oidc_sso.DISCOVERY_ATTR)

    def test_a_provider_that_does_not_answer_is_said_on_the_login_page(self):
        self._configure()

        def down(registry):
            raise IOError('connection refused')

        oidc_sso.discover = down
        response = oidc_sso.begin_login(self.request)
        self.assertIsInstance(response, HTTPFound)
        self.assertIn('@@login', response.location)
        self.assertEqual(self._round_trips(), {})

    # ------------------------------------------------ the round trips

    def test_each_tab_has_its_round_trip(self):
        """One slot for all: a second tab undid the first, and a link
        anybody can build undid any."""
        self._configure()
        self.request.GET.clear()
        oidc_sso.begin_login(self.request)
        first = self._begun(state='tab-1', nonce='no-1')
        oidc_sso.begin_login(self.request)
        self._begun(state='tab-2', nonce='no-2')
        self.assertEqual(set(self._round_trips()), {'tab-1', 'tab-2'})
        self.assertNotEqual(first['verifier'],
                            self._round_trips()['tab-2']['verifier'])
        # a refusal somebody forged, a state nobody started
        self.request.GET.clear()
        self.request.GET['error'] = 'access_denied'
        self.request.GET['state'] = 'forged'
        self.assertIn('@@login', oidc_sso.finish_login(self.request).location)
        self.assertEqual(set(self._round_trips()), {'tab-1', 'tab-2'})
        # the second tab comes back first, then the first one
        self._wire_provider(self._claims('tabs@example.com', nonce='no-2'))
        self.assertEqual(self._callback(state='tab-2').location,
                         self.request.resource_url(self.root))
        self.assertEqual(set(self._round_trips()), {'tab-1'})
        self._wire_provider(self._claims('tabs@example.com', nonce='no-1'))
        self.assertEqual(self._callback(state='tab-1').location,
                         self.request.resource_url(self.root))
        self.assertEqual(self._round_trips(), {})
        # no more than a few at once: the oldest gives way
        started = []
        for number in range(oidc_sso.PENDING_MAX + 2):
            oidc_sso.begin_login(self.request)
            trips = self._round_trips()
            started.append(max(trips, key=lambda key: trips[key]['at']))
        self.assertEqual(len(set(started)), oidc_sso.PENDING_MAX + 2)
        self.assertEqual(set(self._round_trips()),
                         set(started[-oidc_sso.PENDING_MAX:]))

    def test_the_address_to_come_back_to_is_a_plain_one(self):
        safe = oidc_sso.safe_came_from
        root = self.request.resource_url(self.root)
        for odd in ('http://example.com/id\u00e9e', '/id\u00e9e',
                    'http://example.com/a b', '/\u202egnp.exe'):
            self.assertEqual(safe(self.request, odd), root, repr(odd))
        self.assertEqual(safe(self.request, '/id%C3%A9e'), '/id%C3%A9e')
        # too long for the session cookie that carries the round trip
        self._configure()
        self.request.GET.clear()
        self.request.GET['came_from'] = '/idea?' + 'x' * 600
        oidc_sso.begin_login(self.request)
        (entry,) = self._round_trips().values()
        self.assertEqual(entry['came_from'], root)
        # a state that is not ASCII is a state nobody started
        self.assertIn('@@login', self._callback(state='\u00e9tat').location)

    # ------------------------- a pre-existing account and its identity

    def _ask_link(self, local, signed_in_ago=0, offered=True):
        """``local``, who gave its password ``signed_in_ago`` seconds
        ago, follows "Link my account". ``(entry, response)``: the
        round trip that left for the provider (None when none did)
        and where the browser is sent."""
        self.request.user = local
        self.request.session.pop(oidc_sso.SESSION_LINK, None)
        if offered and local is not None:
            # what the login form does after a password sign-in
            oidc_sso.offer_link(self.request, local)
            mark = self.request.session.get(oidc_sso.SESSION_LINK)
            if mark and signed_in_ago:
                self.request.session[oidc_sso.SESSION_LINK] = (
                    mark[0], mark[1] - signed_in_ago)
        self.request.GET.clear()
        self.request.GET['link'] = '1'
        before = dict(self._round_trips())
        response = oidc_sso.begin_login(self.request)
        self.request.GET.clear()
        if self._round_trips() == before:
            return None, response
        return self._begun(), response

    def _link(self, local, email, sub=None, verified=True, auth_age=0,
              **extra):
        """``local``, who just signed in with its password, asks to
        be attached to the identity it then proves at the provider."""
        import time
        entry, response = self._ask_link(local)
        self.assertIsNotNone(entry)
        # the provider is asked to authenticate the member anew
        self.assertIn('prompt=login', response.location)
        self.assertIn('max_age=0', response.location)
        if auth_age is not None:
            extra['auth_time'] = time.time() - auth_age
        claims = self._claims(email, email_verified=verified, **extra)
        if sub:
            claims['sub'] = sub
        self._wire_provider(claims)
        return entry, self._callback(signed_in=local)

    def test_an_account_is_not_adopted_on_its_address_by_default(self):
        """The address is what the provider SAYS: whoever can have
        any address recorded there would take the account that
        carries it here."""
        self._configure(adopt_by_email='false')
        legacy = self._make_member('legacy@example.com', 'legacy')
        users = find_service(self.root, 'principals')['users']
        count = len(users)
        self._prime_session()
        self._wire_provider(self._claims(
            'legacy@example.com', email_verified=True))
        response = self._callback()
        self.assertIn('@@login', response.location)
        self.assertFalse(oidc_sso.is_sso_account(legacy))
        self.assertTrue(legacy.check_password('adapass'))
        # ... and no second account under the same address
        self.assertEqual(len(users), count)
        # the setting is absent: the same
        del self.request.registry.settings['oidc_sso.adopt_by_email']
        self._prime_session()
        self.assertIn('@@login', self._callback().location)
        self.assertFalse(oidc_sso.is_sso_account(legacy))

    def test_the_holder_of_an_account_links_it(self):
        self._configure(adopt_by_email='false', **self.LEVELS)
        legacy = self._make_member('legacy@example.com', 'legacy')
        legacy.api_token = 'a' * 32
        legacy.reindex()
        users = find_service(self.root, 'principals')['users']
        count = len(users)
        # the address at the cooperative need not be the one of here
        entry, response = self._link(
            legacy, 'at-the-coop@example.com', groups=self.COOPERATOR)
        self.assertEqual(entry['link'], str(oidc_sso.get_oid(legacy)))
        self.assertEqual(response.location,
                         self.request.resource_url(self.root))
        self.assertEqual(legacy.oidc_sso_sub, 'sub-at-the-coop@example.com')
        self.assertIs(oidc_sso.find_person_by_subject(
            self.root, 'sub-at-the-coop@example.com'), legacy)
        self.assertEqual(len(users), count)
        self.assertIs(legacy.oidc_sso_participant, True)
        # the address of here is kept: the one the provider vouches
        # for waits until the holder has shown they read it
        self.assertEqual(legacy.email, 'legacy@example.com')
        self.assertEqual(oidc_sso.pending_address(legacy)['address'],
                         'at-the-coop@example.com')
        # the keys of before open nothing any more
        self.assertFalse(legacy.check_password('adapass'))
        self.assertIsNone(legacy.api_token)
        self.assertFalse(oidc_sso.local_login_allowed(self.request, legacy))
        # this browser session is the account's
        self.assertTrue(oidc_sso.opened_through_sso(self.request, legacy))
        # what allowed the link is spent
        self.assertNotIn(oidc_sso.SESSION_LINK, self.request.session)
        # from now on the member signs in through the SSO
        response, _ = self._sign_in(
            'at-the-coop@example.com', self.COOPERATOR)
        self.assertNotIn('@@login', response.location)
        self.assertEqual(len(users), count)
        self.assertTrue(oidc_sso.opened_through_sso(self.request, legacy))

    def test_a_link_attaches_what_was_asked_and_nothing_else(self):
        self._configure(adopt_by_email='false')
        legacy = self._make_member('legacy@example.com', 'legacy')
        other = self._make_member('other@example.com', 'other')
        users = find_service(self.root, 'principals')['users']
        count = len(users)

        def untouched():
            self.assertFalse(oidc_sso.is_sso_account(legacy))
            self.assertFalse(oidc_sso.is_sso_account(other))
            self.assertTrue(legacy.check_password('adapass'))
            self.assertEqual(len(users), count)

        # asked for by one account, completed in the session of another
        entry, _ = self._ask_link(legacy)
        self.assertEqual(entry['link'], str(oidc_sso.get_oid(legacy)))
        self._wire_provider(self._claims(
            'coop@example.com', email_verified=True,
            auth_time=time.time()))
        response = self._callback(signed_in=other)
        self.assertIn('@@login', response.location)
        untouched()
        # ... or of nobody
        entry, _ = self._ask_link(legacy)
        self._wire_provider(self._claims(
            'coop@example.com', email_verified=True,
            auth_time=time.time()))
        self.assertIn('@@login', self._callback().location)
        untouched()
        self.assertIsNone(oidc_sso.find_person_by_email('coop@example.com'))
        # an identity that already has its account here: not merged
        _, member = self._sign_in('coop@example.com', [])
        self.assertTrue(oidc_sso.is_sso_account(member))
        count = len(users)
        _, response = self._link(legacy, 'coop@example.com')
        self.assertIn('@@login', response.location)
        untouched()
        self.assertIs(oidc_sso.find_person_by_subject(
            self.root, 'sub-coop@example.com'), member)

    def test_a_link_takes_a_proof_of_this_moment_on_both_sides(self):
        """Attaching an account hands it over for good. A session
        left open is not enough to ask for it, the identity this
        browser happens to have open at the provider is not the one
        it is given to."""
        self._configure(adopt_by_email='false')
        legacy = self._make_member('legacy@example.com', 'legacy')
        other = self._make_member('other@example.com', 'other')
        users = find_service(self.root, 'principals')['users']
        count = len(users)

        def refused(entry, response):
            # no round trip left for the provider: an ordinary
            # sign-in instead would open — or create — another account
            self.assertIsNone(entry)
            self.assertIn('@@login', response.location)
            self.assertFalse(oidc_sso.is_sso_account(legacy))
            self.assertEqual(len(users), count)

        # the password was not given in this session (another door,
        # a link somebody sent), or too long ago
        refused(*self._ask_link(legacy, offered=False))
        refused(*self._ask_link(
            legacy, signed_in_ago=oidc_sso.LINK_TTL + 60))
        # ... or was given for another account
        self._ask_link(other)
        mark = self.request.session[oidc_sso.SESSION_LINK]
        self.request.user = legacy
        self.request.GET['link'] = '1'
        self.request.session[oidc_sso.SESSION_PENDING] = {}
        response = oidc_sso.begin_login(self.request)
        self.assertEqual(self.request.session[oidc_sso.SESSION_LINK], mark)
        refused(None if not self._round_trips() else 1, response)
        # nobody signed in; an account already bound
        refused(*self._ask_link(None))
        _, member = self._sign_in('bound@example.com', [])
        count = len(users)
        refused(*self._ask_link(member))
        # a moment ago: the round trip leaves
        entry, response = self._ask_link(
            legacy, signed_in_ago=oidc_sso.LINK_TTL - 60)
        self.assertIsNotNone(entry)
        self.request.session[oidc_sso.SESSION_PENDING] = {}
        # at the provider: a session it remembered is not a proof ...
        for auth_age in (3600, None):
            _, response = self._link(
                legacy, 'coop@example.com', auth_age=auth_age)
            self.assertIn('@@login', response.location, auth_age)
            self.assertFalse(oidc_sso.is_sso_account(legacy))
            self.assertTrue(legacy.check_password('adapass'))
            self.assertEqual(len(users), count)
        # ... an authentication of this moment is
        _, response = self._link(legacy, 'coop@example.com')
        self.assertNotIn('@@login', response.location)
        self.assertEqual(legacy.oidc_sso_sub, 'sub-coop@example.com')
        self.assertEqual(len(users), count)

    def test_an_address_that_follows_is_one_the_provider_vouches_for(self):
        self._configure(adopt_by_email='false')
        legacy = self._make_member('legacy@example.com', 'legacy')
        self._make_member('taken@example.com', 'taken')
        sent = len(self._outbox())
        # not verified: linked, the address of here kept, and nothing
        # is even asked of the address the provider names
        self._link(legacy, 'unverified@example.com', verified=False)
        self.assertTrue(oidc_sso.is_sso_account(legacy))
        self.assertEqual(legacy.email, 'legacy@example.com')
        self.assertIsNone(oidc_sso.pending_address(legacy))
        # carried by another account here: kept too
        self._prime_session()
        self._wire_provider(self._claims(
            'taken@example.com', sub='sub-unverified@example.com',
            email_verified=True))
        self.assertNotIn('@@login', self._callback().location)
        self.assertEqual(legacy.email, 'legacy@example.com')
        self.assertIsNone(oidc_sso.pending_address(legacy))
        self.assertEqual(len(self._outbox()), sent)

    def test_adoption_changes_the_keys_of_the_account(self):
        # where adoption on the address is switched on
        self._configure()
        legacy = self._make_member('legacy@example.com', 'legacy')
        legacy.api_token = 'b' * 32
        _, person = self._sign_in('legacy@example.com', [])
        self.assertIs(person, legacy)
        self.assertFalse(legacy.check_password('adapass'))
        self.assertIsNone(legacy.api_token)
        from novaideo.graphql.util import get_user_by_token
        self.assertIsNone(get_user_by_token('b' * 32))

    def test_an_account_with_powers_is_never_adopted(self):
        """Adopted on its address, the account of a moderator or of
        an administrator would be the prize of the first comer."""
        self._configure()
        for role in oidc_sso.PRIVILEGED_ROLES:
            email = 'power-%s@example.com' % role.lower()
            power = self._make_member(email)
            grant_roles(power, roles=(role,))
            self.assertTrue(oidc_sso.is_privileged(power), role)
            self._prime_session()
            self._wire_provider(self._claims(email, email_verified=True))
            self.assertIn('@@login', self._callback().location, role)
            self.assertFalse(oidc_sso.is_sso_account(power), role)
        plain = self._make_member('plain@example.com')
        self.assertFalse(oidc_sso.is_privileged(plain))
        self.assertTrue(oidc_sso.is_privileged(self.admin))
        # its holder links it; an administrator keeps the password
        # door (no lock-out when the provider is down)
        boss = self._make_member('boss@example.com')
        grant_roles(boss, roles=('SiteAdmin',))
        _, response = self._link(boss, 'boss@example.com')
        self.assertNotIn('@@login', response.location)
        self.assertTrue(oidc_sso.is_sso_account(boss))
        self.assertTrue(boss.check_password('adapass'))

    def test_a_local_account_is_told_where_to_link(self):
        flashed = []

        class Api(object):
            def flash(self, message, queue='info'):
                flashed.append((queue, message))

        self.request.sdiapi = Api()
        try:
            local = self._make_member('local@example.com', 'local')
            oidc_sso.offer_link(self.request, local)
            self.assertEqual(flashed, [])   # no connector, no offer
            self.assertNotIn(oidc_sso.SESSION_LINK, self.request.session)
            self._configure(button_title='<Coop>')
            oidc_sso.offer_link(self.request, local)
            # for a while, this session may attach this account
            oid, since = self.request.session[oidc_sso.SESSION_LINK]
            self.assertEqual(oid, str(oidc_sso.get_oid(local)))
            self.assertLessEqual(abs(time.time() - since), 5)
            (queue, message), = flashed
            self.assertEqual(queue, 'info')
            self.assertIn('href="http://example.com/oidcsso/login?link=1"',
                          message)
            # every part is text, the link is ours
            self.assertIn('&lt;Coop&gt;', message)
            self.assertEqual(message.count('<'), 2)
            oidc_sso.bind_subject(self.root, local, 'sub-local')
            oidc_sso.offer_link(self.request, local)
            self.assertEqual(len(flashed), 1)
        finally:
            del self.request.sdiapi

    def test_an_administrator_detaches_an_account(self):
        """The identities of the provider were renumbered: the
        subject of the account no longer exists, and its holder is
        refused under the new one."""
        self._configure(adopt_by_email='false', **self.LEVELS)
        _, person = self._sign_in('moved@example.com', self.COOPERATOR)
        person.api_token = 'd' * 32
        person.reindex()
        self._prime_session()
        self._wire_provider(self._claims(
            'moved@example.com', sub='sub-renumbered',
            email_verified=True, groups=self.COOPERATOR))
        self.assertIn('@@login', self._callback().location)
        self.assertEqual(person.oidc_sso_sub, 'sub-moved@example.com')
        oidc_sso.unbind_subject(self.root, person)
        self.assertFalse(oidc_sso.is_sso_account(person))
        self.assertIsNone(oidc_sso.find_person_by_subject(
            self.root, 'sub-moved@example.com'))
        self.assertIsNone(person.api_token)
        self.assertIsNone(person.oidc_sso_participant)
        # a local account again: a reader until it is linked ...
        self.assertTrue(oidc_sso.local_login_allowed(self.request, person))
        self.assertTrue(oidc_sso.is_reader(person))
        # ... which its holder does, under the identity they have now
        _, response = self._link(
            person, 'moved@example.com', sub='sub-renumbered',
            groups=self.COOPERATOR)
        self.assertNotIn('@@login', response.location)
        self.assertEqual(person.oidc_sso_sub, 'sub-renumbered')
        self.assertFalse(oidc_sso.is_reader(person))

    # ------------------------------------- one door for a bound account

    def test_a_session_the_connector_did_not_open_is_not_the_members(self):
        """A password kept from before the binding, substanced's own
        login form, a social connector: a bound account has ONE door,
        whatever opened the session."""
        self._configure(**self.LEVELS)
        _, person = self._sign_in('door@example.com', self.COOPERATOR)
        # the SSO opened this one
        self.assertTrue(oidc_sso.opened_through_sso(self.request, person))
        self.assertIsNone(oidc_sso.recheck_session(self._event(person)))
        # another door did: a page load goes back through the SSO ...
        with self.assertRaises(HTTPFound) as raised:
            oidc_sso.recheck_session(self._event(person, opened=False))
        self.assertIn('/oidcsso/login', raised.exception.location)
        # ... anything else is refused, however fresh the proof is
        for method, xhr in (('POST', False), ('GET', True)):
            self.assertRaises(
                HTTPForbidden, oidc_sso.recheck_session,
                self._event(person, method=method, xhr=xhr, opened=False))
        # the session of another account is not this one's either
        other = self._make_member('door2@example.com')
        oidc_sso.bind_subject(self.root, other, 'sub-door2')
        event = self._event(person)
        self.request.user = other
        self.assertRaises(HTTPFound, oidc_sso.recheck_session, event)
        # where the password door is open, it is a door
        self.request.registry.settings['oidc_sso.local_login'] = 'true'
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, opened=False)))
        del self.request.registry.settings['oidc_sso.local_login']
        grant_roles(person, roles=('SiteAdmin',))
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, opened=False)))
        # a local account is not concerned
        local = self._make_member('door3@example.com')
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(local, opened=False)))

    @contextlib.contextmanager
    def _clock(self, now):
        """The authentication cookies are dated ``now``."""
        from pyramid import authentication

        class Clock(object):
            @staticmethod
            def time():
                return now

        time_mod = authentication.time_mod
        authentication.time_mod = Clock
        try:
            yield
        finally:
            authentication.time_mod = time_mod

    def _browser(self, person, signed_in_at):
        """A request from a browser in which ``person`` signed in at
        that moment: it carries the authentication cookie of then."""
        from pyramid.interfaces import IAuthenticationPolicy
        from pyramid.request import Request
        from substanced.util import get_oid
        policy = self.request.registry.getUtility(IAuthenticationPolicy)
        blank = Request.blank('/')
        blank.registry = self.request.registry
        with self._clock(signed_in_at):
            cookie = policy.remember(blank, get_oid(person))[0][1]
        request = Request.blank(
            '/', headers={'Cookie': cookie.split(';', 1)[0]})
        request.registry = self.request.registry
        request.context = self.root
        return policy, request

    def test_detaching_an_account_closes_its_sessions(self):
        """Detaching erased the token and the password, and left the
        browser sessions: the cookie of a session names the account,
        which keeps its identifier — still signed in while detached,
        and taken for a session of the new binding afterwards."""
        from substanced.util import get_oid
        self._configure(**self.LEVELS)
        _, person = self._sign_in('detach@example.com', self.COOPERATOR)
        oid = get_oid(person)
        now = time.time()
        # a browser where the account was signed in an hour ago
        mark = self.request.session[oidc_sso.SESSION_ACCOUNT]
        self.assertTrue(mark.startswith(str(oid) + ':'))
        policy, before = self._browser(person, now - 3600)
        self.assertEqual(policy.authenticated_userid(before), oid)
        self.assertFalse(oidc_sso.session_closed(person, before))
        oidc_sso.unbind_subject(self.root, person)
        self.assertIsNone(person.oidc_sso_binding)
        # its cookie names nobody any more: on a new request ...
        policy, before = self._browser(person, now - 3600)
        self.assertTrue(oidc_sso.session_closed(person, before))
        self.assertIsNone(policy.authenticated_userid(before))
        self.assertNotIn(oid, policy.effective_principals(before))
        # ... nor would it be renewed on the way
        self.assertTrue(before._authtkt_reissue_revoked)
        # the cookie of the very second of the detachment neither
        policy, same = self._browser(
            person, person.oidc_sso_sessions_closed_at)
        self.assertIsNone(policy.authenticated_userid(same))
        # the holder asks for a password and signs in: a session of
        # after the detachment is theirs
        policy, after = self._browser(person, now + 60)
        self.assertEqual(policy.authenticated_userid(after), oid)
        self.assertIn(oid, policy.effective_principals(after))
        # an account that was never detached is not concerned
        other = self._make_member('never@example.com')
        policy, plain = self._browser(other, now - 3600)
        self.assertEqual(policy.authenticated_userid(plain), get_oid(other))
        # they link the account to the identity they have now: the
        # mark of the earlier binding is not a mark of this one
        _, response = self._link(
            person, 'detach@example.com', sub='sub-of-now',
            groups=self.COOPERATOR)
        self.assertNotIn('@@login', response.location)
        self.assertEqual(person.oidc_sso_sub, 'sub-of-now')
        fresh = self.request.session[oidc_sso.SESSION_ACCOUNT]
        self.assertNotEqual(fresh, mark)
        self.assertTrue(oidc_sso.opened_through_sso(self.request, person))
        event = self._event(person)
        self.assertIsNone(oidc_sso.recheck_session(event))
        for stale in (mark, str(oid), str(oid) + ':', ''):
            self.request.session[oidc_sso.SESSION_ACCOUNT] = stale
            self.assertFalse(
                oidc_sso.opened_through_sso(self.request, person), stale)
            with self.assertRaises(HTTPFound) as raised:
                oidc_sso.recheck_session(event)
            self.assertIn('/oidcsso/login', raised.exception.location)
        # the cookies of before the detachment stay closed, bound again
        policy, before = self._browser(person, now - 3600)
        self.assertIsNone(policy.authenticated_userid(before))
        # the connector taken off, they are no more believed
        settings = self.request.registry.settings
        for key in list(settings):
            if key.startswith(oidc_sso.SETTINGS_PREFIX):
                del settings[key]
        policy, before = self._browser(person, now - 3600)
        self.assertIsNone(policy.authenticated_userid(before))

    def test_a_closed_session_is_not_renewed(self):
        """Where the authentication cookie has a lifetime
        (``novaideo.auth_timeout``) it is renewed when it is used: a
        cookie closed by a detachment must not come back dated of
        now."""
        from pyramid.interfaces import IAuthenticationPolicy
        from pyramid.response import Response
        from substanced.util import get_oid
        from novaideo.sessions import SignedInPolicy
        registry = self.request.registry
        usual = registry.getUtility(IAuthenticationPolicy)
        registry.registerUtility(SignedInPolicy(
            's' * 40, callback=oidc_sso.session_groups,
            timeout=36000, reissue_time=3600), IAuthenticationPolicy)

        def renewed(request):
            response = Response()
            request._process_response_callbacks(response)
            return any(value.startswith('auth_tkt=') for value in
                       response.headers.getall('Set-Cookie'))

        try:
            self._configure(**self.LEVELS)
            _, person = self._sign_in('renew@example.com', self.COOPERATOR)
            oid = get_oid(person)
            now = time.time()
            policy, request = self._browser(person, now - 7200)
            self.assertEqual(policy.authenticated_userid(request), oid)
            self.assertTrue(renewed(request))
            oidc_sso.unbind_subject(self.root, person)
            policy, request = self._browser(person, now - 7200)
            self.assertIsNone(policy.authenticated_userid(request))
            self.assertFalse(renewed(request))
            # one issued since is, as any other
            policy, request = self._browser(person, now + 60)
            self.assertEqual(policy.authenticated_userid(request), oid)
        finally:
            registry.registerUtility(usual, IAuthenticationPolicy)

    def test_a_cookie_written_again_stays_closed(self):
        """A cookie that has a lifetime is written again while it is
        used, dated of then. A request under way when an account is
        detached — it read the account as it was — brings back a
        cookie dated of AFTER the detachment: the date of a cookie
        says nothing, the moment its browser signed in does, and a
        renewal carries it over."""
        from pyramid.authentication import AuthTktAuthenticationPolicy
        from pyramid.request import Request
        from substanced.util import get_oid
        from novaideo.sessions import SignedInPolicy, signed_in_at
        self._configure(**self.LEVELS)
        _, person = self._sign_in('again@example.com', self.COOPERATOR)
        oid = get_oid(person)
        now = int(time.time())
        policy, before = self._browser(person, now - 7200)
        self.assertIsInstance(policy, SignedInPolicy)
        identity = policy.cookie.identify(before)
        self.assertEqual(signed_in_at(identity['tokens']), now - 7200)

        def browser(cookie):
            request = Request.blank(
                '/', headers={'Cookie': cookie.split(';', 1)[0]})
            request.registry = self.request.registry
            request.context = self.root
            return request

        def written_again(at):
            """What Pyramid does when it renews a ticket: the same
            account, the same tokens, the date of now."""
            with self._clock(at):
                return browser(policy.cookie.remember(
                    before, oid, tokens=identity['tokens'])[0][1])

        oidc_sso.unbind_subject(self.root, person)
        closed_at = person.oidc_sso_sessions_closed_at
        late = written_again(closed_at + 30)
        renewed = policy.cookie.identify(late)
        # dated of after the closing, and signed in before it
        self.assertGreater(renewed['timestamp'], closed_at)
        self.assertEqual(signed_in_at(renewed['tokens']), now - 7200)
        self.assertTrue(oidc_sso.session_closed(person, late))
        self.assertIsNone(policy.authenticated_userid(late))
        self.assertNotIn(oid, policy.effective_principals(late))
        # a cookie that does not say since when was written before
        # cookies did: before anything was closed
        with self._clock(closed_at + 60):
            silent = browser(AuthTktAuthenticationPolicy.remember(
                policy, before, oid)[0][1])
        self.assertIsNone(signed_in_at(
            policy.cookie.identify(silent)['tokens']))
        self.assertIsNone(policy.authenticated_userid(silent))
        # ... which closes nothing for an account never detached
        other = self._make_member('silent@example.com')
        with self._clock(now - 7200):
            silent = browser(AuthTktAuthenticationPolicy.remember(
                policy, before, get_oid(other))[0][1])
        self.assertEqual(
            policy.authenticated_userid(silent), get_oid(other))
        # a moment slipped in by whoever signs in is not kept: the
        # sign-in is of now
        with self._clock(closed_at + 90):
            cookie = policy.remember(
                before, oid, tokens=['since1', 'other'])[0][1]
        tokens = policy.cookie.identify(browser(cookie))['tokens']
        self.assertEqual(signed_in_at(tokens), closed_at + 90)
        self.assertIn('other', tokens)
        self.assertNotIn('since1', tokens)
        self.assertEqual(
            policy.authenticated_userid(browser(cookie)), oid)
        # a context outside the site: nobody, and no error
        stray = browser(cookie)
        stray.context = object()
        self.assertIsNone(policy.authenticated_userid(stray))

    def test_a_binding_made_before_keeps_its_sessions(self):
        """An account bound before bindings were numbered carries no
        generation: its sessions are marked with the account alone,
        and stay good until it is bound anew."""
        from substanced.util import get_oid
        self._configure(**self.LEVELS)
        person = self._bound('early@example.com', 60)
        person.oidc_sso_binding = None
        self.request.session[oidc_sso.SESSION_ACCOUNT] = str(get_oid(person))
        self.assertTrue(oidc_sso.opened_through_sso(self.request, person))
        oidc_sso.bind_subject(self.root, person, 'sub-early-again')
        self.assertFalse(oidc_sso.opened_through_sso(self.request, person))

    # ------------------------------------ the address of a bound account

    @contextlib.contextmanager
    def _flashed(self):
        """What the pages are given to show: ``(queue, markup)``."""
        flashed = []

        class Api(object):
            def flash(self, message, queue='info'):
                flashed.append((queue, message))

        self.request.sdiapi = Api()
        try:
            yield flashed
        finally:
            del self.request.sdiapi

    def _outbox(self):
        from pyramid_mailer import get_mailer
        return get_mailer(self.request).outbox

    def _address_token(self, message):
        """The token the link of a confirmation message carries."""
        found = re.findall(
            r'@@confirmaddress\?token=([A-Za-z0-9_-]+)', message.body)
        self.assertEqual(len(found), 1, message.body)
        return found[0]

    def _moves(self, email, sub, verified=True, **extra):
        """The member bound to ``sub`` signs in; the provider gives
        ``email`` for them."""
        self._prime_session()
        self._wire_provider(self._claims(
            email, sub=sub, email_verified=verified, **extra))
        return self._callback()

    def _aged(self, person, seconds):
        """The last confirmation message left that much earlier."""
        address, digest, sent_at, count = person.oidc_sso_pending_address
        person.oidc_sso_pending_address = (
            address, digest, sent_at - seconds, count)

    def test_a_new_address_waits_for_its_holder(self):
        """The provider vouched for an address, and the account took
        it at once. But a directory can hold an address its member
        never proved to read (AlirPunkto confirms a change by a
        message to the address of BEFORE): that mailbox then got the
        messages of the account and, where the account has a
        password door, the links that recover it."""
        self._configure(**self.LEVELS)
        _, person = self._sign_in('old@example.com', self.COOPERATOR)
        sub = person.oidc_sso_sub
        outbox = self._outbox()
        sent = len(outbox)
        with self._flashed() as flashed:
            response = self._moves(
                'New@Example.com', sub, groups=self.COOPERATOR)
        self.assertEqual(response.location, 'http://example.com/after')
        # the account keeps its address
        self.assertEqual(person.email, 'old@example.com')
        self.assertIs(
            oidc_sso.find_person_by_email('old@example.com'), person)
        self.assertIsNone(oidc_sso.find_person_by_email('new@example.com'))
        pending = oidc_sso.pending_address(person)
        self.assertEqual(pending['address'], 'new@example.com')
        self.assertEqual(pending['messages'], 1)
        # one message, to the new address alone
        self.assertEqual(len(outbox), sent + 1)
        message = outbox[-1]
        self.assertEqual(list(message.recipients), ['new@example.com'])
        token = self._address_token(message)
        # whoever reads that mailbox may be somebody else: the
        # message names neither the account nor its holder
        for private in ('old@example.com', 'Ada', person.__name__,
                        str(oidc_sso.get_oid(person))):
            self.assertNotIn(private, message.body + message.subject)
        # what is read in the database confirms nothing
        self.assertNotIn(token, repr(person.oidc_sso_pending_address))
        # the member is told, with a link that is ours
        self.assertEqual([queue for queue, text in flashed], ['info'])
        self.assertIn('new@example.com', flashed[0][1])
        self.assertIn('@@confirmaddress"', flashed[0][1])
        # signing in again sends nothing more, and tells again
        with self._flashed() as flashed:
            self._moves('new@example.com', sub, groups=self.COOPERATOR)
        self.assertEqual(len(outbox), sent + 1)
        self.assertEqual([queue for queue, text in flashed], ['info'])
        self.assertEqual(oidc_sso.pending_address(person), pending)
        # a token that is not the one of the message confirms nothing
        for wrong in ('', 'x' * 43, token[:-1], token + 'x', None, 7):
            self.assertIs(
                oidc_sso.confirm_address(self.request, person, wrong),
                oidc_sso.ADDRESS_EXPIRED)
            self.assertEqual(person.email, 'old@example.com')
        # nor does the token on another account
        other = self._bound('other@example.com', 60)
        self.assertIsNotNone(
            oidc_sso.confirm_address(self.request, other, token))
        self.assertEqual(other.email, 'other@example.com')
        # the holder presents it: they read that mailbox
        self.assertIsNone(
            oidc_sso.confirm_address(self.request, person, token))
        self.assertEqual(person.email, 'new@example.com')
        self.assertIsNone(oidc_sso.pending_address(person))
        self.assertIs(
            oidc_sso.find_person_by_email('new@example.com'), person)
        # once
        self.assertIsNotNone(
            oidc_sso.confirm_address(self.request, person, token))
        # and nothing waits at the next sign-in
        with self._flashed() as flashed:
            self._moves('new@example.com', sub, groups=self.COOPERATOR)
        self.assertEqual((len(outbox), flashed), (sent + 1, []))

    def test_a_confirmation_message_is_not_sent_for_ever(self):
        """The mailbox may be a stranger's (an address mistyped at
        the cooperative): it is written to when the member asks, a
        few times, and a link does not stay good."""
        self._configure(**self.LEVELS)
        _, person = self._sign_in('limits@example.com', self.COOPERATOR)
        sub = person.oidc_sso_sub
        outbox = self._outbox()
        self._moves('typo@example.com', sub, groups=self.COOPERATOR)
        sent = len(outbox)
        first = self._address_token(outbox[-1])

        def ask():
            return oidc_sso.send_address_confirmation(self.request, person)

        # a moment later: not yet
        self.assertEqual(ask(), 'wait')
        self.assertEqual(len(outbox), sent)
        self._aged(person, oidc_sso.ADDRESS_RESEND + 1)
        self.assertEqual(ask(), 'sent')
        self.assertEqual(len(outbox), sent + 1)
        self.assertEqual(list(outbox[-1].recipients), ['typo@example.com'])
        second = self._address_token(outbox[-1])
        self.assertNotEqual(first, second)
        # the link of the message before stopped working
        self.assertFalse(oidc_sso.holds_address_token(person, first))
        self.assertTrue(oidc_sso.holds_address_token(person, second))
        # a link is good for two days
        self._aged(person, oidc_sso.ADDRESS_TTL - 60)
        self.assertTrue(oidc_sso.holds_address_token(person, second))
        self._aged(person, 120)
        self.assertFalse(oidc_sso.holds_address_token(person, second))
        self.assertIs(
            oidc_sso.confirm_address(self.request, person, second),
            oidc_sso.ADDRESS_EXPIRED)
        self.assertEqual(person.email, 'limits@example.com')
        # ... and what waits still waits: another message can be asked
        self.assertIsNotNone(oidc_sso.pending_address(person))
        # a message dated in the future is not one to wait behind,
        # nor one whose link works
        self._aged(person, -3 * oidc_sso.ADDRESS_TTL)
        self.assertFalse(oidc_sso.holds_address_token(person, second))
        # five messages for one address, no more
        while ask() == 'sent':
            self._aged(person, oidc_sso.ADDRESS_RESEND + 1)
        self.assertEqual(ask(), 'spent')
        self.assertEqual(
            len(outbox), sent + oidc_sso.ADDRESS_MESSAGES - 1)
        self.assertEqual(oidc_sso.pending_address(person)['messages'],
                         oidc_sso.ADDRESS_MESSAGES)
        # signing in again does not start the count again
        self._moves('typo@example.com', sub, groups=self.COOPERATOR)
        self.assertEqual(ask(), 'spent')
        self.assertEqual(
            len(outbox), sent + oidc_sso.ADDRESS_MESSAGES - 1)
        # the last link still works for its two days
        last = self._address_token(outbox[-1])
        self.assertTrue(oidc_sso.holds_address_token(person, last))
        # nothing waits: nothing is sent
        local = self._make_member('nothing-waits@example.com')
        self.assertIsNone(
            oidc_sso.send_address_confirmation(self.request, local))
        # a record nobody can read is no record
        for junk in ((), ('a@example.com',), 'text', 7,
                     ('', 'digest', 0, 0), ('a@example.com', 'd', 'x', 0)):
            local.oidc_sso_pending_address = junk
            self.assertIsNone(oidc_sso.pending_address(local), junk)
            self.assertFalse(oidc_sso.holds_address_token(local, 'd'))

    def test_only_the_address_the_provider_gives_now_waits(self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('here@example.com', self.COOPERATOR)
        sub = person.oidc_sso_sub
        self._make_member('taken@example.com', 'taken')
        outbox = self._outbox()
        self._moves('first@example.com', sub, groups=self.COOPERATOR)
        first = self._address_token(outbox[-1])
        sent = len(outbox)
        # the provider gives yet another one: that one waits, and the
        # link sent to the first confirms nothing
        self._moves('second@example.com', sub, groups=self.COOPERATOR)
        self.assertEqual(len(outbox), sent + 1)
        self.assertEqual(
            list(outbox[-1].recipients), ['second@example.com'])
        self.assertEqual(oidc_sso.pending_address(person)['address'],
                         'second@example.com')
        self.assertIsNotNone(
            oidc_sso.confirm_address(self.request, person, first))
        self.assertEqual(person.email, 'here@example.com')
        # an address the provider does not vouch for, one that
        # another account carries here, the address of the account
        # itself: nothing waits any more
        for email, verified in (('third@example.com', False),
                                ('taken@example.com', True),
                                ('here@example.com', True)):
            self._moves('second@example.com', sub, groups=self.COOPERATOR)
            self.assertIsNotNone(oidc_sso.pending_address(person))
            token = self._address_token(outbox[-1])
            self.assertTrue(oidc_sso.holds_address_token(person, token))
            count = len(outbox)
            with self._flashed() as flashed:
                response = self._moves(
                    email, sub, verified=verified, groups=self.COOPERATOR)
            self.assertNotIn('@@login', response.location)
            self.assertIsNone(oidc_sso.pending_address(person), email)
            self.assertEqual(len(outbox), count, email)
            self.assertEqual(flashed, [], email)
            self.assertIsNotNone(
                oidc_sso.confirm_address(self.request, person, token))
            self.assertEqual(person.email, 'here@example.com')

    def test_an_address_taken_meanwhile_is_not_confirmed(self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('mine@example.com', self.COOPERATOR)
        self._moves('wanted@example.com', person.oidc_sso_sub,
                    groups=self.COOPERATOR)
        token = self._address_token(self._outbox()[-1])
        self._make_member('Wanted@example.com', 'quicker')
        self.assertIs(
            oidc_sso.confirm_address(self.request, person, token),
            oidc_sso.ADDRESS_TAKEN)
        self.assertEqual(person.email, 'mine@example.com')
        self.assertIsNone(oidc_sso.pending_address(person))

    def test_the_address_is_confirmed_by_its_holder_signed_in(self):
        """Reading the mailbox is not enough (its reader may be
        somebody else), nor is being signed in, nor following a link:
        the holder, signed in, is asked, and answers by a form."""
        from novaideo.views.user_management.confirm_address import (
            ConfirmAddressView)
        self._configure(**self.LEVELS)
        _, person = self._sign_in('page@example.com', self.COOPERATOR)
        outbox = self._outbox()
        self._moves('page-new@example.com', person.oidc_sso_sub,
                    groups=self.COOPERATOR)
        token = self._address_token(outbox[-1])
        sent = len(outbox)
        other = self._bound('page-other@example.com', 60)
        home = self.request.resource_url(self.root, '')
        csrf = self.request.session.get_csrf_token()
        signed_in = self.request.user

        def page(user, method='GET', **params):
            self.request.user = user
            self.request.method = method
            self.request.GET.clear()
            self.request.GET.update(params)
            self.assertIs(self.request.POST, self.request.params)
            try:
                with self._flashed() as flashed:
                    result = ConfirmAddressView(
                        self.root, self.request).update()
            finally:
                self.request.method = 'GET'
                self.request.GET.clear()
                self.request.user = signed_in
            queues = [queue for queue, text in flashed]
            if isinstance(result, HTTPFound):
                return result.location, queues
            view = ConfirmAddressView(self.root, self.request)
            return result['coordinates'][view.coordinates][0]['body'], queues

        confirm = {'token': token, 'csrf_token': csrf, 'form.confirm': '1'}
        # nobody signed in: sign in, come back
        location, queues = page(None, token=token)
        self.assertIn('@@login?came_from=', location)
        location, queues = page(None, 'POST', **confirm)
        self.assertIn('@@login?came_from=', location)
        # another account: nothing waits for it, whatever it sends
        self.assertEqual(page(other, token=token), (home, ['info']))
        self.assertEqual(page(other, 'POST', **confirm), (home, ['info']))
        self.assertEqual(other.email, 'page-other@example.com')
        # the holder opens the link: a question, nothing done
        body, queues = page(person, token=token)
        self.assertEqual(queues, [])
        self.assertIn('page-new@example.com', body)
        self.assertIn('page@example.com', body)
        self.assertIn('name="form.confirm"', body)
        self.assertIn('value="%s"' % token, body)
        self.assertIn('value="%s"' % csrf, body)
        self.assertNotIn('form.resend', body)
        # ... whatever the link carries
        page(person, **confirm)
        self.assertEqual(person.email, 'page@example.com')
        # without the link, the page says what waits and offers
        # another message
        body, queues = page(person)
        self.assertEqual(queues, [])
        self.assertIn('page-new@example.com', body)
        self.assertNotIn('form.confirm', body)
        self.assertIn('name="form.resend"', body)
        # a link that is not the one of the last message: told so
        body, queues = page(person, token='x' * 43)
        self.assertEqual(queues, ['warning'])
        self.assertNotIn('form.confirm', body)
        self.assertNotIn('x' * 43, body)
        # a form this session was not given changes nothing
        for forged in ({}, {'csrf_token': 'x' * 40}):
            post = dict(confirm)
            post.pop('csrf_token')
            post.update(forged)
            body, queues = page(person, 'POST', **post)
            self.assertEqual(queues, ['danger'])
            self.assertEqual(person.email, 'page@example.com')
            self.assertIsNotNone(oidc_sso.pending_address(person))
        # another message: not a moment after the one before
        ask = {'csrf_token': csrf, 'form.resend': '1'}
        self.assertEqual(page(person, 'POST', **ask)[1], ['warning'])
        self.assertEqual(len(outbox), sent)
        self._aged(person, oidc_sso.ADDRESS_RESEND + 1)
        location, queues = page(person, 'POST', **ask)
        self.assertEqual(queues, ['success'])
        self.assertIn('@@confirmaddress', location)
        self.assertNotIn('token', location)
        self.assertEqual(len(outbox), sent + 1)
        # its link replaced the one of before
        location, queues = page(person, 'POST', **confirm)
        self.assertEqual(queues, ['warning'])
        self.assertEqual(person.email, 'page@example.com')
        confirm['token'] = self._address_token(outbox[-1])
        # the holder says so
        location, queues = page(person, 'POST', **confirm)
        self.assertEqual((location, queues), (home, ['success']))
        self.assertEqual(person.email, 'page-new@example.com')
        self.assertIsNone(oidc_sso.pending_address(person))
        # once: the page has nothing more to say
        self.assertEqual(page(person, 'POST', **confirm), (home, ['info']))
        self.assertEqual(page(person, token=confirm['token']),
                         (home, ['info']))
        # no more message at the cap: the page says so, without a form
        self._moves('page-typo@example.com', person.oidc_sso_sub,
                    groups=self.COOPERATOR)
        address, digest, sent_at, count = person.oidc_sso_pending_address
        person.oidc_sso_pending_address = (
            address, digest, sent_at, oidc_sso.ADDRESS_MESSAGES)
        body, queues = page(person)
        self.assertNotIn('form.resend', body)
        self.assertNotIn('form.confirm', body)
        self.assertEqual(page(person, 'POST', **ask)[1], ['warning'])

    def test_the_address_of_a_bound_account_is_not_typed_in(self):
        """The profile form wrote the address it was given: for an
        account bound to the single sign-on, an address nobody proved
        to read, beside the one the identity gives."""
        from novaideo import form_guard
        from novaideo.views.user_management.edit import EditView
        self._configure(**self.LEVELS)
        _, bound = self._sign_in('typed@example.com', self.COOPERATOR)
        local = self._make_member('typed-local@example.com', 'local')

        def typed(person, address):
            self.request.user = person
            view = EditView(person, self.request)
            view.before_update()
            schema = view.schema.bind(
                request=self.request, context=person)
            with form_guard.form_scope(EditView, person):
                cstruct = schema.serialize(person)
                schema.deserialize(dict(cstruct, email=address))
            return [node.name for node in view.schema.children]

        self.assertNotIn('email', typed(bound, 'typed-in@example.com'))
        self.assertEqual(bound.email, 'typed@example.com')
        self.assertIn('email', typed(local, 'typed-in@example.com'))
        self.assertEqual(local.email, 'typed-in@example.com')
        # the connector taken off, its accounts are local ones
        settings = self.request.registry.settings
        for key in list(settings):
            if key.startswith(oidc_sso.SETTINGS_PREFIX):
                del settings[key]
        self.assertIn('email', typed(bound, 'typed-again@example.com'))
        self.assertEqual(bound.email, 'typed-again@example.com')

    def test_a_password_link_dies_with_what_it_opened(self):
        """A link to choose a password never expires. Sent to the
        mailbox the account had, or before the account changed hands,
        it would still choose a password after the account was bound,
        after its address changed, after it was detached."""
        self._configure(adopt_by_email='false', **self.LEVELS)
        principals = find_service(self.root, 'principals')
        resets = principals['resets']
        legacy = self._make_member('legacy@example.com', 'legacy')
        bystander = self._make_member('bystander@example.com', 'bystander')
        kept = principals.add_reset(bystander)
        principals.add_reset(legacy)
        principals.add_reset(legacy)
        self.assertEqual(len(resets), 3)
        # the account is bound to an identity
        self._link(legacy, 'legacy@example.com', groups=self.COOPERATOR)
        self.assertTrue(oidc_sso.is_sso_account(legacy))
        self.assertEqual(list(resets.values()), [kept])
        # its address changes
        principals.add_reset(legacy)
        self._moves('legacy-new@example.com', legacy.oidc_sso_sub,
                    groups=self.COOPERATOR)
        token = self._address_token(self._outbox()[-1])
        # (an address that waits changed nothing yet)
        self.assertEqual(len(resets), 2)
        self.assertIsNone(
            oidc_sso.confirm_address(self.request, legacy, token))
        self.assertEqual(list(resets.values()), [kept])
        # it is detached: and the address that waited for the
        # identity it had waits no more
        principals.add_reset(legacy)
        self._moves('legacy-third@example.com', legacy.oidc_sso_sub,
                    groups=self.COOPERATOR)
        token = self._address_token(self._outbox()[-1])
        oidc_sso.unbind_subject(self.root, legacy)
        self.assertEqual(list(resets.values()), [kept])
        self.assertIsNone(oidc_sso.pending_address(legacy))
        self.assertIsNotNone(
            oidc_sso.confirm_address(self.request, legacy, token))
        self.assertEqual(legacy.email, 'legacy-new@example.com')
        # bound again, nothing waits from the binding of before
        legacy.oidc_sso_pending_address = ('stale@example.com', 'd', 0, 1)
        oidc_sso.bind_subject(self.root, legacy, 'sub-anew')
        self.assertIsNone(oidc_sso.pending_address(legacy))

    def test_without_the_connector_its_accounts_are_local_ones(self):
        self._configure(**self.LEVELS)
        _, person = self._sign_in('gone@example.com', self.ORDINARY)
        person.oidc_sso_admitted = False
        self.assertRaises(HTTPFound, oidc_sso.recheck_session,
                          self._event(person))
        settings = self.request.registry.settings
        for key in list(settings):
            if key.startswith(oidc_sso.SETTINGS_PREFIX):
                del settings[key]
        self.assertIsNone(oidc_sso.recheck_session(
            self._event(person, method='POST', opened=False)))

    def test_the_token_opens_a_session_of_the_account(self):
        from novaideo.graphql.views import login as json_login
        self._configure(**self.LEVELS)
        _, person = self._sign_in('tokdoor@example.com', self.COOPERATOR)
        person.api_token = 'c' * 32
        person.reindex()
        self.request.session.pop(oidc_sso.SESSION_ACCOUNT, None)
        self.request.user = None
        self.request.body = json.dumps({'token': 'c' * 32}).encode()
        answer = json_login(self.root, self.request)
        self.assertIs(answer['status'], True)
        self.assertTrue(oidc_sso.opened_through_sso(self.request, person))

    def test_a_social_connector_opens_nothing_the_connector_would_not(self):
        from novaideo.connectors.core.content import validate_user

        def google(email):
            return {'user_data': {'email': email, 'first_name': 'G',
                                  'last_name': 'User'},
                    'source_data': {'app_name': 'google', 'id': email}}

        users = find_service(self.root, 'principals')['users']
        self._configure(**self.LEVELS)
        count = len(users)
        # the SSO keeps the door: no account beside it
        user, valid, headers = validate_user(
            self.root, self.request, google('outsider@example.net'))
        self.assertEqual((user, valid, headers), (None, False, None))
        self.assertEqual(len(users), count)
        # a bound account signs in through the SSO only
        _, bound = self._sign_in('bound@example.com', self.COOPERATOR)
        user, valid, headers = validate_user(
            self.root, self.request, google('bound@example.com'))
        self.assertIs(user, bound)
        self.assertFalse(valid)
        self.assertIsNone(headers)
        self.assertFalse(getattr(bound, 'source_data', None))
        # a local account keeps the door it had
        local = self._make_member('local@example.com', 'local')
        user, valid, headers = validate_user(
            self.root, self.request, google('local@example.com'))
        self.assertIs(user, local)
        self.assertTrue(valid)
        self.assertTrue(headers)

    def test_no_password_reset_for_a_bound_account(self):
        from pyramid_mailer import get_mailer
        from novaideo.views.user_management.reset_password import Send
        flashed = []

        class Api(object):
            def flash(self, message, queue='info'):
                flashed.append(queue)

        self.request.sdiapi = Api()
        try:
            self._configure(**self.LEVELS)
            _, bound = self._sign_in('reset@example.com', self.COOPERATOR)
            local = self._make_member('reset-local@example.com')
            resets = find_service(self.root, 'principals')['resets']
            outbox = get_mailer(self.request).outbox
            sent, count = len(outbox), len(resets)
            Send().start(self.root, self.request,
                         {'email': 'reset@example.com'})
            self.assertEqual((len(outbox), len(resets)), (sent, count))
            self.assertEqual(flashed[-1], 'warning')
            Send().start(self.root, self.request,
                         {'email': 'reset-local@example.com'})
            self.assertEqual(len(resets), count + 1)
            self.assertEqual(len(outbox), sent + 1)
        finally:
            del self.request.sdiapi

    # ------------------------------------------ the proof, at one level

    def test_the_proof_lapses_on_a_site_with_a_door_only(self):
        """No second level: everybody who signs in contributes — but
        a member who left must not keep writing by form posts for as
        long as no page load sends them back to the provider."""
        self._configure(required_claim='groups',
                        required_values='communityMembersGroup',
                        recheck_after='3600')
        _, person = self._sign_in('door-only@example.com', self.ORDINARY)
        self.assertFalse(oidc_sso.is_reader(person))
        self.assertTrue(oidc_sso.may_vote(person))
        self._create_idea('While the proof is fresh')
        person.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        self.assertTrue(oidc_sso.is_reader(person))
        self.assertFalse(oidc_sso.may_vote(person))
        self.request.invalidate_cache = True
        self.assertNotIn('ideamanagement.creatandpublish',
                         self._uids(self.root))
        # signing in again renews it
        self._sign_in('door-only@example.com', self.ORDINARY)
        self.assertFalse(oidc_sso.is_reader(person))
        # no level restricted at all: no delay, as before
        del self.request.registry.settings['oidc_sso.required_values']
        person.oidc_sso_checked_at -= datetime.timedelta(seconds=4000)
        self.assertFalse(oidc_sso.is_reader(person))
        self.assertTrue(oidc_sso.may_vote(person))

    # -------------------------------------------- the new account

    def test_a_new_account_takes_no_name_that_is_taken(self):
        """A pseudonym is a name one signs in with: the login form
        looks it up in the index that also holds the addresses, and
        takes the first account found."""
        self._configure()
        self._make_member('first@example.com', 'ada')
        _, twin = self._sign_in(
            'twin@example.com', [], preferred_username='ada')
        self.assertEqual(getattr(twin, 'pseudonym', ''), '')
        _, squatter = self._sign_in(
            'squatter@example.com', [],
            preferred_username='first@example.com')
        self.assertEqual(getattr(squatter, 'pseudonym', ''), '')
        _, free = self._sign_in(
            'free@example.com', [], preferred_username='grace')
        self.assertEqual(free.pseudonym, 'grace')
        # the claim that carries the public name is a setting
        self.request.registry.settings['oidc_sso.pseudonym_claim'] = \
            'nickname'
        _, nick = self._sign_in(
            'nick@example.com', [], nickname='hopper',
            preferred_username='5d0cbd4c-7b0e-4a7e-9d6a-0c8f5a1c9f10')
        self.assertEqual(nick.pseudonym, 'hopper')
        self.request.registry.settings['oidc_sso.pseudonym_claim'] = 'none'
        _, bare = self._sign_in(
            'bare@example.com', [], preferred_username='lovelace',
            given_name='Bare', family_name='Name')
        self.assertEqual(getattr(bare, 'pseudonym', ''), '')

    def test_a_new_account_speaks_a_language_of_the_site(self):
        """Without one, or with one the site does not have, the
        member's own profile form refused to be saved."""
        from novaideo import AVAILABLE_LANGUAGES
        self._configure()
        self.root.locale = 'fr'
        _, plain = self._sign_in('lang-none@example.com', [])
        self.assertEqual(plain.locale, 'fr')
        _, regional = self._sign_in(
            'lang-en@example.com', [], locale='en-GB')
        self.assertEqual(regional.locale, 'en')
        _, unknown = self._sign_in(
            'lang-tlh@example.com', [], locale='tlh')
        self.assertEqual(unknown.locale, 'fr')
        for person in (plain, regional, unknown):
            self.assertIn(person.locale, AVAILABLE_LANGUAGES)
