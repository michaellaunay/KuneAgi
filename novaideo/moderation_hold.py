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
(``content_ballot_management.start_ballot``): no ballot is left half
built any more. So the rules are short:

- a file is written in the queue only when it has to wait (no
  elector, or a start that failed and was taken back), in the
  transaction that leaves it waiting;
- it leaves the queue in the transaction that starts its ballot, or
  when it no longer waits (decided by a moderator, removed);
- nothing here ever removes a ballot.

What was left before
--------------------
A database that ran an earlier version can hold what an interrupted
start left: a ballot process without a ballot box, in which nobody
can vote. That is not the ballot the file waits for
(``content_ballot_management.ballot_is_void``: no process to vote in,
no vote, no voter — read without guessing, an error is an error). The
file keeps waiting, and the shell is removed in the transaction that
starts its ballot. A file such a shell took out of the queue is put
back by :func:`requeue_stranded`, which an administrator runs once
(see the guide of the connector).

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


def has_ballot(context, kind):
    """Does this file have ITS ballot: one in which somebody can
    vote, or did? An empty shell left by an interrupted start is not
    one. The other ballots of a content (a proposal under a vote of
    its working group) say nothing about this one."""
    from novaideo.content.processes.content_ballot_management import (
        ballot_is_void)
    return any(not ballot_is_void(ballot)
               for ballot in _own_ballots(context, kind))


def still_waiting(context, kind):
    """Does this file still wait for its ballot? Not when it was
    removed, decided by a moderator, or given that ballot
    meanwhile."""
    if context is None or getattr(context, '__parent__', None) is None:
        return False
    if WAITING_STATE[kind] not in getattr(context, 'state', ()):
        return False
    return not has_ballot(context, kind)


def clear_shells(context, kind):
    """Remove the empty shells an interrupted start left on this
    file, before its ballot is started. Returns their number."""
    from novaideo.content.processes.content_ballot_management import (
        ballot_is_void, discard_void_ballot)
    removed = 0
    for ballot in _own_ballots(context, kind):
        if ballot_is_void(ballot):
            log.warning(
                'moderation: the %s %s carried a ballot nobody could '
                'vote in (an interrupted start): removed, a ballot '
                'is started', kind, get_oid(context, None))
            discard_void_ballot(context, ballot)
            removed += 1
    return removed


def _moderated(kind, root):
    """Does a file of this kind wait for a ballot on this site?"""
    if kind == 'registration':
        return bool(getattr(root, 'moderate_registration', False))
    if kind in ('idea', 'proposal'):
        return kind in (getattr(root, 'content_to_moderate', None) or ())
    return True


def _in_waiting_state(kind):
    """The files of this kind the catalog knows in their waiting
    state."""
    from dace.util import find_catalog
    from novaideo.content import interface
    provided = {'idea': interface.Iidea,
                'proposal': interface.IProposal,
                'registration': interface.IPreregistration,
                'report': interface.ISignalableEntity}[kind]
    catalog = find_catalog('dace')
    query = catalog['object_provides'].any((provided.__identifier__,)) & \
        catalog['object_states'].any((WAITING_STATE[kind],))
    return query.execute().all()


def stranded(root, registry=None):
    """The ``(kind, context)`` of the files that wait for a ballot,
    have none in which somebody can vote, and are in no queue: nothing
    would ever take them up.

    That cannot happen any more; it could, while a ballot process
    without a ballot box counted as the ballot of its file. Empty on a
    site that does not hold (no connector): a file without elector is
    decided by default there.
    """
    if not holds_decisions(registry):
        return []
    queued = set(held(root))
    found = []
    for kind in sorted(WAITING_STATE):
        if not _moderated(kind, root):
            continue
        for context in _in_waiting_state(kind):
            if (kind, get_oid(context, None)) not in queued and \
               still_waiting(context, kind):
                found.append((kind, context))
    return found


def requeue_stranded(root, registry=None):
    """Put the stranded files back in the queue: their ballot starts
    when a Cooperator who can vote signs in. Returns their number.

    For an administrator, once, on a database that ran a version in
    which a start could be interrupted (``pshell``; outside a web
    request, ``request.root = root`` first).
    """
    files = stranded(root, registry)
    for kind, context in files:
        hold(context, kind, root, registry,
             reason='found waiting with no ballot')
    return len(files)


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
        clear_shells(context, kind)
        started = _start(kind, context, request, root, **kw)
    except TransientError:
        retry_the_request()
        raise
    except Exception:
        log.exception(
            'moderation: the ballot of the %s %s could not start, or '
            'what follows its start failed', kind, get_oid(context, None))
        try:
            there = has_ballot(context, kind)
        except TransientError:
            retry_the_request()
            raise
        except Exception:
            # cannot even be read: as it was before the attempt
            there = False
        if not there:
            mark.take_back()
            return False, 'the ballot could not start'
        # the ballot is there, the electors can vote: what came
        # after it (a message to the author) is not worth it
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
