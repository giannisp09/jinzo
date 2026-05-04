"""Sandbox abstractions and backends.

Three layers, three threat models (tech-stack.md §11):

* Layer A — tool-execution sandbox (Docker + Kali default; gVisor /
  nsjail opt-in).
* Layer B — meta-agent sandbox for self-modifying code (microsandbox
  default; e2b / Docker / Kata alternatives).
* Layer C — harness-process sandbox (mitigations only in v1; Kata or
  microsandbox in server mode).

The harness depends only on the :class:`Sandbox` ``Protocol``;
backends are pluggable.
"""
