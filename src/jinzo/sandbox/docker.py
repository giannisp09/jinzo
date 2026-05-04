"""Docker sandbox backend — Layer A default.

Docker + Kali, sibling-container pattern. Cap-drop ALL with selective
adds (e.g. ``NET_RAW`` for nmap raw sockets); read-only rootfs + tmpfs
``/tmp``; cgroup limits; ``--security-opt=no-new-privileges``;
isolated bridge network with iptables egress allowlist scoped to the
engagement; egress enforced by an ``egress-proxy`` sidecar
(tech-stack.md §11 Layer A).
"""
