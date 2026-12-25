import subprocess
from unittest.mock import MagicMock, patch

import pytest

from core import git_review_coordinator as grc

VARIABLES = ("GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN")


@pytest.fixture(autouse=True)
def no_token_in_env(monkeypatch: pytest.MonkeyPatch):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)


def sent_authorization(coordinator: grc.GitReviewCoordinator) -> str:
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    response.read.return_value = b"{}"
    with patch.object(grc.urllib.request, "urlopen", return_value=response) as urlopen:
        coordinator._request_sync("/user")
    return urlopen.call_args.args[0].get_header("Authorization")


def test_without_a_variable_the_gh_login_is_used_and_renewed():
    coordinator = grc.GitReviewCoordinator()
    with patch.object(grc, "token_from_gh", side_effect=["first", "renewed"]):
        assert sent_authorization(coordinator) == "Bearer first"
        assert sent_authorization(coordinator) == "Bearer renewed"


def test_a_variable_wins_over_the_gh_login(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_TOKEN", "from-env")
    with patch.object(grc, "token_from_gh") as gh:
        assert sent_authorization(grc.GitReviewCoordinator()) == "Bearer from-env"
    gh.assert_not_called()


def test_no_login_at_all_says_how_to_log_in():
    with (
        patch.object(grc, "token_from_gh", return_value=None),
        pytest.raises(ValueError, match="gh auth login"),
    ):
        grc.GitReviewCoordinator()._request_sync("/user")


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ({"return_value": subprocess.CompletedProcess([], 0, "abc\n", "")}, "abc"),
        ({"return_value": subprocess.CompletedProcess([], 1, "", "not logged in")}, None),
        ({"side_effect": subprocess.TimeoutExpired("gh", 10)}, None),
    ],
)
def test_token_from_gh(outcome: dict, expected: str | None):
    with (
        patch.object(grc.shutil, "which", return_value="/bin/gh"),
        patch.object(grc.subprocess, "run", **outcome),
    ):
        assert grc.token_from_gh() == expected


def test_token_from_gh_without_gh_installed():
    with patch.object(grc.shutil, "which", return_value=None):
        assert grc.token_from_gh() is None
