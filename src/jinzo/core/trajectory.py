"""Trajectory writer for the ``jinzo.trajectory.v1`` schema.

One JSON object per trajectory, written to
``~/.jinzo/runs/<run_id>/trajectory.jsonl``. The ``attrs`` block on
each step is OpenTelemetry GenAI semantic-conventions compatible. The
file holds bulk content; SQLite holds the index (tech-stack.md §8).
"""
