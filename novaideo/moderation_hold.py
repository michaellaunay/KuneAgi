# Copyright (c) 2026 by Logikascium under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Michaël Launay

"""No elector, no decision: the files that wait.

A content under moderation (an idea, a proposal, a registration, a
report) is decided by electors drawn among the accounts that may
contribute. Historically, when the draw found nobody, the application
decided by itself: the idea or the proposal was published, the
registration accepted, the report dismissed.

With the Keycloak connector the electors are the Cooperators who have
signed in through it, and the draw can well be empty (the first days,
or a single Cooperator who is the author). Deciding by default would
then publish what no Cooperator has seen. The file is HELD instead: it
keeps its waiting state, and the ballot starts as soon as a draw
finds electors — when a Cooperator signs in (:func:`release`).

Without the connector nothing changes: a site that starts with its
first members keeps the historical behaviour.
"""
import importlib

import transaction
from transaction.interfaces import TransientError
from persistent.list import PersistentList
from pyramid.threadlocal import get_current_registry

from dace.util import get_obj
from substanced.util import get_oid

from novaideo import log


HELD_ATTR = 'moderation_held'

_PROCESSES = 'novaideo.content.processes.'

#: kind -> (module, function). The function draws the electors and
#: starts the ballot: ``f(context, request, root) -> bool`` (False:
#: the draw is still empty, or the file no longer waits).
STARTERS = {
    'idea': (_PROCESSES + 'idea_management.behaviors',
             'start_idea_moderation'),
    'proposal': (_PROCESSES + 'proposal_management.behaviors',
                 'start_proposal_moderation'),
    'registration': (_PROCESSES + 'user_management.behaviors',
                     'start_registration_moderation'),
    'report': (_PROCESSES + 'reports_management.behaviors',
               'start_report_moderation'),
}

#: kind -> the state in which the file waits for its ballot
WAITING_STATE = {
    'idea': 'submitted',
    'proposal': 'submitted',
    'registration': 'pending',
    'report': 'reported',
}


def holds_decisions(registry=None):
    """Are the files without elector held (True) or decided by
    default, as they always were (False)?"""
    from novaideo.oidc_sso import is_configured
    if registry is None:
        registry = get_current_registry()
    return is_configured(registry)


#: kind -> the ballot the file waits for. A content can carry other
#: ballots (a proposal under a vote of its working group, say): they
#: say nothing about this one.
BALLOT_ID = {
    'idea': 'ideamoderation',
    'proposal': 'proposalmoderation',
    'registration': 'registrationmoderation',
    'report': 'contentreportdecision',
}


def held(root):
    """The ``(kind, oid)`` of the files that wait for electors."""
    return list(getattr(root, HELD_ATTR, None) or ())


def _enter(context, kind, root):
    """Write this file in the queue; its entry."""
    files = getattr(root, HELD_ATTR, None)
    if files is None:
        files = PersistentList()
        setattr(root, HELD_ATTR, files)
    entry = (kind, get_oid(context))
    if entry not in files:
        files.append(entry)
    return entry


def hold(context, kind, root, registry=None):
    """Keep this file waiting for electors. False when the site does
    not hold (no connector): the caller then decides by default."""
    if not holds_decisions(registry):
        return False
    entry = _enter(context, kind, root)
    log.warning(
        'moderation: no elector available, %s %s is held until '
        'a Cooperator who can vote signs in', kind, entry[1])
    return True


def start_or_hold(context, kind, request, root, **kw):
    """Start the ballot of this file, or keep the file waiting.

    False when there is no elector AND the site does not hold (no
    connector): the caller then decides by default, as it always did.

    When the site holds, the file is written in the queue BEFORE the
    start and leaves it only once the ballot is started. The engine
    commits while it builds a ballot: a file queued afterwards would
    be lost by a failure in between — submitted for ever, with no
    ballot and nobody to come back to it.
    """
    starter = _starter(kind)
    if not holds_decisions():
        return starter(context, request, root, **kw)
    entry = _enter(context, kind, root)
    try:
        started = starter(context, request, root, **kw)
    except TransientError:
        raise  # a write conflict: the whole request is retried
    except Exception:
        # Not let through: aborting here would keep what the engine
        # already committed and lose the clean-up. A ballot that
        # failed to start was undone by start_ballot, and the next
        # Cooperator who signs in tries again; a failure after the
        # start (a message that cannot be sent) leaves a ballot under
        # way, and the entry is dropped at that sign-in.
        log.exception('moderation: the ballot of the %s %s could not '
                      'start, the file stays held', kind, entry[1])
        return True
    if started:
        files = getattr(root, HELD_ATTR)
        if entry in files:
            files.remove(entry)
    else:
        log.warning(
            'moderation: no elector available, %s %s is held until '
            'a Cooperator who can vote signs in', kind, entry[1])
    return True


def _own_ballots(context, kind):
    return [ballot
            for ballot in getattr(context, 'ballot_processes', None) or ()
            if getattr(ballot, 'id', None) == BALLOT_ID[kind]]


def still_waiting(context, kind):
    """Does this file still wait for ITS ballot? Not when it was
    removed, decided by a moderator, or given meanwhile a ballot in
    which somebody can vote. A ballot process alone proves nothing:
    an interrupted start leaves one without a ballot box."""
    from novaideo.content.processes.content_ballot_management import (
        ballot_is_usable)
    if context is None or getattr(context, '__parent__', None) is None:
        return False
    if WAITING_STATE[kind] not in getattr(context, 'state', ()):
        return False
    return not any(ballot_is_usable(ballot)
                   for ballot in _own_ballots(context, kind))


def clear_wreckage(context, kind):
    """Remove what an interrupted start left on a file that still
    waits: every ballot of its kind is then unusable."""
    from novaideo.content.processes.content_ballot_management import (
        discard_ballot)
    for ballot in _own_ballots(context, kind):
        log.warning('moderation: removing the unusable %s ballot of '
                    '%s', kind, get_oid(context, None))
        discard_ballot(context, ballot)


def _starter(kind):
    module, name = STARTERS[kind]
    return getattr(importlib.import_module(module), name)


def release(request):
    """Start the ballots that were waiting for electors.

    Called when an account that may vote signs in. Each file is
    tried on its own: one that fails stays held, without touching
    the others nor the sign-in under way.
    Returns the number of ballots started.
    """
    root = request.root
    files = getattr(root, HELD_ATTR, None)
    if not files:
        return 0
    started = 0
    for entry in list(files):
        kind, oid = entry
        context = get_obj(oid)
        if not still_waiting(context, kind):
            files.remove(entry)
            continue
        savepoint = transaction.savepoint()
        try:
            clear_wreckage(context, kind)
            done = _starter(kind)(context, request, root)
        except TransientError:
            raise  # a write conflict: the whole request is retried
        except Exception:
            # what the starter wrote is taken back when it still can
            # be: the engine commits when it creates a process, and a
            # ballot that fails to start then undoes itself
            # (content_ballot_management.start_ballot)
            if savepoint.valid:
                savepoint.rollback()
            log.exception('moderation: cannot start the ballot of the '
                          'held %s %s', kind, oid)
            continue
        if done:
            files.remove(entry)
            started += 1
    if started:
        log.info('moderation: %s held ballot(s) started', started)
    return started
