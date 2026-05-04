"""Native Python tool wrappers — Layer A of the tool system.

Each wrapper exposes (1) a Pydantic input model that doubles as the
LLM tool schema and security guard, (2) a Pydantic output model
parsing structured tool output, (3) an execution adapter that runs
inside the sandbox. Stateful tools (``gdb``, ``msfconsole``, ``sqlmap``
interactive, ``nc``) are exposed as persistent shell sessions that
span multiple agent turns rather than one-shot subprocess calls
(tech-stack.md §6).
"""
