"""Shared interpretation of GitHub check rollups."""
from datetime import datetime, timezone
import re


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
                           and known(check.get('workflowName')))

def _check_time(check):
    """Order attempts by their start, even when an older attempt finishes last."""
    for field in ("createdAt", "startedAt", "completedAt"):
        value = check.get(field)
        if isinstance(value, str) and value and not value.startswith("0001-"):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
            except ValueError:
                continue
    return None


def latest_checks(rollup: list, head=None) -> list:
    """Read checks on the queried commit. gh omits row SHAs on a commit-scoped rollup."""
    groups = {}
    for check in rollup:
        if not isinstance(check, dict):
            continue
        row_head = (check.get("headSha") or check.get("head_sha") or check.get("headRefOid")
                    or (check.get("commit") or {}).get("oid"))
        if head and row_head and row_head.casefold() != head.casefold():
            continue
        if "state" in check and "status" not in check:
            key = ("status", check.get("context") or check.get("name") or "")
        else:
            suite = check.get("checkSuite") or {}
            run = suite.get("workflowRun") or {}
            workflow = check.get("workflowName") or (run.get("workflow") or {}).get("name")
            key = ("run", workflow or "", check.get("name") or "", run.get("event") or check.get("event") or "")
        groups.setdefault(key, []).append(check)

    latest = []
    for entries in groups.values():
        # gh can omit the start of a queued rerun. Preserve source order in
        # that case, and use it to break ties between equally timed entries.
        newest = entries[0]
        newest_time = _check_time(newest)
        for check in entries[1:]:
            timestamp = _check_time(check)
            if timestamp is None or newest_time is None or timestamp >= newest_time:
                newest, newest_time = check, timestamp
        latest.append(newest)
    return latest


PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
