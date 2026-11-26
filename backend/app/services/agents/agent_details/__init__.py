"""Agent Details: the readable capabilities page of every agent.

- ``custom_file`` — the reserved ``docs/AGENT_DETAILS.*`` rules (pure)
- ``cadence`` / ``generator`` — the generated markdown summary (pure)
- ``service`` — the catalog, desktop-commit and live data paths
- ``cache`` — the live env cache of the custom file

Kept import-free so ``custom_file`` can be imported from low-level modules
(``GitRepoStorage``) without pulling in the service layer.
"""
