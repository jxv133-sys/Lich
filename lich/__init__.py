"""Lich: runs a coding agent on a local model and keeps it honest.

The agent does the work. Lich does what a human babysitter does: feeds one
milestone at a time, verifies "done" with a real command, answers "should I
continue?", restarts a milestone in a fresh conversation when the agent gets
lost, and works things out itself when nobody answers.
"""

__version__ = "0.2.0"
