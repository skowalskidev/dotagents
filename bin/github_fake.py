"""For tests: one open pull request as the queue's own reader hands it over (pr_status.authored_check_rollups). A row written by hand had fields the
reader never gives, so the tests passed while the queue saw nothing (31 Dec 2026)."""
from unittest.mock import Mock

import pr_status

ARMED = {"autoMergeRequest": {"enabledAt": "2026-12-23T01:00:00Z"}}
QUEUED = {"mergeQueueEntry": {"id": "entry"}}


def row(number=42, conclusion="SUCCESS", **facts):
    """What GitHub answers is made up here, the row is made by the reader."""
    head = facts.pop("headRefOid", "a" * 40)
    checks = {"totalCount": 1, "nodes": [{"id": "check", "name": "test", "status": "COMPLETED", "conclusion": conclusion}]}
    node = {"number": number, "title": "change", "body": "", "url": f"https://github.com/o/r/pull/{number}", "state": "OPEN", "isDraft": False,
            "createdAt": "2026-12-23T00:00:00Z", "headRefName": "change", "headRefOid": head, "mergeStateStatus": "CLEAN", "author": {"login": "o"},
            "mergeQueueEntry": None, "autoMergeRequest": None, "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"state": conclusion, "contexts": checks}}}]}, **facts}
    route = Mock(login="o")
    route.graphql.return_value = [{"data": {"viewer": {"login": "o"}, "search": {"issueCount": 1, "nodes": [node]}}}]
    return pr_status.authored_check_rollups(route, "o/r")[0]
