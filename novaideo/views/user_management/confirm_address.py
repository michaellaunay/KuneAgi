# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""Where the holder of an account confirms its new e-mail address.

The single sign-on gives the address the member has at the identity
provider. It is not taken on the provider's word (see
``oidc_sso._follow_address``): a message is sent to it, and the
address becomes the one of the account when its holder opens the link
of that message HERE, signed in to the account, and says so. Reading
the mailbox is not enough (whoever reads it may be somebody else),
being signed in is not enough either (the link proves the mailbox is
read), and the change is a form post: a link somebody is made to
follow shows a question, it changes nothing.
"""
import html

from pyramid.httpexceptions import HTTPFound
from pyramid.session import check_csrf_token
from pyramid.view import view_config

from pontus.view import BasicView

from novaideo import _
from novaideo.content.interface import IPerson
from novaideo.content.novaideo_application import NovaIdeoApplication
from novaideo.oidc_sso import (
    ADDRESS_EXPIRED, ADDRESS_MESSAGES,
    confirm_address, confirm_address_url, holds_address_token,
    pending_address, send_address_confirmation)


RESENT = {
    'sent': (_('A new message was sent: its link replaces the one of '
               'the message before.'), 'success'),
    'wait': (_('A message left a moment ago: wait a few minutes '
               'before asking for another one.'), 'warning'),
    'spent': (_('No more message can be sent to this address. If it '
                'is not the right one, correct it at the identity '
                'provider; otherwise ask the site administrator.'),
              'warning'),
}


@view_config(
    name='confirmaddress',
    context=NovaIdeoApplication,
    renderer='pontus:templates/views_templates/grid.pt',
)
class ConfirmAddressView(BasicView):
    title = _('Confirm your e-mail address')
    name = 'confirmaddress'
    template = 'novaideo:views/user_management/templates/confirm_address.pt'
    wrapper_template = 'pontus:templates/views_templates/simple_view_wrapper.pt'
    viewid = 'confirmaddress'
    css_class = 'panel-transparent'

    def _flash(self, message, queue):
        # the pages print flash messages as markup
        self.request.sdiapi.flash(html.escape(
            self.request.localizer.translate(message), quote=False), queue)

    def update(self):
        request = self.request
        root = request.root
        person = getattr(request, 'user', None)
        if person is None:
            # the link of the message, opened where the account is
            # not signed in: sign in, come back
            return HTTPFound(request.resource_url(
                root, '@@login', query={'came_from': request.url}))

        if not IPerson.providedBy(person) or \
           pending_address(person) is None:
            self._flash(_('No change of address is waiting for your '
                          'confirmation.'), 'info')
            return HTTPFound(request.resource_url(root, ''))

        token = request.params.get('token') or ''
        if request.method == 'POST':
            try:
                check_csrf_token(request)
            except Exception:
                self._flash(_('This form is no longer valid. Reload '
                              'the page and try again.'), 'danger')
            else:
                if 'form.confirm' in request.POST:
                    problem = confirm_address(request, person, token)
                    if problem is None:
                        self._flash(_(
                            'Your e-mail address here is now ${address}.',
                            mapping={'address': person.email}), 'success')
                        return HTTPFound(request.resource_url(root, ''))
                    self._flash(problem, 'warning')
                elif 'form.resend' in request.POST:
                    outcome = send_address_confirmation(request, person)
                    if outcome in RESENT:
                        self._flash(*RESENT[outcome])
                # what was asked is done or refused: the page is
                # read again, a reload posts nothing twice
                return HTTPFound(
                    confirm_address_url(request)
                    if pending_address(person) is not None
                    else request.resource_url(root, ''))

        pending = pending_address(person)
        valid = holds_address_token(person, token)
        if token and not valid:
            self._flash(ADDRESS_EXPIRED, 'warning')
        values = {
            'url': confirm_address_url(request),
            'current': person.email,
            'address': pending['address'],
            'token': token if valid else '',
            'valid': valid,
            'can_resend': pending['messages'] < ADDRESS_MESSAGES,
        }
        body = self.content(args=values, template=self.template)['body']
        item = self.adapt_item(body, self.viewid)
        return {'coordinates': {self.coordinates: [item]}}
