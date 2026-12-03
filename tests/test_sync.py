"""sync.process_orders tests: transform + idempotent upsert with dedup."""

from __future__ import annotations

import json
from pathlib import Path

from glia_shopify_sync.sync import process_orders

FIXTURES = Path(__file__).parent / "fixtures"
DONATION_GIDS = {
    "gid://shopify/Product/7962927005795",
    "gid://shopify/Product/7967052890211",
    "gid://shopify/Product/7970874916963",
}
RECURRING_GIDS = {"gid://shopify/Product/7970874916963"}


def _order(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_merch_order_is_skipped(fake_frappe):
    orders = [_order("order_merch_only.json")]
    stats = process_orders(
        orders,
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        dry_run=True,
    )
    assert stats.orders_seen == 1
    assert stats.orders_skipped_not_donation == 1
    assert stats.contacts_created == 0
    assert stats.donations_created == 0


def test_dry_run_counts_but_does_not_write(fake_frappe):
    orders = [_order("order_onetime_tip.json"), _order("order_recurring.json")]
    stats = process_orders(
        orders,
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        dry_run=True,
    )
    assert stats.contacts_created == 2  # two distinct donors
    assert stats.donations_created == 2
    assert fake_frappe.inserted == []  # dry run writes nothing


def test_write_creates_contact_and_donation(fake_frappe):
    orders = [_order("order_onetime_tip.json")]
    stats = process_orders(
        orders, fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    assert stats.contacts_created == 1
    assert stats.donations_created == 1
    doctypes = [d["doctype"] for d in fake_frappe.inserted]
    assert doctypes == ["Contact", "Donation"]
    # Donation is linked to the created Contact's name.
    contact = next(d for d in fake_frappe.inserted if d["doctype"] == "Contact")
    donation = next(d for d in fake_frappe.inserted if d["doctype"] == "Donation")
    assert donation["contact"] == contact["name"]
    assert donation["donor_email"] == "loughryam@yahoo.com"  # denormalized from the donor


def test_idempotent_rerun_skips_existing(fake_frappe):
    """Pre-seed dedup sets as if a prior run already ingested the records."""
    contact_map = {"gid://shopify/Customer/9308425224291": "Existing Contact"}
    donation_keys = {"gid://shopify/Order/6984546943075|gid://shopify/LineItem/18115210575971"}
    orders = [_order("order_onetime_tip.json")]
    stats = process_orders(
        orders,
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        contact_map=contact_map,
        donation_keys=donation_keys,
    )
    assert stats.contacts_reused == 1
    assert stats.contacts_created == 0
    assert stats.donations_skipped == 1
    assert stats.donations_created == 0
    assert fake_frappe.inserted == []  # nothing new written


def test_tags_applied_minus_skiplist(fake_frappe):
    orders = [_order("order_onetime_tip.json")]  # product has 5 tags
    stats = process_orders(
        orders,
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        tag_skiplist={"Donate", "Contribute", "Campaigns"},
    )
    assert stats.donations_created == 1
    # Gaza, Glia4Gaza, Palestine applied; Donate + Campaigns skipped
    assert stats.tags_applied == 3
    applied = {t[0] for t in fake_frappe.tagged}
    assert applied == {"Gaza", "Glia4Gaza", "Palestine"}


def test_last_processed_at_tracked(fake_frappe):
    orders = [_order("order_recurring.json"), _order("order_onetime_tip.json")]
    stats = process_orders(
        orders,
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        dry_run=True,
    )
    # newest processedAt among the two orders
    assert stats.last_processed_at in {"2026-07-28T17:18:22Z", "2026-07-28T14:08:51Z"}
    assert stats.last_processed_at == "2026-07-28T17:18:22Z"


# --- unsubscribe safety ----------------------------------------------------


def test_existing_contact_reused_by_email_never_duplicated(fake_frappe):
    """A donor whose Contact exists (by email, different/absent customer id) is
    reused, and the existing record — including its unsubscribe flag — is not
    touched."""
    fake_frappe.existing["Contact"] = {
        "Existing Contact": {
            "name": "Existing Contact",
            "email_id": "loughryam@yahoo.com",
            "unsubscribed": 1,
            "creation": "2025-01-01 00:00:00",
        }
    }
    orders = [_order("order_onetime_tip.json")]
    stats = process_orders(
        orders, fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )

    assert stats.contacts_created == 0
    assert stats.contacts_reused == 1
    assert stats.contacts_reused_by_email == 1
    # Only the Donation was written; no second Contact, no update.
    assert [d["doctype"] for d in fake_frappe.inserted] == ["Donation"]
    donation = fake_frappe.inserted[0]
    assert donation["contact"] == "Existing Contact"
    assert fake_frappe.existing["Contact"]["Existing Contact"]["unsubscribed"] == 1


def test_new_contact_flagged_when_email_has_global_unsubscribe(fake_frappe):
    fake_frappe.existing["Email Unsubscribe"] = {
        "EU-1": {"name": "EU-1", "email": "loughryam@yahoo.com", "global_unsubscribe": 1}
    }
    orders = [_order("order_onetime_tip.json")]
    stats = process_orders(
        orders, fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )

    contact = next(d for d in fake_frappe.inserted if d["doctype"] == "Contact")
    assert contact["unsubscribed"] == 1
    assert stats.contacts_flagged_unsubscribed == 1


def test_new_contact_not_flagged_when_no_unsubscribe(fake_frappe):
    orders = [_order("order_onetime_tip.json")]
    stats = process_orders(
        orders, fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    contact = next(d for d in fake_frappe.inserted if d["doctype"] == "Contact")
    assert "unsubscribed" not in contact
    assert stats.contacts_flagged_unsubscribed == 0


# --- cursor safety ---------------------------------------------------------


def test_cursor_not_advanced_past_pending_order(fake_frappe):
    newest = _order("order_onetime_tip.json")
    pending = json.loads(json.dumps(_order("order_recurring.json")))
    pending["displayFinancialStatus"] = "PENDING"
    # older order first in the iterable is irrelevant; the cursor must land on the
    # oldest unsafe order, not on the newest successful one.
    stats = process_orders(
        [newest, pending], fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    assert stats.orders_deferred == 1
    assert stats.cursor_at == pending["processedAt"]
    assert stats.cursor_at != stats.last_processed_at


def test_cursor_pulled_back_when_insert_fails(fake_frappe, monkeypatch):
    newest = _order("order_onetime_tip.json")
    failing = json.loads(json.dumps(_order("order_recurring.json")))

    real_insert = fake_frappe.insert

    def insert(doc):
        if doc.get("doctype") == "Donation" and doc.get("shopify_order_name") == failing["name"]:
            raise RuntimeError("ERPNext 500")
        return real_insert(doc)

    monkeypatch.setattr(fake_frappe, "insert", insert)
    stats = process_orders(
        [newest, failing], fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    assert stats.errors
    assert stats.cursor_at == failing["processedAt"]


def test_cursor_is_newest_when_all_handled(fake_frappe):
    a = _order("order_onetime_tip.json")
    b = _order("order_recurring.json")
    stats = process_orders(
        [a, b], fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    assert stats.cursor_at == max(a["processedAt"], b["processedAt"])


def test_cursor_lookback_is_date_only():
    from glia_shopify_sync.sync import _cursor_to_since

    assert _cursor_to_since("2026-12-03T04:42:50Z") == "2026-12-01"
    assert _cursor_to_since("2026-12-03") == "2026-12-01"
    assert _cursor_to_since("2026-01-01T00:00:00Z") == "2025-12-30"


def test_tag_failure_is_warning_not_cursor_blocker(fake_frappe, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Frappe 417 method missing")

    monkeypatch.setattr(fake_frappe, "add_tag", boom)
    a = _order("order_onetime_tip.json")
    stats = process_orders(
        [a], fake_frappe, donation_gids=DONATION_GIDS, recurring_gids=RECURRING_GIDS
    )
    assert stats.warnings
    assert not stats.errors
    assert stats.cursor_at == a["processedAt"]


def test_dry_run_does_not_double_count_repeat_donor(fake_frappe):
    a = _order("order_onetime_tip.json")
    b = json.loads(json.dumps(a))
    b["name"] = "#9999"
    b["lineItems"]["edges"][0]["node"]["id"] = "gid://shopify/LineItem/999"
    stats = process_orders(
        [a, b],
        fake_frappe,
        donation_gids=DONATION_GIDS,
        recurring_gids=RECURRING_GIDS,
        dry_run=True,
    )
    assert stats.contacts_created == 1
    assert stats.contacts_reused == 1
