from datetime import timedelta
from pathlib import PurePosixPath
from uuid import uuid4

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from guardian.models import GroupObjectPermission, UserObjectPermission
from guardian.shortcuts import assign_perm, get_objects_for_user, get_users_with_perms

from ephios.core.models import Notification, UserProfile
from ephios.extra.colors import calculate_luminance, get_text_color_for_background
from ephios.extra.permissions import ObjectSupportingModelBackend, get_groups_with_perms
from ephios.modellogging.log import ModelFieldsLogConfig, register_model_for_logging

MAX_ATTACHMENT_SIZE = 30 * 1024 * 1024


def attachment_upload_path(instance, filename):
    clean_name = PurePosixPath(filename.replace("\\", "/")).name
    return f"deviations/attachments/{uuid4().hex}/{clean_name}"


class DeviationQuerySet(models.QuerySet):
    def viewable_by(self, user):
        """Report pages, exports and attachments share this one visibility gate."""
        if not user.is_authenticated:
            return self.none()
        visible = self.filter(
            models.Q(submitter=user) | models.Q(assigned_to=user)
        ) | get_objects_for_user(
            user,
            ["deviations.view_deviation", "deviations.change_deviation"],
            self,
            any_perm=True,
        )
        return visible.exclude(status=Deviation.Statuses.DRAFT).distinct()

    def with_related(self):
        return self.select_related("assigned_to", "submitter", "type", "subject_content_type")

    def open(self):
        # Reported, under review and in progress: the statuses that still wait for somebody.
        return self.filter(status__in=Deviation.Statuses.values[1:4])

    def for_subject(self, obj):
        """Deviations linked via GenericForeignKey to ``obj``."""
        return self.filter(
            subject_content_type=ContentType.objects.get_for_model(obj),
            subject_object_id=obj.pk,
        )

    def listed_for(self, user):
        """With what a row of the deviation list shows of each: whether the user handles it, and
        whether anyone but its handlers may see it."""
        handled = get_objects_for_user(user, "deviations.change_deviation", Deviation)
        return (
            self.with_related()
            .annotate(is_responsible=models.Q(pk__in=handled))
            .prefetch_related(
                models.Prefetch(
                    "group_object_permission_set",
                    queryset=GroupObjectPermission.objects.filter(
                        permission__codename="view_deviation"
                    ),
                    to_attr="view_permissions",
                )
            )
        )


class DeviationType(models.Model):
    """Its access and linked fields are what deviations of the type start out with."""

    class FieldMode(models.TextChoices):
        HIDDEN = "hidden", _("Hidden")
        OPTIONAL = "optional", _("Optional")
        REQUIRED = "required", _("Required")

    COMPANION_LINK_FIELDS = ("packing_plan", "equipment", "vehicle")
    LINK_FIELDS = ("reference", *COMPANION_LINK_FIELDS)

    title = models.CharField(_("title"), max_length=254)
    color = models.CharField(
        _("color"),
        max_length=7,
        default="#343a40",
        validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$", _("You need to enter a valid color"))],
    )
    reference_field = models.CharField(
        _("Reference"), max_length=16, choices=FieldMode.choices, default=FieldMode.OPTIONAL
    )
    packing_plan_field = models.CharField(
        _("Packing list"), max_length=16, choices=FieldMode.choices, default=FieldMode.OPTIONAL
    )
    equipment_field = models.CharField(
        _("Equipment"), max_length=16, choices=FieldMode.choices, default=FieldMode.OPTIONAL
    )
    vehicle_field = models.CharField(
        _("Vehicle"), max_length=16, choices=FieldMode.choices, default=FieldMode.HIDDEN
    )
    user_object_permission_set = GenericRelation(UserObjectPermission, object_id_field="object_pk")
    group_object_permission_set = GenericRelation(
        GroupObjectPermission, object_id_field="object_pk"
    )

    def __str__(self):
        return str(self.title)

    def field_mode(self, name):
        return getattr(self, f"{name}_field")

    @property
    def color_style(self):
        luminance = calculate_luminance((
            int(self.color[1:3], 16),
            int(self.color[3:5], 16),
            int(self.color[5:7], 16),
        ))
        text_color = get_text_color_for_background(luminance)
        return (
            f".deviationtype-{self.pk}-color{{background-color:{self.color};color:{text_color};}}"
        )


def a_week_ahead():
    return timezone.localdate() + timedelta(days=7)


class Deviation(models.Model):
    class Statuses(models.IntegerChoices):
        DRAFT = 0, _("Draft")
        REPORTED = 1, _("Reported")
        UNDER_REVIEW = 2, _("Under review")
        IN_PROGRESS = 3, _("In progress")
        RESOLVED = 4, _("Resolved")
        CLOSED = 5, _("Closed")

    class Priorities(models.IntegerChoices):
        CRITICAL = 1, _("Critical")
        HIGH = 2, _("High")
        NORMAL = 3, _("Normal")
        LOW = 4, _("Low")

    title = models.CharField(max_length=200, verbose_name=_("Title"))
    type = models.ForeignKey(
        DeviationType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        verbose_name=_("Category"),
    )
    subject_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="+",
        verbose_name=_("Subject type"),
    )
    subject_object_id = models.PositiveBigIntegerField(null=True, blank=True)
    subject = GenericForeignKey("subject_content_type", "subject_object_id")
    reference = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=_("Reference"),
        help_text=_("Optional item, vehicle, location, or reference this deviation concerns."),
    )
    priority = models.PositiveSmallIntegerField(
        choices=Priorities.choices, default=Priorities.NORMAL, verbose_name=_("Priority")
    )
    status = models.PositiveSmallIntegerField(
        choices=Statuses.choices, default=Statuses.REPORTED, verbose_name=_("Status")
    )
    due = models.DateField(null=True, blank=True, default=a_week_ahead, verbose_name=_("Due date"))
    description = models.TextField(verbose_name=_("Description"))
    # Preserve the reporter's address when no account exists or the account is deleted.
    submitter_email = models.EmailField(verbose_name=_("Reported by"))
    submitter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=False,
        db_index=False,
        related_name="reported_deviations",
        verbose_name=_("Reported by"),
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="assigned_deviations",
        verbose_name=_("Assigned to"),
    )
    notify = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="notified_deviations",
        verbose_name=_("Recipients"),
    )
    created = models.DateTimeField(default=timezone.now, verbose_name=_("Reported"))
    user_object_permission_set = GenericRelation(UserObjectPermission, object_id_field="object_pk")
    group_object_permission_set = GenericRelation(
        GroupObjectPermission, object_id_field="object_pk"
    )

    objects = DeviationQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["type"], name="deviation_type_idx"),
            models.Index(fields=["submitter"], name="deviation_submitter_idx"),
            models.Index(fields=["assigned_to"], name="deviation_assigned_to_idx"),
            models.Index(
                fields=["subject_content_type", "subject_object_id"],
                name="deviation_subject_idx",
            ),
        ]
        default_permissions = ("view", "change")
        ordering = ["-created", "-pk"]
        verbose_name = _("Deviation")
        verbose_name_plural = _("Deviations")

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("deviations:deviation_detail", args=[self.pk])

    @property
    def subject_label(self):
        if self.subject_content_type_id:
            model = self.subject_content_type.model_class()
            if model is not None:
                return str(model._meta.verbose_name).capitalize()
        return _("Subject")

    @property
    def subject_url(self):
        subject = self.subject
        if subject is not None and hasattr(subject, "get_absolute_url"):
            try:
                return subject.get_absolute_url()
            except Exception:
                return None
        return None

    def attachments(self, **comments):
        """The files on its comments, or on the comments these lookups name."""
        return DeviationAttachment.objects.filter(comment__in=self.comments.filter(**comments))

    @transaction.atomic
    def delete(self, *args, **kwargs):
        Notification.objects.filter(slug__startswith="deviations", data__deviation=self.pk).delete()
        return super().delete(*args, **kwargs)

    @classmethod
    def report(
        cls,
        user,
        title,
        description,
        *,
        subject=None,
        reference="",
        type=None,
        **fields,
    ):
        """Open a deviation, optionally linked to any model instance ``subject`` or text ``reference``."""
        if subject is not None:
            fields.setdefault("subject_content_type", ContentType.objects.get_for_model(subject))
            fields.setdefault("subject_object_id", subject.pk)
        if reference and not fields.get("reference"):
            fields["reference"] = reference
        submitter_email = user.email if user else settings.SERVER_EMAIL
        deviation = cls.objects.create(
            title=title,
            description=description,
            submitter=user,
            submitter_email=submitter_email,
            type=type,
            **fields,
        )
        if deviation.type:
            assign_perm(
                "view_deviation",
                get_groups_with_perms(
                    deviation.type,
                    only_with_perms_in=["view_deviationtype"],
                    accept_global_perms=False,
                ),
                deviation,
            )
            assign_perm(
                "change_deviation",
                get_groups_with_perms(
                    deviation.type,
                    only_with_perms_in=["change_deviationtype"],
                    accept_global_perms=False,
                ),
                deviation,
            )
            assign_perm(
                "change_deviation",
                get_users_with_perms(
                    deviation.type,
                    only_with_perms_in=["change_deviationtype"],
                    with_group_users=False,
                ),
                deviation,
            )
        return deviation

    def handlers(self):
        users = get_users_with_perms(self, only_with_perms_in=["change_deviation"])
        return UserProfile.all_objects.filter(
            models.Q(pk__in=ObjectSupportingModelBackend().with_perm("deviations.change_deviation"))
            | models.Q(pk__in=users)
            | models.Q(pk=self.assigned_to_id)
        )

    def readers(self):
        """Whoever may open it: its handlers, its viewers and whoever reported it."""
        viewers = get_users_with_perms(self, only_with_perms_in=["view_deviation"])
        return UserProfile.objects.filter(is_active=True).filter(
            models.Q(pk__in=self.handlers())
            | models.Q(pk__in=viewers)
            | models.Q(pk__in=ObjectSupportingModelBackend().with_perm("deviations.view_deviation"))
            | models.Q(pk=self.submitter_id)
        )

    def recipients(self):
        # Someone who lost access since being added hears nothing more and is not shown.
        return self.notify.filter(pk__in=self.readers())

    def team(self):
        # Who hears of it while no person is assigned: its responsible groups, or every handler
        # when it has none.
        responsible = get_users_with_perms(self, only_with_perms_in=["change_deviation"])
        return responsible or self.handlers()

    def may_manage(self, user):
        """The assignee handles it like a responsible person, for as long as it is theirs."""
        return self.assigned_to_id == user.pk or user.has_perm("deviations.change_deviation", self)


class DeviationCommentQuerySet(models.QuerySet):
    def viewable_by(self, user):
        return self.filter(deviation__in=Deviation.objects.viewable_by(user))

    def with_text(self):
        return self.exclude(comment="").select_related("user")

    def thread(self):
        """What was posted after the report, each entry with the files it carries."""
        return (
            self.filter(with_report=False)
            .select_related("user")
            .prefetch_related("attachments")
        )


class DeviationComment(models.Model):
    """A comment or attachment container in a deviation's follow-up thread."""

    deviation = models.ForeignKey(
        Deviation,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="comments",
        verbose_name=_("Deviation"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=False,
        db_index=False,
        related_name="deviation_comments",
        verbose_name=_("User"),
    )
    comment = models.TextField(blank=True, verbose_name=_("Comment"))
    created = models.DateTimeField(default=timezone.now, verbose_name=_("Time"))
    # Holds the files the report itself came with: the Attachments box, not an entry of the thread.
    with_report = models.BooleanField(default=False, editable=False)

    objects = DeviationCommentQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["deviation"], name="deviation_comment_report_idx"),
            models.Index(fields=["user"], name="deviation_comment_user_idx"),
        ]
        ordering = ["created", "pk"]
        verbose_name = _("Deviation comment")
        verbose_name_plural = _("Deviation comments")

    def __str__(self):
        return _("on %(deviation)s") % {"deviation": self.deviation}

    @property
    def author_label(self):
        """Who to credit the entry to once the account behind it is gone."""
        return self.user.get_full_name() if self.user else _("Former user")

    def may_change(self, user):
        return self.user_id == user.pk == self.deviation.submitter_id or self.deviation.may_manage(
            user
        )


class DeviationAttachmentQuerySet(models.QuerySet):
    def viewable_by(self, user):
        return self.filter(comment__deviation__in=Deviation.objects.viewable_by(user))


class DeviationAttachment(models.Model):
    """A file or photo attached to a deviation report or follow-up comment."""

    comment = models.ForeignKey(
        DeviationComment,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="attachments",
        verbose_name=_("Comment"),
    )
    filename = models.CharField(max_length=255, verbose_name=_("Filename"))
    file = models.FileField(
        upload_to=attachment_upload_path, max_length=1024, verbose_name=_("File")
    )
    content_type = models.CharField(max_length=255, default="application/octet-stream")
    uploader = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="deviation_attachments",
        verbose_name=_("Uploaded by"),
    )
    created_at = models.DateTimeField(default=timezone.now, verbose_name=_("Uploaded"))

    objects = DeviationAttachmentQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["comment"], name="dev_att_comment_idx"),
            models.Index(fields=["uploader"], name="dev_att_uploader_idx"),
        ]
        ordering = ["created_at", "pk"]
        verbose_name = _("Deviation attachment")
        verbose_name_plural = _("Deviation attachments")

    def __str__(self):
        return self.filename

    def get_absolute_url(self):
        return reverse("deviations:attachment_download", args=[self.pk])

    @classmethod
    def create_from_upload(cls, comment, user, upload):
        clean_name = PurePosixPath(upload.name.replace("\\", "/")).name
        return cls.objects.create(
            comment=comment,
            filename=clean_name,
            file=upload,
            uploader=user,
            content_type=getattr(upload, "content_type", None) or "application/octet-stream",
        )


@receiver(post_delete, sender=DeviationAttachment)
def _delete_attachment_file(sender, instance, **kwargs):
    if instance.file and instance.file.name:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name))


register_model_for_logging(DeviationType, ModelFieldsLogConfig())
register_model_for_logging(
    Deviation,
    ModelFieldsLogConfig(
        unlogged_fields=[
            "id",
            "created",
            "submitter_email",
            "subject_content_type",
            "subject_object_id",
        ],
    ),
)
register_model_for_logging(
    DeviationComment,
    ModelFieldsLogConfig(
        unlogged_fields=["id", "created"],
        attach_to_func=lambda comment: (Deviation, comment.deviation_id),
    ),
)
register_model_for_logging(
    DeviationAttachment,
    ModelFieldsLogConfig(
        unlogged_fields=["id", "file", "content_type", "uploader", "created_at"],
        attach_to_func=lambda attachment: (Deviation, attachment.comment.deviation_id),
    ),
)
