"""AI assistance layer (Claude): summaries, hypotheses, critique, reports.

Sits on top of the engines. No engine imports this package (enforced by
tests/architecture). AI outputs are persisted as reviewable records and never place orders,
approve strategies or bypass risk checks.
"""
