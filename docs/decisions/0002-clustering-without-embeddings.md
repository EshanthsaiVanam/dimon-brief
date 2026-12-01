# ADR 0002 — Deterministic lexical clustering with LLM adjudication

**Status:** accepted (2026-07-27)

## Context

Story clustering must be testable, cheap, offline-capable, and must never merge
stories just because they share a company or person.

## Decision

Hybrid pipeline: exact dedup (content hash, canonical URL) → single-linkage
agglomerative clustering over a combined score of **60% token-frequency cosine
+ 40% capitalized-phrase entity Jaccard**, constrained to a 48-hour window.
Thresholds calibrated against the synthetic corpus (same-event ≥ 0.22;
0.15–0.22 is an ambiguous band optionally adjudicated by an LLM; below that,
always separate).

Embedding APIs were rejected for the core path: they add cost, network
dependence, and nondeterminism to something tests must pin down. The LLM
adjudicator handles exactly the cases where lexical similarity is genuinely
ambiguous.

## Consequences

- Clustering tests are exact and deterministic (input order invariant).
- Real-world phrasing diversity may under-merge occasionally; the ambiguous
  band + adjudicator is the tuning surface. If under-merging proves common in
  production, an embedding provider can be added behind the same
  `pair_similarity` interface without touching the pipeline.
