# Contributing

For changes to the bot itself. Using the bots or testing Glyde? Start at the [README](README.md).

## Set up and check

Python 3.11+ in a virtual environment (`uv venv -p 3.11 .venv` works where `python3 -m venv` is
missing):

```sh
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q -m "not offline_soak"
ruff check . && ruff format --check . && mypy --strict src/glyde_mm
```

Tests use fake One API servers (`glyde_mm.testing`) and need no network or credentials.

## Rules for a change

- One behavior per PR. Show a failing regression before a fix when practical.
- Use exact Decimal amounts, round to the market step, and go through the shared
  `RiskManagedClient`; never add another signer, order coordinator or risk bypass.
- Never commit keys, tokens, account data, run logs, built packages or test output.
- Adapted algorithms need a public source revision, a compatible license and a NOTICE entry.
- Releases bump the version in `pyproject.toml` and `src/glyde_mm/__init__.py`, add a
  `CHANGELOG.md` entry, and push a matching `v<version>` tag.

## New action shapes need the Glyde order-shape contract

A bot change that sends an action shape Glyde has not seen before must first pass the Glyde Prime
order-shape contract. A new shape is a new action `type`, a new grouping, a new time-in-force, a
trigger or reduce-only combination, or a new way of batching modifies or cancels. Glyde engineers
add the shape to `SHAPES` in `services/prime/crates/prime-engine/tests/order_shape_contract.rs` in
the Glyde repository and run:

```sh
cd services/prime && cargo test --locked -p prime-engine --test order_shape_contract
```

The contract signs the shape through Glyde's engine, Hyperliquid adapter and signer, and fails if it
would stop the adapter or halt trading for everyone. On 28 Nov 2026 a batchModify that only the
signer refused did exactly that. If you can't run it, open an issue here asking for the check
before merging.
