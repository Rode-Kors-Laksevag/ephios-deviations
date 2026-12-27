from django import forms
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import transaction
from django.template.defaultfilters import filesizeformat
from django.utils.translation import gettext_lazy as _
from django_select2.forms import ModelSelect2Widget, Select2MultipleWidget
from guardian.shortcuts import assign_perm, get_users_with_perms, remove_perm

from ephios.core.forms.events import BasePluginFormMixin
from ephios.core.plugins import is_receiver_path_enabled
from ephios.core.widgets import MultiUserProfileWidget, UserProfileWidget
from ephios.extra.permissions import get_groups_with_perms
from ephios.extra.widgets import CustomDateInput
from ephios.modellogging.log import add_log_recorder, update_log
from ephios.modellogging.recorders import InstanceActionType, PermissionLogRecorder

from ephios_deviations.models import (
    MAX_ATTACHMENT_SIZE,
    Deviation,
    DeviationAttachment,
    DeviationComment,
    DeviationType,
)

# Groups hold the access; the one responsible person is whoever the deviation is assigned to.
ACCESS = ("visible_for", "responsible_groups")

# Optional companion plugin models dynamically detected if installed and enabled.
COMPANION_LINKS = {
    "packing_plan": (
        ("resourcekits", "EquipmentList"),
        _("Packing list"),
        ["name__icontains"],
        lambda model, user: (
            model.objects.viewable_by(user)
            if hasattr(model.objects, "viewable_by")
            else model.objects.all()
        ),
    ),
    "equipment": (
        ("resourcekits", "Equipment"),
        _("Equipment"),
        ["title__icontains", "location__name__icontains"],
        lambda model, user: (
            model.objects.viewable_by(user).select_related("location").order_by("title", "pk")
            if hasattr(model.objects, "viewable_by")
            else model.objects.all()
        ),
    ),
    "vehicle": (
        ("vehicles", "Vehicle"),
        _("Vehicle"),
        ["name__icontains", "registration__icontains"],
        lambda model, user: (
            model.objects.permitted(user, "vehicles.view_vehicle").order_by("name", "pk")
            if hasattr(model.objects, "permitted")
            else model.objects.all()
        ),
    ),
}


def get_companion_model(name):
    """Return the installed & enabled companion model for ``name``, or None."""
    app_label, model_name = COMPANION_LINKS[name][0]
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return None
    if not is_receiver_path_enabled(model._meta.app_config.name):
        return None
    return model


def parse_pk(raw):
    try:
        pk = int(raw)
    except (TypeError, ValueError):
        return None
    return pk if 0 < pk < 2**63 else None


def validate_uploads(uploads):
    uploads = [upload for upload in uploads if upload]
    if not uploads:
        return
    if any(upload.size > MAX_ATTACHMENT_SIZE for upload in uploads):
        raise ValidationError(
            _("Files can be up to %(limit)s."),
            params={"limit": filesizeformat(MAX_ATTACHMENT_SIZE)},
        )
    _used, free = settings.GET_USERCONTENT_QUOTA()
    if sum(upload.size for upload in uploads) > free:
        raise ValidationError(
            _("The file is too large. There are only %(quota)s available."),
            params={"quota": filesizeformat(free)},
        )


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_file_clean(item, initial) for item in data if item]
        if not data:
            return []
        return [single_file_clean(data, initial)]


class DeviationAttachmentForm(BasePluginFormMixin, forms.Form):
    upload = MultipleFileField(required=False, label=_("Upload files"))

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("prefix", "attachments")
        self.target = kwargs.pop("target")
        self.request = kwargs.pop("request")
        super().__init__(*args, **kwargs)

    @classmethod
    def bound(cls, request, target):
        """The form for this comment, bound to what the request posted."""
        return cls(request.POST or None, request.FILES or None, request=request, target=target)

    def clean_upload(self):
        uploads = self.cleaned_data.get("upload") or []
        validate_uploads(uploads)
        return uploads

    def save(self):
        uploads = self.cleaned_data.get("upload") or []
        if not uploads:
            return []
        with transaction.atomic():
            return [
                DeviationAttachment.create_from_upload(self.target, self.request.user, upload)
                for upload in uploads
            ]

    @property
    def heading(self):
        return _("Attach files")

    def is_function_active(self):
        return bool(self.errors)


class DeviationAccessForm(forms.ModelForm):
    visible_for = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        label=_("Visible for"),
        help_text=_(
            "Select the groups that should be able to see this deviation. Responsible groups and persons and whoever reported it always have access."
        ),
        widget=Select2MultipleWidget,
    )
    responsible_groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        label=_("Responsible groups"),
        help_text=_(
            "Select the groups responsible for handling this deviation and receiving email notifications while nobody is assigned. If none are selected, everyone who handles deviations receives the notifications."
        ),
        widget=Select2MultipleWidget,
    )

    def history(self):
        return [
            PermissionLogRecorder("view_deviation", _("Visible for")),
            PermissionLogRecorder("change_deviation", _("Responsibles")),
        ]

    def _apply_access(self, obj, *, creating, changed):
        for recorder in self.history():
            add_log_recorder(obj, recorder)
        model_name = obj._meta.model_name
        view_perm = f"view_{model_name}"
        change_perm = f"change_{model_name}"
        if "visible_for" in self.fields:
            visible_for = self.cleaned_data["visible_for"]
            responsible_groups = self.cleaned_data["responsible_groups"]
            for group in get_groups_with_perms(
                obj, only_with_perms_in=[view_perm], accept_global_perms=False
            ).exclude(pk__in=visible_for):
                remove_perm(view_perm, group, obj)
            for group in get_groups_with_perms(
                obj, only_with_perms_in=[change_perm], accept_global_perms=False
            ).exclude(pk__in=responsible_groups):
                remove_perm(change_perm, group, obj)
            assign_perm(view_perm, visible_for, obj)
            assign_perm(change_perm, responsible_groups, obj)
        elif (creating or "type" in changed) and (category := getattr(obj, "type", None)):
            visible_for = get_groups_with_perms(
                category, only_with_perms_in=["view_deviationtype"], accept_global_perms=False
            )
            responsible_groups = get_groups_with_perms(
                category, only_with_perms_in=["change_deviationtype"], accept_global_perms=False
            )
            responsible_users = get_users_with_perms(
                category, only_with_perms_in=["change_deviationtype"], with_group_users=False
            )
            for group in get_groups_with_perms(
                obj, only_with_perms_in=[view_perm], accept_global_perms=False
            ).exclude(pk__in=visible_for):
                remove_perm(view_perm, group, obj)
            for group in get_groups_with_perms(
                obj, only_with_perms_in=[change_perm], accept_global_perms=False
            ).exclude(pk__in=responsible_groups):
                remove_perm(change_perm, group, obj)
            for user in get_users_with_perms(
                obj, only_with_perms_in=[change_perm], with_group_users=False
            ).exclude(pk__in=responsible_users):
                remove_perm(change_perm, user, obj)
            assign_perm(view_perm, visible_for, obj)
            assign_perm(change_perm, responsible_groups, obj)
            assign_perm(change_perm, responsible_users, obj)

    @transaction.atomic
    def save(self, commit=True):
        if not commit:
            return super().save(commit=False)
        creating = not self.instance.pk
        changed = self.changed_data
        if creating:
            obj = super().save()
            self._apply_access(obj, creating=True, changed=changed)
            update_log(obj, InstanceActionType.CREATE)
            return obj
        self._apply_access(self.instance, creating=False, changed=changed)
        return super().save()


class DeviationForm(DeviationAccessForm):
    manage = False

    class Meta:
        model = Deviation
        fields = ["title", "type", "priority", "description", "reference"]

    def __init__(self, *args, user=None, deviationtype=None, **kwargs):
        self.user = user
        self._companion_fields = {}
        if self.manage:
            deviation = kwargs["instance"]
            source = (
                deviationtype
                if deviationtype and deviationtype.pk != deviation.type_id
                else deviation
            )
        else:
            source = deviationtype
            if deviationtype:
                kwargs["instance"] = Deviation(type=deviationtype)
        if source:
            source_model = source._meta.model_name
            kwargs["initial"] = {
                "visible_for": get_groups_with_perms(
                    source,
                    only_with_perms_in=[f"view_{source_model}"],
                    accept_global_perms=False,
                ),
                "responsible_groups": get_groups_with_perms(
                    source,
                    only_with_perms_in=[f"change_{source_model}"],
                    accept_global_perms=False,
                ),
                **kwargs.get("initial", {}),
            }
        super().__init__(*args, **kwargs)
        category = self._selected_type(deviationtype)
        has_types = DeviationType.objects.exists()
        if self.manage and not user.has_perm("deviations.change_deviation", self.instance):
            del self.fields["type"]
        elif not self.manage and not has_types:
            del self.fields["type"]
        elif self.instance.type_id if self.manage else category:
            self.fields["type"].empty_label = None
            self.fields["type"].required = True
        else:
            self.fields["type"].required = False
        self.swap_type_fields = (
            "type" in self.fields if self.manage else bool(deviationtype and "type" in self.fields)
        )
        # Without a type to show, or for whoever may not manage deviations, the type's defaults apply.
        if not user.has_perm("deviations.change_deviation") or not source:
            for name in ACCESS:
                del self.fields[name]
        self._configure_links(category, user)

    @property
    def main_fields(self):
        return [field for field in self if field.name not in (*ACCESS, *DeviationType.LINK_FIELDS)]

    @property
    def link_fields(self):
        return [field for field in self if field.name in DeviationType.LINK_FIELDS]

    @property
    def access_fields(self):
        return [field for field in self if field.name in ACCESS]

    def _selected_type(self, deviationtype=None):
        if (
            self.is_bound
            and "type" in self.fields
            and (key := self.add_prefix("type")) in self.data
        ):
            pk = parse_pk(self.data.get(key))
            return DeviationType.objects.filter(pk=pk).first() if pk else None
        return deviationtype or self.instance.type

    def _configure_links(self, category, user):
        # Standalone text reference field obeys category mode.
        ref_mode = (
            category.field_mode("reference")
            if category
            else DeviationType._meta.get_field("reference_field").default
        )
        if not self.instance.reference and ref_mode == DeviationType.FieldMode.HIDDEN:
            del self.fields["reference"]
        elif ref_mode == DeviationType.FieldMode.REQUIRED and (
            not self.manage
            or bool(self.instance.reference)
            or bool(category and category.pk != self.instance.type_id)
        ):
            self.fields["reference"].required = True

        # Optional companion plugin link fields (dynamically detected when installed & enabled).
        subject_model = (
            self.instance.subject_content_type.model_class()
            if self.instance.subject_content_type_id
            else None
        )
        for name, (__, label, search_fields, queryset_fn) in COMPANION_LINKS.items():
            model = get_companion_model(name)
            if model is None:
                continue
            current_id = self.instance.subject_object_id if subject_model is model else None
            mode = (
                category.field_mode(name)
                if category
                else DeviationType._meta.get_field(f"{name}_field").default
            )
            if not current_id and mode == DeviationType.FieldMode.HIDDEN:
                continue
            queryset = queryset_fn(model, user)
            if self.manage and current_id and not queryset.filter(pk=current_id).exists():
                continue
            required = False
            if mode == DeviationType.FieldMode.REQUIRED and (
                not self.manage or current_id or (category and category.pk != self.instance.type_id)
            ):
                required = bool((self.manage and current_id) or queryset.exists())
            widget = ModelSelect2Widget(search_fields=search_fields)
            widget.is_required = required
            self.fields[name] = forms.ModelChoiceField(
                queryset=queryset,
                required=required,
                label=label,
                widget=widget,
            )
            if current_id and name not in self.initial:
                self.initial[name] = current_id
            self._companion_fields[name] = model

    def clean(self):
        cleaned = super().clean()
        selected = [
            (name, cleaned[name])
            for name in self._companion_fields
            if cleaned.get(name) is not None
        ]
        if len(selected) > 1:
            raise ValidationError(_("Please select at most one linked item."))
        return cleaned

    def save(self, commit=True):
        if self._companion_fields:
            chosen = next(
                (self.cleaned_data[name] for name in self._companion_fields if self.cleaned_data.get(name)),
                None,
            )
            if chosen is not None:
                self.instance.subject = chosen
            elif (
                self.instance.subject_content_type_id
                and self.instance.subject_content_type.model_class()
                in self._companion_fields.values()
            ):
                self.instance.subject_content_type = None
                self.instance.subject_object_id = None
        if not self.instance.pk:
            self.instance.submitter = self.user
            self.instance.submitter_email = self.user.email
        return super().save(commit=commit)


class DeviationManageForm(DeviationForm):
    manage = True
    due = forms.DateField(label=_("Due date"), widget=CustomDateInput)

    class Meta:
        model = Deviation
        fields = [
            "type",
            "status",
            "priority",
            "due",
            "assigned_to",
            "notify",
            "reference",
        ]
        widgets = {
            "assigned_to": UserProfileWidget,
            "notify": MultiUserProfileWidget,
        }

    def __init__(self, *args, user, deviationtype=None, **kwargs):
        super().__init__(*args, user=user, deviationtype=deviationtype, **kwargs)
        deviation = self.instance
        # Only whoever may already open the deviation can be told about it.
        self.fields["notify"].queryset = deviation.readers()
        # Draft is the first status and belongs only to unfinished workflows.
        self.fields["status"].choices = Deviation.Statuses.choices[1:]
        # Whoever only handles it may hand it to another handler or back, and sets no access.
        if "visible_for" not in self.fields:
            self.fields["assigned_to"].queryset = deviation.handlers()

    def _apply_access(self, obj, *, creating, changed):
        super()._apply_access(obj, creating=creating, changed=changed)
        if (
            "type" in changed
            and ("assigned_to" not in changed or "visible_for" not in self.fields)
            and (assignee := obj.assigned_to)
            and not assignee.has_perm("deviations.change_deviation", obj)
        ):
            obj.assigned_to = None


class DeviationTypeForm(DeviationAccessForm):
    visible_for = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        label=_("Deviations of this type should by default be visible for"),
        widget=Select2MultipleWidget,
    )
    responsible_groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        label=_("Groups that are responsible for this deviation type by default"),
        widget=Select2MultipleWidget,
    )

    class Meta:
        model = DeviationType
        fields = ["title", "color", *(f"{name}_field" for name in DeviationType.LINK_FIELDS)]
        widgets = {"color": forms.ColorInput}

    field_order = [
        "title",
        "color",
        *ACCESS,
        *(f"{name}_field" for name in DeviationType.LINK_FIELDS),
    ]

    def __init__(self, *args, **kwargs):
        if (instance := kwargs.get("instance")) is not None and instance.pk:
            kwargs["initial"] = {
                "visible_for": get_groups_with_perms(
                    instance,
                    only_with_perms_in=["view_deviationtype"],
                    accept_global_perms=False,
                ),
                "responsible_groups": get_groups_with_perms(
                    instance,
                    only_with_perms_in=["change_deviationtype"],
                    accept_global_perms=False,
                ),
                **kwargs.get("initial", {}),
            }
        super().__init__(*args, **kwargs)
        for name in DeviationType.COMPANION_LINK_FIELDS:
            if get_companion_model(name) is None:
                del self.fields[f"{name}_field"]

    def history(self):
        return [
            PermissionLogRecorder("view_deviationtype", self.fields["visible_for"].label),
            PermissionLogRecorder(
                "change_deviationtype", self.fields["responsible_groups"].label
            ),
        ]


def comment_attachments(view):
    """get_plugin_forms for the shared attachments box; its files go on a deviation comment."""
    comment = DeviationComment(user=view.request.user)
    return [(None, [DeviationAttachmentForm.bound(view.request, comment)])]


def save_comment_attachments(view):
    """Puts a report's attachments on a comment of the deviation the view has just saved."""
    for attachments in view.plugin_forms:
        if attachments.cleaned_data.get("upload"):
            attachments.target.deviation = view.object
            attachments.target.with_report = True
            attachments.target.save()
        attachments.save()
