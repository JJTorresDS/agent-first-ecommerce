from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction

from .models import MAX_IMAGES, Combo, ComboImage, ProductImage

_URL = URLValidator(schemes=["http", "https"])


def clean_urls(urls):
    """The picture URLs in order, without blanks or repeats. ValidationError for a bad one or more than 10."""
    kept = []
    for url in urls:
        url = (url or "").strip()
        if not url or url in kept:
            continue
        try:
            _URL(url)
        except ValidationError:
            raise ValidationError(f"Not a picture URL: {url[:80]}") from None
        if len(url) > 1024:
            raise ValidationError("A picture URL can be at most 1024 characters.")
        kept.append(url)
    if len(kept) > MAX_IMAGES:
        raise ValidationError(f"Use at most {MAX_IMAGES} pictures.")
    return kept


@transaction.atomic
def set_images(owner, urls):
    """Replace a product's or combo's pictures. The first becomes image_url, so the two never disagree.

    An empty list leaves image_url as it is (a product or combo always has a main picture).
    """
    urls = clean_urls(urls)
    model, key = (ComboImage, "combo") if isinstance(owner, Combo) else (ProductImage, "product")
    model.objects.filter(organization_id=owner.organization_id, **{key: owner}).delete()
    model.objects.bulk_create(
        [
            model(organization_id=owner.organization_id, url=url, position=position, **{key: owner})
            for position, url in enumerate(urls)
        ]
    )
    if urls and owner.image_url != urls[0]:
        owner.image_url = urls[0]
        owner.save(update_fields=["image_url", "updated_at"])
    return urls
