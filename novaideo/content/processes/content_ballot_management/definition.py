# Copyright (c) 2014 by Ecreall under licence AGPL terms
# avalaible on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Amen Souissi
import datetime
from persistent.list import PersistentList
from pyramid.threadlocal import get_current_request

from dace.processdefinition.processdef import ProcessDefinition
from dace.processdefinition.activitydef import (
    SubProcessDefinition as OriginSubProcessDefinition)
from dace.processdefinition.transitiondef import TransitionDefinition
from dace.processdefinition.eventdef import (
    StartEventDefinition,
    EndEventDefinition)
from dace.processinstance.activity import (
    SubProcess as OriginSubProcess)
from dace.util import getSite, find_service
from pontus.core import VisualisableElement

from .behaviors import (
    StartBallot,
)
from novaideo import _
from novaideo.content.processes.ballot_processes import close_votes
from novaideo.content.ballot import Ballot, DEFAULT_BALLOT_GROUP
from . import (
    get_ballot_data_by_type, discard_ballot_box, discard_sub_process)


class SubProcess(OriginSubProcess):

    def __init__(self, definition):
        super(SubProcess, self).__init__(definition)

    def _start_subprocess(self, action):
        """The engine's own, with two differences. The sub-process
        is tied to its action BEFORE the runtime knows it: the engine
        commits while the ballot is built, and what an interruption
        leaves must be findable from the ballot process. And a
        failure takes back what was created."""
        def_container = find_service('process_definition_container')
        pd = def_container.get_definition(getattr(
            self.definition.sub_process_definition, 'id',
            self.definition.sub_process_definition))
        proc = pd()
        proc.__name__ = proc.id
        proc.attachedTo = action
        action.sub_process = proc
        runtime = find_service('runtime')
        runtime.addtoproperty('processes', proc)
        try:
            proc.defineGraph(pd)
            self.definition._init_subprocess(self.process, proc)
            proc.execute()
        except Exception:
            action.sub_process = None
            content = self.process.execution_context.involved_entity(
                'content')
            discard_sub_process(content, proc, runtime)
            raise
        self.sub_processes.append(proc)
        return proc

    def stop(self):
        request = get_current_request()
        for process in self.sub_processes:
            exec_ctx = process.execution_context
            vote_processes = exec_ctx.get_involved_collection('vote_processes')
            vote_processes = [process for process in vote_processes
                              if not process._finished]
            if vote_processes:
                close_votes(None, request, vote_processes)

            ballots = getattr(process, 'ballots', [])
            for ballot in ballots:
                ballot.finish_ballot()

        super(SubProcess, self).stop()


class SubProcessDefinition(OriginSubProcessDefinition):
    """Run the voting process for the moderation of contents"""

    factory = SubProcess

    def _init_subprocess(self, process, subprocess):
        root = getSite()
        initiator = getattr(process, 'initiator', None)
        ballot_subjects = getattr(process, 'subjects', [])
        pvd = getattr(root, 'period_validity_decision', 3)
        pvd = datetime.timedelta(days=pvd)
        duration = datetime.timedelta(
            days=getattr(root, 'duration_moderation_vote', 7))
        execution_context = process.execution_context
        content = execution_context.involved_entity(
            'content')
        electors = execution_context.get_involved_collection(
            'electors')
        # A failure half way must leave nothing behind: the ballot is
        # hung on the content before the sub-process knows it, and the
        # engine only reports that the action failed.
        ballot = None
        processes = []
        try:
            subjects = [content]
            ballot_data = get_ballot_data_by_type(content, process.id)
            ballot = Ballot('Referendum', electors, subjects, duration,
                            true_val=ballot_data.get(
                                'true_value'),
                            false_val=ballot_data.get(
                                'false_value'),
                            group=ballot_data.get(
                                'group', DEFAULT_BALLOT_GROUP),
                            period_validity=pvd)
            if initiator:
                ballot.setproperty('initiator', initiator)

            if ballot_subjects:
                ballot.setproperty('subjects', ballot_subjects)

            # known to the sub-process before anything is committed
            subprocess.ballots = PersistentList([ballot])
            content.addtoproperty('ballots', ballot)
            report = ballot.report
            report.secret_ballot = ballot_data.get('secret_ballot', True)
            report.description = ballot_data.get(
                'ballot_description', '')
            report.description_template = ballot_data.get(
                'ballot_description_template', None)
            title = ballot_data.get('ballot_title')
            if hasattr(title, '__call__'):
                title = title(process, content)

            ballot.title = title
            proc_id = 'content_vote_' + process.id
            processes = ballot.run_ballot() or []
            subprocess.execution_context.add_involved_collection(
                'vote_processes', processes)
            subprocess.duration = duration
        except Exception:
            runtime = find_service('runtime')
            if ballot is not None:
                discard_ballot_box(content, ballot, runtime, processes)
            subprocess.ballots = PersistentList()
            if getattr(subprocess, '__parent__', None) is not None:
                runtime.delfromproperty('processes', subprocess)
            raise


class ContentBallot(ProcessDefinition, VisualisableElement):
    isControlled = True
    isVolatile = True
    ballot_action = StartBallot

    def __init__(self, **kwargs):
        super(ContentBallot, self).__init__(**kwargs)
        self.title = _('Content ballot')
        self.description = _('Content ballot')

    def _init_definition(self):
        self.defineNodes(
                start = StartEventDefinition(),
                start_ballot = SubProcessDefinition(pd='ballotprocess', contexts=[self.ballot_action],
                                       description=_("Start the ballot"),
                                       title=_("Start the ballot"),
                                       groups=[]),
                end = EndEventDefinition(),
        )
        self.defineTransitions(
                TransitionDefinition('start', 'start_ballot'),
                TransitionDefinition('start_ballot', 'end'),
        )
