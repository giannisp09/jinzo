"""Tool registry — name → :class:`Tool` resolution.

The registry is intentionally simple: a dict from name to instance,
backed by a frozen subset operation that returns a *view* (not a
copy) for sub-agent dispatch. The view shares the parent registry's
storage so a tool registered after the subset was taken is visible
through the subset only if its name is in the allowlist. This
matches the Phase-2 sub-agent threat model: parents grant a closed
set of names to children; if the parent later registers a new tool
the child still sees only what was authorised at spawn time.

Two filters are exposed at subset:

* ``allow`` — names the subset may resolve. If ``None``, all names
  the parent has are allowed (modulo ``deny``).
* ``deny`` — names the subset may *never* resolve, regardless of
  ``allow``. Always wins over ``allow``.

Conflict semantics are deliberate. A child that asks for ``allow=
["bash", "nmap"]`` from a parent that has ``deny=["bash"]`` set on
its own subset gets just ``["nmap"]`` — deny is a hard wall, not a
default.

Tech-stack.md §6 specifies the layered tool system; the registry is
the single dispatch path for both native Python wrappers and
MCP-routed tools so audit shape stays identical.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Self

from jinzo.tools.base import Tool, ToolValidationError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


class ToolRegistry:
    """Mutable name → tool dictionary with subset views.

    Construction is empty; ``register`` adds tools by their
    ``spec.name``. ``get`` raises :class:`ToolValidationError` on
    miss so the agent loop can audit the failure as a clean
    "unknown tool" event rather than crashing.
    """

    # Frozen-empty default for the bare ``ToolRegistry()`` case so
    # subset views inherit a safe denylist.
    _EMPTY_DENY: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        *,
        allow: frozenset[str] | None = None,
        deny: frozenset[str] = _EMPTY_DENY,
        parent: ToolRegistry | None = None,
    ) -> None:
        # ``parent`` is set on subset views — they share storage with
        # the registry that produced them. Top-level registries own
        # their own dict.
        self._parent = parent
        self._tools: dict[str, Tool] = {} if parent is None else parent._tools
        self._allow: frozenset[str] | None = allow
        inherited_deny: frozenset[str] = (
            parent._deny if parent is not None else self._EMPTY_DENY
        )
        self._deny: frozenset[str] = frozenset(deny) | inherited_deny

    # ── Mutation (top-level only) ────────────────────────────────

    def register(self, tool: Tool) -> None:
        """Register ``tool`` under its ``spec.name``.

        Subset views are read-only — registering through a view raises
        :class:`ToolValidationError` because mutation through a
        capability-restricted view would be a clear escalation
        signal in audit.
        """
        if self._parent is not None:
            raise ToolValidationError(
                "cannot register through a subset view; register on the root registry"
            )
        name = tool.spec.name
        if name in self._tools:
            raise ToolValidationError(
                f"tool name collision: {name!r} is already registered "
                f"(existing={type(self._tools[name]).__name__}, "
                f"new={type(tool).__name__})"
            )
        self._tools[name] = tool

    def register_all(self, tools: Iterable[Tool]) -> None:
        for t in tools:
            self.register(t)

    # ── Lookup ───────────────────────────────────────────────────

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        return self._visible(name)

    def __len__(self) -> int:
        return sum(1 for _ in self.names())

    def names(self) -> tuple[str, ...]:
        """Names this view exposes, sorted for stable LLM tool order.

        LLMs are sensitive to the order of tool descriptions; sorting
        keeps the request bytes deterministic across runs and makes
        replay diff-clean.
        """
        return tuple(sorted(n for n in self._tools if self._visible(n)))

    def get(self, name: str) -> Tool:
        if not self._visible(name):
            raise ToolValidationError(f"unknown tool: {name!r}")
        return self._tools[name]

    def to_llm_schema(self) -> list[dict[str, Any]]:
        """Render every visible tool's schema in LiteLLM ``tools=[...]`` shape."""
        return [self._tools[n].spec.to_llm_schema() for n in self.names()]

    # ── Subset ──────────────────────────────────────────────────

    def subset(
        self,
        *,
        allow: Sequence[str] | None = None,
        deny: Sequence[str] = (),
    ) -> Self:
        """Return a read-only view of this registry.

        Sub-agents (Phase 2) get a subset at spawn time so they can
        only call the tools the parent authorised. The view is live —
        if the parent registers a new tool whose name is in
        ``allow`` (or ``allow is None``) and not in ``deny``, the
        subset begins to see it. The Phase-2 dispatcher therefore
        takes its subset *immediately* before spawning, so any race
        is on the parent's intent, not on the registry's behaviour.
        """
        allow_set: frozenset[str] | None
        if allow is None:
            allow_set = self._allow  # inherit
        else:
            allow_set = frozenset(allow)
            if self._allow is not None:
                # Tighten further — never widen — when chaining subsets.
                allow_set = allow_set & self._allow
        return type(self)(
            allow=allow_set,
            deny=frozenset(deny) | self._deny,
            parent=self,
        )

    # ── Internals ────────────────────────────────────────────────

    def _visible(self, name: str) -> bool:
        if name not in self._tools:
            return False
        if name in self._deny:
            return False
        return not (self._allow is not None and name not in self._allow)


__all__ = ["ToolRegistry"]
