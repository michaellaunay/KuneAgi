# Copyright (c) 2014 by Ecreall under licence AGPL terms
# avalaible on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Amen Souissi

import datetime

from persistent.list import PersistentList

from dace.util import (
    find_service as dace_find_service)
from dace.objectofcollaboration.principal.util import (
    grant_roles, revoke_roles, has_role)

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
    """The ballot process exists but its first action failed."""


def start_ballot_proc(context, process_id, created=None):
    """Create and start a ballot process. ``created`` receives the
    process as soon as it exists, for whoever must undo a failure."""
    def_container = dace_find_service('process_definition_container')
    runtime = dace_find_service('runtime')
    proc = None
    if process_id:
        pd = def_container.get_definition(process_id)
        proc = pd()
        proc.__name__ = proc.id
        if created is not None:
            created.append(proc)
        runtime.addtoproperty('processes', proc)
        proc.defineGraph(pd)
        proc.execution_context.add_involved_entity(
            'content', context)
        proc.execute()

    return proc


def ballot_sub_process(ballot_proc):
    """The voting sub-process of a ballot process, or None."""
    actions = ballot_proc.get_actions('start_ballot')
    return actions[0].sub_process if actions else None


def ballot_is_usable(ballot_proc):
    """Can somebody vote in this ballot? Not when its start was
    interrupted: the engine commits along the way, and a process
    killed in between leaves a ballot process without a ballot box,
    or a box without its vote process."""
    try:
        sub_process = ballot_sub_process(ballot_proc)
        if sub_process is None or \
           not (getattr(sub_process, 'ballots', None) or ()):
            return False
        return bool(sub_process.execution_context.get_involved_collection(
            'vote_processes'))
    except Exception:
        log.exception('ballot: cannot read the ballot %s',
                      getattr(ballot_proc, 'id', None))
        return False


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


def start_ballot(
        context, author, request,
        root, electors, process_id,
        role='LocalModerator',
        before_start=None,
        initiator=None,
        subjects=[]):
    from transaction.interfaces import TransientError
    from novaideo.oidc_sso import eligible_electors
    electors = eligible_electors(electors)
    # the role may already be held for another ballot on this content
    # (a vote of admission under way when a report comes in): only
    # what this ballot grants is its own to take back
    granted = []
    if role:
        granted = [elector for elector in electors
                   if not has_role(user=elector, role=(role, context),
                                   ignore_superiors=True)]

    known_ballots = list(getattr(context, 'ballots', None) or ())
    created = []
    ballot_proc = None
    # The engine swallows every error of an action and answers False
    # (execute_action): a ballot left half started would look like a
    # ballot under way and never be voted. No transaction can take it
    # back either — the engine commits when it creates a process — so
    # whatever fails here, the start is undone by hand, then reported.
    try:
        # start a moderation process
        ballot_proc = start_ballot_proc(
            context, process_id, created)
        if ballot_proc:
            ballot_proc.execution_context.add_involved_collection(
                'electors', electors)
            context.addtoproperty('ballot_processes', ballot_proc)
            if before_start:
                before_start(ballot_proc)

            ballot_proc.initiator = initiator
            ballot_proc.subjects = subjects
            # written on the process, and granted only now: after an
            # interruption, whoever cleans up finds the process and,
            # on it, the roles to take back
            ballot_proc.granted_role = role
            ballot_proc.granted_electors = PersistentList(granted)
            for elector in granted:
                grant_roles(
                    user=elector,
                    roles=((role, context),))

            if not ballot_proc.execute_action(
                    context, request, 'start_ballot', {}):
                raise BallotNotStarted(
                    'the %s ballot could not be started' % process_id)
    except TransientError:
        raise  # a write conflict: the whole request is retried
    except Exception as error:
        discard_ballot(context, created[0] if created else None,
                       known_ballots)
        if isinstance(error, BallotNotStarted):
            raise
        log.exception('ballot: the %s ballot failed to start', process_id)
        raise BallotNotStarted(
            'the %s ballot could not be started: %r' % (process_id, error))

    return ballot_proc


def discard_ballot(context, ballot_proc, known_ballots=None):
    """Undo a ballot whose start failed or was interrupted: its
    processes, its ballots on the content, the role it gave (to the
    electors who did not hold it before)."""
    if ballot_proc is None:
        return
    runtime = dace_find_service('runtime')
    try:
        sub_process = ballot_sub_process(ballot_proc)
        if sub_process is not None:
            discard_sub_process(context, sub_process, runtime)
        if known_ballots is not None:
            # every ballot the attempt left on the content, even when
            # the sub-process never got to know it
            for ballot in list(getattr(context, 'ballots', None) or ()):
                if ballot not in known_ballots:
                    discard_ballot_box(context, ballot, runtime)
    except Exception:
        log.exception('ballot: cannot clean the sub-processes of %s',
                      getattr(ballot_proc, 'id', None))
    if getattr(ballot_proc, '__parent__', None) is not None:
        runtime.delfromproperty('processes', ballot_proc)
    if ballot_proc in (getattr(context, 'ballot_processes', None) or ()):
        context.delfromproperty('ballot_processes', ballot_proc)
    role = getattr(ballot_proc, 'granted_role', None)
    if role:
        for elector in list(
                getattr(ballot_proc, 'granted_electors', None) or ()):
            revoke_roles(user=elector, roles=((role, context),))


def discard_sub_process(context, sub_process, runtime):
    """Take a voting sub-process out, with its ballots and their
    vote processes."""
    for ballot in list(getattr(sub_process, 'ballots', None) or ()):
        discard_ballot_box(context, ballot, runtime)
    vote_processes = sub_process.execution_context.get_involved_collection(
        'vote_processes') or ()
    for process in list(vote_processes) + [sub_process]:
        if getattr(process, '__parent__', None) is not None:
            runtime.delfromproperty('processes', process)


def discard_ballot_box(context, ballot, runtime, processes=()):
    """Take a ballot off its content, with its vote processes."""
    processes = list(processes) + [
        process for process in runtime.processes
        if getattr(process, 'ballot', None) is ballot]
    for process in processes:
        if getattr(process, '__parent__', None) is not None:
            runtime.delfromproperty('processes', process)
    if ballot in (getattr(context, 'ballots', None) or ()):
        context.delfromproperty('ballots', ballot)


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
