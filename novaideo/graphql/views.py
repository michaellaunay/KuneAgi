# -*- coding: utf-8 -*-
"""GraphQL view."""
import json
import datetime
import pytz
import uuid
from dace.objectofcollaboration.principal.util import has_role
from dace.util import find_catalog
from graphql_wsgi import graphql_wsgi
from pyramid.httpexceptions import HTTPUnauthorized
from pyramid.request import Response
from pyramid.view import view_config
from pyramid.security import remember, forget

from substanced.util import get_oid
from substanced.event import LoggedIn

from novaideo.content.interface import IPerson
from novaideo.oidc_sso import (
    api_access_allowed, local_login_allowed, mark_session)
from .schema import schema, get_user_by_token


def auth_user(token, request):
    current_user = None
    user = get_user_by_token(token) if token else None
    if user is None:
        return None

    if \
       not api_access_allowed(user, request.registry):
        # an SSO account that left, or whose last proof is too old:
        # the token is refused until the member signs in again (what the account
        # may DO is decided at action validation, as on the web)
        return None

    if (has_role(user=user, role=('SiteAdmin', )) or
            'active' in getattr(user, 'state', [])):
        current_user = user
        request.user = current_user

    return current_user


def cors_headers(request):
    """The cross-origin headers of the GraphQL endpoint.

    ``graphql.cors_origins`` lists the origins allowed to call it from
    a browser (space separated; ``*``, the default, allows any — the
    historical behaviour). ``X-Api-Key`` is an explicit header, never
    sent by a browser on its own: allowing it does not lend a
    visitor's cookie session to another site, for which no
    ``Access-Control-Allow-Credentials`` is ever sent.
    """
    allowed = str(request.registry.settings.get(
        'graphql.cors_origins', '*')).split()
    origin = request.headers.get('Origin', '')
    if '*' in allowed:
        headers = [('Access-Control-Allow-Origin', '*')]
    elif origin and origin in allowed:
        headers = [('Access-Control-Allow-Origin', origin),
                   ('Vary', 'Origin')]
    else:
        return [('Vary', 'Origin')]
    headers.extend((
        ('Access-Control-Allow-Headers', 'Content-Type, X-Api-Key'),
        ('Access-Control-Allow-Methods', 'POST, OPTIONS'),
    ))
    return headers


@view_config(
    request_method='OPTIONS',
    route_name='graphql'
)
@view_config(
    request_method='POST',
    route_name='graphql',
    renderer='json'
)
def graphqlview(context, request):  #pylint: disable=W0613
    if request.method == 'OPTIONS':
        # the preflight carries neither key nor cookie: it is answered
        # before any of them is asked for, private site included
        response = Response(status=200, body=b'')
        response.headerlist = []  # we have to reset headerlist
        response.headerlist.extend(cors_headers(request))
        return response

    token = request.headers.get('X-Api-Key', '')
    is_private = getattr(request.root, 'only_for_members', False)
    # a key that is presented is always checked: on a public site too
    # it names the account the call runs for, and a key that does not
    # (or no longer) open anything is refused rather than served as
    # an anonymous call
    # ... and so is an empty one: a client that sends the header
    # means to be named by it, never by a cookie lying around
    presented = 'X-Api-Key' in request.headers
    authenticated = auth_user(token, request) if token else None
    if (is_private or presented) and not authenticated:
        response = HTTPUnauthorized()
        response.content_type = 'application/json'
        # readable by the calling page, which must learn of the refusal
        response.headerlist.extend(cors_headers(request))
        return response

    solver = graphql_wsgi(schema)
    response = solver(request)
    response.headerlist.extend(cors_headers(request))
    return response


@view_config(request_method='POST', name='json_login', renderer='json')
def login(context, request):
    login_data = json.loads(request.body.decode())
    login = login_data.get('login', None)
    password = login_data.get('password', None)
    token = login_data.get('token', None)
    logged_user = None
    by_token = False
    if token:
        logged_user = auth_user(token, request)
        by_token = logged_user is not None

    if login and password:
        novaideo_catalog = find_catalog('novaideo')
        dace_catalog = find_catalog('dace')
        identifier_index = novaideo_catalog['identifier']
        object_provides_index = dace_catalog['object_provides']
        query = object_provides_index.any([IPerson.__identifier__]) &\
            identifier_index.any([login])
        users = list(query.execute().all())
        user = users[0] if users else None
        # an account bound to the SSO has no password door, here as
        # on the login form
        valid_check = user and user.check_password(password) and \
            local_login_allowed(request, user)
        if valid_check and \
           (has_role(user=user, role=('SiteAdmin', )) or \
           'active' in getattr(user, 'state', [])):
            logged_user = user
            if getattr(logged_user, 'api_token', None) is None:
                logged_user.api_token = uuid.uuid4().hex

    if logged_user:
        if by_token:
            # the token is a door of the connector (issued after a
            # confirmation at the provider): the session it opens is
            # the account's own
            mark_session(request, logged_user)

        headers = remember(request, get_oid(logged_user))
        request.registry.notify(LoggedIn(login, logged_user, context, request))
        logged_user.last_connection = datetime.datetime.now(tz=pytz.UTC)
        request.response.headerlist.extend(headers)
        if hasattr(logged_user, 'reindex'):
            logged_user.reindex()

        return {
            'status': True,
            'token': logged_user.api_token
        }

    return {
        'status': False,
        'token': None
    }


@view_config(request_method='POST', name='json_logout')
def logout(context, request):
    headers = forget(request)
    data = {
        'status': True
    }
    return Response(json=data, status=200, headerlist=headers)
