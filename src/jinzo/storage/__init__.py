"""Storage layer.

SQLAlchemy 2.x async + Alembic; SQLite (``aiosqlite``) for local CLI,
Postgres (``asyncpg``) for server mode. Same ORM, same migrations, two
backends. Run metadata, tool-call records, and trajectory indices live
in the SQL store; full trajectories and large artifacts are JSONL /
content-addressed files referenced by pointer (tech-stack.md §14).
"""
