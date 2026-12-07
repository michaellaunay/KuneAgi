# Copyright (c) 2014 by Ecreall under licence AGPL terms
# avalaible on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Amen Souissi

import contextlib
import datetime

import transaction
from transaction.interfaces import TransientError

from dace.util import (
    find_service as dace_find_service)
from dace.relations import invalidate_cache
from dace.objectofcollaboration.principal.util import (
    grant_roles, revoke_roles)

from novaideo.content.processes.ballot_processes import close_votes
from novaideo import _, log
from novaideo.utilities.alerts_utility import (
    get_user_data, get_entity_data)
from novaideo.utilities.util import to_localized_time
from novaideo.mail import MODERATOR_DATA


ELECTORS_NB = 3


BALLOT_DATA = {
    'default': {
        'ballot_description': _("Moderation"),
        'ballot_title': _("Moderation"),
        'true_value': _("In favour"),
        'false_value': _("Against"),
        'process_id': None
    }
}


def get_ballot_data_by_type(context, process_id):
    id_ = context.__class__.__name__ + '-' + process_id
    return BALLOT_DATA.get(id_, BALLOT_DATA['default'])


def close_ballot(action, context, request):
    if action.sub_process:
        exec_ctx = action.sub_process.execution_context
        vote_processes = exec_ctx.get_involved_collection(
            'vote_processes')
        opened_vote_processes = [process for process in vote_processes
                                 if not process._finished]
        if opened_vote_processes:
            close_votes(context, request, opened_vote_processes)


class BallotNotStarted(RuntimeError):
    """The ballot could not be started. Nothing of it is left."""


class _CommitsDeferred(object):
    """Stands in for the thread's transaction manager while a ballot
    is built: ``commit`` waits for the end of the request, everything
    else is the manager's own."""

    def __init__(self, manager):
        object.__setattr__(self, '_manager', manager)

    def commit(self):
        pass

    def __getattr__(self, name):
        return getattr(self._manager, name)

    def __setattr__(self, name, value):
        setattr(self._manager, name, value)


@contextlib.contextmanager
def engine_commits_deferred():
    """Build something with the engine in ONE transaction.

    The engine commits each time it creates a process
    (``dace.processinstance.process.Process.__init__``): a ballot,
    which is three processes, was written in three instalments.
    Whatever stopped in between — an error, a stop of the server, a
    write conflict the engine swallows — left a ballot nobody could
    vote in, visible to the other requests, and a request replayed
    after a conflict found its own first half already there.

    Inside this block those commits are put off: what is built is
    committed with the request, all of it or nothing, and can be
    taken back by a savepoint. Only this thread is concerned (the
    manager of ``transaction`` is per thread), and only until the
    block ends.
    """
    local = transaction.manager
    manager = getattr(local, 'manager', None)
    if manager is None or isinstance(manager, _CommitsDeferred):
        # already deferred by a caller (or a ``transaction`` too old
        # to have a manager per thread: nothing is deferred then, and
        # a failure is refused by ``TransactionMark.take_back``)
        yield
        return
    local.manager = _CommitsDeferred(manager)
    try:
        yield
    finally:
        local.manager = manager


def retry_the_request():
    """A write conflict came up (to be called from its ``except``,
    before raising it again): the whole request is to be run again.

    The transaction is doomed first. The web stack aborts and replays
    the request by itself; but whoever swallows the error on its way
    up — the GraphQL executor turns it into an ``errors`` entry of an
    ordinary answer — would otherwise commit the half that was
    written before it.
    """
    try:
        transaction.doom()
    except Exception:  # no transaction left to doom: nothing to commit
        log.exception('ballot: the transaction cannot be doomed')


class TransactionMark(object):
    """Where the transaction stood before something was built."""

    def __init__(self):
        self.transaction = transaction.get()
        # optimistic: a resource that cannot take a savepoint makes
        # the rollback fail, not the ballot
        self.savepoint = self.transaction.savepoint(optimistic=True)
        self.hooks = self._hooks()
        self.count = len(self.hooks) if self.hooks is not None else 0

    def _hooks(self):
        # no public way to take a hook back: the list is the
        # transaction's own (``transaction`` 1.x to 5.x)
        hooks = getattr(self.transaction, '_after_commit', None)
        return hooks if isinstance(hooks, list) else None

    def take_back(self):
        """Undo everything written since the mark: the objects, and
        the timers the engine armed for them (after-commit hooks: a
        savepoint knows nothing of them, and they would fire for
        events that no longer exist — or, for a reminder, for a
        ballot that was never started).

        When that cannot be done the transaction is doomed: nothing
        of this request will be committed, rather than half a ballot.
        """
        try:
            if not self.savepoint.valid:
                raise RuntimeError(
                    'the engine committed while the ballot was built')
            self.savepoint.rollback()
        except Exception:
            log.exception('ballot: the failed start cannot be taken '
                          'back, the transaction is doomed')
            transaction.doom()
            raise
        hooks = self._hooks()
        if hooks is not None and hooks is self.hooks:
            del hooks[self.count:]
        # what the request memoised (roles, actions) is of before
        invalidate_cache()


@contextlib.contextmanager
def all_or_nothing():
    """Build something with the engine: all of it, in one
    transaction, or nothing.

    An error raised inside the block comes out of it once everything
    written since the block began has been taken back: the objects,
    the messages queued, the timers armed. A write conflict comes out
    as it is, the transaction doomed: the request is run again.
    """
    with engine_commits_deferred():
        mark = TransactionMark()
        try:
            yield
        except TransientError:
            retry_the_request()
            raise
        except Exception:
            mark.take_back()
            raise


def start_ballot_proc(context, process_id):
    def_container = dace_find_service('process_definition_container')
    runtime = dace_find_service('runtime')
    proc = None
    if process_id:
        pd = def_container.get_definition(process_id)
        proc = pd()
        proc.__name__ = proc.id
        runtime.addtoproperty('processes', proc)
        proc.defineGraph(pd)
        proc.execution_context.add_involved_entity(
            'content', context)
        proc.execute()

    return proc


def ballot_result(vote_action, default_value=False):
    ballots = getattr(vote_action.sub_process, 'ballots', [])
    if ballots:
        report = ballots[0].report
        report.calculate_votes()
        if not report.voters:
            return default_value

        electeds = report.get_electeds()
        if electeds is None:
            return False
        else:
            return True

    return default_value


def _open_ballot(ballot_proc, context, request):
    """Run the first action of a ballot process: the one that creates
    the ballot box and the vote process, and tells the electors.

    What ``Process.execute_action`` does, minus its ``except
    Exception: return False``: a ballot that does not start says why
    (the log had nothing), and a write conflict stays a write
    conflict, for the request to be retried.
    """
    workitems = ballot_proc.getWorkItems()
    workitem = workitems[ballot_proc.id + '.start_ballot']
    action = workitem.actions[0]
    action.before_execution(context, request)
    action.execute(context, request, {})


def start_ballot(
        context, author, request,
        root, electors, process_id,
        role='LocalModerator',
        before_start=None,
        initiator=None,
        subjects=[]):
    """Start a ballot on ``context``: all of it, or nothing.

    The electors are those of ``electors`` who may sit in a ballot.
    Raises :class:`BallotNotStarted` when the ballot cannot be
    started; everything written for it has then been taken back,
    roles and timers included, and the caller's transaction is as it
    was before the call.
    """
    from novaideo.oidc_sso import eligible_electors
    electors = eligible_electors(electors)
    ballot_proc = None
    try:
        with all_or_nothing():
            if role:
                for elector in electors:
                    grant_roles(
                        user=elector,
                        roles=((role, context),))

            # start a moderation process
            ballot_proc = start_ballot_proc(
                context, process_id)
            if ballot_proc:
                ballot_proc.execution_context.add_involved_collection(
                    'electors', electors)
                context.addtoproperty('ballot_processes', ballot_proc)
                if before_start:
                    before_start(ballot_proc)

                ballot_proc.initiator = initiator
                ballot_proc.subjects = subjects
                _open_ballot(ballot_proc, context, request)
    except TransientError:
        raise
    except Exception as error:
        log.exception('ballot: the %s ballot failed to start',
                      process_id)
        raise BallotNotStarted(
            'the %s ballot could not be started: %r'
            % (process_id, error))

    return ballot_proc


def ballot_sub_processes(ballot_proc):
    """The voting sub-processes a ballot process started, as the
    process itself holds them."""
    found = []
    for node in ballot_proc.nodes:
        found.extend(getattr(node, 'sub_processes', None) or ())
    return found


def _vote_can_be_cast(ballots):
    """Does the engine hold a process in which a vote of one of these
    ballots is cast? Asked of the engine itself: the list a
    sub-process keeps of its vote processes is written last."""
    runtime = dace_find_service('runtime')
    for process in runtime.processes:
        ballot = getattr(process, 'ballot', None)
        if ballot is not None and any(ballot is known for known in ballots):
            return True
    return False


def ballot_is_void(ballot_proc):
    """Is this ballot process an empty shell: nobody can vote in it,
    and nobody did?

    A ballot is started in one transaction or not at all. It was not
    always so: the engine wrote it in three instalments, and a start
    that stopped in between left a ballot process without a ballot
    box, or a box without the process in which one votes. Such a
    shell is not a ballot: the file it sits on still waits for one,
    the applicant it names is not being voted on.

    Void means: no process to vote in, and not one vote nor one voter
    in any of its boxes. Whatever holds a vote, or can still receive
    one, is a ballot. Nothing is guessed: an error met while reading
    comes out as it is — a shell is removed, so this must never
    answer "void" because something could not be read.
    """
    boxes = []
    for sub_process in ballot_sub_processes(ballot_proc):
        if sub_process.execution_context.get_involved_collection(
                'vote_processes'):
            return False
        boxes.extend(getattr(sub_process, 'ballots', None) or ())
    for ballot in boxes:
        if len(ballot.ballot_box.votes) or len(ballot.report.voters):
            return False
    return not (boxes and _vote_can_be_cast(boxes))


def discard_void_ballot(context, ballot_proc, role='LocalModerator'):
    """Remove an empty shell from its content — ONLY what
    :func:`ballot_is_void` said void: the process, its sub-processes,
    their empty boxes, and the role it gave to electors who sit in no
    other ballot on this content."""
    runtime = dace_find_service('runtime')
    electors = list(ballot_proc.execution_context.get_involved_collection(
        'electors') or ())
    for sub_process in ballot_sub_processes(ballot_proc):
        for ballot in list(getattr(sub_process, 'ballots', None) or ()):
            holder = getattr(ballot, '__parent__', None)
            if holder is not None:
                holder.delfromproperty('ballots', ballot)
        if getattr(sub_process, '__parent__', None) is not None:
            runtime.delfromproperty('processes', sub_process)
    if getattr(ballot_proc, '__parent__', None) is not None:
        runtime.delfromproperty('processes', ballot_proc)
    if ballot_proc in (getattr(context, 'ballot_processes', None) or ()):
        context.delfromproperty('ballot_processes', ballot_proc)
    if role and electors:
        seated = []
        for other in getattr(context, 'ballot_processes', None) or ():
            seated.extend(other.execution_context.get_involved_collection(
                'electors') or ())
        for elector in electors:
            if not any(elector is other for other in seated):
                revoke_roles(user=elector, roles=((role, context),))


def remove_vote_processes(ballot_action, runtime):
    ballot_process = ballot_action.sub_process
    if ballot_process:
        runtime.delfromproperty('processes', ballot_process)
        exec_ctx = ballot_process.execution_context
        vote_processes = exec_ctx.get_involved_collection(
            'vote_processes')
        for v_proc in vote_processes:
            runtime.delfromproperty('processes', v_proc)


def remove_ballot_processes(content, runtime, exclude=[]):
    processes = content.ballot_processes
    if exclude:
        processes = [p for p in processes if p.id not in exclude]

    for ballot_proc in processes:
        a_vote_actions = ballot_proc.get_actions('start_ballot')
        if a_vote_actions:
            remove_vote_processes(a_vote_actions[0], runtime)

        runtime.delfromproperty('processes', ballot_proc)


def remove_elector_vote_processes(ballot_action, user):
    ballot_process = ballot_action.sub_process
    ballots = getattr(ballot_process, 'ballots', [])
    for ballot in ballots:
        report = ballot.report
        if user in report.electors and user not in report.voters:
            report.delfromproperty('electors', user)


def remove_elector_from_ballot_processes(content, user, exclude=[]):
    processes = content.ballot_processes
    if exclude:
        processes = [p for p in processes if p.id not in exclude]

    for ballot_proc in processes:
        a_vote_actions = ballot_proc.get_actions('start_ballot')
        if a_vote_actions:
            remove_elector_vote_processes(a_vote_actions[0], user)


def get_ballot_alert_data(
        context, request,
        root, electors):
    alert_data = get_entity_data(context, 'subject', request)
    moderators_str = ""
    for index, elector in enumerate(electors):
        elector_data = get_user_data(
            elector, 'subject', request)
        elector_data['subject_email'] = elector.email
        elector_data['index'] = str(index+1)
        moderator_str = MODERATOR_DATA.format(
            **elector_data)
        moderators_str += "\n" + moderator_str

    alert_data['moderators'] = moderators_str
    alert_data['url_terms_of_use'] = request.resource_url(
        root.terms_of_use, '@@index')
    alert_data['url_moderation_rules'] = request.resource_url(
        root.moderation_rules, '@@index')
    duration = getattr(root, 'duration_moderation_vote', 7)
    date_end = datetime.datetime.now() + \
        datetime.timedelta(days=duration)
    alert_data['date_end_vote'] = to_localized_time(
        date_end, request, translate=True)
    alert_data['duration'] = duration
    alert_data['novaideo_title'] = root.title
    return alert_data
