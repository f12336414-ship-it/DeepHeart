"""A public GitHub query makes one attempt and explains only limits evidenced by the response."""
import json
import urllib.error
from email.message import Message
from io import BytesIO
from unittest.mock import patch

import pytest

from deepheart.capabilities.connections import GitHubConnector, IssueLookupError, IssueQuery


@pytest.mark.parametrize(("status", "headers", "message", "expected"), [
    (403, {"Retry-After": "37"}, "", "37 秒"),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2000000042"}, "", "42 秒"),
    (429, {}, "", "限流"),
    (403, {}, "You have exceeded a secondary rate limit.", "限流"),
    (403, {"X-RateLimit-Remaining": "5"}, "Resource not accessible by integration", "拒绝"),
])
def test_github_search_reports_provider_evidence_without_retry(status, headers, message, expected):
    response_headers = Message()
    for name, value in headers.items():
        response_headers[name] = value
    # Provider content can contain arbitrary text and must stay out of the user-facing reply.
    payload = BytesIO(json.dumps({"message": message + " private-marker"}).encode())
    failure = urllib.error.HTTPError("https://api.github.com/search/issues", status, "denied", response_headers, payload)
    connector = GitHubConnector()
    with (patch("deepheart.capabilities.connections._get", side_effect=failure) as call,
          patch("time.time", return_value=2000000000),
          pytest.raises(IssueLookupError) as result):
        connector.list_issues(connector.discover("github.com"), "", "", IssueQuery(repository="python/cpython"))
    assert expected in str(result.value) and str(status) in str(result.value)
    assert "private-marker" not in str(result.value)
    call.assert_called_once()
