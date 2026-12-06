# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""Reading is not contributing: the read-only accounts.

Some signed-in accounts may consult the site and nothing else — with
the Keycloak connector, the members of the cooperative who are not
Cooperators (see ``novaideo.oidc_sso.is_reader``, the one rule).

The right to contribute is enforced where EVERY action is validated,
whatever asks for it — a page, a form post, an AJAX call, a GraphQL
mutation, an API token: the ``processsecurity_validation`` of each
business action of the application is wrapped by
:func:`guard_actions`. A reader is refused every action that is not
listed in :data:`READER_ACTIONS` — the default is to refuse, so an
action added tomorrow is closed to readers until someone decides
otherwise.

The roles are left alone on purpose. ``Member`` is what the
application reads to show a signed-in account the content reserved to
members; local roles (``Owner``, ``Participant``, ``Elector``…) record
what the account did while it could contribute, and must be found
intact the day the right comes back.
"""
from dace.objectofcollaboration.principal.util import get_current
from dace.processinstance.activity import BusinessAction

from novaideo import log


#: The actions a reader keeps, by class name: consulting, searching,
#: writing to the site's contact, the session itself, and what an
#: anonymous visitor may do about the newsletter.
READER_ACTIONS = frozenset((
    'Search',
    'Contact',
    'LogIn',
    'LogOut',
    'CompareIdea',
    'CompareProposal',
    'ExtractAlerts',
    'GetAPIToken',
    'SubscribeNewsletter',
    'UserUnsubscribeNewsletter',
))

GUARD_MARK = '__participation_guard__'


def reader_may_run(action_class):
    """Is this action open to a read-only account?"""
    name = action_class.__name__
    return name.startswith('See') or name in READER_ACTIONS


def can_participate(user=None):
    """May the current account run the actions that write?"""
    from novaideo.oidc_sso import is_reader
    if user is None:
        try:
            user = get_current()
        except Exception:  # no request: scripts, the system reactor
            return True
    return not is_reader(user)


def _guarded(original):
    def processsecurity_validation(process, context):
        if not can_participate():
            return False
        if original is NotImplemented or original is None:
            return True
        return original(process, context)

    setattr(processsecurity_validation, GUARD_MARK, original)
    return processsecurity_validation


def _all_subclasses(cls, seen=None):
    seen = set() if seen is None else seen
    for sub in cls.__subclasses__():
        if sub not in seen:
            seen.add(sub)
            _all_subclasses(sub, seen)
    return seen


def guard_actions():
    """Wrap the security check of every action of the application.

    Idempotent. Returns the number of actions newly guarded.
    """
    count = 0
    classes = sorted(
        (cls for cls in _all_subclasses(BusinessAction)
         if cls.__module__.startswith('novaideo.')),
        # parents first: a subclass then sees its parent's final state
        key=lambda cls: len(cls.__mro__))
    for cls in classes:
        current = getattr(cls, 'processsecurity_validation', NotImplemented)
        current = getattr(current, '__func__', current)
        guarded = hasattr(current, GUARD_MARK)
        if reader_may_run(cls):
            if guarded:
                # inherited from a guarded parent: back to the original
                cls.processsecurity_validation = getattr(
                    current, GUARD_MARK)
            continue
        if not guarded:
            cls.processsecurity_validation = _guarded(current)
            count += 1
    if count:
        log.info('participation: %s actions closed to read-only accounts',
                 count)
    return count
