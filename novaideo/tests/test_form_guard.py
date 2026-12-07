# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""The object a form edits is chosen by the site, not by the sender.

The form library trusted the hidden ``__objectoid__`` field of a
returned form: whoever could post a form could have its values
applied to any object of the site — and the registration form, open
to anybody, carries an e-mail address and a password. A file field
gave the content of any file the same way. ``novaideo.form_guard``
seals the reference; what is pinned here is that a form still edits
its object, and that it edits no other one.
"""
import datetime
import io
import re

import colander
import deform
import pytz
from bs4 import BeautifulSoup
from pyramid.events import BeforeRender
from webob.multidict import MultiDict

from dace.objectofcollaboration.principal.util import grant_roles
from dace.util import name_chooser
from substanced.util import find_service, get_oid
from pontus.file import File, ObjectData, OBJECT_OID, OBJECT_DATA
from pontus.widget import FileWidget

from novaideo import form_guard
from novaideo.content.amendment import Amendment
from novaideo.content.ballot import Ballot
from novaideo.content.person import Person, Preregistration
from novaideo.content.proposal import Proposal
from novaideo.layout import GlobalLayout
from novaideo.testing import FunctionalTests
from novaideo.views.ballot_processes.majorityjudgment.vote import (
    VoteFormView)
from novaideo.views.user_management.edit import EditView
from novaideo.views.user_management.registration import RegistrationForm


class _Attachment(colander.Schema):
    attachment = colander.SchemaNode(
        ObjectData(File), widget=FileWidget(), missing=None)


class TestFormGuard(FunctionalTests):

    def setUp(self):
        super(TestFormGuard, self).setUp()
        form_guard.install()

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

    def _profile(self, person):
        """The schema of the profile form, and what the site renders
        for ``person`` when ``person`` asks for it."""
        self.request.user = person
        schema = EditView.schema.bind(request=self.request, context=person)
        return schema, schema.serialize(person)

    def _registration(self):
        self.request.user = None
        schema = RegistrationForm.schema.bind(
            request=self.request, context=self.root)
        post = dict(schema.serialize())
        post.update({
            'first_name': 'Mal', 'last_name': 'Lory',
            'email': 'mallory@example.com', 'pseudonym': 'mallory',
            'password': 'Secret-123456', 'captcha': 'solved',
            'accept_conditions': 'true', 'user_title': 'Mr',
            'birth_date': '1980-01-01', 'birthplace': 'Paris',
            'citizenship': 'FR'})
        return schema, post

    def _refused(self, schema, post):
        with self.assertRaises(colander.Invalid) as raised:
            schema.deserialize(post)
        self.assertEqual(
            list(raised.exception.asdict().values()), [form_guard.EXPIRED])

    def test_a_form_edits_the_object_the_site_named(self):
        alice = self._member('alice@example.com', 'alice')
        schema, cstruct = self._profile(alice)
        reference = cstruct[OBJECT_OID]
        oid, signature = reference.split('~')
        self.assertEqual(oid, str(get_oid(alice)))
        self.assertEqual(len(signature), 32)
        self.assertEqual(form_guard.oid_of(reference), get_oid(alice))
        appstruct = schema.deserialize(
            dict(cstruct, email='alice2@example.com'))
        self.assertIs(appstruct[OBJECT_DATA], alice)
        self.assertEqual(alice.email, 'alice2@example.com')

    def test_a_reference_given_as_data_is_sealed_too(self):
        # the views that build their form from a dictionary
        alice = self._member('alice@example.com', 'alice')
        schema, cstruct = self._profile(alice)
        data = alice.get_data(schema)
        data[OBJECT_OID] = str(get_oid(alice))
        again = schema.serialize(data)
        self.assertEqual(again[OBJECT_OID], cstruct[OBJECT_OID])
        self.assertEqual(data[OBJECT_OID], str(get_oid(alice)))

    def test_a_forged_reference_edits_nobody(self):
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        schema, cstruct = self._profile(alice)
        signature = cstruct[OBJECT_OID].split('~')[1]
        forged = (
            str(get_oid(bob)),                      # another account
            str(get_oid(bob)) + '~' + signature,    # signed for alice
            str(get_oid(bob)) + '~' + '0' * 32,
            str(get_oid(alice)),                    # no signature at all
            cstruct[OBJECT_OID] + '0',
            'nobody', '12~', '~' + signature)
        for reference in forged:
            post = dict(cstruct, email='mallory@example.com')
            post[OBJECT_OID] = reference
            self._refused(schema, post)
            self.assertEqual(bob.email, 'bob@example.com', reference)
            self.assertEqual(alice.email, 'alice@example.com', reference)

    def test_a_reference_is_good_for_its_holder_only(self):
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        schema, cstruct = self._profile(alice)
        post = dict(cstruct, email='mallory@example.com')
        for other in (bob, None):
            self.request.user = other
            self._refused(schema, dict(post))
            self.assertEqual(alice.email, 'alice@example.com')
        self.request.user = alice
        schema.deserialize(dict(post))
        self.assertEqual(alice.email, 'mallory@example.com')

    def test_a_reference_is_good_for_its_field_only(self):
        # the reference of one's own profile, sent back in another
        # form that edits by reference
        alice = self._member('alice@example.com', 'alice')
        _, cstruct = self._profile(alice)
        schema, post = self._registration()
        self.request.user = alice
        post[OBJECT_OID] = cstruct[OBJECT_OID]
        self._refused(schema, post)
        self.assertEqual(alice.email, 'alice@example.com')

    def test_a_reference_is_good_for_its_form_only(self):
        """Sealed for the member and the field alone, a reference
        kept from the day an idea was a draft would still open it in
        another form of the same kind, once it is published: the form
        whose view checks that the member may still edit it is the
        only one that takes it."""
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        self.request.user = alice
        # what the view itself renders
        result = EditView(alice, self.request).update()
        body = result['coordinates'][EditView.coordinates][0]['body']
        rendered = [value for value in re.findall(
            r'name="__objectoid__"\s+value="([^"]*)"', body)
            if value.split('~')[0] == str(get_oid(alice))]
        self.assertEqual(len(rendered), 1, rendered)
        reference = rendered[0]
        schema = EditView.schema.bind(request=self.request, context=alice)
        # ... is sealed for that view, on that object
        with form_guard.form_scope(EditView, alice):
            cstruct = schema.serialize(alice)
        self.assertEqual(cstruct[OBJECT_OID], reference)
        self.assertNotEqual(schema.serialize(alice)[OBJECT_OID], reference)
        post = dict(cstruct, email='alice2@example.com')

        class AnotherForm(EditView):
            pass

        # sent back to another form, to this form on another object,
        # or outside any form
        for view, context in ((AnotherForm, alice), (EditView, bob)):
            with form_guard.form_scope(view, context):
                self._refused(schema, dict(post))
        self._refused(schema, dict(post))
        self.assertEqual(alice.email, 'alice@example.com')
        with form_guard.form_scope(EditView, alice):
            schema.deserialize(dict(post))
        self.assertEqual(alice.email, 'alice2@example.com')
        # nothing is left behind once a form is done, even refused
        self.assertEqual(form_guard._form(), '')

    def test_any_mapping_that_names_an_object_is_checked(self):
        # the form library asks ``OBJECT_OID in cstruct`` of whatever
        # it is given: so does the guard
        from webob.multidict import MultiDict
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        schema, cstruct = self._profile(alice)
        forged = MultiDict(dict(cstruct, email='mallory@example.com'))
        forged[OBJECT_OID] = str(get_oid(bob))
        self._refused(schema, forged)
        self.assertEqual(bob.email, 'bob@example.com')
        honest = MultiDict(dict(cstruct, email='alice2@example.com'))
        schema.deserialize(honest)
        self.assertEqual(alice.email, 'alice2@example.com')

    def test_the_registration_form_takes_no_reference(self):
        # open to anybody, with an e-mail address and a password
        bob = self._member('bob@example.com', 'bob')
        password = bob.password
        schema, post = self._registration()
        self.assertEqual(post[OBJECT_OID], 'None')
        forged = dict(post)
        forged[OBJECT_OID] = str(get_oid(bob))
        self._refused(schema, forged)
        self.assertEqual(bob.email, 'bob@example.com')
        self.assertEqual(bob.password, password)
        # as the site rendered it, it registers somebody new
        appstruct = schema.deserialize(dict(post))
        self.assertIsInstance(appstruct[OBJECT_DATA], Preregistration)
        self.assertEqual(appstruct[OBJECT_DATA].email, 'mallory@example.com')
        self.assertEqual(bob.email, 'bob@example.com')

    def test_a_file_field_reads_no_other_file(self):
        alice = self._member('alice@example.com', 'alice')
        self.request.user = alice
        secret = File(io.BytesIO(b'for the board only'),
                      'text/plain', 'minutes.txt')
        self.root['minutes'] = secret
        field = deform.Form(_Attachment())['attachment']
        with self.assertRaises(colander.Invalid):
            field.widget.deserialize(
                field, {OBJECT_OID: str(get_oid(secret))})
        # the reference the site rendered for this field comes back
        cstruct = field.schema.serialize(secret)
        reference = cstruct[OBJECT_OID]
        self.assertIn('~', reference)
        data = field.widget.deserialize(field, {OBJECT_OID: reference})
        self.assertEqual(data['fp'].read(), b'for the board only')
        appstruct = field.schema.deserialize(data)
        self.assertIs(appstruct[OBJECT_DATA], secret)
        # for its holder only
        self.request.user = self._member('bob@example.com', 'bob')
        with self.assertRaises(colander.Invalid):
            field.widget.deserialize(field, {OBJECT_OID: reference})
        with self.assertRaises(colander.Invalid):
            field.schema.deserialize({OBJECT_OID: reference})

    # ----------------------------------------- the vote on amendments

    def _amendments_ballot(self, elector):
        """A vote on the amendments of a proposal, as the amendment
        work mode starts it."""
        # the pages are rendered inside a layout, the harness has none
        self.request.get_time_zone = pytz.timezone('Europe/Paris')
        self.config.add_subscriber(
            lambda event: event.setdefault(
                'layout', GlobalLayout(None, self.request)), BeforeRender)
        self.request.user = elector
        proposal = Proposal(title='Proposal under vote',
                            text='<p>the text</p>', keywords=['k'])
        self.root.addtoproperty('proposals', proposal)
        amendment = Amendment(title='Amendment under vote',
                              text='<p>the amended text</p>')
        proposal.addtoproperty('amendments', amendment)
        amendment.setproperty('author', elector)
        amendment.text_diff = '<p>the amended text</p>'
        subjects = [proposal, amendment]
        ballot = Ballot('MajorityJudgment', [elector], subjects,
                        datetime.timedelta(days=1), subjects=subjects)
        proposal.addtoproperty('ballots', ballot)
        ballot.title = 'Vote on amendments'
        ballot.run_ballot(context=proposal)
        return proposal, amendment, ballot

    def _secret_of(self, author):
        """An amendment being written in another working group."""
        other = Proposal(title='Another proposal',
                         text='<p>another text</p>', keywords=['k'])
        self.root.addtoproperty('proposals', other)
        secret = Amendment(title='Secret draft',
                           text='<p>What is kept private</p>')
        other.addtoproperty('amendments', secret)
        secret.setproperty('author', author)
        secret.text_diff = \
            '<p>What is <span id="explanation">kept</span> private</p>'
        return secret

    def _vote_form(self, proposal, post=None):
        """The vote form of the signed-in elector: shown, or given
        back with ``post``. Returns the view and what it renders
        (None once the vote is cast)."""
        self.request.invalidate_cache = True
        self.request.POST = MultiDict(post or ())
        view = VoteFormView(proposal, self.request)
        view.before_update()
        result = view.update()
        if not isinstance(result, dict):
            return view, None
        return view, result['coordinates'][view.coordinates][0]['body']

    def _controls(self, body, judgment='Good'):
        """What a browser posts back from this form."""
        controls = []
        form = BeautifulSoup(body, 'html.parser').find('form')
        for field in form.find_all('input'):
            if field.get('type') == 'radio':
                if field.get('value') == judgment:
                    controls.append((field['name'], field['value']))
            elif field.get('name'):
                controls.append((field['name'], field.get('value', '')))
        controls.append(('Vote', 'Vote'))
        return controls

    def _swap(self, controls, old, new):
        return [(name, new if value == old else value)
                for name, value in controls]

    def test_a_refused_vote_shows_the_candidates_of_its_ballot_only(self):
        """A form that is not valid is shown again with what was
        posted: the vote form built the description of each candidate
        from the reference that came back, so anybody with a seat in
        a ballot could read any object of the site — title, author,
        text — by naming it in place of a candidate."""
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        secret = self._secret_of(bob)
        proposal, amendment, ballot = self._amendments_ballot(alice)
        view, body = self._vote_form(proposal)
        self.assertIn('Proposal under vote', body)
        self.assertIn('Amendment under vote', body)
        controls = self._controls(body)
        references = [value for name, value in controls
                      if name == OBJECT_OID]
        self.assertEqual(
            [form_guard.oid_of(reference) for reference in references],
            [get_oid(proposal), get_oid(amendment)])
        # a reference sealed for this very form, as one kept from
        # another ballot on the same proposal would be
        with form_guard.form_scope(VoteFormView, proposal):
            sealed = view.schema.serialize(
                {'candidates': [secret]})['candidates'][0][OBJECT_OID]
        self.assertEqual(form_guard.oid_of(sealed), get_oid(secret))
        self.assertIn('~', sealed)
        signature = references[1].split('~')[1]
        for forged in (str(get_oid(secret)),
                       str(get_oid(secret)) + '~' + signature,
                       sealed,
                       references[0]):    # the same candidate twice
            view, body = self._vote_form(
                proposal, self._swap(controls, references[1], forged))
            self.assertIsNotNone(body, forged)
            self.assertNotIn('Secret draft', body, forged)
            self.assertNotIn('private', body, forged)
            self.assertNotIn(secret.__name__, body, forged)
            self.assertIn('Proposal under vote', body, forged)
            self.assertEqual(list(ballot.ballot_box.votes), [], forged)
            self.assertEqual(list(ballot.report.voters), [], forged)

        # a judgment the ballot does not know is not a vote either
        junk = [(name, 'Whatever' if value == 'Good' else value)
                for name, value in controls]
        view, body = self._vote_form(proposal, junk)
        self.assertIsNotNone(body)
        self.assertEqual(list(ballot.ballot_box.votes), [])
        # ... and the form the site rendered is taken
        view, body = self._vote_form(proposal, controls)
        self.assertIsNone(body)
        votes = list(ballot.ballot_box.votes)
        self.assertEqual(len(votes), 1)
        self.assertEqual(dict(votes[0].value), {
            get_oid(proposal): 'Good', get_oid(amendment): 'Good'})
        self.assertEqual(list(ballot.report.voters), [alice])

    def test_a_vote_holds_judgments_on_candidates_of_its_ballot(self):
        """Whatever sends it, what is written in the ballot box is a
        judgment of the ballot on a candidate of the ballot: an
        unknown judgment stopped the count of every ballot paper."""
        alice = self._member('alice@example.com', 'alice')
        bob = self._member('bob@example.com', 'bob')
        secret = self._secret_of(bob)
        proposal, amendment, ballot = self._amendments_ballot(alice)
        view, body = self._vote_form(proposal)
        vote = list(view.behaviors_instances.values())[0]
        vote.start(proposal, self.request, {'candidates': [
            {OBJECT_DATA: proposal, 'judgment': 'Good'},
            {OBJECT_DATA: amendment, 'judgment': 'Whatever'},
            {OBJECT_DATA: secret, 'judgment': 'Excellent'},
            {'judgment': 'Excellent'}]})
        votes = list(ballot.ballot_box.votes)
        self.assertEqual(len(votes), 1)
        self.assertEqual(dict(votes[0].value), {get_oid(proposal): 'Good'})
        # a ballot paper written before this was checked
        votes[0].value[get_oid(amendment)] = 'Whatever'
        votes[0].value[get_oid(secret)] = 'Excellent'
        result = ballot.report.ballottype.calculate_votes(votes)
        self.assertEqual(sorted(result), sorted(
            [get_oid(proposal), get_oid(amendment)]))
        self.assertEqual(result[get_oid(proposal)]['Good'], 1)
        self.assertEqual(sum(result[get_oid(amendment)].values()), 0)

    def test_the_guard_is_installed_once(self):
        deserialize = ObjectData.deserialize
        form_guard.install()
        self.assertIs(ObjectData.deserialize, deserialize)
        self.assertTrue(getattr(FileWidget.deserialize, '_form_guard', False))
        from pontus.form import FormView
        self.assertTrue(getattr(FormView.update, '_form_guard', False))
