import contextvars
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.forms.users import GroupForm
from ephios.core.models import Event, EventType, Notification, UserProfile
from ephios.core.services.notifications.backends import send_all_notifications

from ephios_deviations.forms import DeviationForm
from ephios_deviations.models import (
    Deviation,
    DeviationAttachment,
    DeviationType,
)
from ephios_deviations.notifications import (
    DeviationAssignedNotification,
    DeviationNotifyNotification,
    DeviationOverdueNotification,
    DeviationUpdatedNotification,
    NewDeviationNotification,
)
from ephios_deviations.signals import remind_overdue
from tests.conftest import DeviationTestCase


class DeviationTests(DeviationTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reporter = UserProfile.objects.create(
            email="reporter@example.test", display_name="Reporter"
        )
        cls.responsible = UserProfile.objects.create(
            email="responsible@example.test", display_name="Responsible"
        )
        cls.category = DeviationType.objects.create(
            title="Equipment and materials",
            color="#8a5a2b",
            reference_field=DeviationType.FieldMode.OPTIONAL,
        )
        cls.strict_category = DeviationType.objects.create(
            title="Vehicle",
            color="#0f7480",
            reference_field=DeviationType.FieldMode.REQUIRED,
        )
        cls.hidden_ref_category = DeviationType.objects.create(
            title="General",
            color="#5c636a",
            reference_field=DeviationType.FieldMode.HIDDEN,
        )
        cls.reporters_group = Group.objects.create(name="Operational crew")
        cls.reporters_group.user_set.add(cls.reporter)
        cls.managers_group = Group.objects.create(name="Resource leaders")
        cls.managers_group.user_set.add(cls.responsible)
        for permission in ("view_deviation", "change_deviation"):
            assign_perm(f"deviations.{permission}", cls.managers_group)

    def report(self, title="Broken radio", expect=302, **extra):
        response = self.client.post(
            reverse("deviations:deviation_create", args=[self.category.pk]),
            {
                "title": title,
                "type": self.category.pk,
                "priority": 3,
                "description": "It does not turn on.",
                "attachments-upload": SimpleUploadedFile("photo.txt", b"photo"),
                **extra,
            },
        )
        self.assertEqual(
            response.status_code,
            expect,
            getattr(response, "context_data", {}).get("form", {})
            and response.context_data["form"].errors,
        )
        return response

    def external_report(self):
        return Deviation.objects.create(
            title="Fault",
            type=self.category,
            description="Broken",
            submitter_email="external@example.test",
        )

    def test_navigation_settings_and_group_permissions_integration(self):
        # Regular member sees Deviations in navbar, not Deviation types in settings.
        self.client.force_login(self.reporter)
        home = self.client.get(reverse("deviations:deviation_list"))
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, reverse("deviations:deviation_list"))
        settings_page = self.client.get(reverse("core:settings_personal_data"))
        self.assertNotContains(settings_page, reverse("deviations:deviationtype_list"))

        # Handler sees Deviation types in Management settings.
        self.client.force_login(self.responsible)
        settings_page = self.client.get(reverse("core:settings_personal_data"))
        self.assertContains(settings_page, reverse("deviations:deviationtype_list"))
        self.assertEqual(
            self.client.get(reverse("deviations:deviationtype_list")).status_code, 200
        )

        # GroupForm exposes both deviation permission fields and persists them.
        form = GroupForm(
            data={"name": "QA Team", "deviation_view": True, "deviation_manage": True}
        )
        self.assertIn("deviation_view", form.fields)
        self.assertIn("deviation_manage", form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        group = form.save()
        self.assertEqual(
            set(group.permissions.filter(content_type__app_label="deviations").values_list("codename", flat=True)),
            {"view_deviation", "change_deviation"},
        )

    def test_untyped_reporting_works_when_no_categories_exist(self):
        DeviationType.objects.all().delete()
        self.client.force_login(self.reporter)
        list_page = self.client.get(reverse("deviations:deviation_list"))
        self.assertContains(list_page, reverse("deviations:deviation_create_untyped"))
        create_url = reverse("deviations:deviation_create_untyped")
        get_resp = self.client.get(create_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertNotIn("type", get_resp.context["form"].fields)
        post_resp = self.client.post(
            create_url,
            {
                "title": "Standalone issue",
                "priority": Deviation.Priorities.HIGH,
                "description": "Reported before any category was configured.",
                "reference": "Hallway B",
            },
        )
        deviation = Deviation.objects.get(title="Standalone issue")
        self.assertRedirects(post_resp, deviation.get_absolute_url())
        self.assertIsNone(deviation.type)
        self.assertEqual(deviation.reference, "Hallway B")

    def test_create_form_preselects_reference_from_query_string_and_obeys_field_modes(self):
        self.client.force_login(self.reporter)
        response = self.client.get(
            reverse("deviations:deviation_create", args=[self.category.pk])
            + "?reference=Radio+3"
        )
        self.assertEqual(response.context["form"].initial.get("reference"), "Radio 3")
        self.assertContains(response, 'value="Radio 3"')
        self.assertFalse(response.context["form"].fields["reference"].required)

        hidden_page = self.client.get(
            reverse("deviations:deviation_create", args=[self.hidden_ref_category.pk])
        )
        self.assertNotIn("reference", hidden_page.context["form"].fields)

        strict_url = reverse("deviations:deviation_create", args=[self.strict_category.pk])
        strict_page = self.client.get(strict_url)
        self.assertTrue(strict_page.context["form"].fields["reference"].required)
        invalid = self.client.post(
            strict_url,
            {
                "title": "Flat tyre",
                "type": self.strict_category.pk,
                "priority": Deviation.Priorities.HIGH,
                "description": "Front left tyre is flat.",
            },
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertIn("reference", invalid.context["form"].errors)

        valid = self.client.post(
            strict_url,
            {
                "title": "Flat tyre",
                "type": self.strict_category.pk,
                "priority": Deviation.Priorities.HIGH,
                "description": "Front left tyre is flat.",
                "reference": "Rescue 99",
            },
        )
        deviation = Deviation.objects.get(title="Flat tyre")
        self.assertRedirects(valid, deviation.get_absolute_url())
        self.assertEqual(deviation.reference, "Rescue 99")
        detail = self.client.get(deviation.get_absolute_url())
        self.assertContains(detail, "<strong>Reference:</strong> Rescue 99")

    def test_generic_subject_linking_and_report_classmethod(self):
        event_type = EventType.objects.create(title="Exercise", color="#0b5ed7")
        event = Event.objects.create(
            title="Winter SAR", description="Training", location="Base", type=event_type
        )
        deviation = Deviation.report(
            self.reporter,
            title="Missing stretcher",
            description="Not in bag.",
            subject=event,
            reference="Bag 4",
            type=self.category,
        )
        self.assertEqual(deviation.subject, event)
        self.assertEqual(deviation.reference, "Bag 4")
        self.assertEqual(list(Deviation.objects.for_subject(event)), [deviation])
        self.assertEqual(deviation.subject_url, event.get_absolute_url())

        # Detail view renders both subject (as link) and reference.
        self.client.force_login(self.reporter)
        detail = self.client.get(deviation.get_absolute_url())
        self.assertContains(detail, event.get_absolute_url())
        self.assertContains(detail, "Winter SAR")
        self.assertContains(detail, "<strong>Reference:</strong> Bag 4")

        # Editing the deviation via manage form preserves the GenericForeignKey subject untouched.
        self.client.force_login(self.responsible)
        self.client.post(
            deviation.get_absolute_url(),
            {
                "save": "",
                "status": Deviation.Statuses.IN_PROGRESS,
                "priority": deviation.priority,
                "due": deviation.due,
                "type": deviation.type_id,
                "reference": "Bag 4 updated",
            },
        )
        deviation.refresh_from_db()
        self.assertEqual(deviation.subject, event)
        self.assertEqual(deviation.reference, "Bag 4 updated")

        # Programmatic anonymous/system report falls back to SERVER_EMAIL.
        system_dev = Deviation.report(
            None,
            title="Automated check failed",
            description="Battery below 20%",
            subject=event,
        )
        self.assertIsNone(system_dev.submitter)
        self.assertEqual(system_dev.submitter_email, "server@example.com")

    def test_permission_guidance_is_shown_when_reporting_and_managing(self):
        guidance = {
            "visible_for": (
                "Select the groups that should be able to see this deviation. "
                "Responsible groups and persons and whoever reported it always have access."
            ),
            "responsible_groups": (
                "Select the groups responsible for handling this deviation and "
                "receiving email notifications while nobody is assigned. If none are selected, "
                "everyone who handles deviations receives the notifications."
            ),
        }
        deviation = self.external_report()
        self.client.force_login(self.responsible)
        for address, context_name in (
            (reverse("deviations:deviation_create", args=[self.category.pk]), "form"),
            (deviation.get_absolute_url(), "manage_form"),
        ):
            with self.subTest(address=address):
                response = self.client.get(address)
                self.assertEqual(response.status_code, 200)
                form = response.context[context_name]
                for name, text in guidance.items():
                    with self.subTest(field=name):
                        self.assertEqual(str(form.fields[name].help_text), text)
                        self.assertContains(response, text)

    def test_reporting_places_attachments_before_permissions_and_permissions_last(self):
        self.client.force_login(self.responsible)
        response = self.client.get(reverse("deviations:deviation_create", args=[self.category.pk]))
        self.assertContains(response, "Attach files")
        self.assertContains(response, 'id="id_attachments-upload"', count=1)
        self.assertContains(response, 'id="advancedSettings"', count=1)
        html = response.content.decode()
        attachments_start = html.index("Attach files")
        permissions_start = html.index('data-bs-target="#advancedSettings"')
        submit = html.index('type="submit"', permissions_start)
        for field in response.context["form"].main_fields:
            self.assertLess(html.index(f'id="{field.auto_id}"'), attachments_start)
        for plugin_form in response.context["plugin_forms"]:
            for field in plugin_form:
                self.assertLess(html.index(f'id="{field.auto_id}"'), permissions_start)
        self.assertLess(attachments_start, permissions_start)
        for name in ("visible_for", "responsible_groups"):
            position = html.index(f'id="id_{name}"')
            self.assertLess(permissions_start, position)
            self.assertLess(position, submit)
        self.assertRegex(
            html,
            r'(?s)<a [^>]*>Back</a>\s*<input type="submit" class="btn btn-primary float-end"',
        )

    def test_reporting_attachments_download_permissions_and_notifications(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            self.assertEqual(deviation.submitter_email, self.reporter.email)
            self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)
            attachment = deviation.comments.get().attachments.get()
            self.assertEqual(attachment.filename, "photo.txt")
            download_url = reverse("deviations:attachment_download", args=[attachment.pk])
            self.assertContains(
                self.client.get(reverse("deviations:deviation_detail", args=[deviation.pk])),
                download_url,
            )
            dl_resp = self.client.get(download_url)
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp["Cache-Control"], "private, no-store")
            self.assertEqual(dl_resp["Content-Type"], "application/octet-stream")
            self.assertIn('attachment; filename="photo.txt"', dl_resp["Content-Disposition"])
            self.assertEqual(b"".join(dl_resp.streaming_content), b"photo")
            dl_resp.close()

            # Outsider cannot download the attachment (404); anonymous redirected to login.
            outsider = UserProfile.objects.create(email="outsider@example.test", display_name="Out")
            self.client.force_login(outsider)
            self.assertEqual(self.client.get(download_url).status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.get(download_url).status_code, 302)

            self.assertEqual(
                list(Notification.objects.values_list("user", "slug")),
                [(self.responsible.pk, "deviations_new")],
            )

    def test_attachment_size_limit_validation(self):
        self.client.force_login(self.reporter)
        with patch("ephios_deviations.forms.MAX_ATTACHMENT_SIZE", 5):
            response = self.client.post(
                reverse("deviations:deviation_create", args=[self.category.pk]),
                {
                    "title": "Too big",
                    "type": self.category.pk,
                    "priority": 3,
                    "description": "Attachment exceeds limit.",
                    "attachments-upload": SimpleUploadedFile("huge.bin", b"0123456789"),
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Deviation.objects.filter(title="Too big").exists())
        self.assertTrue(response.context["plugin_forms"][0].errors)

    def test_saving_the_report_form_again_keeps_the_submitter(self):
        deviation = self.external_report()
        form = DeviationForm(
            {"title": "Fault", "type": self.category.pk, "description": "Broken", "priority": 3},
            instance=deviation,
            user=self.reporter,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        deviation.refresh_from_db()
        self.assertEqual(
            (deviation.submitter, deviation.submitter_email), (None, "external@example.test")
        )

    def test_the_edit_history_records_the_report(self):
        self.client.force_login(self.responsible)
        assign_perm("modellogging.view_logentry", self.responsible)
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            log_url = f"{reverse('core:log')}?object_type=deviation&object_id={deviation.pk}"
            response = self.client.get(reverse("deviations:deviation_detail", args=[deviation.pk]))
            self.assertNotContains(response, "was created")
            self.assertContains(self.client.get(log_url), "Broken radio")

    def test_reporters_only_see_their_own_deviations(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            self.report()
            self.client.force_login(self.responsible)
            self.report("Flat tyre")
            self.assertContains(
                self.client.get(reverse("deviations:deviation_list")), "Broken radio"
            )
            self.client.force_login(self.reporter)
            response = self.client.get(reverse("deviations:deviation_list"))
            self.assertContains(response, "Broken radio")
            self.assertNotContains(response, "Flat tyre")

    def test_the_list_can_be_filtered_including_reference_and_bulk_assign(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.responsible)
            self.report("Broken radio", reference="Shelf-42")
            self.report("Flat tyre", reference="Garage-1")
            list_url = reverse("deviations:deviation_list")
            response = self.client.get(list_url, {"query": "radio"})
            self.assertContains(response, "Broken radio")
            self.assertNotContains(response, "Flat tyre")
            by_ref = self.client.get(list_url, {"query": "Shelf-42"})
            self.assertContains(by_ref, "Broken radio")
            self.assertNotContains(by_ref, "Flat tyre")
            self.assertContains(self.client.get(list_url), "Flat tyre")
            self.assertNotContains(self.client.get(list_url, {"status": 5}), "Flat tyre")
            self.assertContains(self.client.get(list_url, {"priority": 3}), "Flat tyre")
            self.assertNotContains(self.client.get(list_url, {"priority": 1}), "Flat tyre")

            # Bulk assign through DeviationBulkUpdateView.
            radio = Deviation.objects.get(title="Broken radio")
            self.client.post(
                reverse("deviations:deviation_bulk"),
                {"deviation": [radio.pk], "assigned_to": self.responsible.pk},
            )
            radio.refresh_from_db()
            self.assertEqual(radio.assigned_to, self.responsible)
            assigned = self.client.get(list_url, {"assigned_to": self.responsible.pk})
            self.assertContains(assigned, "Broken radio")
            self.assertNotContains(assigned, "Flat tyre")

    def test_the_reported_by_search_offers_only_people_the_handler_already_sees(self):
        UserProfile.objects.create(email="hidden@example.test", display_name="Hidden")
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            self.report()
            self.client.force_login(self.responsible)
            page = self.client.get(reverse("deviations:deviation_list"))
            field_id = page.context["filter_form"].fields["submitter"].widget.field_id
            results = self.client.get(
                reverse("django_select2:auto-json"), {"field_id": field_id, "term": "example"}
            )
            self.assertCountEqual(
                [result["id"] for result in results.json()["results"]],
                [self.reporter.pk, self.responsible.pk],
            )

    def test_the_cards_show_assignment_category_and_overdue(self):
        DeviationType.objects.filter(pk=self.category.pk).update(color="#1ba1e2")
        gone = UserProfile.objects.create(email="gone@example.test", is_active=False)
        late = timezone.localdate() - timedelta(days=1)
        for fields in (
            {"submitter": self.reporter},
            {"assigned_to": self.responsible},
            {
                "assigned_to": self.responsible,
                "status": Deviation.Statuses.IN_PROGRESS,
                "due": late,
            },
            {"assigned_to": gone, "status": Deviation.Statuses.RESOLVED, "due": late},
        ):
            Deviation.objects.create(
                title="Card item", type=self.category, description="x", submitter_email="x@example.test", **fields
            )
        assign_perm(
            "deviations.view_deviation",
            self.reporters_group,
            Deviation.objects.get(assigned_to=gone),
        )
        self.client.force_login(self.responsible)
        page = self.client.get(reverse("deviations:deviation_list")).content.decode()
        for icon in ("info fa fa-user-check", "success fa", "info far"):
            self.assertIn(f"text-{icon}", page)
        self.assertNotIn("text-body-secondary far", page)
        self.assertIn(f"deviationtype-{self.category.pk}-color{{background-color:#1ba1e2;", page)
        self.assertEqual(page.count("fa-hourglass-half pe-1"), 1)
        self.assertEqual(page.count("fa-eye-slash pe-1"), 3)
        self.client.force_login(self.reporter)
        page = self.client.get(reverse("deviations:deviation_list")).content.decode()
        self.assertIn("text-body-secondary far", page)

    def test_crew_get_the_list_without_the_handlers_tiles_and_assignment_filters(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            self.report()
            page = self.client.get(reverse("deviations:deviation_list"), {"show": "mine"})
            self.assertContains(page, "Broken radio")
            self.assertEqual(page.context["tiles"], [])
            for name in ("assigned_to", "submitter", "show"):
                self.assertNotIn(name, page.context["filter_form"].fields)
            self.client.force_login(self.responsible)
            page = self.client.get(reverse("deviations:deviation_list"))
            self.assertEqual(len(page.context["tiles"]), 4)
            self.assertIn("show", page.context["filter_form"].fields)

    def test_only_managers_can_assign_and_close(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            self.assertEqual(deviation.due, timezone.localdate() + timedelta(days=7))
            manage_url = reverse("deviations:deviation_detail", args=[deviation.pk])
            self.assertEqual(self.client.post(manage_url, {"save": "", "status": 5}).status_code, 403)
            self.client.force_login(self.responsible)
            self.client.post(
                manage_url, {"save": "", "status": Deviation.Statuses.DRAFT, "priority": 3}
            )
            deviation.refresh_from_db()
            self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)
            self.assertNotContains(self.client.get(reverse("deviations:deviation_list")), ">Draft<")
            Notification.objects.all().delete()
            self.client.post(
                manage_url,
                {
                    "save": "",
                    "status": 5,
                    "assigned_to": self.responsible.pk,
                    "priority": deviation.priority,
                    "due": deviation.due,
                    "type": deviation.type_id,
                    "comment": "Unsaved draft",
                },
            )
            deviation.refresh_from_db()
            self.assertEqual(deviation.status, 5)
            self.assertEqual(deviation.assigned_to, self.responsible)
            self.assertFalse(deviation.comments.filter(comment="Unsaved draft").exists())
            self.assertEqual(
                sorted(Notification.objects.values_list("user", "slug")),
                [
                    (self.reporter.pk, "deviations_updated"),
                    (self.responsible.pk, "deviations_assigned"),
                ],
            )

    def test_repeated_updates_reach_the_reporter_once_and_render_mails(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            Notification.objects.all().delete()
            self.client.force_login(self.responsible)
            self.client.post(
                reverse("deviations:deviation_detail", args=[deviation.pk]),
                {"comment": "Looking into it."},
            )
            self.client.post(
                reverse("deviations:deviation_detail", args=[deviation.pk]),
                {
                    "save": "",
                    "status": Deviation.Statuses.IN_PROGRESS,
                    "priority": deviation.priority,
                    "due": deviation.due,
                    "type": deviation.type_id,
                },
            )
            updates = Notification.objects.filter(user=self.reporter).order_by("pk")
            self.assertEqual([update.is_obsolete for update in updates], [True, False])
            mail.outbox.clear()
            with patch(
                "ephios.core.services.notifications.backends.send_user_notification"
            ) as pushed:
                contextvars.Context().run(send_all_notifications)
            self.assertEqual(len(pushed.call_args_list), 1)
            self.assertEqual(pushed.call_args_list[0].kwargs["user"], self.reporter)
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn("Broken radio", mail.outbox[0].subject)
            self.assertFalse(Notification.objects.filter(processing_completed=False).exists())

            # Verify every notification subclass renders both plaintext and HTML cleanly.
            for handler in (
                NewDeviationNotification,
                DeviationAssignedNotification,
                DeviationNotifyNotification,
                DeviationUpdatedNotification,
                DeviationOverdueNotification,
            ):
                n = Notification(
                    slug=handler.slug,
                    user=self.reporter,
                    data={"deviation": deviation.pk, "deviation_title": deviation.title},
                )
                self.assertIn("Broken radio", handler.as_html(n))
                self.assertIn(deviation.get_absolute_url(), handler.as_plaintext(n))

    def test_being_assigned_replaces_the_new_deviation_notification_waiting_for_the_same_person(
        self,
    ):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            manager = UserProfile.objects.create(
                email="manager@example.test", display_name="Manager"
            )
            self.managers_group.user_set.add(manager)
            self.client.force_login(manager)
            self.client.post(
                reverse("deviations:deviation_detail", args=[deviation.pk]),
                {
                    "save": "",
                    "status": 3,
                    "assigned_to": self.responsible.pk,
                    "priority": deviation.priority,
                    "due": deviation.due,
                    "type": deviation.type_id,
                },
            )
            waiting = Notification.objects.filter(user=self.responsible)
            self.assertEqual(
                sorted((n.slug, n.is_obsolete) for n in waiting),
                [("deviations_assigned", False), ("deviations_new", True)],
            )

    def test_managers_delete_a_deviation_and_clean_up_stored_files(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            attachment = deviation.comments.get().attachments.get()
            stored_name = attachment.file.name
            storage = attachment.file.storage
            self.assertTrue(storage.exists(stored_name))
            self.assertTrue(Notification.objects.filter(data__deviation=deviation.pk).exists())
            delete_url = reverse("deviations:deviation_bulk_delete")
            chosen = {"deviation": deviation.pk}
            self.assertEqual(self.client.post(delete_url, chosen).status_code, 403)
            self.client.force_login(self.responsible)
            self.assertContains(self.client.post(delete_url, chosen), "Broken radio")
            with self.captureOnCommitCallbacks(execute=True):
                self.assertRedirects(
                    self.client.post(delete_url, {**chosen, "confirm": "1"}),
                    reverse("deviations:deviation_list"),
                )
            self.assertFalse(Deviation.objects.filter(pk=deviation.pk).exists())
            self.assertFalse(Notification.objects.filter(data__deviation=deviation.pk).exists())
            self.assertFalse(DeviationAttachment.objects.filter(pk=attachment.pk).exists())
            self.assertFalse(storage.exists(stored_name))

    def test_commenting_with_open_edits_saves_both_and_notifies_once(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            detail_url = reverse("deviations:deviation_detail", args=[deviation.pk])
            Notification.objects.all().delete()
            self.client.force_login(self.responsible)
            self.assertRedirects(
                self.client.post(
                    detail_url,
                    {
                        "comment": "Priority raised.",
                        "status": Deviation.Statuses.IN_PROGRESS,
                        "priority": Deviation.Priorities.HIGH,
                        "due": deviation.due,
                        "type": deviation.type_id,
                    },
                ),
                detail_url,
            )
            deviation.refresh_from_db()
            self.assertEqual(
                (deviation.status, deviation.priority),
                (Deviation.Statuses.IN_PROGRESS, Deviation.Priorities.HIGH),
            )
            self.assertTrue(deviation.comments.filter(comment="Priority raised.").exists())
            self.assertEqual(
                list(Notification.objects.values_list("user", "slug")),
                [(self.reporter.pk, "deviations_updated")],
            )

            # Invalid edits keep both forms and draft intact.
            Notification.objects.all().delete()
            assignee = UserProfile.objects.create(
                email="assignee@example.test",
                display_name="Assignee",
                preferred_language="en",
            )
            Deviation.objects.filter(pk=deviation.pk).update(assigned_to=assignee)
            self.client.force_login(assignee)
            invalid = self.client.post(
                detail_url,
                {
                    "comment": "Keep this draft.",
                    "status": Deviation.Statuses.IN_PROGRESS,
                    "priority": Deviation.Priorities.CRITICAL,
                    "assigned_to": "",
                    "due": "",
                },
            )
            self.assertEqual(invalid.status_code, 200)
            self.assertContains(invalid, "Keep this draft.")
            self.assertContains(invalid, 'name="status"')
            self.assertIn("due", invalid.context["manage_form"].errors)
            self.assertContains(invalid, "invalid-feedback")
            deviation.refresh_from_db()
            self.assertEqual(
                (deviation.assigned_to, deviation.priority), (assignee, Deviation.Priorities.HIGH)
            )
            self.assertFalse(deviation.comments.filter(comment="Keep this draft.").exists())
            self.assertFalse(Notification.objects.exists())

            # Reporters without manage rights cannot sneak edit fields into a comment.
            self.client.force_login(self.reporter)
            self.client.post(
                detail_url,
                {
                    "comment": "Reporter note.",
                    "status": Deviation.Statuses.CLOSED,
                    "priority": Deviation.Priorities.CRITICAL,
                    "due": deviation.due,
                },
            )
            deviation.refresh_from_db()
            self.assertEqual(
                (deviation.status, deviation.priority),
                (Deviation.Statuses.IN_PROGRESS, Deviation.Priorities.HIGH),
            )
            self.assertTrue(deviation.comments.filter(comment="Reporter note.").exists())

    def test_an_overdue_deviation_reminds_its_assignee_once_a_day_until_closed(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            Deviation.objects.filter(pk=deviation.pk).update(
                due=timezone.localdate() - timedelta(days=1), assigned_to=self.responsible
            )
            Notification.objects.all().delete()
            remind_overdue(sender=None)
            remind_overdue(sender=None)
            self.assertEqual(
                list(Notification.objects.values_list("user", "slug")),
                [(self.responsible.pk, "deviations_overdue")],
            )
            Deviation.objects.filter(pk=deviation.pk).update(status=Deviation.Statuses.CLOSED)
            Notification.objects.all().delete()
            remind_overdue(sender=None)
            self.assertFalse(Notification.objects.exists())

    def test_view_only_access_neither_offers_nor_accepts_comments(self):
        viewer = UserProfile.objects.create(email="viewer@example.test", display_name="Viewer")
        assign_perm("deviations.view_deviation", viewer)
        deviation = self.external_report()
        self.client.force_login(viewer)
        page = deviation.get_absolute_url()
        self.assertNotContains(self.client.get(page), 'name="comment"')
        self.assertEqual(self.client.post(page, {"comment": "Hidden write"}).status_code, 403)
        self.assertFalse(deviation.comments.exists())

    def test_comment_attachments_and_ordering(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(self.reporter)
            deviation = Deviation.objects.get(pk=self.report().url.split("/")[-2])
            page = deviation.get_absolute_url()
            # A file posted afterwards without text is an entry of the thread, not the Attachments box.
            self.client.post(
                page, {"attachments-upload": SimpleUploadedFile("later.txt", b"later")}
            )
            self.client.force_login(self.responsible)
            self.client.post(
                page,
                {
                    "comment": "See the fix.",
                    "attachments-upload": [
                        SimpleUploadedFile("fix1.txt", b"fix1"),
                        SimpleUploadedFile("fix2.txt", b"fix2"),
                    ],
                },
            )
            response = self.client.get(page)
            self.assertEqual(
                [att.filename for att in response.context["attachments"]], ["photo.txt"]
            )
            self.assertEqual(
                [
                    (entry.comment, [att.filename for att in entry.attachments.all()])
                    for entry in response.context["comments"]
                ],
                [("See the fix.", ["fix1.txt", "fix2.txt"]), ("", ["later.txt"])],
            )
            for filename in ("photo.txt", "fix1.txt", "fix2.txt", "later.txt"):
                self.assertContains(response, filename, count=1)

    def test_dynamic_category_switching_and_edge_cases(self):
        team = Group.objects.create(name="VehicleTeam")
        assign_perm("deviations.change_deviationtype", team, self.strict_category)
        handler = UserProfile.objects.create(email="vhandler@example.test", display_name="Handler")
        team.user_set.add(handler)

        url = reverse("deviations:deviation_create", args=[self.category.pk])
        fields_url = reverse("deviations:deviation_type_fields", args=["SELECT_VALUE"])
        strict_fields_url = reverse(
            "deviations:deviation_type_fields", args=[self.strict_category.pk]
        )

        self.client.force_login(self.reporter)
        page = self.client.get(url)
        self.assertContains(page, 'data-ajax-replace-select="id_type"')
        self.assertContains(page, f'data-ajax-replace-url="{fields_url}"')

        link_fragment = self.client.get(f"{strict_fields_url}?reference=Unit+5")
        self.assertContains(link_fragment, 'value="Unit 5"')
        self.assertContains(link_fragment, "required")
        self.assertEqual(self.client.get(f"{strict_fields_url}?part=access").content.strip(), b"")
        self.assertEqual(
            self.client.get(reverse("deviations:deviation_type_fields", args=["bad"])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("deviations:deviation_type_fields", args=["9" * 30])
            ).status_code,
            404,
        )

        self.client.force_login(self.responsible)
        self.assertContains(
            self.client.get(f"{strict_fields_url}?part=access"),
            f'<option value="{team.pk}" selected>VehicleTeam</option>',
            html=True,
        )

        # Switching to strict category on POST requires reference and transfers responsible team.
        self.client.force_login(self.reporter)
        payload = {
            "title": "Cracked mirror",
            "type": self.strict_category.pk,
            "priority": Deviation.Priorities.HIGH,
            "description": "Right wing mirror.",
        }
        invalid = self.client.post(url, payload)
        self.assertIn("reference", invalid.context["form"].errors)
        response = self.client.post(url, {**payload, "reference": "Unit 5"})
        deviation = Deviation.objects.get(title="Cracked mirror")
        self.assertRedirects(response, deviation.get_absolute_url())
        self.assertEqual((deviation.type, deviation.reference), (self.strict_category, "Unit 5"))
        self.assertTrue(handler.has_perm("deviations.change_deviation", deviation))

        # Deleted category supports "none" fields endpoint cleanly.
        self.client.force_login(self.responsible)
        none_url = (
            f"{reverse('deviations:deviation_type_fields', args=['none'])}?deviation={deviation.pk}"
        )
        self.assertEqual(self.client.get(none_url).status_code, 404)
        Deviation.objects.filter(pk=deviation.pk).update(type=None)
        self.assertEqual(self.client.get(none_url).status_code, 200)

    def test_every_member_may_report(self):
        stranger = UserProfile.objects.create(
            email="stranger@example.test", display_name="Stranger"
        )
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.client.force_login(stranger)
            self.assertEqual(self.client.get(reverse("deviations:deviation_list")).status_code, 200)
            self.report()

    def test_dynamic_companion_link_detection_via_generic_subject(self):
        # Simulate an installed & enabled companion model (using stock EventType as stand-in).
        item = EventType.objects.create(title="Rescue Boat 1", color="#0b5ed7")
        boat_cat = DeviationType.objects.create(
            title="Fleet",
            color="#0f7480",
            reference_field=DeviationType.FieldMode.HIDDEN,
            vehicle_field=DeviationType.FieldMode.REQUIRED,
        )
        fake_links = {
            "vehicle": (
                ("core", "EventType"),
                "Vehicle",
                ["title__icontains"],
                lambda model, user: model.objects.all(),
            )
        }
        with (
            patch("ephios_deviations.forms.COMPANION_LINKS", fake_links),
            patch("ephios_deviations.forms.get_companion_model", lambda name: EventType if name == "vehicle" else None),
        ):
            self.client.force_login(self.reporter)
            url = reverse("deviations:deviation_create", args=[boat_cat.pk])
            page = self.client.get(f"{url}?vehicle={item.pk}")
            self.assertEqual(page.status_code, 200)
            self.assertIn("vehicle", page.context["form"].fields)
            self.assertTrue(page.context["form"].fields["vehicle"].required)

            # Submitting without required companion field fails validation.
            invalid = self.client.post(
                url,
                {
                    "title": "Engine stall",
                    "type": boat_cat.pk,
                    "priority": Deviation.Priorities.HIGH,
                    "description": "Stalled on launch.",
                },
            )
            self.assertEqual(invalid.status_code, 200)
            self.assertIn("vehicle", invalid.context["form"].errors)

            # Submitting with companion object stores it into GenericForeignKey subject.
            valid = self.client.post(
                url,
                {
                    "title": "Engine stall",
                    "type": boat_cat.pk,
                    "priority": Deviation.Priorities.HIGH,
                    "description": "Stalled on launch.",
                    "vehicle": item.pk,
                },
            )
            deviation = Deviation.objects.get(title="Engine stall")
            self.assertRedirects(valid, deviation.get_absolute_url())
            self.assertEqual(deviation.subject, item)

            # Manager sees companion field pre-populated on detail page without duplicate fact row.
            self.client.force_login(self.responsible)
            detail = self.client.get(deviation.get_absolute_url())
            self.assertEqual(detail.context["manage_form"].initial.get("vehicle"), item.pk)
            self.assertTrue(detail.context["manage_shows_subject"])

    def test_vehicle_deviations_insert_html_renders_open_subject_deviations(self):
        from django.test import RequestFactory
        from ephios.core.signals import insert_html

        subject = EventType.objects.create(title="Patrol Car 1", color="#0b5ed7")
        open_dev = Deviation.report(
            self.reporter, "Broken headlight", "Front left light out.", subject=subject
        )
        closed_dev = Deviation.report(
            self.reporter, "Old dent", "Already fixed.", subject=subject
        )
        Deviation.objects.filter(pk=closed_dev.pk).update(status=Deviation.Statuses.CLOSED)
        unrelated = Deviation.report(self.reporter, "Unrelated", "Other issue.")

        rf = RequestFactory()
        request = rf.get("/")
        request.user = self.responsible
        html = "".join(
            fragment
            for __, fragment in insert_html.send(
                sender="vehicle_deviations", request=request, vehicle=subject
            )
            if fragment
        )
        self.assertIn("Open deviations", html)
        self.assertIn(open_dev.title, html)
        self.assertIn(open_dev.get_absolute_url(), html)
        self.assertNotIn(closed_dev.title, html)
        self.assertNotIn(unrelated.title, html)

    def test_disabled_plugin_notification_subclass_is_filtered_out(self):
        from ephios.core.services.notifications.types import enabled_notification_types

        class FakePluginNotification(NewDeviationNotification):
            slug = "deviations_fake_disabled_plugin"
            title = "Fake disabled plugin"

        FakePluginNotification.__module__ = "ephios_disabled_plugin.notifications"
        try:
            slugs = [handler.slug for handler in enabled_notification_types()]
            self.assertNotIn(FakePluginNotification.slug, slugs)
            with patch(
                "ephios_deviations.signals.is_receiver_path_enabled",
                side_effect=lambda mod: mod == "ephios_disabled_plugin.notifications",
            ):
                enabled_slugs = [handler.slug for handler in enabled_notification_types()]
                self.assertIn(FakePluginNotification.slug, enabled_slugs)
        finally:
            # Avoid leaving the temporary subclass attached to NewDeviationNotification.
            del FakePluginNotification
            import gc

            gc.collect()

