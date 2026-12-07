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
import io
import re

import colander
import deform

from dace.objectofcollaboration.principal.util import grant_roles
from dace.util import name_chooser
from substanced.util import find_service, get_oid
from pontus.file import File, ObjectData, OBJECT_OID, OBJECT_DATA
from pontus.widget import FileWidget

from novaideo import form_guard
from novaideo.content.person import Person, Preregistration
from novaideo.testing import FunctionalTests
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

    def test_the_guard_is_installed_once(self):
        deserialize = ObjectData.deserialize
        form_guard.install()
        self.assertIs(ObjectData.deserialize, deserialize)
        self.assertTrue(getattr(FileWidget.deserialize, '_form_guard', False))
        from pontus.form import FormView
        self.assertTrue(getattr(FormView.update, '_form_guard', False))
