from django.dispatch import receiver
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.plugins import is_receiver_path_enabled
from ephios.core.signals import (
    insert_html,
    nav_link,
    periodic_signal,
    register_group_permission_fields,
    register_notification_types,
    settings_sections,
)
from ephios.core.views.settings import SETTINGS_MANAGEMENT_SECTION_KEY
from ephios.extra.permissions import PermissionField

from ephios_deviations.models import Deviation
from ephios_deviations.notifications import (
    DeviationAssignedNotification,
    DeviationNotifyNotification,
    DeviationOverdueNotification,
    DeviationUpdatedNotification,
    NewDeviationNotification,
)


@receiver(nav_link, dispatch_uid="ephios_deviations.signals.nav_link")
def add_nav_link(sender, request, **kwargs):
    return [
        {
            "label": _("Deviations"),
            "url": reverse("deviations:deviation_list"),
            "active": bool(
                request.resolver_match and request.resolver_match.app_name == "deviations"
            ),
        }
    ]


@receiver(
    register_notification_types,
    dispatch_uid="ephios_deviations.signals.register_deviation_notification_types",
)
def register_deviation_notification_types(sender, **kwargs):
    return [
        NewDeviationNotification,
        # Plugins that report deviations of a kind of their own subclass it.
        # Only expose subclasses whose owning plugin is currently enabled.
        *(
            cls
            for cls in NewDeviationNotification.__subclasses__()
            if is_receiver_path_enabled(cls.__module__)
        ),
        DeviationAssignedNotification,
        DeviationNotifyNotification,
        DeviationUpdatedNotification,
        DeviationOverdueNotification,
    ]


@receiver(
    insert_html,
    sender="vehicle_deviations",
    dispatch_uid="ephios_deviations.signals.vehicle_deviations",
)
def vehicle_deviations(sender, request, vehicle, **kwargs):
    from ephios_deviations.views import list_context

    reports = Deviation.objects.viewable_by(request.user).open().for_subject(vehicle)
    return render_to_string(
        "deviations/fragments/subject_deviations.html",
        list_context(reports, request.user),
        request=request,
    )


@receiver(
    register_group_permission_fields,
    dispatch_uid="ephios_deviations.signals.group_permission_fields",
)
def group_permission_fields(sender, **kwargs):
    return [
        (
            "deviation_view",
            PermissionField(
                label=_("Can view deviations"),
                help_text=_("If checked, users in this group can view deviations."),
                permissions=["deviations.view_deviation"],
            ),
        ),
        (
            "deviation_manage",
            PermissionField(
                label=_("Can manage deviations"),
                help_text=_(
                    "If checked, users in this group can assign and change the status of deviations."
                ),
                permissions=["deviations.change_deviation"],
            ),
        ),
    ]


@receiver(settings_sections, dispatch_uid="ephios_deviations.signals.settings_sections")
def add_settings_section(sender, request, **kwargs):
    if not request.user.has_perm("deviations.change_deviation"):
        return []
    return [
        {
            "label": _("Deviation types"),
            "url": reverse("deviations:deviationtype_list"),
            "group": SETTINGS_MANAGEMENT_SECTION_KEY,
            "active": bool(
                request.resolver_match
                and request.resolver_match.url_name
                and request.resolver_match.url_name.startswith("deviationtype")
            ),
        }
    ]


@receiver(periodic_signal, dispatch_uid="ephios_deviations.signals.remind_overdue")
def remind_overdue(sender, **kwargs):
    today = timezone.localdate()
    reminded = Notification.objects.filter(
        slug=DeviationOverdueNotification.slug, created_at__date=today
    ).values_list("data__deviation", flat=True)
    overdue = Deviation.objects.open().filter(due__lt=today).select_related("assigned_to")
    for deviation in overdue.exclude(pk__in=list(reminded)):
        DeviationOverdueNotification.send(deviation)
