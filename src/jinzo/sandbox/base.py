"""``Sandbox`` protocol — pluggable backend interface.

The harness depends only on this protocol::

    class Sandbox(Protocol):
        backend: Literal["docker", "gvisor", "microsandbox", "e2b",
                         "firecracker", "kata", "k8s"]
        async def exec(self, cmd, env, mounts, network) -> Result: ...
        async def cleanup(self) -> None: ...

Matched to Inspect's ``sandbox`` abstraction so Jinzo trajectories can
later run *inside* Inspect tasks unchanged (tech-stack.md §11).
"""
