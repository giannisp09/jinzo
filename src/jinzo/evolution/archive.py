"""Evolution archive — JSONL store at ``outputs/evolve_<run_id>/archive.jsonl``.

Each entry: ``(genid, parent_genid, patch_files, scores, valid_parent,
can_select_next_parent, metadata)``. Generation 0 is the initial node
(current ``main`` HEAD). Append-only; SHA-256 of every patch file plus
every metadata entry is committed to the audit chain so the archive
can be rebuilt from audit + content-addressed blobs after corruption
(tech-stack.md §10; roadmap.md risk #16).
"""
