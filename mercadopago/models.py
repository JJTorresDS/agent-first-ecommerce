from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

from meli.tokens import decrypt_secret, encrypt_secret


class MercadoPagoAccount(models.Model):
    """One Mercado Pago account connected to an organization (OAuth).

    An account may be connected to several organizations. Each keeps its own row, and new tokens go to
    every row with that mp_user_id, because a refresh token works only once.
    """

    organization = models.OneToOneField(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="mercadopago_account",
    )
    mp_user_id = models.CharField(max_length=64, db_index=True)
    access_token = models.TextField()
    refresh_token = models.TextField(blank=True)
    expires_at = models.DateTimeField()
    # Who connected it: the uploader of the movements it imports into Cashflow.
    connected_by = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mercadopago_account"

    def __str__(self):
        return self.mp_user_id

    def store_token_response(self, payload):
        from meli.client import expires_at_from

        self.access_token = encrypt_secret(payload.get("access_token") or "")
        refresh = payload.get("refresh_token")
        if refresh:
            self.refresh_token = encrypt_secret(refresh)
        if payload.get("user_id") is not None:
            self.mp_user_id = str(payload["user_id"])
        self.expires_at = expires_at_from(payload.get("expires_in"))

    def _is_fresh(self):
        # Tokens last 180 days: renew a day ahead.
        return self.expires_at > timezone.now() + timedelta(days=1)

    def _siblings(self):
        return MercadoPagoAccount.objects.filter(mp_user_id=self.mp_user_id)

    def share_tokens(self):
        """Give every organization connected to this account this row's tokens."""
        self._siblings().exclude(pk=self.pk).update(
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            expires_at=self.expires_at,
            updated_at=timezone.now(),
        )

    def fresh_access_token(self):
        if self._is_fresh():
            return decrypt_secret(self.access_token)
        from .client import refresh_access_token

        with transaction.atomic():
            list(self._siblings().select_for_update().order_by("pk"))
            self.refresh_from_db(fields=["access_token", "refresh_token", "expires_at"])
            if not self._is_fresh():
                self.store_token_response(refresh_access_token(decrypt_secret(self.refresh_token)))
                self.save(update_fields=["access_token", "refresh_token", "expires_at", "updated_at"])
                self.share_tokens()
        return decrypt_secret(self.access_token)


class MercadoPagoImport(models.Model):
    """The organization's import of Mercado Pago's released-money report into Cashflow.

    synced_until is where the next import starts. A report Mercado Pago is still preparing keeps its
    task_id and range (waiting), so the next run picks it up instead of asking for another.
    """

    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        WAITING = "waiting", "Waiting for Mercado Pago"
        OK = "ok", "Done"
        FAILED = "failed", "Failed"

    organization = models.OneToOneField(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="mercadopago_import",
    )
    state = models.CharField(max_length=16, choices=State.choices, blank=True)
    error = models.TextField(blank=True)
    task_id = models.BigIntegerField(null=True, blank=True)
    range_begin = models.DateTimeField(null=True, blank=True)
    range_end = models.DateTimeField(null=True, blank=True)
    synced_until = models.DateTimeField(null=True, blank=True)
    rows = models.PositiveIntegerField(default=0)
    created = models.PositiveIntegerField(default=0)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mercadopago_import"

    def busy(self):
        """Queued or running, unless it has been stuck for longer than an import can take."""
        if self.state not in {self.State.QUEUED, self.State.RUNNING}:
            return False
        return self.updated_at > timezone.now() - timedelta(minutes=30)
