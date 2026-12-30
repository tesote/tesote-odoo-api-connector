# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

tesote.com Odoo API Connector - Integration between Odoo 18.0 and tesote.com API v2.0.0 for financial data synchronization.

**Features**:
- Single API configuration (singleton pattern)
- Account and transaction synchronization
- Cursor-based incremental sync
- Rate limiting support (Standard/Premium/Enterprise tiers)
- Webhook support for real-time updates
- Multi-language support (English/Spanish)

## Finding code: ulsp

Ask the `ulsp` MCP server before a grep and read loop: `explore` for where something is and how it works, `relations` for who calls it. Before you change a symbol run `impact`, and fix the cause its callers share. Grep stays right for strings, comments and config.

## Key Components

### Error Tracking (`utils/sentry_config.py`)
- Sentry.io integration for production error monitoring
- DSN obfuscation via base64 encoding
- Module-specific error filtering (only tesote_connector errors)
- Manual capture helpers: `capture_exception()`, `capture_message()`
- See `docs/SENTRY_USAGE.md` for detailed documentation

### API Adapter (`components/adapter.py`)
- Handles all communication with tesote.com API v2
- Key method: `sync_transactions()` - Uses v2 sync endpoint for cursor-based updates
- Rate limiting: 200 requests/minute (standard tier)

### Models
- `tesote_backend.py` - Backend configuration and sync orchestration
- `tesote_account.py` - Financial accounts with sync cursor tracking
- `tesote_transaction.py` - Transactions with pending/completed status handling
- `tesote_binding.py` - Abstract base for all tesote.com models

### Components
- `binder.py` - Maps tesote.com IDs ↔ Odoo IDs
- `mapper.py` - Data transformation between formats
- `importer.py` - Handles sync response (added/modified/removed)
- `transaction_sync.py` - Reads the transactions page by page, for every path that syncs them
- `webhook_processor.py` - Processes the stored webhook events, from a scheduled action

### Webhooks
- `tesote_webhook_config.py` - Webhook configuration (singleton pattern)
- `tesote_webhook_event.py` - Webhook event records and processing
- `webhook_controller.py` - HTTP endpoint for receiving webhooks (`/tesote/webhook`)
- Real-time event processing with HMAC-SHA256 signature verification
- Supports sync triggers, account updates, transaction notifications

## Development Setup

### Initial Setup with uv

This project uses [uv](https://docs.astral.sh/uv/) for fast dependency management.

```bash
# Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install all dependencies (including dev tools)
uv sync --dev

# Activate virtual environment
source .venv/bin/activate

# Install pre-commit hooks
pre-commit install
```

### Hot Code Reloading (Docker Development)

This project enables automatic Python code reloading during development using Odoo's `--dev=all` mode with watchdog.

**How it works:**
- Docker container runs with `--dev=all` flag (configured in `docker-compose.yml`)
- `watchdog` library monitors file changes in the volume-mounted module
- Python files auto-reload on save without container restart

**What auto-reloads:**
- ✓ Python files: `components/*.py`, `models/*.py`, `controllers/*.py`
- ✓ Changes apply immediately after save

**What requires manual reload:**
- ✗ XML views/data: Run `./bin/docker-dev install` to upgrade module
- ✗ Manifest changes: Restart container with `./bin/docker-dev restart`
- ✗ New Python files: Restart container for Odoo to discover them

**Development workflow:**
```bash
# Before (without hot reload): Edit → Restart (30-60s) → Test
# After (with hot reload): Edit → Save → Test immediately
```

**Note:** Hot reload only active in development mode (--dev=all flag). Production deployments are unaffected.

### Development Tools

**Linting & Formatting**:
- `ruff` - Fast Python linter (replaces flake8, isort partially)
- `black` - Code formatter (100 char line length)
- `isort` - Import sorter with Odoo-specific sections
- `pre-commit` - Git hooks for automated checks

**Configuration**: All tools configured in `pyproject.toml`

```bash
# Run linters
uv run ruff check --fix .
uv run black .
uv run isort .

# Or use pre-commit to run all checks
uv run pre-commit run --all-files
```

## Testing

There are two suites:

- `tests/test_*.py` run with pytest and mock Odoo. Fast, but a mock accepts any field and any method.
- `tests/real_odoo/` runs in a real Odoo 18 with a database: `bin/test-odoo` (needs Docker, about two minutes). Whatever depends on Odoo itself (fields, currencies, access rights, commits, views) is tested there. A new module must be imported in `tests/__init__.py`.
- `bin/test-odoo-upgrade` installs an earlier version, fills it with `tests/upgrade/fill.py`, upgrades it and runs `tests/upgrade/check.py`.

### Running Tests

```bash
# Run all tests with Odoo mocked
uv run pytest

# Run the tests in a real Odoo 18, all or some
bin/test-odoo
bin/test-odoo :TestBalanceEntry

# Run with verbose output
uv run pytest -v

# Run specific test file
uv run pytest tests/test_adapter_simple.py -v

# Run with coverage
uv run pytest --cov=. --cov-report=term-missing

# Run tests matching a pattern
uv run pytest -k "webhook" -v
```

### Test Structure

- `tests/conftest.py` - Mocks Odoo modules and dependencies
- `tests/test_*.py` - 12 test modules covering all components
- Tests use `responses` library to mock HTTP calls
- All Odoo imports are mocked via conftest.py

**Test Categories**:
- `test_adapter*.py` - API communication (23 tests)
- `test_models.py` - Odoo model behavior (12 tests)
- `test_webhook*.py` - Webhook processing (65 tests)
- `test_sync_log.py` - Sync logging (12 tests)
- `test_phase4_security.py` - Security features (12 tests)

### Mocked Odoo Components

The `conftest.py` file mocks:
- `odoo.models.Model` - Base model class
- `odoo.fields` - All field types (Char, Integer, etc.)
- `odoo.api` - Decorators (@api.model, @api.depends)
- `odoo.exceptions.UserError` - Exception classes
- `odoo._()` - Translation function

This allows running tests in any Python environment without Odoo installation.

## tesote.com API v2 Key Points

- **Sync Endpoint**: `POST /api/v2/transactions/sync` with cursor management
- **Transaction States**: `pending` → `completed` (36 business hours aging)
- **Sync Arrays**: Process in order: removed → modified → added
- **Cursor**: Always store `next_cursor` for incremental updates
- **Rate Limits**: 200/min standard, 500/min premium, 1000/min enterprise
- **Webhooks**: Real-time notifications for `sync.updates_available`, `accounts.created/updated`, `transactions.created/updated`

## Development Guidelines

1. **No v1 code** - Only v2 API is supported
2. **Test First** - TDD approach with pytest
3. **SOLID Principles** - Single responsibility, open/closed, etc.
4. **Cursor Management** - Sync only through `TransactionSync`: it commits each page with its cursor
5. **Singleton Backend** - Only one backend configuration allowed
6. **Date Handling** - Convert ISO dates with timezone to Odoo format
7. **Webhook Security** - Always verify HMAC-SHA256 signatures and check idempotency. A public method that uses `sudo()` or starts a sync calls `check_access("write")` first
8. **Companies** - A record belongs to the company of its Tesote account, or of the settings when it has none; `security/tesote_security.xml` has a rule for every model, and a new model needs one. Imports, syncs and webhooks run as superuser, for all companies, and post in `account.company_id`. A sync log names accounts, so each company gets its own. What ties a record to Tesote (the `_connection_fields` of `tesote.binding`) is set by the sync only
9. **Money** - An amount has a currency. Read it with `amount_from_tesote` or `balance_from_tesote` (`components/mapper.py`), store it in a `Monetary` field, and convert only with `res.currency._tesote_convert`, which refuses when Odoo has no rate
10. **File Size Limit** - Keep files under 500 LOC when possible. If a file exceeds 500 lines, split into smaller modules using OOP principles. Only exceed this limit when splitting would create unnecessary complexity.

## Internationalization (i18n)

The module supports multiple languages with complete translations:

### Supported Languages
- **English** (en_US) - Default
- **Spanish** (es) - Full translation

### Translation Files
- `i18n/tesote_connector.pot` - Translation template
- `i18n/en_US.po` - English translations
- `i18n/es.po` - Spanish translations

### Key Translated Elements
- All menu items and navigation
- Button labels and actions
- Field labels and help text
- Error messages and notifications
- Status values and selections
- Search filters and groupings

### Adding New Translations
1. All user-facing strings in Python use `_()` function
2. XML view strings use `string` attribute (auto-translatable)
3. Update `.po` files when adding new strings. Odoo 18 skips an entry in another format: a text of the Python code needs the comment `#. odoo-python`, a text of a view the reference `model_terms:ir.ui.view,arch_db:`
4. Test in target language via user preferences
