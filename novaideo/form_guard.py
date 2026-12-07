# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""The object a form edits is chosen by the site, not by the sender.

The form library (``pontus``) writes the identifier of the object a
form edits in a hidden field, ``__objectoid__``. On the way back it
applied the posted values to WHATEVER object that field named
(``pontus.file.ObjectData.deserialize``: ``get_obj(oid)`` then
``set_data``), while the form is validated, before any action is.
Whoever could post one form — their own profile — could so rewrite
the fields of that form on any object of the site: the e-mail address
of another member, which is the key of the password reset and of the
adoption of an account by the SSO. A file field resolved the same way
(``pontus.widget.FileWidget.deserialize``) gave the content of any
file to whoever named it.

The edited object should be bound on the server side: that fix
belongs in the ``pontus`` fork. Until then the reference is SEALED
here:

- going out, the identifier is followed by a signature made with the
  secret of the site, bound to the member the form is rendered for,
  to the form it is rendered in (the view, and the object that view
  is about) and to its field;
- coming back, a reference that does not carry that signature is
  refused: the form is invalid, nothing is read, nothing is written.

A member can thus only send back a reference the site handed to them,
in the very form it was handed out in — the one form whose view
checks, before reading anything, that the member may still use it on
that object. A reference kept from the day an idea was a draft is of
no use in another form, nor once the idea is published. A creation
form hands out none: it accepts none (the registration form, which is
open to anybody, was the worst of them: it carries an e-mail address
and a password).
"""
import contextlib
import hashlib
import hmac
import re
import threading

import colander
from pyramid.threadlocal import get_current_registry, get_current_request
from substanced.util import get_oid

from pontus.file import ObjectData, OBJECT_OID
from pontus.form import FormView
from pontus.widget import FileWidget

from novaideo import _, log


_SEALED = re.compile(r'^(-?\d+)~([0-9a-f]{32})$')
_BARE = re.compile(r'^-?\d+$')
#: the values that stand for "no object" in a form
_NOTHING = (None, '', 'None')

EXPIRED = _('This form is no longer valid. Reload the page and '
            'try again.')


def _key():
    secret = get_current_registry().settings.get('novaideo.secret')
    if not secret:
        # novaideo.main refuses to start without it
        raise ValueError('novaideo.secret is not set')
    return str(secret).encode('utf-8')


def _holder():
    """The member the form is rendered for, and comes back from."""
    request = get_current_request()
    oid = get_oid(getattr(request, 'user', None), None)
    return 'anonymous' if oid is None else str(oid)


_forms = threading.local()


def _form():
    """The form being rendered or read: the class of its view and the
    object that view is about (empty outside a form view)."""
    stack = getattr(_forms, 'stack', None)
    return stack[-1] if stack else ''


def _kind(typ, node):
    """What a reference belongs to: the form it is in, then the
    factory of its type, the class and the name of its schema node. A
    reference handed out in one form is of no use in another, nor in
    the same form on another object."""
    return '/'.join((
        _form(),
        getattr(getattr(typ, 'factory', None), '__name__', '') or '',
        type(node).__name__,
        str(getattr(node, 'name', '') or '')))


def _signature(oid, kind):
    message = '|'.join((_holder(), kind, str(oid)))
    return hmac.new(_key(), message.encode('utf-8'),
                    hashlib.sha256).hexdigest()[:32]


def seal(value, kind=''):
    """The reference as it goes out in a form."""
    text = str(value)
    if _BARE.match(text):
        return text + '~' + _signature(text, kind)
    return value


def unseal(value, kind=''):
    """The identifier a returned reference names. ``ValueError`` when
    the site did not hand this reference to this member for this kind
    of object."""
    match = _SEALED.match(str(value))
    if match is None:
        raise ValueError('reference without signature')
    oid, signature = match.groups()
    if not hmac.compare_digest(signature, _signature(oid, kind)):
        raise ValueError('reference with a foreign signature')
    return int(oid)


def oid_of(value):
    """The identifier in a reference the site itself just made, sealed
    or not: for the code that renders a form. Never to decide what a
    returned form may touch."""
    return int(str(value).split('~', 1)[0])


def _present(mapping):
    """Does this structure carry a reference — as the form library
    itself asks (``OBJECT_OID in cstruct``), whatever kind of mapping
    it is?"""
    if mapping is None or mapping is colander.null or \
       isinstance(mapping, (str, bytes)):
        return False
    try:
        if OBJECT_OID not in mapping:
            return False
        value = mapping.get(OBJECT_OID, None)
    except (AttributeError, TypeError):
        return False
    return value not in _NOTHING and value is not colander.null


def _refuse(node, value):
    request = get_current_request()
    log.warning(
        'form_guard: a form came back with a reference the site did '
        'not hand out (%r, account %s, %s)', str(value)[:80], _holder(),
        getattr(request, 'path', ''))
    raise colander.Invalid(node, EXPIRED)


_serialize = ObjectData.serialize
_deserialize = ObjectData.deserialize
_file_deserialize = FileWidget.deserialize
_form_update = FormView.update


@contextlib.contextmanager
def form_scope(view, context):
    """Whatever is sealed or opened inside is sealed or opened for
    the form of this view class on this object."""
    stack = getattr(_forms, 'stack', None)
    if stack is None:
        stack = _forms.stack = []
    stack.append('%s.%s@%s' % (
        view.__module__, view.__name__, get_oid(context, None)))
    try:
        yield
    finally:
        stack.pop()


def form_update(self):
    """``FormView.update`` builds the form, reads it when it comes
    back and renders it: all of it for this view, on this object."""
    with form_scope(type(self), self.context):
        return _form_update(self)


def serialize(self, node, appstruct):
    result = _serialize(self, node, appstruct)
    if getattr(self, 'editable', False) and _present(result):
        if result is appstruct:
            # the data of a file come back as they were given: the
            # caller's own mapping is left alone
            result = dict(result)
        result[OBJECT_OID] = seal(result[OBJECT_OID], _kind(self, node))
    return result


def deserialize(self, node, cstruct):
    if getattr(self, 'editable', False) and _present(cstruct):
        value = cstruct[OBJECT_OID]
        try:
            oid = unseal(value, _kind(self, node))
        except ValueError:
            _refuse(node, value)
        cstruct = dict(cstruct)
        cstruct[OBJECT_OID] = str(oid)
    return _deserialize(self, node, cstruct)


def file_deserialize(self, field, pstruct):
    if not _present(pstruct):
        return _file_deserialize(self, field, pstruct)
    value = pstruct[OBJECT_OID]
    try:
        oid = unseal(
            value, _kind(getattr(field.schema, 'typ', None), field.schema))
    except ValueError:
        _refuse(field.schema, value)
    opened = dict(pstruct)
    opened[OBJECT_OID] = str(oid)
    data = _file_deserialize(self, field, opened)
    if _present(data):
        # sealed again for the type, which checks it in its turn
        data[OBJECT_OID] = value
    return data


serialize._form_guard = deserialize._form_guard = True
file_deserialize._form_guard = form_update._form_guard = True


def install():
    """Seal the references of every form. Idempotent."""
    if getattr(ObjectData.deserialize, '_form_guard', False):
        return
    ObjectData.serialize = serialize
    ObjectData.deserialize = deserialize
    FileWidget.deserialize = file_deserialize
    FormView.update = form_update


def includeme(config):
    install()
