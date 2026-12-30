"""Live checks against a real Discord test server (.github/workflows/integration.yml).

Kept outside tests/ on purpose: the regular `pytest` run (testpaths = ["tests"]) never collects
them, and they skip when the test bot's secrets are absent. Run them with `pytest integration`."""
