"""M38: a harness for measuring when GAWE reads authority (docs/m38-design.md, D1 and D2).

Test-only. Nothing here is imported by `src/`. Runs go through the real HTTP API, sign-in,
orchestrator, executor and Postgres; the fixture adds a test-owned runner, barriers that hold a
run at an exact boundary, and a causal record of what happened in what order.
"""


class HarnessFault(Exception):
    """The harness itself failed (a barrier never reached, a thread that won't exit). Never a
    finding about GAWE: the plan's rule is to fix the harness and re-run."""
