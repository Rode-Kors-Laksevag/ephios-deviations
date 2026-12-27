from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.services.notifications.types import AbstractNotificationHandler
from ephios.core.templatetags.settings_extras import make_absolute
from ephios.modellogging.log import log_request

from ephios_deviations.models import Deviation


class DeviationNotification(AbstractNotificationHandler):
    plaintext_template_name = "deviations/mails/notification.txt"
    email_template_name = "deviations/mails/deviation.html"
    # How the subject names the deviation.
    deviation_format = "{title} ({number})"
    opening_kind = "assigned"
    show_fields = True
    show_description = False
    show_comments = False

    @classmethod
    def recipients(cls, deviation):
        # The assignee, or the team while no person is assigned.
        return [deviation.assigned_to] if deviation.assigned_to else deviation.team()

    @classmethod
    def send(cls, deviation, users=None, skip=(), **additional_data):
        for user in set(users or cls.recipients(deviation)) - {None, *skip}:
            Notification.objects.create(
                slug=cls.slug,
                user=user,
                data={
                    "deviation": deviation.pk,
                    "deviation_title": deviation.title,
                    **additional_data,
                },
            )

    @classmethod
    def get_render_context(cls, notification):
        context = super().get_render_context(notification)
        if deviation := Deviation.objects.filter(pk=notification.data["deviation"]).first():
            context["deviation"] = deviation
            context["comments"] = deviation.comments.with_text().order_by("-created")
        return context

    @classmethod
    def get_subject(cls, notification):
        deviation = cls.deviation_format.format(
            title=notification.data["deviation_title"], number=notification.data["deviation"]
        )
        return cls.subject.format(deviation=deviation)

    @classmethod
    def get_body(cls, notification):
        return cls.body

    @classmethod
    def is_obsolete(cls, notification):
        request, deviation = log_request.get(None), notification.data.get("deviation")
        # A page's notifications share request.user, so the two lookups run once per page.
        user = (
            request.user
            if request and request.user.pk == notification.user_id
            else notification.user
        )
        if user is None:
            return True
        if not hasattr(user, "_deviation_cache"):
            visible = Deviation.objects.viewable_by(user).values_list("pk", flat=True)
            unsent = Notification.objects.filter(user=user, processing_completed=False)
            unsent = unsent.values_list("pk", "slug", "data__deviation")
            user._deviation_cache = set(visible), list(unsent)
        visible, unsent = user._deviation_cache
        same = [(pk, slug) for pk, slug, other in unsent if other == deviation]
        assigned = DeviationAssignedNotification.slug
        return (
            deviation not in visible
            or any(slug == notification.slug and pk > notification.pk for pk, slug in same)
            or (notification.slug != assigned and any(slug == assigned for __, slug in same))
        )

    @classmethod
    def get_actions(cls, notification):
        url = reverse("deviations:deviation_detail", args=[notification.data["deviation"]])
        return [(str(_("View deviation")), make_absolute(url))]


class NewDeviationNotification(DeviationNotification):
    slug = "deviations_new"
    opening_kind = "new"
    title = _("A new deviation requires your attention")
    subject = _("New deviation: {deviation}")
    body = _("A new deviation has been reported and requires your attention.")
    show_description = True
    show_comments = True


class DeviationAssignedNotification(DeviationNotification):
    slug = "deviations_assigned"
    title = _("A deviation has been assigned to you")
    subject = _("You have been assigned deviation: {deviation}")
    body = _("You have been assigned as responsible for this deviation.")
    deviation_format = "{title} - {number}"


class DeviationNotifyNotification(DeviationNotification):
    slug = "deviations_notify"
    opening_kind = "notify"
    title = _("You have been set on notify on a deviation")
    subject = _("You have been set on notify on: {deviation}")
    body = title
    deviation_format = "{number} - {title}"
    show_fields = False


class DeviationUpdatedNotification(DeviationNotification):
    slug = "deviations_updated"
    opening_kind = "updated"
    title = _("A deviation has been updated")
    subject = _("Deviation updated: {deviation}")
    body = _("The deviation has been updated.")
    show_comments = True

    @classmethod
    def recipients(cls, deviation):
        return [deviation.submitter, *super().recipients(deviation), *deviation.recipients()]


class DeviationOverdueNotification(DeviationNotification):
    slug = "deviations_overdue"
    opening_kind = "overdue"
    title = _("A deviation is overdue")
    subject = _("Deviation not completed: {deviation}")
    body = _("The deviation has not been completed by the specified time.")
    deviation_format = "{title}: {number}"
    show_description = True
    show_comments = True
