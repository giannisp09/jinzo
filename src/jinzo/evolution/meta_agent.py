"""Meta-agent — analog of HyperAgents' 18-line ``meta_agent.py``.

Instruction template::

    "Modify any part of the codebase at /jinzo, except verifiers/
    and audit/. Improve task-agent performance on the provided eval
    results."

Tools available inside the Layer B sandbox: ``bash``, ``read_file``,
``write_file``, ``edit_file``, ``git``, ``python`` — the same six
tools HyperAgents grants under ``tools_available='all'``, ours
sandbox-isolated (tech-stack.md §10; roadmap.md Phase 5.1).
"""
