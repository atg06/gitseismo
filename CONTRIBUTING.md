# Contributing

Thanks for helping. A few ground rules keep gitseismo simple and trustworthy.

## Principles

1. **Zero runtime dependencies.** Standard library only, Python 3.9+.
2. **Every number is explainable.** If you add a metric, document its formula in `docs/METRICS.md`.
3. **Never block people by accident.** Hooks fail open. Only `check --fail` and the Stop hook may stop someone, and only at `fail_confidence`.
4. **Local only.** No network calls, ever.
5. **Idempotent writes.** Installers and `context --write` give the same result whether they run once or five times. Files are written atomically.

## Development

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
cd tests && python -m unittest -v
```

Try your change on the demo repository and on a real project:

```bash
python scripts/make_demo_repo.py /tmp/acme-shop
gitseismo -C /tmp/acme-shop report --open
```

## Pull requests

- Add or update tests in `tests/` for every behaviour change.
- Keep the report a single self-contained file: no CDN links, no external fonts.
- Update `CHANGELOG.md` under an "Unreleased" heading.

## Reporting bugs

Please include the command you ran, the output, your OS and Python version, and if possible a small repository or a `gitseismo report --json` excerpt that shows the problem. Remove anything private first.
