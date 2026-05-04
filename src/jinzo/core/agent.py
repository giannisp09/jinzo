"""Main agent loop (~200 LOC target).

A "dumb loop" per Anthropic's framing: assemble prompt → call model →
parse output → execute tool calls in sandbox → append observations →
repeat until a stop condition fires. Hook lifecycle (``PreToolUse``,
``PostToolUse``, ``Stop``, ``SessionStart``, ``SessionEnd``,
``UserPromptSubmit``) is named after Claude Agent SDK conventions for
durability across vendors (tech-stack.md §3).
"""
