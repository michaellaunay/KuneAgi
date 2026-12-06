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
import datetime
import json

import pytz
from pyramid.httpexceptions import HTTPForbidden, HTTPFound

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
        for key, value in extra.items():
            settings['oidc_sso.' + key] = value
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
                       came_from='http://example.com/after'):
        self.request.session[oidc_sso.SESSION_STATE] = state
        self.request.session[oidc_sso.SESSION_NONCE] = nonce
        self.request.session[oidc_sso.SESSION_CAME_FROM] = came_from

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

    def _callback(self, state='st-1', code='code-1'):
        self.request.GET.clear()
        self.request.GET['state'] = state
        self.request.GET['code'] = code
        return oidc_sso.finish_login(self.request)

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
        session = self.request.session
        state = session[oidc_sso.SESSION_STATE]
        nonce = session[oidc_sso.SESSION_NONCE]
        self.assertIn('state=' + state, response.location)
        self.assertIn('nonce=' + nonce, response.location)
        self.assertIn('client_id=kuneagi', response.location)
        self.assertIn('response_type=code', response.location)
        self.assertEqual(session[oidc_sso.SESSION_CAME_FROM],
                         'http://example.com/idea')
        button = oidc_sso.login_button(self.request)
        self.assertTrue(button['url'].endswith('/oidcsso/login'))
        self.assertEqual(button['title'], 'Keycloak')

    def test_callback_rejects_a_forged_state(self):
        self._configure()
        self._prime_session(state='st-good')
        self._wire_provider(self._claims('mallory@example.com'))
        response = self._callback(state='st-forged')
        self.assertIn('@@login', response.location)
        # the one-shot state is consumed either way
        self.assertNotIn(oidc_sso.SESSION_STATE, self.request.session)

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
        self.assertNotIn(oidc_sso.SESSION_CAME_FROM, self.request.session)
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
        session = self.request.session
        verifier = session[oidc_sso.SESSION_VERIFIER]
        claims = self._claims('pk@example.com',
                              nonce=session[oidc_sso.SESSION_NONCE])
        self._wire_provider(claims)
        self._callback(state=session[oidc_sso.SESSION_STATE])
        self.assertEqual(self.exchanged, [('code-1', verifier)])
        self.assertNotIn(oidc_sso.SESSION_VERIFIER, session)

    def test_a_stale_round_trip_is_refused(self):
        self._configure()
        self._prime_session()
        self.request.session[oidc_sso.SESSION_STARTED_AT] = 1.0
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
        self.assertEqual(
            self.request.session[oidc_sso.SESSION_CAME_FROM], root)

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
        self._prime_session()
        self._wire_provider(self._claims('new@example.com', sub='sub-7'))
        response = self._callback()
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(users), before)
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

    def _event(self, person, method='GET', xhr=False):
        class Event(object):
            pass
        event = Event()
        event.request = self.request
        self.request.user = person
        self.request.method = method
        self.request.is_xhr = xhr
        self.request.matched_route = None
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
            if not guarded:
                opened.add(cls.__name__)
        self.assertEqual(
            set(name for name in opened if not name.startswith('See')),
            set(participation.READER_ACTIONS))
        self.assertEqual(participation.guard_actions(), 0)  # idempotent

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
