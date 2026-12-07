# Copyright (c) 2014 by Ecreall under licence AGPL terms
# avalaible on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Amen Souissi

import colander
import deform
from pyramid.view import view_config

from dace.processinstance.core import DEFAULTMAPPING_ACTIONS_VIEWS
from dace.objectofcollaboration.principal.util import get_current
from pontus.default_behavior import Cancel
from pontus.form import FormView
from pontus.schema import select, omit, Schema
from pontus.view import BasicView
from pontus.view_operation import MultipleView

from novaideo.content.processes.user_management.behaviors import GetAPIToken
from novaideo.content.person import PersonSchema, Person
from novaideo.widget import SimpleMappingtWidget
from novaideo import _
from novaideo.oidc_sso import (
    confirms_through_sso, local_login_allowed, reauth_url,
    reauthenticated)


def _sso_only(request, context):
    """Is the SSO the only way this account can confirm?"""
    return confirms_through_sso(request, context) and \
        not local_login_allowed(request, context)


class DisplayAPITokenStudyReport(BasicView):

    title = _('API token')
    name = 'display_api_token'
    template = 'novaideo:views/user_management/templates/display_api_token.pt'

    def update(self):
        result = {}
        sso = confirms_through_sso(self.request, self.context)
        sso_only = _sso_only(self.request, self.context)
        if 'invalid_password' in self.request.GET:
            self.request.sdiapi.flash(
                _('The single sign-on confirmation is missing or too '
                  'old. Please confirm again.') if sso_only else
                _('Your password is incorrect. Please try again'), 'danger')

        # a token IS the account: its holder reads it, nobody else
        # does — not even an administrator, who may open this page
        # and would then act through the API under the member's name
        own = getattr(self.request, 'user', None) is self.context
        token = getattr(self.context, 'api_token', None)
        values = {
            'api_token': token if own else None,
            'has_token': bool(token),
            'own': own,
            'sso': sso,
            'sso_confirmed': sso and reauthenticated(
                self.request, self.context),
            'sso_confirm_url': reauth_url(
                self.request, self.request.resource_url(
                    self.context, '@@get_api_token')) if sso else None,
        }
        body = self.content(args=values, template=self.template)['body']
        item = self.adapt_item(body, self.viewid)
        result['coordinates'] = {self.coordinates: [item]}
        return result


class GetAPITokenSchema(Schema):

    password = colander.SchemaNode(
        colander.String(),
        title=_('Please enter your password to generate a new API token'),
        widget=deform.widget.PasswordWidget(redisplay=True),
        missing=''
    )


class EditAPITokenView(FormView):

    title = _('Edit the API token')
    schema = GetAPITokenSchema()
    behaviors = [GetAPIToken]
    formid = 'formgetapitoken'
    name = 'get_api_token'
    css_class = 'panel-transparent'

    def before_update(self):
        if _sso_only(self.request, self.context):
            # no password to ask: the single sign-on confirmed it
            self.schema = omit(self.schema, ['password'])

        return super(EditAPITokenView, self).before_update()


@view_config(
    name='get_api_token',
    context=Person,
    renderer='pontus:templates/views_templates/grid.pt',
)
class GetAPITokenView(MultipleView):
    title = _('Get API token')
    name = 'get_api_token'
    behaviors = [GetAPIToken]
    viewid = 'get_api_token'
    template = 'daceui:templates/mergedmultipleview.pt'
    views = (DisplayAPITokenStudyReport, EditAPITokenView)
    validators = [GetAPIToken.get_validator()]
    css_class = 'panel-transparent'


DEFAULTMAPPING_ACTIONS_VIEWS.update({
    GetAPIToken: GetAPITokenView
})
