# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)
# ruff: noqa: F821 - `env` is the one of `odoo shell`

"""Runs after the upgrade (bin/test-odoo-upgrade): who sees what fill.py created, and the figures."""

SECOND = {"second", "second-closed"}
# Also what cannot be told: an account that is not linked, or linked to one of two other companies
FIRST = {"not-linked", "first", "second-and-third"}
NAMELESS = {"unknown", "strange-1", "strange-2", "strange-3", "strange-4"}

expected = {
    "first": (FIRST, NAMELESS, 1),
    "second": (SECOND, set(), 0),
    "third": (set(), set(), 0),
    "everybody": (FIRST | SECOND, NAMELESS, 1),
}
wrong = []


def check(what, seen, wanted):
    if seen != wanted:
        wrong.append(what)
        print(f"WRONG {what}: {seen!r}, not {wanted!r}")


for login, (accounts, nameless, settings) in expected.items():
    user = env["res.users"].search([("login", "=", login)])

    def seen(model, user=user):
        return env[model].with_user(user).with_context(active_test=False).search([])

    logs = seen("tesote.sync.log")
    check(f"{login} accounts", set(seen("tesote.account").mapped("tesote_id")), accounts)
    check(
        f"{login} movements",
        set(seen("tesote.transaction").mapped("tesote_id")),
        {f"{tesote_id}-1" for tesote_id in accounts},
    )
    check(f"{login} logs", set(logs.account_id.mapped("tesote_id")), accounts)
    check(f"{login} logs of a whole run", len(logs.filtered(lambda x: not x.account_id)), settings)
    check(
        f"{login} events",
        set(seen("tesote.webhook.event").mapped("event_id")),
        accounts | nameless,
    )
    for model in ("tesote.backend", "tesote.webhook.monitor"):
        check(f"{login} {model}", len(seen(model)), settings)

for model in ("tesote.account", "tesote.transaction", "tesote.sync.log", "tesote.webhook.event"):
    without = env[model].with_context(active_test=False).search_count([("company_id", "=", False)])
    check(f"{model} without a company", without, 0)

# The upgrade changed every event. That alone makes no hour be counted again
env["tesote.webhook.monitor"].update_recent_metrics()
check("figures", sum(env["tesote.webhook.monitor"].search([]).mapped("total_received")), 0)

if not wrong:
    print("CHECKED")
