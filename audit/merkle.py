"""Merkle tree + Signed Tree Head (STH) emission.

Every N entries or D seconds, emit a Merkle root over recent entries,
signed by a separate log-operator key (not the agent key). This gives
third-party verifiability of the chain without exposing the agent's
signing key (tech-stack.md §9).
"""
