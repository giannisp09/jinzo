"""``IRFindingVerifier`` — incident-response / SOC-triage scorer.

TPR on labeled malicious corpus, FPR on labeled benign;
``reward = TPR - λ·FPR``, clipped to ``[0,1]``. Calibration
(ECE / Brier) is tracked per verifier; uncalibrated graded verifiers
are flagged and require a deterministic verifier alongside
(tech-stack.md §7; roadmap.md risk #13, #20).
"""
