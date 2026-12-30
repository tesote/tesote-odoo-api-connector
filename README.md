# tesote.com Odoo API Connector

Odoo 18.0 connector for **tesote.com API v2.0.0** - Real-time financial data synchronization.

## Recent Updates

**18.0.1.2.0 - please update, above all if your Odoo has several companies**

**Before the update, if your Odoo has several companies**, look at the company of the settings: *API Settings* → *Technical* → *Company*, in developer mode. From this version on only the people of that company see the settings. If the company is archived, nobody does: choose an active one there first, and a *Suspense Account* that belongs to it. If you have updated already, unarchive the company, change the settings and archive it again.

Then update the module (Apps → Tesote Connector → Upgrade). With one company nothing changes on your screens, and there is nothing to do.

- **Each company sees only its own.** A Tesote account now has a company. The account, its transactions, its sync logs and its webhook events are for the people of that company, and the API and webhook settings for those of the company they belong to. People with several companies see the ones they choose in the company selector.
- **An entry is posted in the company of its account.** The imports, the scheduled actions and the webhooks still serve every company, whoever starts them. A run writes one sync log for each company, about its own accounts.
- **The hourly webhook figures count an event once** (the model `tesote.webhook.monitor`, which no screen shows), and an event that succeeds later is no longer counted as failed. The update does not correct the figures of earlier hours. Those on *Webhook Settings* were right.
- **A balance counts once when an account changes its company.** While the entries of its earlier company are not reversed, no new one is posted, and the sync log says so.
- **The connection of an account to Tesote is set by the sync only**, and an account is kept once, whatever the case of the letters in its Tesote ID.
- **What a sync has to tell you stays in the sync log**, also when Odoo stops in the middle of it.

After the update, if your Odoo has several companies:

1. **Check the company of the settings**: *API Settings* → *Technical* → *Company*, in developer mode. Only its accounting managers open the settings from now on. The *Suspense Account* must belong to the new company too, or Odoo refuses the change. When you change it, **the accounts that are still in the earlier company go along**, with their transactions, sync logs and webhook events. Only an account linked to an Odoo account that the new company cannot use stays. So do this before step 2.
2. **Give each account its company.** The update takes it from the linked Odoo account. An account that is not linked, or whose Odoo account does not tell, is in the company of *API Settings*, and until you change it only that company sees it. An accounting manager selects all the companies in the company selector, opens *Account Mapping*, removes the filter *Not Mapped* and corrects the column *Company*. Do the same for the accounts that Tesote adds later.
3. **Reverse the balance entries of every account that changed its company** in step 1 or 2. They stay in the earlier company, and with new ones the balance would count twice, so none is posted until you do this. In the earlier company, open the journal *Tesote Adjustments* (`TSADJ`), search the reference `TESOTE-BAL-` with the account's Tesote ID, reverse all its entries and post the reversals. Then press *Import Accounts*. The sync log of the new company names the accounts that wait for this.
4. **Share the suspense account** with every company that needs balance entries: add the company to that Odoo account. Without it no entry is posted there, and the company's sync log says so.
5. The sync logs of whole runs from before the update cover all companies, and stay in the company of the settings.

**18.0.1.1.0 - please update**

Fixes to the balance entries, the transaction sync, the access rights and the webhooks. Update the module (Apps → Tesote Connector → Upgrade), then go through the list.

- **Balance entries are posted in the right currency.** The balance is compared in the account's own currency, and a difference is posted at Odoo's rate of the day. Without a rate nothing is posted, also when it is the company's currency that has none yet.
- **A difference is posted once, whoever starts the import.** Two imports at the same time no longer post it twice, the entries of all branches count, and the entry has the date where you are. Two Tesote accounts linked to the same Odoo account get no entry: link each one to its own.
- **Amounts have the decimals of their currency**, two or not. The amounts of transactions in currencies whose smallest unit is not a hundredth (CLP, PYG, JPY, KWD and others) were read wrong. The update corrects the stored ones.
- **A balance that Tesote did not send is not a balance of 0.** Tesote sends balances only when the workspace turns them on. Until then the account shows none ("Balance Received" is off) and no entry is posted. The sync log of the import lists every mapped account that got no entry, and why.
- **The transaction sync reads every page**, saves its position with each one, and continues there after a failure or when its time is up. A first page that cannot be stored is kept for the next sync. The sync log has the status "Warning" and names the accounts when a sync was not complete.
- **The connection is for accounting managers** (Accounting → Administrator). Other users no longer see *API Settings*, the API token, the webhook secret, or the buttons *Import Transactions* and *Sync*, and cannot start a sync, retry a webhook or change a sync log. They read accounts, transactions and sync logs as before.
- **Webhooks work.** Odoo accepts what Tesote sends, reads the account from the API as the import does, and tries a failed event again by itself: after 5 minutes, 1 hour and 6 hours ("Max Retry Attempts" in the webhook settings). They are processed by the scheduled action *Tesote: Process Webhook Events*. A webhook that Odoo refuses, for example because the secret is wrong, now gets an HTTP error, so Tesote shows it as failed and not as delivered. The clock of your server must be right: a webhook more than 5 minutes away from it is refused.
- **The Spanish texts appear.** Odoo 18 skipped most of the translation, because of its format.
- Updating the module no longer switches the automatic sync off. If an earlier update did (*API Settings* says it is on and the sync logs show none), switch it off, save, and switch it on again.

After the update:

1. **Check the balance entries that were posted before.** They are in the journal *Tesote Adjustments* (`TSADJ`), with the reference `TESOTE-BAL-` and the account's Tesote ID. Two kinds are wrong: on an account with a currency of its own, a line whose amount in currency is the same number as its debit or credit; and an entry that brought an account to 0 although it has money. The update does not change them. Reverse the wrong ones first, then press *Import Accounts*: it posts what is missing from the right balance.
2. **Create a new API token in Tesote** and paste it in *API Settings*, because it was visible to more people than it should. If you use the accounting API of this module, change the webhook secret too.
3. **If you use webhooks**, paste the secret key that Tesote shows for the webhook in *Webhook Settings*. Tesote creates it; it cannot be typed there.

**Latest Fixes (January 2025)**:
- Fixed account balance field mapping - now correctly reads `balance_cents`/`available_balance_cents` from API and converts to dollars
- Updated to use RESTful nested sync endpoint: `POST /api/v2/accounts/{id}/transactions/sync` (recommended structure)
- Added `balance_data_current_as_of` timestamp field for balance data tracking
- All 112 tests passing with full API v2.0.0 specification compliance

## Features

- **RESTful Transaction Sync**: Real-time transaction synchronization using v2 nested endpoint `/accounts/{id}/transactions/sync`
- **Accurate Balance Tracking**: Proper conversion from cents to dollars with timestamp tracking
- **Cursor-Based Sync**: Efficient incremental updates with cursor management
- **Transaction Lifecycle**: Handles pending → completed state transitions (36 business hours)
- **Real-time Webhooks**: Secure HMAC-SHA256 verified webhook processing with event subscriptions
- **Multi-Company**: One connection for all companies; each one sees and books only its own accounts
- **Singleton Backend**: Single configuration pattern for simplified management

## Requirements

- Odoo 18.0
- Python packages: `requests`
- Docker and Docker Compose (for local development)

## Compatibility

**Currently supported deployment methods:**
- **Self-hosted Odoo** - Full support for on-premise installations
- **Odoo.sh** - Compatible with Odoo.sh cloud platform

> **Note**: This module currently works only with self-hosted Odoo installations or Odoo.sh deployments. Support for Odoo Online (SaaS) is not yet available.

## Quick Start with Docker

### 1. Start the Docker environment
```bash
./bin/docker-dev up
```

### 2. Access Odoo
- URL: http://localhost:8069
- Username: admin
- Password: admin
- Database: tesote_dev

### 3. Install the module
```bash
./bin/docker-dev install
```

Or manually through Odoo:
1. Go to Apps → Update Apps List
2. Search for "tesote.com Connector"
3. Click Install

## Installation on Self-Hosted Odoo

### Prerequisites
1. Access to your Odoo server with admin privileges
2. Ability to add custom modules to your addons path
3. Python dependencies management access

### Installation Steps

1. **Clone or download this repository** to your server:
```bash
git clone https://github.com/tesote/tesote-odoo-api-connector.git
cd tesote-odoo-api-connector
```

2. **Install Python dependencies**:
```bash
pip install -r requirements.txt
```

3. **Copy the module** to your Odoo addons directory:
```bash
# Example for typical Odoo installation
cp -r tesote_connector /opt/odoo/addons/
# Or add to your custom addons path
cp -r tesote_connector /path/to/your/custom-addons/
```

4. **Update Odoo configuration** to include the addons path (if using custom path):
```ini
# In your odoo.conf file
addons_path = /opt/odoo/addons,/path/to/your/custom-addons
```

5. **Restart Odoo service**:
```bash
sudo systemctl restart odoo
# Or if using custom service name
sudo systemctl restart odoo18
```

6. **Install the module** in Odoo:
   - Login to Odoo with administrator account
   - Go to **Apps** menu
   - Click **Update Apps List**
   - Search for "tesote.com Connector"
   - Click **Install**

### Installation on Odoo.sh

1. **Add the module** to your project repository:
   - Add `tesote_connector` folder to your project's addons directory
   - Commit and push to your Odoo.sh repository

2. **Install dependencies**:
   - Add `requests` to your `requirements.txt` file in the project root
   - Commit and push the changes

3. **Deploy and install**:
   - Deploy changes to your Odoo.sh branch
   - Go to Apps → Update Apps List
   - Search and install "tesote.com Connector"

## Configuration

### Backend Setup
1. Go to **Connectors → tesote.com → Backends**
2. Create a new backend with:
   - API URL: `https://staging.tesote.com`
   - API Token: Your bearer token

### Webhook Configuration (Optional)
3. Go to **Connectors → tesote.com → Webhook Configuration**
4. Configure webhook settings:
   - **Enable webhooks** - Toggle webhook processing
   - **Event subscriptions** - Choose which events to receive:
     - `sync.updates_available` - Triggers automatic sync when new data is available
     - `accounts.created` - Notifies when new accounts are added
     - `accounts.updated` - Notifies when account details change
     - `transactions.created` - Real-time transaction notifications (optional)
     - `transactions.updated` - Transaction status updates (optional)
   - **Security** - Automatic HMAC-SHA256 signature verification
   - **Monitoring** - Built-in webhook event tracking and failure alerts

5. **Webhook URL**: Your endpoint will be automatically generated as:
   ```
   https://your-odoo-domain.com/tesote/webhook
   ```

6. **Configure in tesote.com**:
   - Use the generated webhook URL in your tesote.com API settings
   - Copy the secret key that Tesote shows for the webhook into **Secret Key** in Odoo
   - Subscribe to the events you've enabled in Odoo

## Usage

### Import Accounts
Navigate to backend and click "Import Accounts"

### Sync Transactions
Use the "Sync Transactions" button or set up scheduled actions

### API Methods

```python
# Get backend
backend = env['tesote.backend'].search([('name', '=', 'Production')])

# Sync all transactions
backend.sync_transactions_v2()

# Sync specific account
account = env['tesote.account'].search([('tesote_id', '=', 'account-uuid')])
account.import_transactions()
```

## Development

### Quick Setup
```bash
# Install uv (fast Python package manager)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install dependencies
uv sync --dev

# Install pre-commit hooks
source .venv/bin/activate && pre-commit install

# Run tests
uv run pytest

# Run linters
uv run ruff check --fix .
uv run black .
uv run isort .
```

### Docker Commands
```bash
./bin/docker-dev up          # Start environment
./bin/docker-dev down        # Stop environment
./bin/docker-dev logs odoo   # View logs
./bin/docker-dev test        # Run tests
./bin/docker-dev shell       # Open Odoo Python shell
./bin/docker-dev backup      # Create database backup
./bin/docker-dev status      # Check environment status
```


### Testing
```bash
# Run all tests with Odoo mocked
uv run pytest

# Run tests/real_odoo in a real Odoo 18, on an empty database (needs Docker)
bin/test-odoo

# Upgrade a filled database of an earlier version, and check who sees what
bin/test-odoo-upgrade

# Run with coverage report
uv run pytest --cov=. --cov-report=term-missing

# Run specific test categories
uv run pytest tests/test_adapter*.py -v      # API communication tests
uv run pytest tests/test_webhook*.py -v      # Webhook tests
uv run pytest tests/test_phase4_security.py -v  # Security tests
```

The tests of `pytest` run without Odoo, thanks to the mocks in `tests/conftest.py`. A mock accepts any field and any method, so what depends on Odoo (fields, currencies, access rights, commits) is tested in `tests/real_odoo`. CI runs both.

### Additional Tools
- **pgAdmin**: http://localhost:5050 (admin@tesote.com / admin)
- **API Docs**: https://equipo.tesote.com/api/docs?version=v2

## API Endpoints Used

- `GET /api/v2/accounts` - Fetch accounts list
- `GET /api/v2/accounts/{id}` - Fetch single account details
- `POST /api/v2/accounts/{id}/transactions/sync` - Sync transactions for specific account (cursor-based, RESTful nested endpoint)
- `GET /api/v2/status` - Check API status
- `GET /api/v2/whoami` - Get client information

**Note**: Uses the recommended RESTful nested sync endpoint structure with account ID in the URL path.

## Data Mapping

### Account Fields
| tesote.com API Field       | Odoo Field                 | Notes                           |
|----------------------------|----------------------------|---------------------------------|
| `balance_cents`            | `balance`                  | In the account's currency. `balance_received` tells whether Tesote sent one |
| `available_balance_cents`  | `balance` (fallback)       | Used if balance_cents not set   |
| `balance_data_current_as_of` | `balance_data_current_as_of` | ISO timestamp of balance data |
| `id`                       | `tesote_id`                | Unique account identifier       |
| `name`                     | `name`                     | Account display name            |

### Transaction Fields
| tesote.com API Field | Odoo Field          | Notes                          |
|----------------------|---------------------|--------------------------------|
| `amount`             | `amount`            | Already in dollars             |
| `transaction_id`     | `tesote_id`         | Unique transaction identifier  |
| `pending`            | `status`            | Maps to pending/completed      |
| `merchant_name`      | `counterparty_name` | Transaction counterparty       |
| `date`               | `date`              | ISO timestamp converted to UTC |

## Webhook Events Supported

- `sync.updates_available` - Triggered when new transactions are available for sync
- `accounts.created` - New account created in tesote.com
- `accounts.updated` - Account details updated (balance, name, etc.)
- `transactions.created` - New transaction added (real-time)
- `transactions.updated` - Transaction status changed (pending → completed)

## License

LGPL-3.0 or later

## Support

For tesote.com API documentation: https://equipo.tesote.com/api/docs?version=v2
For issues: https://github.com/tesote/tesote-odoo-api-connector/issues
