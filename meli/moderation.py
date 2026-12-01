"""Moderated listings (status under_review): why Mercado Libre took them down, read in the worker.

Mercado Libre answers why in /moderations/infractions/<seller>?related_item_id=<item>. A forbidden item can't
come back: the seller lists a corrected copy instead (Flagged tab → Fix and relist, meli/listing_copy.py).
The item's description is read with it, so the AI proposal has it and pages never call Mercado Libre.
"""

import logging

from django.db import transaction
from django.utils import timezone

from .client import describe_failure, fetch_infractions, fetch_item_description
from .models import MeliListing, MeliModeration

logger = logging.getLogger(__name__)

FLAGGED = "under_review"
SUB_STATUS_LABELS = {
    "forbidden": "Removed by Mercado Libre",
    "warning": "Warning",
    "waiting_for_patch": "Waiting for your fix",
    "held": "Held for review",
    "pending_documentation": "Documents requested",
    "paused_by_seller": "Paused by you",
}
# Text fields an infraction may carry, in the order they're shown.
TEXT_KEYS = ("reason", "remedy", "filter_subgroup", "element_type", "type")


def _words(value):
    """An infraction field as text: a string, or a dict's description/name/text."""
    if isinstance(value, dict):
        for key in ("description", "name", "text", "title", "id"):
            if value.get(key):
                return str(value[key])
        return ""
    if isinstance(value, list):
        return ", ".join(text for text in (_words(item) for item in value) if text)
    return "" if value is None else str(value)


def summary(infraction):
    """{reason, remedy, kind, date}: what the page and the AI read from one infraction."""
    return {
        "reason": _words(infraction.get("reason"))[:500],
        "remedy": _words(infraction.get("remedy"))[:500],
        "kind": _words(infraction.get("filter_subgroup") or infraction.get("element_type") or infraction.get("type"))[:120],
        "date": str(infraction.get("date_created") or "")[:40],
    }


def sub_status_labels(sub_status):
    return [SUB_STATUS_LABELS.get(str(item), str(item).replace("_", " ").capitalize()) for item in sub_status or []]


def read_moderations(organization, item_ids):
    """Read why each item was moderated, and its description, into MeliModeration."""
    from .listings import _reason
    from .postsale import _account_for

    item_ids = [str(item) for item in item_ids if item][:50]
    account = _account_for(organization)
    if account is None:
        MeliModeration.objects.filter(organization=organization, item_id__in=item_ids).update(
            state=MeliModeration.State.FAILED, error="Mercado Libre isn't connected."
        )
        return 0
    try:
        token = account.fresh_access_token()
    except Exception as error:
        logger.warning("Moderations not read for %s: %s", organization.pk, describe_failure(error))
        MeliModeration.objects.filter(organization=organization, item_id__in=item_ids).update(
            state=MeliModeration.State.FAILED, error=_reason(error)[:300]
        )
        return 0
    read = 0
    for item_id in item_ids:
        try:
            infractions = fetch_infractions(token, account.meli_user_id, item_id)
            description = fetch_item_description(token, item_id)
        except Exception as error:
            # One item that can't be read keeps its reason on its row; the others still read.
            logger.warning("Moderation of %s not read for %s: %s", item_id, organization.pk, describe_failure(error))
            MeliModeration.objects.update_or_create(
                organization=organization, item_id=item_id,
                defaults={"state": MeliModeration.State.FAILED, "error": _reason(error)[:300]},
            )
            continue
        MeliModeration.objects.update_or_create(
            organization=organization, item_id=item_id,
            defaults={
                "state": MeliModeration.State.OK,
                "error": "",
                "infractions": infractions[:20],
                "description": description[:50000],
                "fetched_at": timezone.now(),
            },
        )
        read += 1
    return read


def dispatch_moderations(organization, item_ids):
    """Queue reading these items' moderations on the drafts queue. Items already being read are left."""
    from .jobs import dispatch_drafts_job

    item_ids = list(dict.fromkeys(str(item) for item in item_ids if item))
    busy = {row.item_id for row in MeliModeration.objects.filter(organization=organization, item_id__in=item_ids) if row.busy()}
    queued = [item for item in item_ids if item not in busy][:50]
    if not queued:
        return []
    for item_id in queued:
        MeliModeration.objects.update_or_create(
            organization=organization, item_id=item_id, defaults={"state": MeliModeration.State.QUEUED, "error": ""}
        )
    dispatch_drafts_job(organization, "moderations", item_ids=queued)
    return queued


def queue_newly_flagged(organization, before, items):
    """After a sync or an items webhook: read why for items that just turned under_review.

    before: {item_id: status} as stored before this write.
    """
    flagged = [
        item_id for item_id, item in items.items()
        if item and item.get("status") == FLAGGED and before.get(item_id) != FLAGGED
    ]
    if flagged:
        transaction.on_commit(lambda: dispatch_moderations(organization, flagged))


def flagged_listings(organization):
    """This organization's moderated listing rows, one per item (variations of an item are one item)."""
    rows = {}
    for row in MeliListing.objects.filter(organization=organization, status=FLAGGED).select_related("product", "combo").order_by(
        "-meli_updated_at", "item_id", "variation_id"
    ):
        rows.setdefault(row.item_id, row)
    return list(rows.values())


def flagged_count(organization):
    """Items under review, for the bell and the sidebar: one query."""
    from django.core.cache import cache

    if organization is None:
        return 0
    key = flagged_key(organization.pk)
    count = cache.get(key)
    if count is None:
        count = MeliListing.objects.filter(organization=organization, status=FLAGGED).values("item_id").distinct().count()
        # Listing writes clear it (store_items); this only bounds a write that didn't.
        cache.set(key, count, 5 * 60)
    return count


def flagged_key(organization_id):
    return f"meli:flagged-count:{organization_id}"


def forget_flagged(organization_id):
    from django.core.cache import cache

    cache.delete(flagged_key(organization_id))


def family_of(listing):
    """The family a moderated item belongs to: variations made as separate items share a family_name."""
    payload = listing.payload or {}
    return str(payload.get("family_name") or listing.title or listing.item_id).strip()
