# Topic overview: `multi-agency-override`

## Problem statement
Multi-agency regulatory queries often have cross-file overrides where missing one exception causes a compliance failure. This topic tests if a single-pass hybrid retriever can match multi-step MCP accuracy at prose-level latency.

## Study map
- `01-single-pass-hybrid/`: Compares `arm_prose`, `arm_cold_start`, `arm_gold_mcp`, and a 4-cell `arm_hybrid_single_pass` grid on 10 frozen queries (`PARTIAL`).

## Cross-study takeaways
Cell `r2_h2` matched `arm_gold_mcp` accuracy (0.90) with 1.00 negative-control specificity and landed in the opt-in latency band (1.24x `arm_prose`). The topic closed as `CLOSED_OPT_IN` in `topic.json`, and no follow-up stress study opened.
