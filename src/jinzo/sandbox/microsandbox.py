"""microsandbox backend — Layer B default.

libkrun-based microVM, self-hosted by design (no SaaS dependency for
offline evolution runs). Hardware-level isolation, ~200ms startup,
Apache-2.0. Each evolution generation gets its own fresh microVM with
root-commit reset and clean between generations, exactly like
HyperAgents' ``docker_utils.cleanup_container`` (tech-stack.md §11
Layer B).
"""
