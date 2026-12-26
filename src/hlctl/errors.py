"""Errors that are shown to a person without a traceback."""


class HlctlError(Exception):
    """Base class for expected failures."""

    exit_code = 1


class ConfigError(HlctlError):
    """The configuration is invalid."""


class SecretError(HlctlError):
    """A secret is missing or can't be stored."""


class BackendError(HlctlError):
    """The VPN backend refused a request or didn't answer."""


class NotFoundError(HlctlError):
    """The requested object doesn't exist."""


class ConflictError(HlctlError):
    """The request doesn't fit the current state."""
