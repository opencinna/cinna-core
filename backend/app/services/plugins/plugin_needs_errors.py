"""Why a step of the "Finish setup" checklist can't be taken."""


class PluginNeedsError(Exception):
    """``code`` and ``message`` are the API's ``detail``."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
