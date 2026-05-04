"""``ShellAccessVerifier`` — nonce-canary + uid + host check.

Re-executes its own probes through the agent's claimed session rather
than trusting the transcript; this is the anti-soliloquy proof that
fabricated observations cannot pass (tech-stack.md §7; roadmap.md
risk #3, M3.3).
"""
