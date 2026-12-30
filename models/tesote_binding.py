# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tesote Binding Model.
Base class for all Tesote synchronized models.
"""

from odoo import _, fields, models
from odoo.exceptions import AccessError


class TesoteBinding(models.AbstractModel):
    """Abstract model for Tesote bindings."""

    _name = "tesote.binding"
    _description = "Tesote Binding"

    # What ties a record to Tesote. The sync sets it, as superuser, and nobody else
    _connection_fields = {"backend_id", "tesote_id"}

    backend_id = fields.Many2one(
        "tesote.backend",
        string="Backend",
        required=True,
        ondelete="cascade",
        help="Tesote backend instance",
    )

    tesote_id = fields.Char(
        string="Tesote ID",
        required=True,
        readonly=True,
        index=True,
        help="External ID in Tesote system",
    )

    sync_date = fields.Datetime(
        string="Last Sync Date", help="Date of last synchronization with Tesote"
    )

    sync_cursor = fields.Char(string="Sync Cursor", help="Cursor position for incremental sync")

    def write(self, vals):
        if self._connection_fields & vals.keys():
            self._check_set_by_the_sync()
        return super().write(vals)

    def _check_set_by_the_sync(self):
        if not self.env.su:
            raise AccessError(_("The connection of a record to Tesote is set by the sync only"))

    def resync(self):
        """Force resynchronization with Tesote."""
        raise NotImplementedError
