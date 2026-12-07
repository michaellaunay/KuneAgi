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
        self.request.session[oidc_sso.SESSION_NONCE] = 'no-1'
        self.request.session[oidc_sso.SESSION_STATE] = 'st-1'
        self._wire_provider(self._claims(
            'tok@example.com', groups=self.ORDINARY,
            auth_time=time.time() - 3600))
        self.assertIn('@@login', self._callback().location)
        self.assertFalse(oidc_sso.reauthenticated(self.request, person))
        # ... one of this very moment does, once
        self.request.GET['reauth'] = '1'
        oidc_sso.begin_login(self.request)
        self.request.session[oidc_sso.SESSION_NONCE] = 'no-1'
        self.request.session[oidc_sso.SESSION_STATE] = 'st-1'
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
        self.request.session[oidc_sso.SESSION_NONCE] = 'no-1'
        self.request.session[oidc_sso.SESSION_STATE] = 'st-1'
        self.request.session[oidc_sso.SESSION_STARTED_AT] -= began_ago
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

    def _submit_idea(self, title):
        actions = getAllBusinessAction(
            self.root, self.request, process_id='ideamanagement',
            node_id='creat')
        actions[0].execute(self.root, self.request, {
            '_object_data': Idea(title=title, text='Text',
                                 keywords=['k1'])})
        idea = self.root.ideas[-1]
        submit = getAllBusinessAction(
            idea, self.request, process_id='ideamanagement',
            node_id='submit')
        submit[0].execute(idea, self.request, {})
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

        class Context(object):
            def get_involved_collection(self, name):
                return ['a vote process']

        class Voting(object):
            ballots = ['a ballot box']
            execution_context = Context()

        class Action(object):
            sub_process = Voting()

        class Ballot(object):
            def __init__(self, id, usable=True):
                self.id = id
                self.actions = [Action()] if usable else []

            def get_actions(self, name):
                return self.actions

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
        # ... and a ballot in which nobody can vote is no ballot
        content.ballot_processes = [
            Ballot('contentreportdecision', usable=False)]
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

    def test_a_ballot_that_fails_to_start_keeps_the_file_waiting(self):
        from dace.processinstance.process import Process
        from novaideo import moderation_hold
        self._configure(**self.LEVELS)
        self.request.moderate_ideas = True
        self.root.content_to_moderate = ['idea', 'proposal']
        self._sign_in('fail-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Engine down')
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        # the voting engine fails once: execute_action answers False
        original = Process.execute_action
        Process.execute_action = lambda *args, **kw: False
        try:
            response, elector = self._sign_in(
                'fail-c@example.com', self.COOPERATOR)
        finally:
            Process.execute_action = original
        # the sign-in went through, nothing half started is left
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertFalse(idea.ballot_processes)
        self.assertFalse(has_role(
            user=elector, role=('LocalModerator', idea),
            ignore_superiors=True))
        # the engine is back: the next sign-in starts the ballot
        self._sign_in('fail-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertTrue(has_role(
            user=elector, role=('LocalModerator', idea),
            ignore_superiors=True))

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

    def test_a_failure_at_the_first_start_keeps_the_file_queued(self):
        from substanced.util import get_oid
        from dace.processinstance.process import Process
        from novaideo import moderation_hold
        self._moderated()
        _, elector = self._sign_in('first-c@example.com', self.COOPERATOR)
        self._sign_in('first-a@example.com', self.COOPERATOR)
        # an elector is there, and the engine fails on the submission
        original = Process.execute_action

        def failing(process, context, request, name, appstruct, **kw):
            if name == 'start_ballot':
                return False
            return original(process, context, request, name,
                            appstruct, **kw)

        Process.execute_action = failing
        try:
            idea = self._submit_idea('First start down')
        finally:
            Process.execute_action = original
        self.assertEqual(list(idea.state), ['submitted'])
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(moderation_hold.held(self.root),
                         [('idea', get_oid(idea))])
        # the next Cooperator who signs in starts the ballot
        self._sign_in('first-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)

    def test_a_started_ballot_leaves_the_queue(self):
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('queue-c@example.com', self.COOPERATOR)
        self._sign_in('queue-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Started at once')
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(moderation_hold.held(self.root), [])

    def test_a_discarded_ballot_keeps_the_roles_of_the_others(self):
        from novaideo.content.processes.content_ballot_management import (
            start_ballot, BallotNotStarted)
        from dace.processinstance.process import Process
        self._moderated()
        _, old = self._sign_in('role-o@example.com', self.COOPERATOR)
        _, author = self._sign_in('role-a@example.com', self.COOPERATOR)
        # a first ballot is under way: its elector holds the role
        idea = self._create_idea('Two ballots')
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertTrue(has_role(
            user=old, role=('LocalModerator', idea),
            ignore_superiors=True))
        _, new = self._sign_in('role-n@example.com', self.COOPERATOR)
        self.request.user = author
        # a second ballot on the same content fails to start
        original = Process.execute_action
        Process.execute_action = lambda *args, **kw: False
        try:
            self.assertRaises(
                BallotNotStarted, start_ballot, idea, author,
                self.request, self.root, [old, new],
                'contentreportdecision')
        finally:
            Process.execute_action = original
        # the first ballot keeps its elector, the newcomer gets nothing
        self.assertTrue(has_role(
            user=old, role=('LocalModerator', idea),
            ignore_superiors=True))
        self.assertFalse(has_role(
            user=new, role=('LocalModerator', idea),
            ignore_superiors=True))
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertEqual(len(idea.ballots), 1)

    def test_a_failure_after_the_ballot_box_leaves_no_box(self):
        from dace.util import find_service
        from novaideo import moderation_hold
        from novaideo.content.ballot import Ballot
        self._moderated()
        self._sign_in('box-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Box then failure')
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        runtime = find_service('runtime')
        before = len(runtime.processes)
        original = Ballot.run_ballot

        def failing(ballot, context=None):
            original(ballot, context)
            raise RuntimeError('after the box')

        Ballot.run_ballot = failing
        try:
            response, _ = self._sign_in(
                'box-c@example.com', self.COOPERATOR)
        finally:
            Ballot.run_ballot = original
        self.assertEqual(response.location, 'http://example.com/after')
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertEqual(list(idea.ballots), [])
        self.assertFalse(idea.ballot_processes)
        self.assertEqual(len(runtime.processes), before)
        # the next attempt gives the idea one box, not two
        self._sign_in('box-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(len(idea.ballot_processes), 1)

    def test_an_interrupted_start_is_cleared_then_done_again(self):
        from dace.util import find_service
        from novaideo import moderation_hold
        from novaideo.content.ballot import Ballot
        from novaideo.content.processes.content_ballot_management import (
            ballot_is_usable)
        self._moderated()
        self._sign_in('kill-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Killed half way')
        runtime = find_service('runtime')
        before = len(runtime.processes)

        class Killed(BaseException):
            """The process dies: no handler cleans anything."""

        original = Ballot.run_ballot

        def dying(ballot, context=None):
            original(ballot, context)
            raise Killed()

        Ballot.run_ballot = dying
        try:
            self.assertRaises(
                Killed, self._sign_in, 'kill-c@example.com',
                self.COOPERATOR)
        finally:
            Ballot.run_ballot = original
        # what the engine had committed: a ballot process, nobody
        # can vote in it
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertFalse(ballot_is_usable(idea.ballot_processes[0]))
        self.assertEqual(len(moderation_hold.held(self.root)), 1)
        self.assertTrue(moderation_hold.still_waiting(idea, 'idea'))
        # the next sign-in clears it and starts a ballot that works
        _, elector = self._sign_in('kill-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(idea.ballot_processes), 1)
        self.assertTrue(ballot_is_usable(idea.ballot_processes[0]))
        self.assertEqual(len(idea.ballots), 1)
        self.assertEqual(len(runtime.processes), before + 3)
        self.assertTrue(has_role(
            user=elector, role=('LocalModerator', idea),
            ignore_superiors=True))

    def test_a_failing_graph_leaves_no_process(self):
        from dace.util import find_service
        from dace.processinstance.process import Process
        from novaideo import moderation_hold
        self._moderated()
        self._sign_in('graph-a@example.com', self.COOPERATOR)
        idea = self._submit_idea('Graph down')
        runtime = find_service('runtime')
        before = len(runtime.processes)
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
            self.assertEqual(len(runtime.processes), before, level)
            self.assertEqual(list(idea.ballots), [])
            self.assertFalse(idea.ballot_processes)
            self.assertFalse(has_role(
                user=elector, role=('LocalModerator', idea),
                ignore_superiors=True))
        self._sign_in('graph-c@example.com', self.COOPERATOR)
        self.assertEqual(moderation_hold.held(self.root), [])
        self.assertEqual(len(runtime.processes), before + 3)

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
