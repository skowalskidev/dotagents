"""Shared interpretation of GitHub check rollups."""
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

def _check_time(c: dict) -> str:
    """completedAt, else startedAt, as an ISO string; "" when neither is set (gh reports an unset
    time as 0001-01-01)."""
    for field in ("completedAt", "startedAt"):
        t = str(c.get(field) or "")
        if t and not t.startswith("0001-"):
            return t
    return ""


def latest_checks(rollup: list) -> list:
    """The newest entry per check identity (a CheckRun's workflowName + name, a StatusContext's
    context), by completedAt, else startedAt, else list order. Branch protection reads only the
    latest run per check, so a superseded run never decides readiness. A pending entry always ranks
    newest: an unfinished run has not been superseded, and a queued rerun may carry no time yet."""
    latest: dict = {}
    for i, c in enumerate(c for c in rollup if isinstance(c, dict)):
        if "state" in c and "status" not in c:
            key = ("status", c.get("context") or c.get("name") or "")
            pending = c.get("state") in ("PENDING", "EXPECTED")
        else:
            key = ("run", c.get("workflowName") or "", c.get("name") or "")
            pending = c.get("status") != "COMPLETED"
        rank = (pending, _check_time(c), i)
        if key not in latest or rank >= latest[key][0]:
            latest[key] = (rank, c)
    return [c for _, c in latest.values()]


PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
