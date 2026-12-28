from django.contrib.auth.models import Group, Permission
from django.urls import reverse
from guardian.shortcuts import assign_perm, get_users_with_perms

from ephios.core.models import Notification, UserProfile
from ephios.extra.permissions import get_groups_with_perms
from ephios.modellogging.models import LogEntry

from ephios_deviations.forms import DeviationForm, DeviationManageForm
from ephios_deviations.models import Deviation, DeviationType
from ephios_deviations.notifications import NewDeviationNotification
from tests.conftest import DeviationTestCase


class DeviationTypeAccessTests(DeviationTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.transport = Group.objects.create(name="Transport")
        cls.crew = Group.objects.create(name="Crew")
        viewers = Group.objects.create(name="Viewers")
        viewers.permissions.add(Permission.objects.get(codename="view_deviation"))

        cls.equipment_type = DeviationType.objects.create(
            title="Equipment and materials",
            color="#8a5a2b",
            reference_field=DeviationType.FieldMode.OPTIONAL,
        )
        cls.vehicle_type = DeviationType.objects.create(
            title="Vehicle",
            color="#0f7480",
            reference_field=DeviationType.FieldMode.REQUIRED,
        )
        cls.hse_type = DeviationType.objects.create(
            title="HSE",
            color="#14783c",
            reference_field=DeviationType.FieldMode.HIDDEN,
        )
        assign_perm("deviations.view_deviationtype", cls.crew, cls.vehicle_type)
        assign_perm("deviations.change_deviationtype", cls.transport, cls.vehicle_type)
        cls.reporter = cls.member("reporter@example.test", cls.crew)
        cls.crewmate = cls.member("crewmate@example.test", cls.crew)
        cls.responsible = cls.member("responsible@example.test", cls.transport)
        cls.viewer = cls.member("viewer@example.test", viewers)
        cls.outsider = cls.member("outsider@example.test")
        cls.manager = cls.member("manager@example.test")
        cls.manager.user_permissions.add(Permission.objects.get(codename="change_deviation"))

    @staticmethod
    def member(email, *groups):
        user = UserProfile.objects.create(email=email, display_name=email.split("@")[0])
        user.groups.set(groups)
        return user

    def as_user(self, user):
        self.client.force_login(user)
        return self.client

    def report(self, **data):
        response = self.as_user(self.reporter).post(
            reverse("deviations:deviation_create", args=[self.vehicle_type.pk]),
            {
                "title": "Brake light",
                "type": self.vehicle_type.pk,
                "priority": 3,
                "description": "Left one.",
                "reference": "Rescue 1",
                **data,
            },
        )
        self.assertEqual(response.status_code, 302)
        return Deviation.objects.get(title="Brake light")

    def manage(self, user, deviation, **data):
        return self.as_user(user).post(
            reverse("deviations:deviation_detail", args=[deviation.pk]),
            {
                "save": "",
                "status": 2,
                "priority": 3,
                "due": deviation.due,
                "type": deviation.type_id,
                "reference": deviation.reference,
                "responsible_groups": [self.transport.pk],
                **data,
            },
        )

    def test_a_reporter_gets_the_type_defaults_and_cannot_change_them(self):
        deviation = self.report(visible_for=[], responsible_groups=[])
        self.assertEqual(deviation.type, self.vehicle_type)
        self.assertTrue(self.responsible.has_perm("deviations.change_deviation", deviation))
        self.assertTrue(self.crewmate.has_perm("deviations.view_deviation", deviation))

    def test_links_do_not_get_anyone_past_the_rules(self):
        deviation = self.report()
        detail = reverse("deviations:deviation_detail", args=[deviation.pk])
        delete = reverse("deviations:deviation_bulk_delete")
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 404)
        self.assertEqual(self.manage(self.outsider, deviation).status_code, 404)
        self.assertEqual(
            self.as_user(self.outsider).post(delete, {"deviation": deviation.pk}).status_code, 403
        )
        types = reverse("deviations:deviationtype_list")
        self.assertEqual(self.as_user(self.outsider).get(types).status_code, 403)
        self.assertEqual(self.as_user(self.viewer).get(detail).status_code, 200)
        self.assertEqual(self.manage(self.viewer, deviation).status_code, 403)
        self.assertEqual(
            self.as_user(self.viewer).post(delete, {"deviation": deviation.pk}).status_code, 403
        )

    def test_moving_category_transfers_access_and_notifies_new_responsible_group(self):
        hse_group = Group.objects.create(name="HSETeam")
        hse_handler = self.member("hse@example.test", hse_group)
        assign_perm("deviations.change_deviationtype", hse_group, self.hse_type)
        deviation = self.report()
        Notification.objects.all().delete()

        # Moving away transfers access to HSE, drops an invalid assignee without a bogus log entry, and redirects.
        response = self.manage(
            self.responsible,
            deviation,
            type=self.hse_type.pk,
            assigned_to=self.responsible.pk,
        )
        self.assertRedirects(response, reverse("deviations:deviation_list"))
        deviation.refresh_from_db()
        self.assertEqual((deviation.type, deviation.assigned_to), (self.hse_type, None))
        self.assertTrue(hse_handler.has_perm("deviations.change_deviation", deviation))
        self.assertFalse(self.responsible.has_perm("deviations.change_deviation", deviation))
        self.assertFalse(self.crewmate.has_perm("deviations.view_deviation", deviation))
        self.assertCountEqual(
            Notification.objects.values_list("user", "slug"),
            [(self.reporter.pk, "deviations_updated"), (hse_handler.pk, "deviations_updated")],
        )
        last_log = LogEntry.objects.filter(content_type__model="deviation").latest("pk")
        self.assertNotIn("field-assigned_to", last_log.data)

        # Global managers preview defaults on switch, restore saved access on switch-back, and keep custom choices.
        assign_perm("deviations.view_deviation", self.crew, deviation)
        self.as_user(self.manager)
        for type_, group in ((self.vehicle_type, self.transport), (self.hse_type, self.crew)):
            url = reverse("deviations:deviation_type_fields", args=[type_.pk])
            self.assertContains(
                self.client.get(f"{url}?part=access&deviation={deviation.pk}"),
                f'<option value="{group.pk}" selected>{group.name}</option>',
                html=True,
            )
        # Moving to Vehicle while keeping the previous permissions preserves the manager's explicit choice.
        self.manage(
            self.manager,
            deviation,
            type=self.vehicle_type.pk,
            visible_for=[self.crew.pk],
            responsible_groups=[hse_group.pk],
        )
        self.assertFalse(self.responsible.has_perm("deviations.change_deviation", deviation))
        self.assertTrue(hse_handler.has_perm("deviations.change_deviation", deviation))

        # Switching category on Create as a global manager also keeps custom permissions.
        self.as_user(self.manager).post(
            reverse("deviations:deviation_create", args=[self.hse_type.pk]),
            {
                "title": "Private vehicle",
                "type": self.vehicle_type.pk,
                "priority": 3,
                "description": "Confidential.",
                "reference": "Car 7",
                "visible_for": [],
                "responsible_groups": [hse_group.pk],
            },
        )
        private = Deviation.objects.get(title="Private vehicle")
        self.assertFalse(self.crewmate.has_perm("deviations.view_deviation", private))
        self.assertTrue(hse_handler.has_perm("deviations.change_deviation", private))

    def test_the_responsible_group_manages_but_cannot_delete(self):
        deviation = self.report()
        self.assertEqual(self.manage(self.responsible, deviation).status_code, 302)
        delete = reverse("deviations:deviation_bulk_delete")
        response = self.as_user(self.responsible).post(delete, {"deviation": deviation.pk})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Deviation.objects.filter(pk=deviation.pk).exists())

    def test_access_follows_being_added_and_removed(self):
        deviation = self.report()
        detail = reverse("deviations:deviation_detail", args=[deviation.pk])
        others = Group.objects.create(name="Others")
        others.user_set.add(self.outsider)
        self.manage(self.manager, deviation, visible_for=[others.pk])
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 200)
        # A handler's own save leaves the access as the manager set it.
        self.manage(self.responsible, deviation, visible_for=[])
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 200)
        self.manage(self.manager, deviation, visible_for=[])
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 404)
        self.assertEqual(self.as_user(self.crewmate).get(detail).status_code, 404)

    def test_no_person_is_made_responsible_beside_whoever_it_is_assigned_to(self):
        deviation = self.report()
        response = self.as_user(self.manager).get(deviation.get_absolute_url())
        self.assertNotContains(response, 'name="responsible_users"')
        self.manage(self.manager, deviation, responsible_users=[self.outsider.pk])
        self.assertFalse(self.outsider.has_perm("deviations.change_deviation", deviation))

    def test_whoever_is_assigned_handles_the_deviation_but_sets_no_access(self):
        deviation = self.report()
        detail = reverse("deviations:deviation_detail", args=[deviation.pk])
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 404)
        self.manage(self.manager, deviation, assigned_to=self.outsider.pk)
        page = self.as_user(self.outsider).get(detail)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="visible_for"')
        self.assertNotContains(page, 'name="type"')
        self.assertContains(page, f"<strong>Category:</strong> {self.vehicle_type}")
        self.manage(
            self.outsider,
            deviation,
            status=3,
            assigned_to=self.outsider.pk,
            visible_for=[self.crew.pk, self.transport.pk],
        )
        deviation.refresh_from_db()
        self.assertEqual(deviation.status, 3)
        self.assertEqual(self.as_user(self.crewmate).get(detail).status_code, 404)
        # Handing it to someone outside the handlers is refused; handing it back works.
        self.manage(self.outsider, deviation, assigned_to=self.crewmate.pk)
        deviation.refresh_from_db()
        self.assertEqual(deviation.assigned_to, self.outsider)
        self.manage(self.outsider, deviation, assigned_to="")
        deviation.refresh_from_db()
        self.assertIsNone(deviation.assigned_to)
        self.assertEqual(self.as_user(self.outsider).get(detail).status_code, 404)

    def test_recipients_are_picked_among_readers_and_hear_of_every_update(self):
        deviation = self.report()
        detail = reverse("deviations:deviation_detail", args=[deviation.pk])
        self.manage(self.manager, deviation, notify=[self.outsider.pk])
        self.assertFalse(deviation.notify.exists())
        self.manage(self.manager, deviation, notify=[self.crewmate.pk], visible_for=[self.crew.pk])
        self.assertEqual(list(deviation.notify.all()), [self.crewmate])
        # Being told grants nothing: the crewmate still only reads it.
        self.assertEqual(self.manage(self.crewmate, deviation).status_code, 403)
        # Only handlers get the cards; a manager on the list finds it under Notifications.
        deviation.notify.add(self.manager)
        page = self.as_user(self.manager).get(reverse("deviations:deviation_list"))
        self.assertEqual(
            {tile["key"]: tile["count"] for tile in page.context["tiles"]}["notify"], 1
        )
        deviation.notify.remove(self.manager)
        Notification.objects.all().delete()
        self.as_user(self.reporter).post(detail, {"comment": "Still broken"})
        updated = Notification.objects.filter(slug="deviations_updated")
        self.assertIn(self.crewmate.pk, updated.values_list("user", flat=True))
        # Once the crewmate may no longer open it, the list stops telling them anything.
        self.manage(self.manager, deviation, visible_for=[], notify=[self.crewmate.pk])
        self.assertEqual(list(deviation.notify.all()), [self.crewmate])
        Notification.objects.all().delete()
        self.as_user(self.reporter).post(detail, {"comment": "Fixed"})
        self.assertNotIn(self.crewmate.pk, updated.values_list("user", flat=True))
        self.assertNotContains(self.as_user(self.manager).get(detail), "crewmate")

    def test_whoever_may_be_told_is_exactly_whoever_may_open_it(self):
        deviation = self.report()
        everyone = self.member("everyone@example.test")
        everyone.user_permissions.add(Permission.objects.get(codename="view_deviation"))
        assignee = self.member("assignee@example.test")
        deviation.assigned_to = assignee
        deviation.save()
        readers = set(deviation.readers())
        for user in UserProfile.objects.all():
            with self.subTest(user=user.email):
                self.assertEqual(
                    user in readers,
                    Deviation.objects.viewable_by(user).filter(pk=deviation.pk).exists(),
                )

    def test_changing_only_the_recipients_tells_only_whoever_was_added(self):
        deviation = self.report()
        Notification.objects.all().delete()
        self.manage(
            self.manager,
            deviation,
            status=deviation.status,
            notify=[self.crewmate.pk],
            visible_for=[self.crew.pk],
        )
        self.assertEqual(list(deviation.notify.all()), [self.crewmate])
        self.assertEqual(
            list(Notification.objects.values_list("user", "slug")),
            [(self.crewmate.pk, "deviations_notify")],
        )

    def test_changing_only_access_sends_no_notification(self):
        deviation = self.report()
        Notification.objects.all().delete()
        self.manage(
            self.manager,
            deviation,
            status=deviation.status,
            visible_for=[],
            responsible_groups=[self.crew.pk],
        )
        self.assertTrue(self.crewmate.has_perm("deviations.change_deviation", deviation))
        self.assertFalse(self.responsible.has_perm("deviations.change_deviation", deviation))
        self.assertFalse(Notification.objects.exists())

    def test_commenting_while_assigning_and_notifying_sends_each_person_one_notification(self):
        deviation = self.report()
        Notification.objects.all().delete()
        self.as_user(self.manager).post(
            deviation.get_absolute_url(),
            {
                "comment": "Please take a look.",
                "status": Deviation.Statuses.IN_PROGRESS,
                "priority": deviation.priority,
                "due": deviation.due,
                "type": deviation.type_id,
                "reference": deviation.reference,
                "assigned_to": self.responsible.pk,
                "notify": [self.crewmate.pk],
                "visible_for": [self.crew.pk],
                "responsible_groups": [self.transport.pk],
            },
        )
        deviation.refresh_from_db()
        self.assertEqual(deviation.assigned_to, self.responsible)
        self.assertEqual(list(deviation.notify.all()), [self.crewmate])
        self.assertTrue(deviation.comments.filter(comment="Please take a look.").exists())
        self.assertEqual(
            sorted(Notification.objects.values_list("user", "slug")),
            sorted([
                (self.reporter.pk, "deviations_updated"),
                (self.responsible.pk, "deviations_assigned"),
                (self.crewmate.pk, "deviations_notify"),
            ]),
        )

    def test_deleting_a_category_keeps_every_page_working(self):
        admin = UserProfile.objects.create(email="admin@example.test", is_superuser=True)
        self.assertEqual(
            self.as_user(admin).get(reverse("deviations:deviation_list")).status_code, 200
        )
        delete_url = reverse("deviations:deviationtype_delete", args=[self.equipment_type.pk])
        confirm_page = self.client.get(delete_url)
        self.assertEqual(confirm_page.status_code, 200)
        self.assertTemplateUsed(confirm_page, "deviations/deviationtype_confirm_delete.html")
        self.assertContains(
            confirm_page,
            f'Are you sure you want to delete the deviation type "{self.equipment_type}"?',
        )
        self.client.post(delete_url)
        self.assertFalse(DeviationType.objects.filter(pk=self.equipment_type.pk).exists())
        self.assertEqual(self.client.get(reverse("deviations:deviation_list")).status_code, 200)
        self.assertIsNone(Deviation.report(admin, "Short", "One short").type)

    def test_the_type_pages_save_the_defaults_and_hide_uninstalled_companion_fields(self):
        admin = UserProfile.objects.create(email="admin@example.test", is_superuser=True)
        self.as_user(admin)
        list_page = self.client.get(reverse("deviations:deviationtype_list"))
        self.assertEqual(list_page.status_code, 200)
        self.assertTemplateUsed(list_page, "deviations/deviationtype_list.html")
        self.assertContains(list_page, self.vehicle_type.title)

        create_page = self.client.get(reverse("deviations:deviationtype_create"))
        self.assertEqual(create_page.status_code, 200)
        self.assertTemplateUsed(create_page, "deviations/deviationtype_form.html")
        self.assertIn("reference_field", create_page.context["form"].fields)
        for companion in DeviationType.COMPANION_LINK_FIELDS:
            self.assertNotIn(f"{companion}_field", create_page.context["form"].fields)

        self.client.post(
            reverse("deviations:deviationtype_create"),
            {
                "title": "Boat",
                "color": "#343a40",
                "visible_for": [self.crew.pk],
                "reference_field": DeviationType.FieldMode.REQUIRED,
            },
        )
        boat = DeviationType.objects.get(title="Boat")
        self.assertEqual(boat.field_mode("reference"), DeviationType.FieldMode.REQUIRED)
        self.assertEqual(
            list(
                get_groups_with_perms(
                    boat, only_with_perms_in=["view_deviationtype"], accept_global_perms=False
                )
            ),
            [self.crew],
        )
        for address in (
            reverse("deviations:deviationtype_create"),
            reverse("deviations:deviationtype_edit", args=[boat.pk]),
        ):
            with self.subTest(address=address):
                response = self.client.get(address)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "deviations/deviationtype_form.html")
                for name, label in (
                    ("visible_for", "Deviations of this type should by default be visible for"),
                    (
                        "responsible_groups",
                        "Groups that are responsible for this deviation type by default",
                    ),
                ):
                    with self.subTest(field=name):
                        field = response.context["form"].fields[name]
                        self.assertEqual(field.help_text, "")
                        self.assertEqual(str(field.label), label)
                        self.assertContains(response, label)
                        self.assertNotContains(response, f'id="id_{name}_helptext"')
        self.client.post(
            reverse("deviations:deviationtype_edit", args=[boat.pk]),
            {
                "title": "Boat",
                "color": "#343a40",
                "responsible_groups": [self.transport.pk],
                "reference_field": DeviationType.FieldMode.OPTIONAL,
            },
        )
        self.assertEqual(
            list(
                get_groups_with_perms(
                    boat, only_with_perms_in=["view_deviationtype"], accept_global_perms=False
                )
            ),
            [],
        )
        self.assertEqual(
            list(
                get_groups_with_perms(
                    boat, only_with_perms_in=["change_deviationtype"], accept_global_perms=False
                )
            ),
            [self.transport],
        )
        self.assertEqual(
            list(
                get_users_with_perms(
                    boat, only_with_perms_in=["change_deviationtype"], with_group_users=False
                )
            ),
            [],
        )

    def test_the_type_history_keeps_one_line_per_default(self):
        admin = UserProfile.objects.create(email="historian@example.test", is_superuser=True)
        self.as_user(admin).post(
            reverse("deviations:deviationtype_create"),
            {
                "title": "Boat",
                "color": "#343a40",
                "responsible_groups": [self.transport.pk],
                "reference_field": DeviationType.FieldMode.REQUIRED,
            },
        )
        boat = DeviationType.objects.get(title="Boat")
        entry = LogEntry.objects.get(
            content_type__model="deviationtype", content_object_id=boat.pk, action_type="create"
        )
        statements = [
            statement for record in entry.records for statement in record.value_statements()
        ]
        self.assertEqual(
            {str(s["label"]): list(s["objects"]) for s in statements if "objects" in s},
            {
                "Deviations of this type should by default be visible for": [],
                "Groups that are responsible for this deviation type by default": ["Transport"],
            },
        )
        self.assertEqual(
            {str(s["label"]): str(s["value"]) for s in statements if "value" in s}["Reference"],
            "Required",
        )

    def test_while_no_person_is_assigned_the_responsible_team_gets_the_mails(self):
        team = Group.objects.create(name="IT-team")
        member = UserProfile.objects.create(email="member@example.test", display_name="Member")
        team.user_set.add(member)
        deviation_type = DeviationType.objects.create(title="IT")
        assign_perm("deviations.change_deviationtype", team, deviation_type)
        reporter = UserProfile.objects.create(email="it@example.test", display_name="Reporter")
        deviation = Deviation.report(reporter, "Printer", "Out of toner", type=deviation_type)
        NewDeviationNotification.send(deviation)
        self.assertEqual(list(deviation.team()), [member])
        self.assertEqual(list(Notification.objects.values_list("user", flat=True)), [member.pk])

    def test_save_commit_false_does_not_persist_access_or_log_entries(self):
        create_form = DeviationForm(
            {
                "title": "Unsaved",
                "type": self.vehicle_type.pk,
                "priority": 3,
                "description": "Draft only.",
                "reference": "Car 1",
            },
            user=self.reporter,
            deviationtype=self.vehicle_type,
        )
        self.assertTrue(create_form.is_valid(), create_form.errors)
        unsaved = create_form.save(commit=False)
        self.assertIsNone(unsaved.pk)

        deviation = self.report()
        log_count = LogEntry.objects.filter(content_type__model="deviation").count()
        manage_form = DeviationManageForm(
            {
                "status": deviation.status,
                "priority": deviation.priority,
                "due": deviation.due,
                "type": deviation.type_id,
                "reference": deviation.reference,
                "visible_for": [],
                "responsible_groups": [self.crew.pk],
            },
            instance=deviation,
            user=self.manager,
        )
        self.assertTrue(manage_form.is_valid(), manage_form.errors)
        manage_form.save(commit=False)
        self.assertTrue(self.responsible.has_perm("deviations.change_deviation", deviation))
        self.assertFalse(self.crewmate.has_perm("deviations.change_deviation", deviation))
        self.assertEqual(
            LogEntry.objects.filter(content_type__model="deviation").count(), log_count
        )

        # Saving access-only edits updates permissions and writes one change log entry.
        manage_form.save()
        self.assertTrue(self.crewmate.has_perm("deviations.change_deviation", deviation))
        self.assertEqual(
            LogEntry.objects.filter(content_type__model="deviation").count(), log_count + 1
        )
        last_log = LogEntry.objects.filter(content_type__model="deviation").latest("pk")
        self.assertIn("permission-change_deviation", last_log.data)

    def test_color_badge_style_uses_stock_contrast_calculation(self):
        light = DeviationType.objects.create(title="Light", color="#ffffff")
        dark = DeviationType.objects.create(title="Dark", color="#343a40")
        self.assertEqual(
            light.color_style,
            f".deviationtype-{light.pk}-color{{background-color:#ffffff;color:#000000;}}",
        )
        self.assertEqual(
            dark.color_style,
            f".deviationtype-{dark.pk}-color{{background-color:#343a40;color:#ffffff;}}",
        )

    def test_deviationtype_list_emits_deviation_settings_signal(self):
        from ephios.core.signals import insert_html

        def extra_setting(sender, request, **kwargs):
            return '<div id="extra-deviation-setting">Extra default</div>'

        extra_setting.__module__ = "ephios_deviations.test_receiver"
        insert_html.connect(
            extra_setting,
            sender="deviation_settings",
            dispatch_uid="test.deviation_settings_slot",
        )
        try:
            admin = UserProfile.objects.create(email="slot@example.test", is_superuser=True)
            page = self.as_user(admin).get(reverse("deviations:deviationtype_list"))
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'id="extra-deviation-setting"')
        finally:
            insert_html.disconnect(
                sender="deviation_settings",
                dispatch_uid="test.deviation_settings_slot",
            )
