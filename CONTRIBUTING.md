# Contributing to Sherlock

Thank you for considering contributing to Sherlock!

## Development Setup

Sherlock uses [uv](https://docs.astral.sh/uv/) for dependency management (and optionally [mise](https://mise.jdx.dev/) for tool and task management).

1. Fork and clone the repository:
   ```bash
   git clone https://github.com/<your-username>/sherlock.git
   cd sherlock
   ```

2. Sync all extras and development dependencies:
   ```bash
   uv sync --locked --all-extras --all-groups
   ```

3. (Optional) Install pre-commit hooks:
   ```bash
   pre-commit install
   ```

## Running Checks & Tests

- **Lint and format check:**
  ```bash
  uv run ruff check src tests
  uv run ruff format --check src tests
  ```

- **Type checking:**
  ```bash
  uv run ty check src tests
  ```

- **Unit tests** (no external services required):
  ```bash
  uv run pytest -m "not integration"
  ```

- **Integration tests** (requires Docker):
  ```bash
  docker compose up -d --wait
  KUBECONFIG=$PWD/kubeconfig.yaml uv run pytest
  docker compose down
  ```

- **Documentation build:**
  ```bash
  uv run mkdocs build --strict
  # Or preview locally:
  uv run mkdocs serve
  ```

## Pull Request Guidelines

- Keep pull requests focused on a single concern with clear, descriptive commit messages.
- Include unit tests (and integration tests where applicable) for bug fixes and new features.
- Ensure `ruff`, `ty`, `pytest`, and `mkdocs build --strict` pass before requesting review.
- Update `CHANGELOG.md` when introducing user-facing changes.
