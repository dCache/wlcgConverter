# Contributing

Issues and pull requests are welcome.

## Running the tests

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt pytest flake8
venv/bin/python -m pytest tests/
venv/bin/flake8 --max-line-length 120 wlcgConverterPackage tests
```

The tests run offline: they need no Kafka, broker or network. CI runs the same commands on Python 3.10, 3.12 and 3.14.

## Changes

- Tests build billing records by hand (`tests/conftest.py`). Do not put real billing records in tests or issues: they contain user names, DNs and IP addresses.
- A change to the record (`wlcg/schema.py`) updates [docs/RECORD.md](docs/RECORD.md) in the same commit.
- A change that admins notice gets a line in [CHANGELOG.md](CHANGELOG.md).
- Dependencies are pinned exactly in `requirements.txt`.
- Keep commits small, one change each.

Security problems: see [SECURITY.md](SECURITY.md).
