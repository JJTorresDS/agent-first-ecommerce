"""{% swap_region %}: a form that posts back to its own page updates only its card.

    <form method="post" {% swap_region "stock-card" %}>
    <form method="post" {% swap_region "product-main" also="product-media" %}>

The form posts as before (same action, submitter, CSRF) and the view answers as before: a redirect
to the same page, or the page re-rendered with errors. htmx follows the redirect and keeps only the
element with that id (and the also= ones, space-separated) plus #flash, Django's notices.
Nothing else on the page reloads. base.html handles the rest: an answer from another page is opened
as a page, an error shows in #flash, and a swap fires region-saved {region} on body.

The form's own inner hx-* elements don't inherit any of this (hx-disinherit).
Registered as a template builtin: no {% load %} needed.
"""

from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def swap_region(region, also=""):
    extra = ",".join(f"#{name}" for name in also.split() if name)
    oob = "#flash" + (f",{extra}" if extra else "")
    return format_html(
        'hx-boost="true" hx-push-url="false" hx-target="#{0}" hx-select="#{0}" '
        'hx-swap="outerHTML show:none ignoreTitle:true" hx-select-oob="{1}" hx-disinherit="*" data-region="{0}"',
        region,
        oob,
    )


def partial_request(request):
    """An htmx request for a view's partial: not a swap_region form, whose answer must be the whole page
    (htmx follows the redirect with the same headers, HX-Boosted included, and keeps only the region)."""
    return request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"
