from uuid import uuid4

from django.conf import settings
from django.db import models


class Publication(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    publisher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    source_id = models.UUIDField(unique=True)


class Release(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name="releases")
    number = models.PositiveIntegerField()
    digest = models.CharField(max_length=64)
    recipe = models.JSONField()
    name = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["publication", "number"], name="number_per_publication"),
            models.UniqueConstraint(fields=["publication", "digest"], name="content_per_publication"),
        ]


class Share(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    release = models.ForeignKey(Release, on_delete=models.PROTECT, related_name="shares")
    sharer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["release", "sharer"], name="link_per_sharer_release")]


class Adoption(models.Model):
    installer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name="adoptions")
    share = models.ForeignKey(Share, on_delete=models.PROTECT, related_name="adoptions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["installer", "publication"], name="one_user_per_publication")]
