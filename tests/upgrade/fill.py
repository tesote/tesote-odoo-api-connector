# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)
# ruff: noqa: F821 - `env` is the one of `odoo shell`

"""Runs in the old version (bin/test-odoo-upgrade): records of three companies, and people of two."""

import json

from odoo import Command

first = env.company
second, third = env["res.company"].create([{"name": "Second company"}, {"name": "Third company"}])
env.user.company_ids |= second + third
env = env(context={"allowed_company_ids": (first + second + third).ids})
for company in first + second + third:
    env["account.chart.template"].try_loading("generic_coa", company, install_demo=False)

env["res.users"].create(
    [
        {
            "name": login,
            "login": login,
            "company_id": companies[0].id,
            "company_ids": [Command.set(companies.ids)],
            "groups_id": [Command.set(env.ref("base.group_user").ids)],
        }
        for login, companies in (
            ("first", first),
            ("second", second),
            ("third", third),
            ("everybody", first + second + third),
        )
    ]
)


def odoo_account(companies, code, account_type="asset_cash"):
    return env["account.account"].create(
        {
            "name": f"Account {code}",
            "account_type": account_type,
            "company_ids": [Command.set(companies.ids)],
            "code_mapping_ids": [
                Command.create({"company_id": company.id, "code": code}) for company in companies
            ],
        }
    )


backend = env["tesote.backend"].create(
    {
        "api_token": "test-token",
        "company_id": first.id,
        "suspense_account_id": odoo_account(first, "190001", "asset_current").id,
    }
)
config = env["tesote.webhook.config"].create({"backend_id": backend.id})
accounts = env["tesote.account"].create(
    [
        {
            "name": f"Account {tesote_id}",
            "tesote_id": tesote_id,
            "backend_id": backend.id,
            "currency_id": first.currency_id.id,
            "odoo_account_id": linked_to and linked_to.id,
            "active": tesote_id != "second-closed",
        }
        for tesote_id, linked_to in (
            ("not-linked", False),
            ("first", odoo_account(first, "101951")),
            ("second", odoo_account(second, "101952")),
            ("second-closed", odoo_account(second, "101953")),
            ("second-and-third", odoo_account(second + third, "101954", "asset_current")),
        )
    ]
)
env["tesote.transaction"].create(
    [
        {
            "name": "Movement",
            "tesote_id": f"{account.tesote_id}-1",
            "account_id": account.id,
            "backend_id": backend.id,
            "amount": 1.0,
            "currency_id": first.currency_id.id,
            "transaction_date": "2026-01-15",
        }
        for account in accounts
    ]
)
for account in (env["tesote.account"], *accounts):
    env["tesote.sync.log"].create_log(backend, "manual_sync", account_id=account.id)

payloads = {
    **{a.tesote_id: json.dumps({"data": {"id": a.tesote_id}}) for a in accounts},
    "unknown": json.dumps({"data": {"id": "unknown"}}),
    "strange-1": "not JSON",
    "strange-2": "[]",
    "strange-3": '{"data": []}',
    "strange-4": '{"data": {"id": ["second"]}}',
}
env["tesote.webhook.event"].create(
    [
        {
            "event_id": event_id,
            "event_type": "accounts.updated",
            "payload": payload,
            "status": "completed",
            "received_at": "2026-01-15 12:30:00",
            "processed_at": "2026-01-15 12:30:00",
            "backend_id": backend.id,
            "webhook_config_id": config.id,
        }
        for event_id, payload in payloads.items()
    ]
)
env["tesote.webhook.monitor"].create({"backend_id": backend.id})
env.cr.commit()
print("FILLED")
