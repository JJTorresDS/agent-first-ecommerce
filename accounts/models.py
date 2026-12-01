import hashlib
import secrets
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models.functions import Lower
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

IMPERSONATOR_SESSION_KEY = "impersonator_id"


class Organization(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class OrganizationApiKey(models.Model):
    """The one key another service of the owner's uses to call Vimple for this organization.

    Looked up by its sha256 on each call; kept encrypted too, so owners can copy it later. Never rendered whole.
    """

    PREFIX = "vk_"

    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name="api_key")
    key_hash = models.CharField(max_length=64, unique=True)
    key_encrypted = models.TextField()
    last4 = models.CharField(max_length=4)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "accounts_organization_api_key"

    def __str__(self):
        return f"{self.organization} {self.masked()}"

    @staticmethod
    def hash_of(raw):
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def generate(cls, organization, user):
        """A new key for the organization; the old one, if any, stops working at once. Returns the raw key."""
        from meli.tokens import encrypt_secret

        raw = cls.PREFIX + secrets.token_urlsafe(32)
        with transaction.atomic():
            cls.objects.filter(organization=organization).delete()
            cls.objects.create(
                organization=organization,
                key_hash=cls.hash_of(raw),
                key_encrypted=encrypt_secret(raw),
                last4=raw[-4:],
                created_by=user,
            )
        return raw

    @classmethod
    def matching(cls, raw):
        if not raw or not raw.startswith(cls.PREFIX):
            return None
        return cls.objects.select_related("organization").filter(key_hash=cls.hash_of(raw)).first()

    def value(self):
        """The raw key, or "" when it was encrypted with another SECRET_KEY (a laptop against Render's database)."""
        from cryptography.fernet import InvalidToken

        from meli.tokens import decrypt_secret

        try:
            return decrypt_secret(self.key_encrypted)
        except InvalidToken:
            return ""

    def masked(self):
        return f"{self.PREFIX}{'•' * 12}{self.last4}"


class TenantModel(models.Model):
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="%(app_label)s_%(class)s_set",
    )

    class Meta:
        abstract = True


class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        CONTRIBUTOR = "contributor", "Contributor"
        OPERATOR = "operator", "Operator"
        VIEWER = "viewer", "Viewer"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    role = models.CharField(max_length=32, choices=Role.choices, default=Role.OWNER)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "organization"],
                name="uniq_user_organization",
            ),
        ]

    def __str__(self):
        return f"{self.user} {self.organization}"


class Invitation(models.Model):
    """An email invited to an organization before that person has signed up."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="invitations",
    )
    email = models.CharField(max_length=254)
    role = models.CharField(
        max_length=32,
        choices=[
            (Membership.Role.ADMIN, Membership.Role.ADMIN.label),
            (Membership.Role.CONTRIBUTOR, Membership.Role.CONTRIBUTOR.label),
        ],
        default=Membership.Role.CONTRIBUTOR,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invitation"
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                "organization",
                name="uniq_invitation_org_email",
            ),
        ]

    def __str__(self):
        return f"{self.email} {self.organization}"


_MEMBER_ROLES = {Membership.Role.ADMIN, Membership.Role.CONTRIBUTOR}


def can_manage_members(membership):
    return membership is not None and membership.role in {
        Membership.Role.OWNER,
        Membership.Role.ADMIN,
    }


def can_connect_mercadolibre(membership):
    return can_manage_members(membership)


def add_organization_member(organization, email, role):
    """Attach an existing user, or store an invitation for a later signup."""
    email = (email or "").strip()
    if not email:
        raise ValueError("Enter an email address.")
    if role not in _MEMBER_ROLES:
        raise ValueError("Choose admin or contributor.")
    user = get_user_model().objects.filter(email__iexact=email).order_by("pk").first()
    if user is not None:
        membership = Membership.objects.filter(
            user=user,
            organization=organization,
        ).first()
        if membership is None:
            membership = Membership.objects.create(
                user=user,
                organization=organization,
                role=role,
            )
        elif membership.role != Membership.Role.OWNER:
            membership.role = role
            membership.save(update_fields=["role"])
        Invitation.objects.filter(
            organization=organization,
            email__iexact=email,
        ).delete()
        return membership
    invitation = Invitation.objects.filter(
        organization=organization,
        email__iexact=email,
    ).first()
    if invitation is None:
        invitation = Invitation.objects.create(
            organization=organization,
            email=email,
            role=role,
        )
    else:
        invitation.role = role
        invitation.save(update_fields=["role"])
    return invitation


def claim_invitations(user):
    """Join every organization that invited this email and activate the first."""
    email = (getattr(user, "email", "") or "").strip()
    if not email:
        return []
    invitations = list(
        Invitation.objects.filter(email__iexact=email)
        .select_related("organization")
        .order_by("pk")
    )
    if not invitations:
        return []
    memberships = []
    for invitation in invitations:
        membership = Membership.objects.filter(
            user=user,
            organization=invitation.organization,
        ).first()
        if membership is None:
            membership = Membership.objects.create(
                user=user,
                organization=invitation.organization,
                role=invitation.role,
            )
        elif membership.role != Membership.Role.OWNER:
            membership.role = invitation.role
            membership.save(update_fields=["role"])
        memberships.append(membership)
    Invitation.objects.filter(pk__in=[item.pk for item in invitations]).delete()
    ensure_profile(user, memberships[0].organization)
    return memberships


class AppAccess(TenantModel):
    class App(models.TextChoices):
        TASKS = "tasks", "Tasks"
        CASHFLOW = "cashflow", "Cashflow"
        CATALOG = "catalog", "Catalog"
        PURCHASING = "purchasing", "Purchasing"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="app_access",
    )
    app = models.CharField(max_length=32, choices=App.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "app", "organization"],
                name="uniq_user_app_organization",
            ),
        ]

    def __str__(self):
        return f"{self.user} {self.app}"


class Profile(TenantModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    display_name = models.CharField(max_length=200, blank=True)
    avatar_url = models.URLField(max_length=2048, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.display_name or self.user.email or self.user.get_username()


# Bumped by every membership, profile or organization write in this process, so a
# user's cached memberships are read again after a switch, a join or a removal.
_membership_writes = 0


@receiver([post_save, post_delete], sender=Membership)
@receiver([post_save, post_delete], sender=Profile)
@receiver([post_save, post_delete], sender=Organization)
def _forget_memberships(**kwargs):
    global _membership_writes
    _membership_writes += 1


def memberships_for(user):
    """The user's memberships by organization name, in one query, kept on the user for the request.

    Each Postgres query costs a network round trip; the view, apps_for and the nav all read these.
    """
    if not getattr(user, "is_authenticated", False):
        return []
    cached = getattr(user, "_memberships_cache", None)
    if cached is not None and cached[0] == _membership_writes:
        return cached[1]
    writes = _membership_writes
    rows = list(
        Membership.objects.filter(user=user)
        .select_related("organization")
        .order_by("organization__name", "pk")
    )
    user._memberships_cache = (writes, rows)
    return rows


def membership_for(user):
    memberships = memberships_for(user)
    if not memberships:
        return None
    profile = _profile_for(user)
    if profile is not None and profile.organization_id:
        for membership in memberships:
            if membership.organization_id == profile.organization_id:
                return membership
    return min(memberships, key=lambda membership: membership.pk)


def _profile_for(user):
    try:
        return user.profile
    except Profile.DoesNotExist:
        return None


_app_access_writes = 0


@receiver([post_save, post_delete], sender=AppAccess)
def _forget_apps(**kwargs):
    global _app_access_writes
    _app_access_writes += 1


def apps_for(user, membership=None):
    """The apps this user can open in the active organization, in one query, kept on the user for the request.

    require_app, the nav and a view's own checks all ask; any AppAccess write clears it.
    """
    if not getattr(user, "is_authenticated", False):
        return set()
    if user.is_superuser:
        return set(AppAccess.App.values)
    membership = membership or membership_for(user)
    if membership is None:
        return set()
    cached = getattr(user, "_apps_cache", None)
    key = (_app_access_writes, membership.organization_id)
    if cached is not None and cached[0] == key:
        return set(cached[1])
    apps = set(
        AppAccess.objects.filter(
            user=user,
            organization=membership.organization,
        ).values_list("app", flat=True)
    )
    user._apps_cache = (key, frozenset(apps))
    return apps


def user_can_open(user, app, membership=None):
    return app in apps_for(user, membership)


def can_edit_products(membership):
    """Catalog and purchasing: everyone with access reads, owners and admins edit."""
    return can_manage_members(membership)


def grant_access_task(user, organization):
    from django.contrib.auth import get_user_model

    from tasks.models import Task

    admin = get_user_model().objects.filter(is_superuser=True).order_by("pk").first()
    who = user.email or user.get_username()
    return Task.objects.create(
        organization=organization,
        email_address=who,
        task_title=f"Grant access to {who}",
        assignee=admin.email if admin and admin.email else "",
        status=Task.Status.TODO,
    )


def ensure_profile(user, organization):
    profile, _ = Profile.objects.get_or_create(
        user=user,
        defaults={"organization": organization},
    )
    if profile.organization_id != organization.id:
        profile.organization = organization
        profile.save(update_fields=["organization", "updated_at"])
    # membership_for reads user.profile; keep it on this row, not one loaded earlier.
    user.profile = profile
    return profile


def assign_default_organization(user):
    """Give a user with no membership an organization named default."""
    existing = Membership.objects.filter(user=user).select_related("organization").first()
    if existing:
        return existing.organization
    organization = Organization.objects.create(name="default")
    Membership.objects.create(
        user=user,
        organization=organization,
        role=Membership.Role.OWNER,
    )
    ensure_profile(user, organization)
    grant_access_task(user, organization)
    return organization


def create_owned_organization(user, name):
    organization = Organization.objects.create(name=name)
    Membership.objects.create(
        user=user,
        organization=organization,
        role=Membership.Role.OWNER,
    )
    ensure_profile(user, organization)
    _copy_google_profile(user)
    grant_access_task(user, organization)
    return organization


def _copy_google_profile(user):
    from allauth.socialaccount.models import SocialAccount

    account = SocialAccount.objects.filter(user=user, provider="google").first()
    if account is None:
        return
    extra = account.extra_data or {}
    profile = user.profile
    name = (extra.get("name") or "").strip()
    picture = (extra.get("picture") or "").strip()
    if name:
        profile.display_name = name
    if picture:
        profile.avatar_url = picture
    if name or picture:
        profile.save(update_fields=["display_name", "avatar_url", "updated_at"])
