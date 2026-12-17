"""GET /api/mercadopago/token: an organization's Mercado Pago access token, for another service of the owner's.

Same contract as GET /api/meli/token: the organization's API key (accounts.OrganizationApiKey) as a Bearer
token, the organization named in the query, a key only ever reaching its own organization. Vimple keeps
renewing the token itself (refresh tokens work once and are shared across the account's organizations), so
the refresh token never leaves.
"""

import logging
from datetime import datetime

from cryptography.fernet import InvalidToken
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError

from accounts.models import OrganizationApiKey
from meli.token_api import OrganizationKeyAuth
from tasks.api import _organization_or_404

from .client import MercadoPagoError, describe_failure
from .models import MercadoPagoAccount

logger = logging.getLogger(__name__)

router = Router(tags=["Mercado Pago"])


class TokenOut(Schema):
    access_token: str
    token_type: str
    expires_at: datetime
    mp_user_id: str


@router.get("/token", response=TokenOut, auth=OrganizationKeyAuth())
def mercadopago_token(request, organization: str):
    key = request.auth
    named = _organization_or_404(organization)
    if named.pk != key.organization_id:
        # Same answer as an unknown id: the key doesn't confirm another organization exists.
        raise HttpError(404, "Not Found")
    account = MercadoPagoAccount.objects.filter(organization_id=key.organization_id).first()
    if account is None:
        raise HttpError(404, "Mercado Pago isn't connected for this organization.")
    try:
        access_token = account.fresh_access_token()
    except (InvalidToken, MercadoPagoError, OSError, ValueError) as error:
        logger.warning("Mercado Pago token for %s not issued: %s", key.organization_id, describe_failure(error))
        reason = error.message if isinstance(error, MercadoPagoError) else describe_failure(error)
        raise HttpError(503, f"The Mercado Pago token isn't available: {reason}") from None
    OrganizationApiKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
    logger.info("Mercado Pago token issued to the API key of %s", key.organization_id)
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_at": account.expires_at,
        "mp_user_id": account.mp_user_id,
    }
