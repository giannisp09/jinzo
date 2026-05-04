"""gVisor sandbox backend — Layer A opt-in.

Application-kernel isolation via ``--runtime=runsc``. Use for tasks
where target traffic is highly suspect (untrusted networks,
supply-chain pentests). ~10% perf overhead, ~100ms startup, no
hardware-virt requirement (tech-stack.md §11 Layer A).
"""
