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

How it holds together
---------------------
A ballot starts in one transaction or not at all
(``content_ballot_management.start_ballot``): there is never a ballot
half built to find, to finish or to clean. So the rules are short:

- a file is written in the queue only when it has to wait (no
  elector, or a start that failed and was taken back), in the
  transaction that leaves it waiting;
- it leaves the queue in the transaction that starts its ballot, or
  when it no longer waits (decided by a moderator, removed);
- nothing here ever removes a ballot.

Two requests that deal with the same file at once — two sign-ins
that take it up, a sign-in and a moderator who decides it — write
the same objects (the file and its state, the queue): the storage
refuses the second, which is run again and sees what the first did.
"""
import importlib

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
    return [tuple(entry) for entry in getattr(root, HELD_ATTR, None) or ()]


def hold(context, kind, root, registry=None,
         reason='no elector available'):
    """Keep this file waiting for electors. False when the site does
    not hold (no connector): the caller then decides by default."""
    if not holds_decisions(registry):
        return False
    files = getattr(root, HELD_ATTR, None)
    if files is None:
        files = PersistentList()
        setattr(root, HELD_ATTR, files)
    entry = (kind, get_oid(context))
    if entry not in files:
        files.append(entry)
    log.warning(
        'moderation: %s, %s %s is held until a Cooperator who can '
        'vote signs in', reason, kind, entry[1])
    return True


def _own_ballots(context, kind):
    return [ballot
            for ballot in getattr(context, 'ballot_processes', None) or ()
            if getattr(ballot, 'id', None) == BALLOT_ID[kind]]


def still_waiting(context, kind):
    """Does this file still wait for ITS ballot? Not when it was
    removed, decided by a moderator, or given that ballot meanwhile.
    The other ballots of a content (a proposal under a vote of its
    working group) say nothing about this one."""
    if context is None or getattr(context, '__parent__', None) is None:
        return False
    if WAITING_STATE[kind] not in getattr(context, 'state', ()):
        return False
    return not _own_ballots(context, kind)


def _start(kind, context, request, root, **kw):
    """Run the starter of this kind, in one transaction: whatever
    the engine creates for it (the ballot, the reminder of a
    registration) is committed with the request, never on the way."""
    from novaideo.content.processes.content_ballot_management import (
        engine_commits_deferred)
    module, name = STARTERS[kind]
    starter = getattr(importlib.import_module(module), name)
    with engine_commits_deferred():
        return starter(context, request, root, **kw)


def _forget(context, kind, root):
    """Take this file off the queue, if it is there."""
    files = getattr(root, HELD_ATTR, None)
    entry = (kind, get_oid(context, None))
    if files and entry in files:
        files.remove(entry)


def _claim(context):
    """Mark this file, and its state, as written by the transaction
    that starts its ballot.

    A ballot is made of new objects: by itself, starting one writes
    nothing that a decision on the file writes too. A moderator who
    archives the file while a Cooperator signs in would then leave a
    decided file with a ballot under way — which decides it again
    when it ends. Marked, the two transactions write the same
    objects: the storage refuses the second one, which is run again
    and sees what the first did.
    """
    for obj in (context, getattr(context, 'state', None)):
        if getattr(obj, '_p_jar', None) is not None:
            obj._p_changed = True


def _attempt(context, kind, request, root, **kw):
    """Draw the electors of this file and start its ballot.

    Returns ``(started, reason)``: whether the file has its ballot
    now, and why not otherwise. A start that fails leaves the file
    exactly as it was: it simply still waits. Only a write conflict
    goes through, for the request to be retried — and a failure that
    cannot be taken back, which dooms the transaction.
    """
    from novaideo.content.processes.content_ballot_management import (
        TransactionMark, retry_the_request)
    mark = TransactionMark()
    try:
        started = _start(kind, context, request, root, **kw)
    except TransientError:
        retry_the_request()
        raise
    except Exception:
        if not _own_ballots(context, kind):
            log.exception(
                'moderation: the ballot of the %s %s could not start',
                kind, get_oid(context, None))
            mark.take_back()
            return False, 'the ballot could not start'
        # the ballot is there, the electors can vote: what came
        # after it (a message to the author) is not worth it
        log.exception(
            'moderation: the ballot of the %s %s is started, but '
            'what follows its start failed',
            kind, get_oid(context, None))
        started = True
    if not started:
        return False, 'no elector available'
    _claim(context)
    return True, None


def start_or_hold(context, kind, request, root, **kw):
    """Start the ballot of this file, or keep the file waiting.

    False when there is no elector AND the site does not hold (no
    connector): the caller then decides by default, as it always did.
    When the site holds, always True: the file has its ballot, or it
    is in the queue — never in between, whatever the caller does
    with an error.
    """
    if not holds_decisions():
        return _start(kind, context, request, root, **kw)
    started, reason = _attempt(context, kind, request, root, **kw)
    if started:
        # a report held earlier, started by this new report
        _forget(context, kind, root)
    else:
        hold(context, kind, root, reason=reason)
    return True


def release(request):
    """Start the ballots that were waiting for electors.

    Called when an account that may vote signs in. Each file is
    tried on its own: one that fails stays held, without touching
    the others nor the sign-in under way.
    Returns the number of ballots started.
    """
    from novaideo.content.processes.content_ballot_management import (
        retry_the_request)
    from novaideo.participation import site_acts
    root = request.root
    files = getattr(root, HELD_ATTR, None)
    if not files:
        return 0
    started = 0
    for entry in list(files):
        try:
            kind, oid = entry
            context = get_obj(oid)
            if not still_waiting(context, kind):
                files.remove(entry)
                continue
            # the site takes the file up: not an action of whoever
            # the browser is signed in as while the member signs in
            with site_acts():
                taken = _attempt(context, kind, request, root)[0]
            if taken:
                files.remove(entry)
                started += 1
        except TransientError:
            retry_the_request()
            raise
        except Exception:
            # an entry nobody can read must not close the door on
            # the member who signs in
            log.exception('moderation: cannot take up the held file '
                          '%r', entry)
    if started:
        log.info('moderation: %s held ballot(s) started', started)
    return started
