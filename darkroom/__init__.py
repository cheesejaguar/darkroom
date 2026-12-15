"""Darkroom: a small, local-first harness for agentic and compute workflows.

The controller keeps workflows, runs, tasks and attempts in SQLite, hands tasks to workers under
leases, and records every decision as an event. Workers advertise what their machine can do, run
each attempt in its own folder, stream logs back and recover from disconnects. Everything that is
specific to one domain (ML training, LLM agents) lives in plugins.
"""
__version__ = "0.1.0"
