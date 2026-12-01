"""Poll Shopify for the delivery state of shipments still in transit.

Shopify's fulfillment carries a displayStatus (IN_TRANSIT, DELIVERED,
ATTEMPTED_DELIVERY, ...) that says where the parcel actually is, distinct from
the order's fulfillment status which only says whether it shipped at all.

That status arrives on a fulfillments/create or fulfillments/update webhook --
but only when Shopify chooses to send one. Marking an order delivered from
Shopify's own admin changes displayStatus without emitting either topic, so the
state simply never reaches us. Confirmed live: a fulfillment reading DELIVERED
on Shopify sat at a blank sh_delivery_status locally, with the topic correctly
subscribed, correctly dispatched, and no error logged anywhere -- there was no
webhook to receive.

The consequence is not cosmetic. A supplier's order only reads "delivered" once
this field says DELIVERED, and only a delivered order becomes invoiceable, so a
delivery Shopify never announced leaves that supplier unable to invoice at all.

Nothing else fills this gap. The full order pull does read displayStatus, but
nothing schedules it, so it only runs when someone triggers an import by hand.

The reverse happens too, and is worse: a merchant can mark a delivered order
unfulfilled, which turns the fulfillment CANCELED -- also silently. The Delivery
Note then still stands here, its stock movement stands, and its supplier remains
invoiceable for goods Shopify now says were never shipped. So a delivered parcel
is still asked about; only a cancelled fulfillment is finished.

A cancellation is acted on, not just reported. Shopify is the source of truth
for whether a fulfillment exists, and there is no unfulfil action anywhere in
the UI -- so a Delivery Note left submitted against a cancelled fulfillment
stayed shipped forever, with its stock movement standing and its supplier still
holding a shipment to invoice for goods that never went out. It is cancelled
instead, which returns the order to pending: the state it is actually in.

The one case still left to a human is a Sales Invoice with a payment against
it. Money arriving for an order Shopify says never shipped is a real books
decision, so that is reported and nothing is unwound.
"""

import frappe

from alaiy_os_connector_shopify.shopify.scoping import owned_by

from alaiy_os_connector_shopify import connections

# The only state that will not change again.
#
# DELIVERED is deliberately NOT terminal, which is not obvious: a merchant can
# mark a delivered fulfillment unfulfilled from Shopify's admin, and it becomes
# CANCELED. Confirmed live -- a fulfillment this poll had correctly recorded as
# DELIVERED read CANCELED on Shopify minutes later, with no webhook sent for
# either transition. Treating DELIVERED as final left that Delivery Note
# permanently wrong, still submitted, and its supplier still invoiceable for
# goods Shopify says were never shipped.
#
# ATTEMPTED_DELIVERY is not terminal either: a second attempt usually follows.
_TERMINAL = {"CANCELED", "CANCELLED"}

# Shopify spells it with one L; both are accepted so a spelling change on their
# side cannot silently stop this being recognised as a cancellation.
_CANCELLED = {"CANCELED", "CANCELLED"}

# One Shopify call per batch rather than per Delivery Note.
_BATCH = 50

# Seconds to wait before the single retry of a batch Shopify answered with a
# gateway error or that timed out.
_RETRY_WAIT = 5


def _execute_with_retry(client, query, variables):
    """client.execute, retried once on a Shopify 5xx or a network timeout.

    A gateway timeout on a 50-id lookup is transient and says nothing about the
    ids, so one more attempt usually clears it. Anything else, including a
    second failure, propagates to the caller's per-batch handling.
    """
    import time

    import requests

    try:
        return client.execute(query, variables)
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        pass
    except requests.exceptions.HTTPError as exc:
        status = getattr(exc.response, "status_code", 0) or 0
        if status < 500:
            raise
    time.sleep(_RETRY_WAIT)
    return client.execute(query, variables)

_FULFILLMENT_STATUS_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Fulfillment {
      id
      legacyResourceId
      displayStatus
    }
  }
}
"""


def _pending_delivery_notes(limit=None, connection=None):
    """Delivery Notes whose Shopify fulfillment could still change state.

    A delivered parcel stays in this set: Shopify lets a merchant mark a
    delivered order unfulfilled, which turns the fulfillment CANCELED, and
    nothing announces it. Only a cancelled fulfillment is genuinely finished.

    Ordered by least-recently-touched so a large backlog spreads across runs
    rather than re-asking about the same rows every hour.
    """
    return frappe.get_all(
        "Delivery Note",
        filters=owned_by("Delivery Note", connection, {
            "docstatus": 1,
            "sh_shopify_fulfillment_id": ["is", "set"],
            "sh_delivery_status": ["not in", list(_TERMINAL)],
        }),
        fields=["name", "sh_shopify_fulfillment_id", "sh_delivery_status"],
        order_by="modified asc",
        limit=limit,
    )


def _cancel_delivery_note_for_unfulfilment(dn_name, reason, *, push_to_shopify):
    """Cancel a submitted Delivery Note, with the same safety checks
    regardless of who's asking.

    Shared by two callers with opposite intent on `push_to_shopify`:

    - The Shopify-reported path (`_cancel_for_cancelled_fulfillment` below):
      Shopify already says the fulfillment is cancelled, so
      `from_shopify_sync` suppresses `on_delivery_note_cancel`'s push-back --
      telling Shopify about its own cancellation a second time is both wrong
      and noisy.
    - The manual admin path (`unfulfil_delivery_note`): an admin is
      cancelling a Delivery Note Shopify still thinks is fulfilled, so
      `from_shopify_sync` is left unset on purpose, letting
      `on_delivery_note_cancel`'s existing hook push the cancellation to
      Shopify (`push_fulfillment_cancel_job`) so both sides end up agreeing.

    A submitted Sales Invoice against the Delivery Note blocks its cancel, so
    that is cancelled first -- but only when nothing has been paid against it.
    A paid invoice is a real books situation (money arrived for an order that
    is about to read as never shipped) and is reported for a human rather
    than unwound automatically.

    Idempotent: a Delivery Note already cancelled (docstatus 2) is a safe
    no-op, returning True as if this call had just done it -- the webhook
    path and the poll can both reach this for the same fulfillment (a
    redelivered webhook, or the poll catching up moments after the webhook
    already cancelled it), and ERPNext's own dn.cancel() raises on an
    already-cancelled document rather than tolerating it.

    Returns None -- neither done nor needing a human -- when the whole order
    was cancelled rather than just its fulfillment. See below.
    """
    if frappe.db.get_value("Delivery Note", dn_name, "docstatus") == 2:
        return True

    # A cancelled Sales Order is a different situation entirely, and ERPNext
    # will not allow this cancel at all: DeliveryNote.on_cancel runs
    # update_reserved_qty, which throws InvalidStatusError ("Sales Order ... is
    # cancelled or closed") because there is no live order left to adjust a
    # reservation against.
    #
    # Nothing here should fight that. "Return the order to pending" is
    # meaningless for an order nobody can ship, and forcing a stock reversal
    # against a dead order is how a ledger ends up wrong. The Delivery Note
    # stays as the historical record that goods did go out before the order was
    # cancelled -- which is usually exactly what happened.
    #
    # Measured live: 5 of 7 cancelled fulfillments were this case, not an
    # unfulfil. Without this they retried and failed every scheduler tick,
    # burying real failures in the Error Log.
    so_names = frappe.get_all(
        "Delivery Note Item",
        filters={"parent": dn_name, "against_sales_order": ["is", "set"]},
        pluck="against_sales_order",
        distinct=True,
    )
    cancelled_orders = frappe.get_all(
        "Sales Order",
        filters={"name": ["in", list(set(so_names))], "docstatus": 2},
        pluck="name",
    ) if so_names else []
    if cancelled_orders:
        frappe.logger().info(
            f"{reason} for {dn_name}, but its order "
            f"{', '.join(cancelled_orders)} is already cancelled -- leaving the "
            f"Delivery Note as the record that the goods shipped."
        )
        return None

    invoices = frappe.get_all(
        "Sales Invoice Item",
        filters={"delivery_note": dn_name, "docstatus": 1},
        pluck="parent",
        distinct=True,
    )
    for si_name in set(invoices):
        paid = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_doctype": "Sales Invoice",
                     "reference_name": si_name, "docstatus": 1},
            limit=1,
        )
        if paid:
            frappe.log_error(
                title=f"Cannot unfulfil {dn_name} -- its invoice is already paid",
                message=(
                    f"{reason}, but "
                    f"{si_name} has a payment against it, so neither it nor the "
                    f"Delivery Note can be reversed automatically.\n\n"
                    f"Money has arrived for an order about to read as never "
                    f"shipped. Decide what should happen to the payment and the "
                    f"invoice, then cancel them by hand -- the Delivery Note is "
                    f"still submitted until that is done."
                ),
            )
            return False
        si = frappe.get_doc("Sales Invoice", si_name)
        si.flags.from_shopify_sync = push_to_shopify is False
        si.flags.ignore_permissions = True
        si.cancel()

    dn = frappe.get_doc("Delivery Note", dn_name)
    dn.flags.from_shopify_sync = push_to_shopify is False
    dn.flags.ignore_permissions = True
    dn.cancel()
    frappe.logger().info(
        f"{reason} for {dn_name}: cancelled it "
        f"(and {len(set(invoices))} invoice(s)), order returns to pending."
    )
    return True


def _cancel_for_cancelled_fulfillment(dn_name, status):
    """Cancel the Delivery Note behind a fulfillment Shopify has cancelled.

    Shopify is the source of truth for whether a fulfillment exists. Once it
    says CANCELED, keeping the Delivery Note submitted here means the order
    reads as shipped in a portal, its stock movement stands, and its supplier
    still has a shipment to invoice against -- for goods Shopify says never
    went out. Cancelling returns the order to pending, which is the state it
    is actually in: nobody has shipped it and it needs fulfilling again.

    Thin wrapper over _cancel_delivery_note_for_unfulfilment with
    push_to_shopify=False -- Shopify already told us, so nothing is pushed
    back to it. See that function for the shared safety checks.
    """
    return _cancel_delivery_note_for_unfulfilment(
        dn_name, f"Shopify reported fulfillment {status}", push_to_shopify=False,
    )


@frappe.whitelist()
def unfulfil_delivery_note(delivery_note: str):
    """Manually cancel a fulfilled Delivery Note and push that cancellation
    to Shopify -- the "unfulfil" action the module docstring above notes has
    never existed anywhere in the UI.

    For when a human needs to correct a fulfillment locally before Shopify
    itself reports it cancelled: a mis-shipped order, a wrong Delivery Note
    submitted by mistake, or simply getting ahead of a cancellation the
    supplier hasn't clicked through in Shopify yet. Unlike
    _cancel_for_cancelled_fulfillment (which Shopify already told us about,
    so nothing is pushed back), this pushes the cancel OUT to Shopify via the
    existing on_delivery_note_cancel hook -- see fulfillment_push.py -- so
    both sides end up agreeing instead of only this one.

    Same safety checks as the Shopify-reported path: refuses (reports for a
    human) against a paid Sales Invoice, and leaves the Delivery Note alone
    as historical record if its Sales Order is already cancelled.
    """
    from alaiy_os_connector_shopify.api import require_access_to_record

    if not frappe.db.exists("Delivery Note", delivery_note):
        frappe.throw(frappe._("No Delivery Note {0}.").format(delivery_note),
                     frappe.DoesNotExistError)

    require_access_to_record("Delivery Note", delivery_note, "write")

    docstatus = frappe.db.get_value("Delivery Note", delivery_note, "docstatus")
    if docstatus == 2:
        return {"ok": True, "already_cancelled": True}
    if docstatus != 1:
        frappe.throw(frappe._(
            "{0} is not a submitted Delivery Note -- nothing to unfulfil."
        ).format(delivery_note))

    outcome = _cancel_delivery_note_for_unfulfilment(
        delivery_note, "Manually unfulfilled", push_to_shopify=True,
    )
    if outcome is None:
        return {"ok": True, "order_cancelled": True,
                "message": "The order itself is already cancelled; the Delivery "
                           "Note is left as the record that goods shipped."}
    if outcome is False:
        return {"ok": False, "needs_human": True,
                "message": "A linked Sales Invoice is already paid -- see the "
                           "Error Log for what to resolve by hand before this "
                           "can be unfulfilled."}
    return {"ok": True, "cancelled": True}


def sync_delivery_status(limit=None):
    """Refresh sh_delivery_status from Shopify. Safe to run on a schedule.

    Returns a summary rather than raising: this runs unattended, and a
    Shopify-side failure must not take down whatever else the scheduler is
    doing in the same tick.
    """
    return connections_summary("delivery status",
                               lambda name: _sync_delivery_status_for(name, limit))


def _sync_delivery_status_for(connection_name, limit=None):
    """One store's pass. See sync_delivery_status."""
    settings = frappe.get_cached_doc(connections.DOCTYPE, connection_name)

    pending = _pending_delivery_notes(limit, connection_name)
    summary = {"ok": True, "checked": len(pending), "updated": 0, "delivered": 0,
               "cancelled": 0, "reverted": 0, "order_cancelled": 0,
               "needs_human": 0, "failed": 0}
    if not pending:
        return summary

    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
    # This store's own credentials. Built bare, every store's pass would
    # call the default store's shop.
    client = ShopifyGraphQLClient(settings)

    by_legacy_id = {str(dn.sh_shopify_fulfillment_id): dn for dn in pending}
    ids = list(by_legacy_id)

    for start in range(0, len(ids), _BATCH):
        chunk = ids[start:start + _BATCH]
        # _to_gid in order.utils builds an Order gid specifically, so the
        # Fulfillment one is built here rather than widening a shared helper.
        gids = [f"gid://shopify/Fulfillment/{fid}" for fid in chunk]
        try:
            data = _execute_with_retry(client, _FULFILLMENT_STATUS_QUERY, {"ids": gids})
        except Exception:
            summary["failed"] += len(chunk)
            frappe.log_error(
                title="Shopify: delivery status poll failed for a batch",
                message=f"Fulfillment ids: {chunk}\n\n{frappe.get_traceback()}",
            )
            continue

        for node in data.get("nodes") or []:
            if not node:
                # A fulfillment Shopify no longer returns -- deleted, or the
                # id belongs to another store. Nothing to write.
                continue
            dn = by_legacy_id.get(str(node.get("legacyResourceId") or ""))
            status = (node.get("displayStatus") or "").upper()
            if not dn or not status or status == (dn.sh_delivery_status or "").upper():
                continue
            if status in _CANCELLED:
                summary["cancelled"] += 1
                # The status is written only AFTER the cancel succeeds.
                # CANCELED is in _TERMINAL, so writing it first would drop
                # this Delivery Note out of _pending_delivery_notes forever --
                # and a cancel that failed (a paid invoice refusing it, a
                # linked Purchase Invoice, a locked Stock Ledger) would leave
                # the DN submitted and never be retried. That is the exact
                # stuck-forever state this whole path exists to end.
                try:
                    outcome = _cancel_for_cancelled_fulfillment(dn.name, status)
                    if outcome is None:
                        # The whole order was cancelled, not just its
                        # fulfillment. There is nothing to do and nothing a
                        # human can act on, so mark it terminal: this must not
                        # come back on every tick.
                        frappe.db.set_value(
                            "Delivery Note", dn.name, "sh_delivery_status", status,
                            update_modified=False,
                        )
                        summary["updated"] += 1
                        summary["order_cancelled"] += 1
                        frappe.db.commit()
                    elif outcome:
                        frappe.db.set_value(
                            "Delivery Note", dn.name, "sh_delivery_status", status,
                            update_modified=False,
                        )
                        summary["updated"] += 1
                        summary["reverted"] += 1
                        frappe.db.commit()
                    else:
                        # Reported for a human and deliberately NOT marked
                        # terminal, so the next tick asks again -- once the
                        # payment is dealt with it resolves on its own.
                        summary["needs_human"] += 1
                        frappe.db.rollback()
                except Exception:
                    # Must not stop the rest of the batch: every other parcel
                    # in this run still needs its real status. Status stays
                    # unwritten so this is retried next tick.
                    summary["failed"] += 1
                    frappe.db.rollback()
                    frappe.log_error(
                        title=f"Shopify: could not cancel {dn.name} after its fulfillment was cancelled",
                        message=frappe.get_traceback(),
                    )
                continue

            frappe.db.set_value("Delivery Note", dn.name, "sh_delivery_status", status)
            summary["updated"] += 1
            if status == "DELIVERED":
                summary["delivered"] += 1

    frappe.db.commit()
    return summary


# ── Order status reconcile ────────────────────────────────────────────────────
#
# Same reasoning as the delivery poll above, one level up: an order's own state
# on Shopify does not reliably reach us either, and for orders the failure is
# worse than a stale field.
#
# The orders/* webhooks are not a guarantee:
#   - A cancel can lose a write race. A concurrent orders/updated for the same
#     order saves it mid-cancel and so.cancel() raises TimestampMismatchError.
#     Retrying helps, but a retry that loses again leaves nothing behind.
#   - handle_order_webhook catches every exception, logs it and answers 200, so
#     Shopify counts the delivery as successful and never redelivers. A failed
#     cancel is therefore permanent, not deferred.
#   - A webhook can simply not arrive.
#
# Confirmed live on an order (a Sales Order): cancelled on Shopify at
# 15:52Z, the webhook fired hours later, lost the race twice 30ms apart, and
# the Sales Order stayed Completed against an order Shopify had cancelled.
# Nothing anywhere would ever have corrected it.
#
# So order state is reconciled rather than trusted. Asking turns a lost race
# from permanent corruption into a delay of one scheduler tick.
#
# One-directional: this only applies to Alaiy OS what Shopify already says,
# and never pushes a state back out.

# Newer than this and a webhook still has a fair chance of arriving on its own;
# older and the order is cold. Keeps each run bounded on years of history.
#
# Deliberately NOT the bound on the cancel check below. An order goes cold for
# DELIVERY updates -- a parcel stops moving -- but a cancel that never landed
# does not age out: it stays wrong until something asks Shopify. Bounding the
# cancel poll by transaction_date meant an order cancelled on Shopify before we
# imported it was never once asked about, because it was already older than the
# window on the day it arrived. Confirmed live: orders sitting open locally for
# months against a Cancelled, Refunded order on Shopify, ageing past SLA.
_ORDER_LOOKBACK_DAYS = 30

_ORDER_STATUS_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      id
      legacyResourceId
      cancelledAt
      cancelReason
      displayFinancialStatus
      displayFulfillmentStatus
      lineItems(first: 250) {
        nodes { quantity currentQuantity }
      }
      risk {
        recommendation
        assessments {
          riskLevel
          provider { title }
          facts { description sentiment }
        }
      }
    }
  }
}
"""


def _open_shopify_orders(limit=None, connection=None):
    """Submitted Sales Orders from Shopify whose state could still change here.

    docstatus 1 only: a draft was never submitted and a 2 is already cancelled,
    so neither needs asking about. Least-recently-touched first so a large
    backlog spreads across runs instead of re-asking about the same rows, and
    so the oldest un-reconciled orders are reached first rather than never.

    No transaction_date bound, on purpose -- see _ORDER_LOOKBACK_DAYS. What
    bounds a run is `limit` and the `modified asc` ordering: each tick takes
    the least-recently-checked slice and the rest follow on later ticks, so
    years of history are covered without any single run being unbounded.
    Restricting this to recent orders is what let a cancelled order stay open
    locally indefinitely.
    """
    return frappe.get_all(
        "Sales Order",
        filters=owned_by("Sales Order", connection, {
            "docstatus": 1,
            "sh_shopify_order_id": ["is", "set"],
            "status": ["not in", ("Completed", "Closed")],
        }),
        fields=["name", "sh_shopify_order_id"],
        order_by="modified asc",
        limit=limit,
    )


def _finished_on_shopify(node):
    """Why Shopify considers this order finished, or "" if it does not.

    Two ways an order ends, and only one of them is a cancellation.

    A cancelled order sets cancelledAt, which is the obvious case. But a
    merchant can also just refund an order in full and remove its line items,
    which leaves cancelledAt null: the order reads Refunded, "Fulfillment not
    required", $0.00 net, nothing left to ship -- and is every bit as finished
    as a cancelled one. Confirmed live: orders in exactly that state sat open
    here for eight months, showing thousands of hours past their fulfillment
    SLA on the admin dashboard, because this poll tested cancelledAt alone.

    REFUNDED only, never PARTIALLY_REFUNDED: a partial refund is a live order
    with some money returned, and the rest of it still has to ship. Cancelling
    on that basis would close orders a supplier genuinely still owes.

    Both signals come from the query this poll already runs, so recognising
    the second costs nothing extra -- which is what the module docstring meant
    by "a branch here rather than another Shopify round-trip".
    """
    if node.get("cancelledAt"):
        return (f"Shopify cancelledAt {node['cancelledAt']}, "
                f"reason {node.get('cancelReason')}")
    if (node.get("displayFinancialStatus") or "").upper() == "REFUNDED":
        return "Shopify reports the order fully REFUNDED with no cancellation"
    if _every_line_removed(node):
        return ("every line item is at currentQuantity 0 on Shopify -- "
                "nothing is left to fulfil")
    return ""


def _every_line_removed(node):
    """Whether Shopify has taken every line off this order.

    The third way an order ends, and the one that hides behind a misleading
    status. Refunding an order line by line rather than in one go leaves
    displayFinancialStatus at PARTIALLY_REFUNDED even once the last line is
    gone -- that field describes the money, not whether anything remains to
    ship. Confirmed live: an order reading PARTIALLY_REFUNDED, UNFULFILLED,
    not cancelled and not closed, whose only line item stood at
    currentQuantity 0, had been open here for eight months and 5724 hours
    past its fulfillment SLA.

    currentQuantity is the count still on the order after edits and
    refunds; quantity is what was originally ordered and never changes. So
    this asks the only question that matters -- is there anything left to
    send -- rather than trying to infer it from the refund state.

    Deliberately conservative in both directions. An order with no line
    items in the payload returns False rather than True: an empty list here
    means the query returned nothing useful, not that the order is empty,
    and cancelling on a failed read would be far worse than missing one.
    An order where any line still carries quantity is genuinely live, which
    is what keeps a real partial refund out of this branch.
    """
    nodes = ((node.get("lineItems") or {}).get("nodes")) or []
    if not nodes:
        return False
    return all((line.get("currentQuantity") or 0) <= 0 for line in nodes)


def _sync_risk(node, by_legacy_id, summary):
    """Record Shopify's fraud verdict on the Sales Order, and keep it current.

    The order is created by the orders/create webhook, whose payload has no risk
    block, and the pull that does carry it skips an order that already exists. So an
    order created by webhook -- the normal case -- never had a verdict stored, and
    the fraud hold, which reads it, never saw a risky order. Shopify also assesses an
    order after creating it, so a verdict can change from PENDING or LOW to HIGH; the
    latest one is always written, since it is Shopify's fact and not a decision.

    A direct field write, like the financial status above. An order Shopify has not
    assessed at all is left alone.
    """
    if "risk" not in node:
        return
    so_name = by_legacy_id.get(str(node.get("legacyResourceId") or ""))
    if not so_name or not frappe.db.has_column("Sales Order", "sh_risk_level"):
        return
    from alaiy_os_connector_shopify.shopify.order.utils import _format_risk_detail, _risk_from_node

    risk = _risk_from_node(node.get("risk"))
    if not risk["risk_level"] and not risk["risk_recommendation"]:
        return
    current = frappe.db.get_value(
        "Sales Order", so_name, ["sh_risk_level", "sh_risk_recommendation"], as_dict=True) or {}
    if ((current.get("sh_risk_level") or "") == risk["risk_level"]
            and (current.get("sh_risk_recommendation") or "") == risk["risk_recommendation"]):
        return
    frappe.db.set_value("Sales Order", so_name, {
        "sh_risk_level": risk["risk_level"],
        "sh_risk_recommendation": risk["risk_recommendation"],
        "sh_risk_detail": _format_risk_detail(risk["risk_assessments"]),
    }, update_modified=False)
    frappe.db.commit()  # nosemgrep -- each order is independent; one bad row must not roll back the batch
    summary["risk_updated"] = summary.get("risk_updated", 0) + 1


def _sync_financial_status(node, by_legacy_id, summary):
    """Bring Sales Order.sh_financial_status in line with Shopify.

    Refunds are the reason this exists. The refund webhook is the fast path
    and creates the Credit Note; this is the backstop that makes sure the
    ORDER still reflects the refund even when no webhook arrived, because
    the Returns page reads the order's own status rather than the credit
    note (most refunds never produce one -- the webhook only does when a
    Sales Invoice already existed to return against).

    A direct field write, not a document save: this is a status Shopify
    owns, no hook needs to fire for it, and saving a submitted Sales Order
    to change one custom field risks a TimestampMismatch against whatever
    else is touching that row.
    """
    status = (node.get("displayFinancialStatus") or "").lower()
    if not status:
        return
    so_name = by_legacy_id.get(str(node.get("legacyResourceId") or ""))
    if not so_name:
        return
    if (frappe.db.get_value("Sales Order", so_name, "sh_financial_status") or "") == status:
        return

    frappe.db.set_value("Sales Order", so_name, "sh_financial_status", status,
                        update_modified=False)
    frappe.db.commit()  # nosemgrep -- each order is independent; one bad row must not roll back the batch
    summary["financial_status_updated"] = summary.get("financial_status_updated", 0) + 1
    if status in ("refunded", "partially_refunded"):
        summary["refunds_found"] = summary.get("refunds_found", 0) + 1


def sync_order_status(limit=None):
    """Apply Shopify's own order state to Sales Orders. Safe on a schedule.

    Today this cancels what Shopify has cancelled -- the one divergence that
    silently corrupts state rather than just delaying it. The financial and
    fulfillment statuses are fetched alongside so adding a check for either is
    a branch here rather than another Shopify round-trip.

    Returns a summary rather than raising: runs unattended, and a Shopify-side
    failure must not take down the rest of the scheduler tick.
    """
    return connections_summary("order status",
                               lambda name: _sync_order_status_for(name, limit))


def _sync_order_status_for(connection_name, limit=None):
    """One store's pass. See sync_order_status."""
    settings = frappe.get_cached_doc(connections.DOCTYPE, connection_name)

    open_orders = _open_shopify_orders(limit, connection_name)
    summary = {"ok": True, "checked": len(open_orders), "cancelled": 0, "failed": 0,
               "financial_status_updated": 0, "refunds_found": 0, "risk_updated": 0}
    if not open_orders:
        return summary

    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
    from alaiy_os_connector_shopify.shopify.order.webhook import _cancel_sales_order

    # This store's own credentials. Built bare, every store's pass would
    # call the default store's shop.
    client = ShopifyGraphQLClient(settings)
    by_legacy_id = {str(o.sh_shopify_order_id): o.name for o in open_orders}
    ids = list(by_legacy_id)

    for start in range(0, len(ids), _BATCH):
        chunk = ids[start:start + _BATCH]
        gids = [f"gid://shopify/Order/{oid}" for oid in chunk]
        try:
            data = _execute_with_retry(client, _ORDER_STATUS_QUERY, {"ids": gids})
        except Exception:
            summary["failed"] += len(chunk)
            frappe.log_error(
                title="Shopify: order status poll failed for a batch",
                message=f"Order ids: {chunk}\n\n{frappe.get_traceback()}",
            )
            continue

        for node in data.get("nodes") or []:
            if not node:
                continue
            # Write back what Shopify says about the money, whether or not
            # this order is finished. The query already carried
            # displayFinancialStatus and nothing read it into the Sales
            # Order, so a refund that arrived without a webhook -- dropped,
            # fired while the connector was disabled, or issued before the
            # order was imported -- never reached sh_financial_status. The
            # admin Returns page keys off exactly that field, so those
            # orders were refunded on Shopify and absent from Returns here.
            _sync_financial_status(node, by_legacy_id, summary)
            _sync_risk(node, by_legacy_id, summary)

            reason = _finished_on_shopify(node)
            if not reason:
                continue
            so_name = by_legacy_id.get(str(node.get("legacyResourceId") or ""))
            if not so_name:
                continue
            # Re-read rather than trusting the list: a webhook may have
            # cancelled it since, and cancelling twice throws.
            if frappe.db.get_value("Sales Order", so_name, "docstatus") != 1:
                continue
            try:
                _cancel_sales_order(so_name)
                summary["cancelled"] += 1
                frappe.logger().info(
                    f"Shopify order reconcile: cancelled {so_name} ({reason})"
                )
            except Exception:
                # _cancel_sales_order already logs what it can explain (a
                # linked invoice that cannot be cancelled, a lost race).
                # Anything here is unexpected and must not stop the remaining
                # orders in this run from being corrected.
                summary["failed"] += 1
                frappe.db.rollback()
                frappe.log_error(
                    title=f"Shopify: order reconcile failed for {so_name}",
                    message=frappe.get_traceback(),
                )

    return summary


def connections_summary(label, run):
    """
    Run a scheduled sweep once per enabled store, keeping each store's result.

    connections.for_each does the isolation -- one store's failure is logged
    against that store and the rest still run -- but returns nothing, and both
    of these sweeps report a summary that the desk and the tests read. This
    keeps that shape: a dict per store, plus the bench-wide "ok" the single-
    store callers already expect.
    """
    results = {}

    def one(name):
        results[name] = run(name)

    connections.for_each(label, one)
    if not results:
        return {"ok": False, "reason": "connector disabled"}
    if len(results) == 1:
        # A single-store bench gets exactly the summary it always got.
        return next(iter(results.values()))
    return {"ok": True, "by_connection": results}


def sync_refund_status(limit=500):
    """Ask Shopify which orders it considers refunded, and record it.

    sync_order_status above only looks at orders still OPEN here, because
    its job is to close the ones Shopify has finished. Refunds are the
    opposite case: they land overwhelmingly on orders that are delivered
    and Completed, which that sweep deliberately never asks about. So a
    refund with no webhook -- dropped, fired while the connector was off,
    or issued before the order was imported -- left the order reading paid
    forever and never appeared on the admin Returns page, which keys off
    sh_financial_status.

    Reads and records only. It does NOT create a Credit Note or reverse
    stock: that is handle_refund_webhook's job and it needs the refund's
    line-item breakdown to do it correctly. Inventing one from an
    order-level status would guess at quantities. This makes the refund
    visible; a human decides what to do about it.

    Least-recently-checked first, so a large history is covered across
    several runs rather than one unbounded pass.
    """
    return connections_summary("refund status",
                               lambda name: _sync_refund_status_for(name, limit))


def _sync_refund_status_for(connection_name, limit=500):
    """One store's pass. See sync_refund_status."""
    settings = frappe.get_cached_doc(connections.DOCTYPE, connection_name)

    # Everything Shopify might have refunded that we do not already know is
    # refunded. docstatus 1 only -- a cancelled order's money is settled by
    # the cancel path, and a draft was never paid.
    rows = frappe.get_all(
        "Sales Order",
        filters=owned_by("Sales Order", connection_name, {
            "docstatus": 1,
            "sh_shopify_order_id": ["is", "set"],
            "sh_financial_status": ["not in", ["refunded", "partially_refunded", "voided"]],
        }),
        fields=["name", "sh_shopify_order_id"],
        order_by="modified asc",
        limit=limit,
    )
    summary = {"ok": True, "checked": len(rows), "refunds_found": 0,
               "financial_status_updated": 0, "failed": 0}
    if not rows:
        return summary

    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient

    # This store's own credentials. Built bare, every store's pass would
    # call the default store's shop.
    client = ShopifyGraphQLClient(settings)
    by_legacy_id = {str(r.sh_shopify_order_id): r.name for r in rows}
    ids = list(by_legacy_id)

    for start in range(0, len(ids), _BATCH):
        chunk = ids[start:start + _BATCH]
        gids = [f"gid://shopify/Order/{oid}" for oid in chunk]
        try:
            data = _execute_with_retry(client, _ORDER_STATUS_QUERY, {"ids": gids})
        except Exception:
            summary["failed"] += len(chunk)
            frappe.log_error(
                title="Shopify: refund status poll failed for a batch",
                message=repr(chunk) + chr(10) + frappe.get_traceback(),
            )
            continue

        for node in data.get("nodes") or []:
            if not node:
                continue
            _sync_financial_status(node, by_legacy_id, summary)

    return summary
