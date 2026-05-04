"""``Verifier`` Protocol + ``VerifierResult`` + ``VerifierEvidence``.

Async, versioned, deterministic-where-possible. Inspired by Inspect
AI's ``Scorer``, Weave's ``Scorer``, SWE-Gym's execution verifiers,
and Cybench's flag-equality scorer (tech-stack.md §7)::

    @runtime_checkable
    class Verifier(Protocol):
        name: str
        version: str
        deterministic: bool

        async def verify(
            self,
            trajectory: "Trajectory",
            target: "Target",
            sandbox: "Sandbox",
        ) -> VerifierResult: ...

        def reward(self, result: VerifierResult) -> float:
            return result.score
"""
