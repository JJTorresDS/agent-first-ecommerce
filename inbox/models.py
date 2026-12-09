import uuid
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models import F, Q

from accounts.models import TenantModel

BUENOS_AIRES = ZoneInfo("America/Argentina/Buenos_Aires")


class Channel(models.TextChoices):
    MELI_ITEM_QUESTIONS = "meli-itemquestions", "meli-itemquestions"
    MELI_POSTSALES = "meli-postsales", "meli-postsales"


def waiting_q(prefix=""):
    """Chats waiting for the seller: the channel says a reply is due, and nothing arrived the user marked read.

    needs_reply is the channel's own state, rewritten on every sync; read_at is the user's.
    A message newer than read_at makes the chat wait again.
    """
    return Q(**{f"{prefix}needs_reply": True}) & (
        Q(**{f"{prefix}read_at__isnull": True}) | Q(**{f"{prefix}last_message_at__gt": F(f"{prefix}read_at")})
    )


class Conversation(TenantModel):
    """One source thread, such as a single Mercado Libre question."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.CharField(max_length=32)
    external_id = models.CharField(max_length=64)
    title = models.CharField(max_length=200, blank=True)
    preview = models.CharField(max_length=200, blank=True)
    link_url = models.CharField(max_length=512, blank=True)
    needs_reply = models.BooleanField(default=False)
    read_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Marked read in Vimple up to this time. Only the inbox reads it; Mercado Libre is not told.",
    )
    last_message_at = models.DateTimeField(null=True, blank=True)
    counterpart_id = models.CharField(
        max_length=64,
        blank=True,
        help_text="Who the replies go to on the channel, such as the Mercado Libre buyer.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-needs_reply", "-last_message_at", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "channel", "external_id"],
                name="inbox_conversation_source",
            )
        ]

    def __str__(self):
        return f"{self.channel}:{self.external_id}"

    @property
    def is_waiting(self):
        """waiting_q for one row already loaded."""
        if not self.needs_reply:
            return False
        if self.read_at is None:
            return True
        return self.last_message_at is not None and self.last_message_at > self.read_at

    def safe_link(self):
        if self.link_url.startswith(("http://", "https://")):
            return self.link_url
        return ""


class Message(TenantModel):
    """One bubble in a conversation."""

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    direction = models.CharField(max_length=16)
    body = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    external_id = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sent_at", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "external_id"],
                name="inbox_message_source",
            )
        ]

    def __str__(self):
        return self.external_id

    def is_pending(self):
        return self.external_id == "pending"

    def sent_label(self):
        if self.sent_at is None:
            return ""
        return self.sent_at.astimezone(BUENOS_AIRES).strftime("%Y-%m-%d %H:%M")
