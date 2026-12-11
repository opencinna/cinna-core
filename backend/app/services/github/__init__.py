"""A user's GitHub account: sign-in, token refresh, coverage, repositories.

No function here holds a database connection over a call to GitHub: each opens
its own short sessions and takes ids, never a caller's session, except where its
docstring says it is database only. A caller commits (or closes) its own session
before awaiting one that calls GitHub.
"""
