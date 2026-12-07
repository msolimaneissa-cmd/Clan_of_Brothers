"""Compatibility import for the social subsystem.

Instantiate Social with explicit dependencies; this module owns no runtime state.
"""
from cogs.social import Social

__all__ = ["Social"]
