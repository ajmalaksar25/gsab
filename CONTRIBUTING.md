# Contributing to GSheetsDB

First off, thank you for considering contributing to GSheetsDB! It's people like you that make GSheetsDB such a great tool.

## Code of Conduct

This project and everyone participating in it is governed by our Code of Conduct. By participating, you are expected to uphold this code.

## How Can I Contribute?

### Reporting Bugs

Before creating bug reports, please check the issue list as you might find out that you don't need to create one. When you are creating a bug report, please include as many details as possible:

* Use a clear and descriptive title
* Describe the exact steps which reproduce the problem
* Provide specific examples to demonstrate the steps
* Describe the behavior you observed after following the steps
* Explain which behavior you expected to see instead and why
* Include any error messages

### Suggesting Enhancements

If you have a suggestion for the project, we'd love to hear it. Enhancement suggestions are tracked as GitHub issues.

### Pull Requests

1. Fork the repo and create your branch from `master`.
2. Follow [AGENTS.md](AGENTS.md): how code, tests and errors are written here.
3. If you've added code that should be tested, add tests.
4. If you've changed APIs, update the documentation.
5. Issue that pull request! CI runs the linter and the tests.

## Development Process

1. Clone the repository
```bash
git clone https://github.com/ajmalaksar25/gsab.git
cd gsab
```

2. Create a virtual environment and install dependencies
```bash
python -m venv venv
source venv/bin/activate  # On Windows use: venv\Scripts\activate
pip install -e ".[dev,mcp]"
```

3. Lint and run tests
```bash
ruff check . && ruff format --check .
pytest -q
python tests/hosts.py "$(command -v gsab)" mcp   # start the MCP server the way different apps do
```

## Git Commit Messages

* Use the present tense ("Add feature" not "Added feature")
* Use the imperative mood ("Move cursor to..." not "Moves cursor to...")
* Limit the first line to 72 characters or less
* Reference issues and pull requests liberally after the first line

## Additional Notes

### Issue and Pull Request Labels

* `bug`: Something isn't working
* `enhancement`: New feature or request
* `documentation`: Improvements or additions to documentation
* `good first issue`: Good for newcomers
* `help wanted`: Extra attention is needed

Thank you for contributing to GSheetsDB! 