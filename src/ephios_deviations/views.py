import django_filters
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.forms import TextInput, modelform_factory
from django.http import FileResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django.views import View
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
)
from django.views.generic.base import TemplateResponseMixin
from django_filters.views import FilterView

from ephios.core.models import UserProfile
from ephios.core.widgets import UserProfileWidget
from ephios.extra.mixins import CustomPermissionRequiredMixin, PluginFormMixin
from ephios.extra.widgets import CustomDateInput

from ephios_deviations.forms import (
    ACCESS,
    DeviationForm,
    DeviationManageForm,
    DeviationTypeForm,
    comment_attachments,
    parse_pk,
    save_comment_attachments,
)
from ephios_deviations.models import (
    Deviation,
    DeviationAttachment,
    DeviationComment,
    DeviationType,
)
from ephios_deviations.notifications import (
    DeviationAssignedNotification,
    DeviationNotifyNotification,
    DeviationUpdatedNotification,
    NewDeviationNotification,
)


class DeviationFilter(django_filters.FilterSet):
    query = django_filters.CharFilter(
        label=_("Free text"),
        method="filter_query",
        widget=TextInput(attrs={"placeholder": _("Search for…")}),
    )
    # Labels without label= come from the model's verbose names; querysets are set per request.
    assigned_to = django_filters.ModelChoiceFilter(widget=UserProfileWidget)
    submitter = django_filters.ModelChoiceFilter(widget=UserProfileWidget)
    period = django_filters.DateRangeFilter(field_name="created", label=_("Created"))
    start = django_filters.DateFilter(
        field_name="created", lookup_expr="date__gte", label=_("From date"), widget=CustomDateInput
    )
    end = django_filters.DateFilter(
        field_name="created", lookup_expr="date__lte", label=_("To date"), widget=CustomDateInput
    )
    show = django_filters.ChoiceFilter(
        label=_("Show"),
        choices=[
            ("mine", _("Mine")),
            ("overdue", pgettext_lazy("deviations", "Overdue")),
            ("unassigned", _("Unassigned")),
            ("notify", _("Notifications")),
        ],
        method="filter_show",
        empty_label=_("All"),
    )
    status = django_filters.ChoiceFilter(
        choices=[("open", _("open")), *Deviation.Statuses.choices[1:]],
        method="filter_status",
        empty_label=_("all"),
    )
    type = django_filters.ModelChoiceFilter(queryset=DeviationType.objects.all())
    priority = django_filters.ChoiceFilter(choices=Deviation.Priorities.choices)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.request.user.has_perm("deviations.change_deviation"):
            # Assignment is the handlers' business.
            for name in ("assigned_to", "submitter", "show"):
                del self.filters[name]
            return
        # The person searches look up whatever they are given, so only ids get through.
        self.data = self.data.copy()
        for name in ("assigned_to", "submitter"):
            if self.data.get(name) and not parse_pk(self.data[name]):
                del self.data[name]
        self.filters["assigned_to"].queryset = UserProfile.objects.filter(
            pk__in=self.queryset.values("assigned_to")
        ).order_by("display_name", "pk")
        self.filters["submitter"].queryset = UserProfile.objects.filter(
            Q(pk=self.request.user.pk) | Q(pk__in=self.queryset.values("submitter"))
        ).order_by("display_name", "pk")

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(title__icontains=value)
            | Q(description__icontains=value)
            | Q(reference__icontains=value)
            | Q(comments__comment__icontains=value)
        ).distinct()

    def filter_status(self, queryset, name, value):
        if value == "open":
            return queryset.open()
        return queryset.filter(status=value)

    def filter_show(self, queryset, name, value):
        if value == "notify":
            return queryset.filter(notify=self.request.user)
        if value == "overdue":
            queryset = queryset.filter(due__lt=timezone.localdate())
        return queryset.filter(assigned_to=None if value == "unassigned" else self.request.user)


def viewable(view):
    return Deviation.objects.viewable_by(view.request.user).with_related()


def list_context(deviations, user):
    """What another page needs to list these deviations with the rows of the deviation list."""
    return {
        "deviations": deviations.listed_for(user),
        "deviation_types": DeviationType.objects.all(),
        "today": timezone.localdate(),
    }


class DeviationListView(LoginRequiredMixin, FilterView):
    filterset_class = DeviationFilter
    strict = False
    template_name_suffix = "_list"
    paginate_by = settings.DEFAULT_LISTVIEW_PAGINATION

    def get_queryset(self):
        return Deviation.objects.viewable_by(self.request.user).listed_for(self.request.user)

    def get_tiles(self):
        user, today = self.request.user, timezone.localdate()
        specs = (
            ("mine", _("Open"), "bar", Q(assigned_to=user)),
            (
                "overdue",
                pgettext_lazy("deviations", "Overdue"),
                "hourglass",
                Q(assigned_to=user, due__lt=today),
            ),
            ("notify", _("Notifications"), "check", Q(notify=user)),
            ("unassigned", _("Unassigned"), "check", Q(assigned_to=None)),
        )
        open_deviations = Deviation.objects.filter(
            pk__in=Deviation.objects.viewable_by(user).open()
        )
        counts = open_deviations.aggregate(**{
            key: Count("pk", filter=cond, distinct=True) for key, __, __, cond in specs
        })
        tiles = []
        for key, label, icon, __ in specs:
            query = QueryDict(urlencode({"show": key, "status": "open"}))
            pressed = query == self.request.GET
            tiles.append({
                "key": key,
                "label": label,
                "icon": icon,
                "count": counts[key],
                "url": "?" if pressed else f"?{query.urlencode()}",
                "pressed": pressed,
            })
        return tiles

    def get_context_data(self, **kwargs):
        kwargs["deviation_types"] = DeviationType.objects.all()
        kwargs["today"] = timezone.localdate()
        handler = self.request.user.has_perm("deviations.change_deviation")
        kwargs["tiles"] = self.get_tiles() if handler else []
        if handler:
            kwargs["assign_form"] = DeviationBulkUpdateView.form_class(auto_id="assign_%s")
            kwargs["assign_form"].fields["assigned_to"].widget.attrs |= {
                "form": "bulk-form",
                "data-dropdown-parent": "#assign-menu",
            }
        return super().get_context_data(filter_form=self.filterset.form, **kwargs)


def link_initial(request):
    initial = {
        name: pk
        for name in DeviationType.COMPANION_LINK_FIELDS
        if (pk := parse_pk(request.GET.get(name)))
    }
    if ref := (request.GET.get("reference") or "").strip():
        initial["reference"] = ref[:255]
    return initial


class DeviationCreateView(LoginRequiredMixin, PluginFormMixin, CreateView):
    model = Deviation
    form_class = DeviationForm

    def get_initial(self):
        return link_initial(self.request)

    def get_form_kwargs(self):
        type_ = (
            get_object_or_404(DeviationType, pk=self.kwargs["type"])
            if "type" in self.kwargs
            else None
        )
        return {**super().get_form_kwargs(), "user": self.request.user, "deviationtype": type_}

    def get_context_data(self, **kwargs):
        kwargs["link_query"] = urlencode(self.get_initial())
        return super().get_context_data(**kwargs)

    get_plugin_forms = comment_attachments
    save_plugin_forms = save_comment_attachments

    @transaction.atomic
    def form_valid(self, form):
        if not self.is_valid(form):
            return self.form_invalid(form)
        response = super().form_valid(form)
        NewDeviationNotification.send(self.object, acting_user=self.request.user)
        return response


class DeviationTypeFieldsView(LoginRequiredMixin, TemplateView):
    template_name = "deviations/fragments/fields.html"

    def get_context_data(self, **kwargs):
        request = self.request
        deviation = None
        if "deviation" in request.GET:
            deviation = get_object_or_404(viewable(self), pk=parse_pk(request.GET["deviation"]))
            if not request.user.has_perm("deviations.change_deviation", deviation):
                raise PermissionDenied
        type_ = (
            None
            if self.kwargs["type"] == "none" and deviation and deviation.type_id is None
            else get_object_or_404(DeviationType, pk=parse_pk(self.kwargs["type"]))
        )
        form = (
            DeviationManageForm(instance=deviation, user=request.user, deviationtype=type_)
            if deviation
            else DeviationForm(
                user=request.user, deviationtype=type_, initial=link_initial(request)
            )
        )
        fields = form.access_fields if request.GET.get("part") == "access" else form.link_fields
        return super().get_context_data(fields=fields, **kwargs)


def save_manage(deviation, user, form=None, *, commented=False):
    # Read changed_data before save(), while lazy access querysets in initial still hold old perms.
    changed = form.changed_data if form else ()
    if form and changed:
        deviation = form.save()
    newly_assigned = deviation.assigned_to if "assigned_to" in changed else None
    newly_notified = (
        set(deviation.recipients()) - set(form.initial["notify"])
        if form and "notify" in changed
        else set()
    )
    # Like ResponsibleMixin, skip users that receive the more specific notification.
    # Notify existing recipients only when the deviation itself or its thread changes.
    if commented or (set(changed) - {"notify", *ACCESS}):
        DeviationUpdatedNotification.send(deviation, skip=[user, newly_assigned, *newly_notified])
    if newly_assigned:
        DeviationAssignedNotification.send(deviation, [newly_assigned], acting_user=user)
    if newly_notified:
        DeviationNotifyNotification.send(deviation, newly_notified, skip=[user, newly_assigned])
    return deviation


class DeviationDetailView(LoginRequiredMixin, PluginFormMixin, DetailView):
    # Comments, attachments and edits are posted from the page that shows them.
    comment_form_class = modelform_factory(DeviationComment, fields=["comment"])

    get_queryset = viewable
    get_plugin_forms = comment_attachments

    def get_comment_form(self):
        return self.comment_form_class(self.request.POST if self.request.method == "POST" else None)

    def get_manage_form(self, data=None):
        return DeviationManageForm(data, instance=self.object, user=self.request.user)

    def get_context_data(self, **kwargs):
        kwargs["can_manage"] = can_manage = self.object.may_manage(self.request.user)
        kwargs["can_comment"] = can_manage or self.object.submitter_id == self.request.user.pk
        kwargs.setdefault("form", self.get_comment_form())
        manage_form = kwargs.get("manage_form")
        if can_manage and manage_form is None:
            manage_form = self.get_manage_form()
            kwargs["manage_form"] = manage_form
        kwargs["manage_shows_subject"] = bool(
            manage_form
            and self.object.subject_content_type_id
            and self.object.subject_content_type.model_class()
            in manage_form._companion_fields.values()
        )
        # The Attachments box is the report's own; a comment's files stand in the comment.
        kwargs["attachments"] = self.object.attachments(with_report=True)
        kwargs["comments"] = self.object.comments.thread().order_by("-created", "-pk")
        return super().get_context_data(**kwargs)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        can_manage = self.object.may_manage(request.user)
        saving = "save" in request.POST
        if not (can_manage or (not saving and self.object.submitter_id == request.user.pk)):
            raise PermissionDenied
        form = self.get_comment_form()
        manage_form = (
            self.get_manage_form(request.POST)
            if can_manage and (saving or "status" in request.POST)
            else None
        )
        if all((saving or self.is_valid(form), not manage_form or manage_form.is_valid())):
            commented = not saving and bool(
                form.cleaned_data["comment"] or self.plugin_forms[0].cleaned_data.get("upload")
            )
            if commented:
                form.instance.deviation = self.object
                form.instance.user = request.user
                self.plugin_forms[0].target = form.save()
                self.plugin_forms[0].save()
            save_manage(self.object, request.user, manage_form, commented=commented)
            return redirect(
                self.object.get_absolute_url()
                if viewable(self).filter(pk=self.object.pk).exists()
                else "deviations:deviation_list"
            )
        self.object.refresh_from_db()
        return self.render_to_response(
            self.get_context_data(
                form=form, **({"manage_form": manage_form} if manage_form else {})
            )
        )


class DeviationAttachmentDownloadView(LoginRequiredMixin, DetailView):
    def get_queryset(self):
        return DeviationAttachment.objects.viewable_by(self.request.user)

    def get(self, request, *args, **kwargs):
        attachment = self.get_object()
        response = FileResponse(
            attachment.file.storage.open(attachment.file.name, "rb"),
            as_attachment=True,
            filename=attachment.filename,
            content_type="application/octet-stream",
        )
        response["Cache-Control"] = "private, no-store"
        return response


class DeviationBulkUpdateView(CustomPermissionRequiredMixin, TemplateResponseMixin, View):
    http_method_names = ["post"]
    permission_required = "deviations.change_deviation"
    accept_object_perms = False
    form_class = modelform_factory(
        Deviation, fields=["assigned_to"], widgets={"assigned_to": UserProfileWidget}
    )
    deleting = False

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        deviations = viewable(self).filter(pk__in=request.POST.getlist("deviation"))
        if self.deleting:
            if deviations and not request.POST.get("confirm"):
                return self.render_to_response({"deviations": deviations})
            for deviation in deviations:
                deviation.delete()
            return redirect("deviations:deviation_list")
        for deviation in deviations:
            form = self.form_class(request.POST, instance=deviation)
            form.fields["assigned_to"].required = True
            if form.is_valid():
                save_manage(deviation, request.user, form)
        return redirect(f"{reverse('deviations:deviation_list')}?{request.GET.urlencode()}")


class DeviationBulkDeleteView(DeviationBulkUpdateView):
    deleting = True
    template_name = "deviations/deviation_bulk_delete.html"


class DeviationTypeListView(CustomPermissionRequiredMixin, ListView):
    permission_required = "deviations.change_deviation"
    accept_object_perms = False
    model = DeviationType


class DeviationTypeCreateView(CustomPermissionRequiredMixin, SuccessMessageMixin, CreateView):
    permission_required = "deviations.change_deviation"
    accept_object_perms = False
    model = DeviationType
    form_class = DeviationTypeForm
    success_url = reverse_lazy("deviations:deviationtype_list")
    success_message = _("The deviation type %(title)s has been saved.")


class DeviationTypeUpdateView(CustomPermissionRequiredMixin, SuccessMessageMixin, UpdateView):
    permission_required = "deviations.change_deviation"
    accept_object_perms = False
    model = DeviationType
    form_class = DeviationTypeForm
    success_url = reverse_lazy("deviations:deviationtype_list")
    success_message = _("The deviation type %(title)s has been saved.")


class DeviationTypeDeleteView(CustomPermissionRequiredMixin, DeleteView):
    permission_required = "deviations.change_deviation"
    accept_object_perms = False
    model = DeviationType

    def get_success_url(self):
        messages.info(
            self.request,
            _("Deviation type {type} successfully deleted.").format(type=self.object),
        )
        return reverse("deviations:deviationtype_list")
