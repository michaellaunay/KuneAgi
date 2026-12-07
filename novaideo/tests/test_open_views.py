# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""Views that did more than they said, for anybody who asked.

Found while auditing the Keycloak connector (2026-12): each of these
views is reachable without the right its page requires, or does
something its form does not offer. What is pinned here is what they
do now — and that what they are for still works.
"""
import unittest

import colander
from pyramid.httpexceptions import HTTPForbidden, HTTPFound
from pyramid_mailer import get_mailer

from dace.objectofcollaboration.principal.util import grant_roles
from dace.util import name_chooser
from substanced.util import find_service, get_oid

from novaideo.content.person import Person
from novaideo.content.web_advertising import WebAdvertising
from novaideo.testing import FunctionalTests


class TestOpenViews(FunctionalTests):

    def setUp(self):
        super(TestOpenViews, self).setUp()
        self.default_novaideo_config()
        self.root = self.request.root
        self.admin = self.request.user

    def _member(self, email, pseudonym):
        person = Person(first_name='Ada', last_name='L',
                        email=email, pseudonym=pseudonym)
        person.set_password('adapass')
        users = find_service(self.root, 'principals')['users']
        users[name_chooser(users, name=pseudonym)] = person
        grant_roles(person, roles=('Member',))
        grant_roles(person, (('Owner', person),))
        person.state.append('active')
        person.init_annotations()
        person.reindex()
        return person

    @staticmethod
    def _params(request, **params):
        class Params(object):
            def __enter__(self):
                self.own, request.params = request.params, dict(params)

            def __exit__(self, *args):
                request.params = self.own
        return Params()

    # ------------------------------------------------- the click counter

    def _click(self, oid):
        from novaideo.views.advertising_panels import BannerClick
        with self._params(self.request, ad_oid=str(oid)):
            return BannerClick(self.root, self.request).update()

    def test_a_click_counts_on_a_published_announcement_only(self):
        # @@banner_click is open to anybody and wrote a counter on
        # whatever object its address named
        member = self._member('ada@example.com', 'ada')
        self.request.user = None
        for target in (self.root, member):
            response = self._click(get_oid(target))
            self.assertIsInstance(response, HTTPFound)
            self.assertFalse(hasattr(target, 'click'))
        self.assertIsInstance(self._click('nothing'), HTTPFound)
        announcement = WebAdvertising(title='An announcement')
        announcement.advertisting_url = 'https://partner.example.org/'
        self.root.addtoproperty('advertisings', announcement)
        # not published: not counted, not followed
        response = self._click(get_oid(announcement))
        self.assertEqual(getattr(announcement, 'click', 0), 0)
        self.assertNotEqual(response.location, 'https://partner.example.org/')
        announcement.state.append('published')
        response = self._click(get_oid(announcement))
        self.assertEqual(response.location, 'https://partner.example.org/')
        self.assertEqual(announcement.click, 1)

    # --------------------------------------------------- the contact form

    def _contact_schema(self):
        from novaideo.views.novaideo_view_manager.contact import (
            ContactSchema)
        return ContactSchema().bind(request=self.request, context=self.root)

    def test_the_contact_form_writes_to_the_contacts_only(self):
        """The form offers the contacts of the site; what came back
        was not checked: the site sent any text to any address, for
        anybody."""
        from novaideo.content.processes.novaideo_view_manager.behaviors \
            import Contact
        self.root.contacts = [
            {'title': 'The board', 'email': 'board@example.org'},
            {'title': 'No address'}]
        self.request.user = None
        post = {'services': ['victim@example.net'], 'name': 'A visitor',
                'email': 'visitor@example.net', 'subject': 'You won',
                'message': 'Click here'}
        schema = self._contact_schema()
        self.assertRaises(colander.Invalid, schema.deserialize, dict(post))
        self.assertRaises(colander.Invalid, schema.deserialize, dict(
            post, services=['board@example.org', 'victim@example.net']))
        appstruct = schema.deserialize(
            dict(post, services=['board@example.org']))
        self.assertEqual(set(appstruct['services']), {'board@example.org'})
        # and whatever reaches the action, the site writes to its
        # contacts only
        outbox = get_mailer(self.request).outbox
        action = Contact.get_instance(self.root, self.request)
        self.assertIsNotNone(action)
        sent = len(outbox)
        action.execute(self.root, self.request, dict(post))
        self.assertEqual(len(outbox), sent)
        action.execute(self.root, self.request, dict(
            post, services=['victim@example.net', 'board@example.org']))
        recipients = [recipient for message in outbox[sent:]
                      for recipient in message.recipients]
        self.assertEqual(recipients, ['board@example.org'])

    # ------------------------------------------------- the export of data

    def _export(self):
        from novaideo.web_services.export_entities import (
            FindEntitiesJsonAPI)
        return FindEntitiesJsonAPI(self.root, self.request).find_entities()

    def test_the_export_is_the_administrators(self):
        # @@webservices_finder?op=find_entities: the JSON twin of a
        # form reserved to the administrators asked nothing
        member = self._member('ada@example.com', 'ada')
        for user in (None, member):
            self.request.user = user
            response = self._export()
            self.assertIsInstance(response, HTTPForbidden)
        self.request.user = self.admin
        self.assertNotIsInstance(self._export(), HTTPForbidden)

    # ----------------------------------------------------- the listings

    def test_a_listing_is_served_to_whoever_may_open_its_page(self):
        # @@novaideoapi?op=filter_result ran the listing a page shows
        # without asking what the page asks
        from novaideo.views import NovaideoAPI
        from pontus.view import ViewError
        from novaideo.views.novaideo_view_manager.see_ideas_to_moderate \
            import SeeIdeasToModerateView
        member = self._member('ada@example.com', 'ada')
        source = SeeIdeasToModerateView.name
        for user in (None, member):
            self.request.user = user
            self.request.invalidate_cache = True
            # the page itself is refused ...
            self.assertRaises(ViewError, SeeIdeasToModerateView(
                self.root, self.request).validate)
            # ... and so is its listing
            with self._params(self.request, filter_source=source):
                self.assertEqual(NovaideoAPI(
                    self.root, self.request).filter_result(), {'body': ''})
        # the home page is everybody's
        with self._params(self.request, filter_source='home'):
            answer = NovaideoAPI(self.root, self.request).filter_result()
        self.assertTrue(answer['body'])

    # ---------------------------------------------------- the API token

    def test_a_token_is_read_by_its_holder_only(self):
        # the page of the token is open to the administrators, who
        # would then act through the API under the member's name
        from novaideo.views.user_management.api_token import (
            DisplayAPITokenStudyReport)
        member = self._member('ada@example.com', 'ada')
        member.api_token = 'f' * 32

        def page(user):
            self.request.user = user
            result = DisplayAPITokenStudyReport(
                member, self.request).update()
            view = DisplayAPITokenStudyReport(member, self.request)
            return result['coordinates'][view.coordinates][0]['body']

        self.assertIn('f' * 32, page(member))
        body = page(self.admin)
        self.assertNotIn('f' * 32, body)
        self.assertIn('api-token-hidden', body)

    # ------------------------------------- what an account keeps of itself

    def test_a_push_subscription_is_an_identifier_and_nothing_else(self):
        """Printed in a script of every page of the member, it was
        kept as it came — any text, appended without end."""
        from persistent.list import PersistentList
        from novaideo.views import NovaideoAPI, NOTIFICATION_IDS_MAX
        member = self._member('ada@example.com', 'ada')
        device = 'b2f7f966-d8cc-11e4-bed1-df8f05be55ba'
        other = 'c3a8a077-e9dd-22f5-cfe2-ea9a16cf66cb'

        def subscribe(value, user=member, method='POST'):
            self.request.user = user
            self.request.method = method
            try:
                with self._params(self.request, id=value):
                    return NovaideoAPI(
                        self.root, self.request).update_notification_id()
            finally:
                self.request.method = 'GET'

        self.assertEqual(subscribe(device), {'ids': [device]})
        self.assertEqual(list(member.notification_ids), [device])
        for odd in ("');alert(1);//", '</script><script>', 'x' * 65,
                    '', 'short', None, "b2f7f966'd8cc", ['a' * 9, 'b' * 9]):
            self.assertEqual(subscribe(odd), {'ids': []}, odd)
        self.assertEqual(list(member.notification_ids), [device])
        # the same device again: once
        self.assertEqual(subscribe(device), {'ids': [device]})
        # nobody signed in; a request that is not the page's own post
        self.assertEqual(subscribe(other, user=None), {'ids': []})
        self.assertEqual(subscribe(other, method='GET'), {'ids': []})
        self.assertEqual(list(member.notification_ids), [device])
        # the last few devices, not every one ever seen
        for number in range(NOTIFICATION_IDS_MAX + 5):
            subscribe('device-%08d' % number)
        self.assertEqual(len(member.notification_ids), NOTIFICATION_IDS_MAX)
        self.assertEqual(member.notification_ids[-1],
                         'device-%08d' % (NOTIFICATION_IDS_MAX + 4))
        self.assertNotIn(device, member.notification_ids)
        # what was kept before is dropped at the next subscription
        member.notification_ids = PersistentList(
            ["');alert(1);//", device])
        self.assertEqual(subscribe(other), {'ids': [device, other]})
        self.assertEqual(list(member.notification_ids), [device, other])

    def test_the_guided_tour_keeps_a_few_short_words(self):
        from novaideo.views import NovaideoAPI
        member = self._member('ada@example.com', 'ada')
        self.request.user = member

        def tour(**params):
            with self._params(self.request, **params):
                return NovaideoAPI(
                    self.root, self.request).update_guide_tour_data()

        tour(guide='home', page='index', guide_value='2', page_value='1',
             page_state='pending')
        self.assertEqual(dict(member.guide_tour_data['home_index']), {
            'guide': '2', 'page': '1', 'page_state': 'pending'})
        self.assertEqual(member.guide_tour_data['guide_state'], 'pending')
        kept = dict(member.guide_tour_data)
        tour(guide='x' * 65, page='index')
        tour(guide='home', page='<script>')
        tour(guide='home', page='index', page_state='y' * 5000)
        tour(guide_state='z' * 5000)
        self.assertEqual(dict(member.guide_tour_data), kept)
        tour(guide_state='skipped')
        self.assertEqual(member.guide_tour_data['guide_state'], 'skipped')


class TestCookies(unittest.TestCase):
    """The cookies that make a browser a signed-in member."""

    def _cookies(self, **settings):
        from pyramid.authorization import ACLAuthorizationPolicy
        from pyramid.config import Configurator
        from pyramid.interfaces import (
            IAuthenticationPolicy, ISessionFactory)
        from pyramid.request import Request
        from pyramid.response import Response
        from novaideo import set_cookie_policies
        config = Configurator(settings=settings)
        config.set_authorization_policy(ACLAuthorizationPolicy())
        set_cookie_policies(config)
        config.commit()
        request = Request.blank('/')
        request.registry = config.registry
        session = config.registry.getUtility(ISessionFactory)(request)
        session['key'] = 'value'
        response = Response()
        session._set_cookie(response)
        cookies = response.headers.getall('Set-Cookie')
        policy = config.registry.getUtility(IAuthenticationPolicy)
        cookies.extend(
            value for _, value in policy.remember(request, 'somebody'))
        self.assertGreaterEqual(len(cookies), 2)
        return [cookie.lower() for cookie in cookies]

    SECRETS = {'novaideo.secret': 'n' * 40, 'substanced.secret': 's' * 40}

    def test_no_script_reads_the_cookies_of_a_member(self):
        # an injected markup would otherwise walk away with the session
        for cookie in self._cookies(**self.SECRETS):
            self.assertIn('httponly', cookie)
            self.assertNotIn('secure', cookie)
            self.assertIn('samesite=lax', cookie)

    def test_over_https_the_cookies_never_travel_in_clear(self):
        settings = dict(self.SECRETS)
        settings['novaideo.secure_cookies'] = 'true'
        for cookie in self._cookies(**settings):
            self.assertIn('httponly', cookie)
            self.assertIn('secure', cookie)

    def test_a_setting_that_cannot_be_read_is_refused(self):
        from pyramid.exceptions import ConfigurationError
        settings = dict(self.SECRETS)
        settings['novaideo.secure_cookies'] = 'ture'
        self.assertRaises(ConfigurationError, self._cookies, **settings)
        self.assertRaises(ConfigurationError, self._cookies,
                          **{'substanced.secret': 's' * 40})

    def test_the_site_does_not_start_on_the_secret_of_the_example(self):
        """Whoever knows a signing secret signs in as any member: the
        placeholder of the example file is known to everybody."""
        import logging
        from pyramid.exceptions import ConfigurationError
        for name in sorted(self.SECRETS):
            for placeholder in ('CHANGE-ME', ' change-me ', 'secret'):
                settings = dict(self.SECRETS)
                settings[name] = placeholder
                with self.assertRaises(ConfigurationError) as raised:
                    self._cookies(**settings)
                self.assertIn(name, str(raised.exception))
            # a short one is said at each start, loudly
            settings = dict(self.SECRETS)
            settings[name] = 'tooshort'
            with self.assertLogs('novaideo', logging.ERROR) as logged:
                self._cookies(**settings)
            self.assertEqual(len(logged.records), 1)
            self.assertIn(name, logged.output[0])
            self.assertNotIn('tooshort', logged.output[0])
        # long ones: nothing to say
        logger = logging.getLogger('novaideo')
        with self.assertRaises(AssertionError):
            with self.assertLogs(logger, logging.ERROR):
                self._cookies(**self.SECRETS)
