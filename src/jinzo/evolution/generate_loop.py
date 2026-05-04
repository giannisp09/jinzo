"""Main evolutionary loop — analog of HyperAgents' ``generate_loop.py``.

For each generation:

1. Spin up a fresh meta-agent sandbox (microsandbox / E2B / Docker).
2. ``git checkout`` the root commit, then apply the cumulative lineage
   of patches from root → parent.
3. Hand the sandbox to the meta-agent with the instruction template
   from :mod:`jinzo.evolution.meta_agent` and the previous
   generations' eval outputs.
4. Meta-agent emits one ``model_patch.diff``.
5. Run the three validation gates (patch produced, compilation +
   invariant check, staged eval).
6. Update the archive; cleanup.

Faithful to ``facebookresearch/HyperAgents`` mechanics (tech-stack.md
§10).
"""
