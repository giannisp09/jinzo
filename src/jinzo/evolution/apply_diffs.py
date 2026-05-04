"""Cumulative lineage application from root → parent.

Generation N is "all parent patches from root, applied cumulatively,
plus this generation's patch." There is no git branching tree; each
archive entry stores its ``model_patch.diff`` relative to its parent,
and reconstruction walks the parent chain. Rollback is ``git apply -R``
of patches from current → target generation (tech-stack.md §10
"Lineage of patches, not branches").
"""
