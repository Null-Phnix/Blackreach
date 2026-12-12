# Contributing to Blackreach

Thank you for your interest in contributing to Blackreach! This document explains how to get started, how to run the tests, and how to submit changes.

---

## Setting Up the Development Environment

1. **Clone the repository**

   ```bash
   git clone https://github.com/Null-Phnix/Blackreach
   cd Blackreach
   ```

2. **Install in editable mode with dev dependencies**

   ```bash
   pip install -e ".[dev,server]"
   ```

3. **Install the Playwright browser**

   ```bash
   playwright install chromium
   ```

4. **Verify the installation**

   ```bash
   blackreach --version
   python -m pytest tests/ -q --require-chromium
   ```

---

## Running Tests

Run the complete suite with a real Chromium browser. This is the required
browser check for a release or a change to either adapter.

```bash
python -m pytest tests/ --require-chromium -q
```

For a host without the Chromium executable, run the portable checks and
inspect the missing prerequisites. Tests that launch Chromium use the
`chromium_runtime` fixture directly or through `browser`. Keep browser-free
checks independent of that fixture. See [setup](docs/START_HERE.md).

```bash
python -m pytest tests/ -q -rs
```

To collect coverage, add `--cov=blackreach --cov-report=term-missing`.

Run a single test file:

```bash
pytest tests/test_browser.py -v
```

---

## Code Style

Blackreach uses **black** for formatting and **ruff** for linting.

Format code:

```bash
black blackreach/ tests/
```

Lint code:

```bash
ruff check blackreach/ tests/
```

Both tools are included in the `[dev]` extras and are checked in CI. Please run them before submitting a PR.

---

## Submitting a Pull Request

1. Fork the repository and create a branch from `main`.
2. Make your changes. Write or update tests for any code you add or modify.
3. Ensure all tests pass: `pytest tests/ -q --tb=short`.
4. Ensure code is formatted: `black blackreach/ tests/` and `ruff check blackreach/`.
5. Open a pull request against `main` and fill out the PR template.

Keep pull requests focused on a single concern. If you have multiple unrelated improvements, open separate PRs.

---

## Reporting Bugs

Please use the [GitHub Issues](https://github.com/Null-Phnix/Blackreach/issues) tracker. Before opening a new issue, search to see if it has already been reported.

When filing a bug report, use the **Bug Report** issue template and include:

- A clear description of what went wrong
- Steps to reproduce
- Expected vs actual behavior
- Your OS, Python version, and LLM provider
- Any relevant log output (use `blackreach run --verbose` to capture logs)

---

## Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](https://www.contributor-covenant.org/version/2/1/code_of_conduct/). By participating, you agree to uphold this standard. Please report unacceptable behavior to the project maintainers via GitHub Issues.
