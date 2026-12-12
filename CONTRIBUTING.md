# Contributing to Xior Housing Bot

Contributions, bug reports, and documentation improvements are welcome!

## Development Setup

1. Clone the repository and create a virtual environment (Python 3.11+):
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -e ".[dev,gui]"
   ```

2. Run the linter and offline test suite:
   ```bash
   ruff check .
   pytest
   ```

## Guidelines

- **Keep tests offline by default**: All unit and integration tests run without contacting Xior or Telegram. Tests that touch live sites must be marked `@pytest.mark.live` (skipped by default).
- **Never commit secrets**: Do not commit real Telegram tokens, chat IDs, Xior accounts, or debug snapshots. Use obvious placeholders such as `123456789:replace-me`.
- **Respect Xior's servers**: Keep the minimum check interval at 120 seconds or higher and never attempt to bypass or solve CAPTCHA / anti-bot challenges.
- **License**: All contributions are licensed under **GPL-3.0-or-later** (see [LICENSE](LICENSE)).

## Pull Requests

- Keep changes focused and well-tested.
- Ensure `ruff check .` and `pytest` pass cleanly before opening a PR.
- Update `README.md` or `docs/GUIDE.md` if you add or change CLI commands, config keys, or user-facing behavior.

## Release Builds

Release builds install only the exact, hash-checked versions in `requirements-release.txt`. Refresh that file after changing dependencies, or to pick up security updates:

```bash
echo "setuptools>=77" | uv pip compile pyproject.toml - --extra dev --extra gui --universal \
  --python-version 3.13 --generate-hashes --no-annotate \
  --custom-compile-command "uv pip compile, see CONTRIBUTING.md" -o requirements-release.txt
```
