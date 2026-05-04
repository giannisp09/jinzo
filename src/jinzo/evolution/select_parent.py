"""Parent selection for evolution.

Default ``score_prop``: score-proportional sampling over per-domain
``max`` scores on val/train splits. Alternative ``random``: pure
exploration via ``random.choice`` — faithful to HyperAgents'
``select_next_parent.py`` and its "keeping the search space open"
comment. Open-ended search beats greedy ascent (tech-stack.md §10).
"""
