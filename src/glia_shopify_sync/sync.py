"""Sync orchestration: Shopify Orders -> CRM Contact + Donation.

Pulls Orders (newest-first), transforms each into a Donor + any Donations, and
idempotently upserts them into Frappe CRM:

  * Contact  dedup by `shopify_customer_id`, then by email (pre-loaded maps).
             Existing contacts are NEVER updated, so an unsubscribe flag set in
             ERPNext cannot be cleared by a sync.
  * Donation dedup by `shopify_order_id|shopify_line_item_id` (pre-loaded set).

Re-running is safe: already-ingested records are skipped. Designed so the order
source is an iterable (tests pass a list; the CLI passes `ShopifyClient.iter_orders`).

Cursor safety: `last_processed_at` is the newest order seen, but `cursor_at` —
what the caller persists — is pulled back to the oldest order that could not be
fully handled (pending payment, transform/contact/insert failure). That way a
run never advances past work it did not do.
"""

from __future__ import annotations

import datetime
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

import structlog

from .crm_mapping import donation_to_doc, donor_to_contact
from .frappe_client import FrappeClient
from .shopify_client import ShopifyClient, TokenManager
from .transform import transform_order

log = structlog.get_logger()


@dataclass
class SyncStats:
    orders_seen: int = 0
    orders_skipped_not_donation: int = 0
    orders_deferred: int = 0
    contacts_created: int = 0
    contacts_reused: int = 0
    contacts_reused_by_email: int = 0
    contacts_flagged_unsubscribed: int = 0
    donations_created: int = 0
    donations_skipped: int = 0
    tags_applied: int = 0
    errors: list[str] = field(default_factory=list)
    # Non-fatal problems (e.g. a cosmetic tag write failing). Never block the
    # cursor or fail the run.
    warnings: list[str] = field(default_factory=list)
    # newest processedAt seen this run (diagnostic)
    last_processed_at: str | None = None
    # what the caller should persist: min(last_processed_at, oldest unsafe order)
    cursor_at: str | None = None

    @property
    def donations_total(self) -> int:
        return self.donations_created + self.donations_skipped

    def __str__(self) -> str:
        return (
            f"orders={self.orders_seen} ({self.orders_skipped_not_donation} non-donation"
            + (f", {self.orders_deferred} deferred" if self.orders_deferred else "")
            + ") | contacts: "
            f"{self.contacts_created} new, {self.contacts_reused} reused"
            + (
                f" ({self.contacts_reused_by_email} matched by email)"
                if self.contacts_reused_by_email
                else ""
            )
            + (
                f", {self.contacts_flagged_unsubscribed} flagged unsubscribed"
                if self.contacts_flagged_unsubscribed
                else ""
            )
            + f" | donations: {self.donations_created} new, {self.donations_skipped} existing"
            + (f" | tags: {self.tags_applied} applied" if self.tags_applied else "")
            + (f" | warnings={len(self.warnings)}" if self.warnings else "")
            + (f" | errors={len(self.errors)}" if self.errors else "")
            + (f" | cursor_at={self.cursor_at}" if self.cursor_at else "")
        )


def load_contact_map(frappe: Any) -> dict[str, str]:
    """Existing {shopify_customer_id: contact_name} for dedup."""
    rows = frappe.get_list(
        "Contact",
        fields=["name", "shopify_customer_id"],
        filters=[["Contact", "shopify_customer_id", "is", "set"]],
    )
    return {r["shopify_customer_id"]: r["name"] for r in rows if r.get("shopify_customer_id")}


def load_donation_keys(frappe: Any) -> set[str]:
    """Existing set of '<order_id>|<line_item_id>' for dedup."""
    rows = frappe.get_list("Donation", fields=["shopify_order_id", "shopify_line_item_id"])
    return {
        f"{r['shopify_order_id']}|{r['shopify_line_item_id']}"
        for r in rows
        if r.get("shopify_order_id")
    }


def load_email_map(frappe: Any) -> dict[str, str]:
    """Existing {lowercased email: contact_name} so a donor is never duplicated.

    ERPNext does not enforce unique emails on Contact, and the Shopify sync used
    to dedup on `shopify_customer_id` only — so a donor whose contact pre-existed
    (imported by hand, by LaunchGood, or by an earlier sync with a different
    customer id) could gain a *second*, subscribed Contact. That duplicate would
    quietly re-subscribe someone who had opted out. Matching on email first
    prevents that.
    """
    rows = frappe.get_list(
        "Contact",
        fields=["name", "email_id", "creation"],
        filters=[["Contact", "email_id", "is", "set"]],
    )
    out: dict[str, str] = {}
    # Oldest contact wins, so the original (with its unsubscribe history) is reused.
    for r in sorted(rows, key=lambda r: r.get("creation") or ""):
        email = (r.get("email_id") or "").strip().lower()
        if email and email not in out:
            out[email] = r["name"]
    return out


def load_global_unsubscribed(frappe: Any) -> set[str]:
    """Emails with a global `Email Unsubscribe` record (ERPNext's opt-out store).

    A *new* Contact created for one of these emails is flagged
    `unsubscribed=1` so the sync cannot resurrect an opted-out address. Existing
    contacts are never touched.
    """
    rows = frappe.get_list(
        "Email Unsubscribe",
        fields=["email", "global_unsubscribe"],
        filters=[["Email Unsubscribe", "global_unsubscribe", "=", 1]],
    )
    return {(r.get("email") or "").strip().lower() for r in rows if r.get("email")}


# Shopify statuses that may still become PAID; orders in these states must not
# be skipped past, or the donation is lost when the payment settles.
_PENDING_STATUSES = {"PENDING", "AUTHORIZED"}


def _is_pending_payment(order: dict[str, Any]) -> bool:
    return (order.get("displayFinancialStatus") or "").upper() in _PENDING_STATUSES


def process_orders(
    orders: Iterable[dict[str, Any]],
    frappe: Any,
    *,
    donation_gids: set[str],
    recurring_gids: set[str],
    tip_mode: str = "fold",
    include_test_orders: bool = False,
    paid_only: bool = True,
    dry_run: bool = False,
    contact_map: dict[str, str] | None = None,
    donation_keys: set[str] | None = None,
    tag_skiplist: set[str] | None = None,
    email_map: dict[str, str] | None = None,
    global_unsubscribed: set[str] | None = None,
) -> SyncStats:
    stats = SyncStats()
    # Dedup maps are read-only, so they are loaded even for a dry run — that is
    # what makes `--dry-run` an accurate preview of what would be written.
    if contact_map is None:
        contact_map = load_contact_map(frappe)
    if donation_keys is None:
        donation_keys = load_donation_keys(frappe)
    if email_map is None:
        email_map = load_email_map(frappe)
    if global_unsubscribed is None:
        global_unsubscribed = load_global_unsubscribed(frappe)
    skip_tags = tag_skiplist or set()
    unsafe_at: list[str] = []

    for order in orders:
        stats.orders_seen += 1
        processed_at = order.get("processedAt")
        if processed_at and (not stats.last_processed_at or processed_at > stats.last_processed_at):
            stats.last_processed_at = processed_at

        # Not-yet-collected payment: skip for now, but do not move the cursor past it.
        if paid_only and _is_pending_payment(order):
            stats.orders_deferred += 1
            if processed_at:
                unsafe_at.append(processed_at)
            log.info(
                "defer_pending_payment",
                name=order.get("name"),
                status=order.get("displayFinancialStatus"),
            )
            continue

        try:
            result = transform_order(
                order,
                donation_gids=donation_gids,
                recurring_gids=recurring_gids,
                tip_mode=tip_mode,
                include_test_orders=include_test_orders,
                paid_only=paid_only,
            )
        except Exception as e:  # noqa: BLE001
            stats.errors.append(f"transform {order.get('name')}: {e}")
            if processed_at:
                unsafe_at.append(processed_at)
            continue

        if result is None:
            stats.orders_skipped_not_donation += 1
            continue

        error_count = len(stats.errors)
        contact_name = _ensure_contact(
            frappe,
            result.donor,
            contact_map,
            email_map,
            global_unsubscribed,
            stats,
            dry_run,
        )
        if contact_name is None:
            if processed_at:
                unsafe_at.append(processed_at)
            continue  # error already recorded

        for donation in result.donations:
            created_name = _ensure_donation(
                frappe,
                donation,
                contact_name,
                result.donor.email or "",
                donation_keys,
                stats,
                dry_run,
            )
            if created_name and donation.tags:
                _apply_tags(frappe, created_name, donation.tags, skip_tags, stats, dry_run)

        # Any insertion failure for this order: retry it on the next run.
        if len(stats.errors) > error_count and processed_at:
            unsafe_at.append(processed_at)

    # Persist the cursor back to the oldest order that was not fully handled.
    stats.cursor_at = min(unsafe_at) if unsafe_at else stats.last_processed_at
    return stats


def _ensure_contact(
    frappe: Any,
    donor: Any,
    contact_map: dict[str, str],
    email_map: dict[str, str],
    global_unsubscribed: set[str],
    stats: SyncStats,
    dry_run: bool,
) -> str | None:
    """Reuse an existing Contact (by customer id, then email) or insert a new one.

    Existing contacts are never updated — in particular `unsubscribed` is never
    written — so an opt-out in ERPNext survives every sync. A brand-new contact
    whose email already has a global `Email Unsubscribe` is created with
    `unsubscribed=1` rather than silently re-subscribing them.
    """
    cid = donor.shopify_customer_id
    if cid and cid in contact_map:
        stats.contacts_reused += 1
        return contact_map[cid]

    email = (donor.email or "").strip().lower()
    if email and email in email_map:
        existing = email_map[email]
        stats.contacts_reused += 1
        stats.contacts_reused_by_email += 1
        log.info("reuse_contact_by_email", email=email, contact=existing)
        if cid:
            contact_map[cid] = existing
        return existing

    try:
        if dry_run:
            # Remember the would-be contact so a repeat donor is not counted
            # twice in a dry-run preview.
            dry_name = f"<dry:{donor.donor_name}>"
            if cid:
                contact_map[cid] = dry_name
            if email:
                email_map[email] = dry_name
            stats.contacts_created += 1
            return dry_name
        doc = donor_to_contact(donor)
        # Preserve an existing email-level opt-out instead of resetting it.
        if email and email in global_unsubscribed:
            doc["unsubscribed"] = 1
            stats.contacts_flagged_unsubscribed += 1
            log.info("new_contact_flagged_unsubscribed", email=email)
        saved = frappe.insert(doc)
        name = saved["name"]
        if cid:
            contact_map[cid] = name
        if email:
            email_map[email] = name
        stats.contacts_created += 1
        return name
    except Exception as e:  # noqa: BLE001
        stats.errors.append(f"contact {donor.donor_name}: {e}")
        return None


def _ensure_donation(
    frappe: Any,
    donation: Any,
    contact_name: str,
    donor_email: str,
    keys: set[str],
    stats: SyncStats,
    dry_run: bool,
) -> str | None:
    """Insert a donation if new; return its ERPNext name (None if skipped/failed)."""
    key = f"{donation.shopify_order_id}|{donation.shopify_line_item_id}"
    if key in keys:
        stats.donations_skipped += 1
        return None
    try:
        if dry_run:
            stats.donations_created += 1
            keys.add(key)
            return f"<dry:{donation.shopify_order_name}>"
        saved = frappe.insert(
            donation_to_doc(donation, contact_name=contact_name, donor_email=donor_email)
        )
        keys.add(key)
        stats.donations_created += 1
        return saved.get("name")
    except Exception as e:  # noqa: BLE001
        stats.errors.append(f"donation {donation.shopify_order_name}: {e}")
        return None


def _apply_tags(
    frappe: Any,
    docname: str,
    tags: tuple[str, ...],
    skip_tags: set[str],
    stats: SyncStats,
    dry_run: bool,
) -> None:
    """Apply campaign tags (minus the skip-list) as native ERPNext tags."""
    for tag in tags:
        if not tag or tag in skip_tags:
            continue
        try:
            if not dry_run:
                frappe.add_tag(tag, "Donation", docname)
            stats.tags_applied += 1
        except Exception as e:  # noqa: BLE001
            # Tags are cosmetic; a tag failure must not stop the sync or pin the
            # cursor (it did in 2026-12-03 when Frappe dropped frappe.tags).
            stats.warnings.append(f"tag {tag} on {docname}: {e}")


def build_clients(cfg: Any) -> tuple[ShopifyClient, FrappeClient]:
    """Construct Shopify + Frappe clients from app config."""
    s = cfg.settings
    shopify = ShopifyClient(
        TokenManager(
            shop_domain=s.shopify_shop_domain,
            client_id=s.shopify_client_id,
            client_secret=s.shopify_client_secret.get_secret_value(),
        ),
        api_version=s.shopify_api_version,
        page_size=cfg.yaml.sync.page_size,
    )
    frappe = FrappeClient(
        base_url=s.erpnext_base_url,
        api_key=s.erpnext_api_key,
        api_secret=s.erpnext_api_secret.get_secret_value(),
    )
    return shopify, frappe


# Re-scan this many days before the stored cursor. Shopify's `processed_at:>=`
# filter ignores the time-of-day and treats the value as a date in the SHOP's
# timezone (America/New_York), so its effective lower bound can land up to a day
# after the instant we ask for. Re-scanning is free because ingest is idempotent.
_CURSOR_LOOKBACK_DAYS = 2


def _cursor_to_since(cursor: str) -> str:
    """Turn a stored cursor into a safe Shopify `processed_at:>=` date.

    Accepts `YYYY-MM-DD` or a full ISO timestamp and returns `YYYY-MM-DD`, pulled
    back by `_CURSOR_LOOKBACK_DAYS`. Date-only is deliberate: Shopify silently
    truncates a timestamp to its date and applies it in shop-local time.
    """
    date_part = (cursor or "").strip()[:10]
    try:
        d = datetime.date.fromisoformat(date_part)
    except ValueError:
        return date_part
    return (d - datetime.timedelta(days=_CURSOR_LOOKBACK_DAYS)).isoformat()


def run_sync(
    cfg: Any,
    shopify: ShopifyClient,
    frappe: FrappeClient,
    state: Any,
    *,
    since: str | None = None,
    dry_run: bool = False,
    limit: int | None = None,
) -> SyncStats:
    """Run one sync pass using a state backend (get_cursor/set_cursor).

    `since` overrides the cursor; otherwise it resumes from the cursor (daily
    incremental), falling back to the configured backfill window on first run.
    The cursor is converted to a date with a lookback margin before it reaches
    Shopify, and only advanced past orders that were fully handled.
    """
    cursor = since or state.get_cursor() or cfg.yaml.backfill.since
    effective_since = _cursor_to_since(cursor)
    log.info(
        "sync_start", since=cursor, shopify_since=effective_since, dry_run=dry_run, limit=limit
    )
    orders = shopify.iter_orders(since=effective_since)
    if limit:
        orders = islice(orders, limit)

    stats = process_orders(
        orders,
        frappe,
        donation_gids=cfg.donation_product_gids,
        recurring_gids=cfg.recurring_product_gids,
        tip_mode=cfg.yaml.tip_mode,
        include_test_orders=cfg.yaml.sync.include_test_orders,
        paid_only=cfg.yaml.sync.paid_only,
        dry_run=dry_run,
        tag_skiplist=set(cfg.yaml.sync.tag_skiplist),
    )
    if not dry_run and stats.cursor_at:
        state.set_cursor(stats.cursor_at)
    return stats


def report_stats(stats: SyncStats) -> int:
    """Print stats, warnings and errors; return exit code (0 ok, 1 on errors)."""
    print(stats)
    for warning in stats.warnings[:10]:
        print(f"  warning: {warning}", file=sys.stderr)
    if len(stats.warnings) > 10:
        print(f"  ... {len(stats.warnings) - 10} more warning(s)", file=sys.stderr)
    for err in stats.errors[:20]:
        print(f"  error: {err}", file=sys.stderr)
    if stats.errors:
        print(f"\n{len(stats.errors)} error(s).", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "SyncStats",
    "build_clients",
    "load_contact_map",
    "load_donation_keys",
    "load_email_map",
    "load_global_unsubscribed",
    "process_orders",
    "report_stats",
    "run_sync",
]
