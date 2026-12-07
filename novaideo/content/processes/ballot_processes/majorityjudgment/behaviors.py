# -*- coding: utf8 -*-
# Copyright (c) 2014 by Ecreall under licence AGPL terms
# available on http://www.gnu.org/licenses/agpl.html

# licence: AGPL
# author: Amen Souissi

"""
This module represent all of behaviors used in the
Majority Judgment election process definition.
"""

from substanced.util import get_oid

from dace.objectofcollaboration.principal.util import get_current
from pontus.file import OBJECT_DATA

from novaideo.content.processes.ballot_processes import VoteBase


class Vote(VoteBase):

    def start(self, context, request, appstruct, **kw):
        user = get_current()
        ballot = self.process.ballot
        report = ballot.report
        # a judgment of this ballot on a candidate of this ballot:
        # anything else is not a vote, whatever view sent it
        candidates = set(get_oid(subject) for subject in report.subjects)
        judgments = report.ballottype.judgments
        vote_result = {}
        for candidate in appstruct['candidates']:
            oid = get_oid(candidate.get(OBJECT_DATA, None), None)
            judgment = candidate['judgment']
            if oid in candidates and judgment in judgments:
                vote_result[oid] = judgment

        votefactory = report.ballottype.vote_factory
        vote_instance = votefactory(vote_result)
        ballot.ballot_box.addtoproperty('votes', vote_instance)
        elector = report.get_elector(user)
        report.addtoproperty('voters', elector)
        return {'vote_uid': vote_instance.uid,
                'ballot': ballot}


#TODO behaviors
