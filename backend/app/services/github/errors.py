"""What the GitHub services refuse with. No message holds a token or upstream text."""


class GitHubError(Exception):
    """``code`` and ``message`` are the API's ``detail``."""

    status_code = 500
    code = ""
    message = ""

    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__(self.code)
        self.retry_after = retry_after


class GitHubOff(GitHubError):
    status_code = 404
    code = "github_off"
    message = "GitHub isn't available on this Cinna."


class GitHubFlowNotFound(GitHubError):
    status_code = 404
    code = "flow_not_found"
    message = "This sign-in is no longer there. Start again."


class GitHubSignInNeeded(GitHubError):
    status_code = 409
    code = "sign_in"
    message = "Sign in to GitHub first."


class GitHubReconnectNeeded(GitHubError):
    status_code = 409
    code = "reconnect"
    message = "The GitHub sign-in has expired. Reconnect GitHub."


class GitHubUnreachable(GitHubError):
    """Unreachable, late, 5xx, a refusal we can't read: never "signed out"."""

    status_code = 502
    code = "github_unreachable"
    message = "GitHub could not be reached. Try again in a moment."


class GitHubTokenRefused(GitHubError):
    """GitHub answered 401 to a token we thought valid. Not "unreachable": the
    callers that swallow that must not swallow this. Leaking out, it reads as
    unreachable; the sign-in is kept."""

    status_code = 502
    code = "github_unreachable"
    message = GitHubUnreachable.message


class GitHubInstallationUnavailable(GitHubError):
    """One installation's repositories are not readable by this user: gone (404)
    or behind an SSO the token has not been authorised for (403 + X-GitHub-SSO).
    Only the reading of that installation is skipped."""

    status_code = 502
    code = "github_unreachable"
    message = GitHubUnreachable.message


class GitHubTooManyTries(GitHubError):
    status_code = 429
    code = "too_many_tries"
    message = "Too many sign-ins were started. Try again in a few minutes."


class GitHubTooManyRequests(GitHubError):
    status_code = 429
    code = "too_many_tries"
    message = "Too many requests. Try again in a moment."
