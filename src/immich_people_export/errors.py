"""Exceptions shown to the user as a plain message, without a traceback."""


class ToolError(Exception):
    """Something the user can act on. Stops the run."""


class ItemError(Exception):
    """One file could not be exported. The run goes on with the next one."""
