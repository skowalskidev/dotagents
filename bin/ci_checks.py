"""Shared interpretation of GitHub check rollups."""
from datetime import datetime, timezone
import re


def workflow_name(check):
    run = (check.get("checkSuite") or {}).get("workflowRun") or {}
    return check.get("workflowName") or (run.get("workflow") or {}).get("name") or ""


def metadata_only(check: dict) -> bool:
    """Recognize explicit PR-description checks, not code tests that happen to mention metadata."""
    def label(value):
        return re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).strip()
    def known(value):
        value = label(value)
        value = re.sub(r'^(?:check|validate|verify|lint) ', '', value)
        value = re.sub(r' (?:check|checks|validation|lint)$', '', value)
        return bool(re.fullmatch(r'(?:pr|pull request) (?:metadata|title|body|description)', value))
    name = check.get('name') or check.get('context') or ''
    return known(name) or (label(name) in {'check', 'validate', 'verify', 'lint'}
                           and known(workflow_name(check)))


def check_time(check):
    """Order attempts by their start, even when an older attempt finishes last."""
    for field in ("createdAt", "startedAt", "completedAt"):
        value = check.get(field)
        if isinstance(value, str) and value and not value.startswith("0001-"):
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    return stamp.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                continue
    return None


def latest_checks(rollup: list, head=None) -> list:
    """Read checks on the queried commit. gh omits row SHAs on a commit-scoped rollup."""
    latest = {}
    for position, check in enumerate(rollup):
        if not isinstance(check, dict):
            continue
        row_head = (check.get("headSha") or check.get("head_sha") or check.get("headRefOid")
                    or (check.get("commit") or {}).get("oid"))
        if head and row_head and row_head.casefold() != head.casefold():
            continue
        if "state" in check and "status" not in check:
            key = ("status", check.get("context") or check.get("name") or "")
            pending = check.get("state") in ("PENDING", "EXPECTED")
        else:
            suite = check.get("checkSuite") or {}
            run = suite.get("workflowRun") or {}
            app = (suite.get("app") or {}).get("id")
            key = ("run", app, workflow_name(check), check.get("name") or "", run.get("event") or check.get("event") or "")
            pending = check.get("status") not in (None, "COMPLETED")
        stamp = check_time(check)
        # With no start time an unfinished attempt could supersede every dated
        # attempt. Compare dated attempts by time, keeping ties pending.
        rank = (pending and stamp is None, stamp is not None, stamp, pending, position)
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, check)
    return [check for _, check in latest.values()]


PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
