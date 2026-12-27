import sys

from django import forms
from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.db import models
from django.urls import path, reverse
from django.views.generic import DeleteView, ListView, UpdateView
from django_select2.forms import Select2MultipleWidget
from guardian.shortcuts import assign_perm, get_users_with_perms, remove_perm

from ephios.extra.colors import calculate_luminance, get_text_color_for_background
from ephios.extra.permissions import get_groups_with_perms

# Field helpers (inlined for pure stock ephios compatibility).


def choose_many(queryset, label, **kwargs):
    return forms.ModelMultipleChoiceField(
        queryset=queryset, required=False, label=label, widget=Select2MultipleWidget, **kwargs
    )


def foreign_key(to, on_delete, related_name=None, verbose_name=None, **options):
    """A nullable foreign key; its index is declared and named in Meta.indexes."""
    options = {"null": True, "blank": True, "db_index": False} | options
    return models.ForeignKey(
        to, on_delete, related_name=related_name, verbose_name=verbose_name, **options
    )


def indexes(prefix, *fields):
    """A named index on each of these foreign keys."""
    return [models.Index(fields=[field], name=f"{prefix}_{field}_idx") for field in fields]


# Object-permission helpers.

ACCESS = {"visible_for": "view", "responsible_users": "change", "responsible_groups": "change"}


def get_access(obj):
    """The groups the object is visible for and the users and groups responsible for it."""
    model = obj._meta.concrete_model._meta.model_name
    return {
        "visible_for": get_groups_with_perms(
            obj, only_with_perms_in=[f"view_{model}"], accept_global_perms=False
        ),
        "responsible_users": get_users_with_perms(
            obj, only_with_perms_in=[f"change_{model}"], with_group_users=False
        ),
        "responsible_groups": get_groups_with_perms(
            obj, only_with_perms_in=[f"change_{model}"], accept_global_perms=False
        ),
    }


def set_access(obj, **access):
    current = get_access(obj)
    model = obj._meta.concrete_model._meta.model_name
    for name, holders in access.items():
        permission = f"{ACCESS[name]}_{model}"
        for holder in current[name].exclude(pk__in=holders):
            remove_perm(permission, holder, obj)
        assign_perm(permission, holders, obj)


# Color badge helpers.


def get_text_color_for_hex(hex_color: str):
    return get_text_color_for_background(calculate_luminance(tuple(bytes.fromhex(hex_color[1:]))))


def get_dark_mode_background(hex_color: str):
    """Lift very dark badge colours (like default #343a40) so they separate from dark cards."""
    rgb = tuple(bytes.fromhex(hex_color[1:]))
    if calculate_luminance(rgb) >= 0.06:
        return None
    if max(rgb) - min(rgb) <= 20:
        return "var(--bs-border-color)"

    def tint(factor):
        return tuple(round(channel + (255 - channel) * factor) for channel in rgb)

    lo, hi = 0.0, 1.0
    for _ in range(16):
        mid = (lo + hi) / 2
        if calculate_luminance(tint(mid)) < 0.08:
            lo = mid
        else:
            hi = mid
    return f"#{bytes(tint(hi)).hex()}"


def get_color_badge_style(css_class: str, hex_color: str):
    text_color = get_text_color_for_hex(hex_color)
    css = f".{css_class}{{background-color:{hex_color};color:{text_color};}}"
    if dark_bg := get_dark_mode_background(hex_color):
        css += f"[data-bs-theme=dark] .{css_class}{{background-color:{dark_bg};}}"
    return css


# Settings type CRUD view helpers.

HTML_TYPE_FORM = sys.intern("type_form")


class SettingsTypeMixin:
    @property
    def urls(self):
        prefix = f"{self.model._meta.app_label}:{self.model._meta.model_name}"
        return {action: f"{prefix}_{action}" for action in ("list", "create", "edit", "delete")}

    def get_success_url(self):
        return reverse(self.urls["list"])


class TypeListView(SettingsTypeMixin, ListView):
    template_name = "deviations/type_list.html"


class TypeUpdateView(SettingsTypeMixin, SuccessMessageMixin, UpdateView):
    template_name = "deviations/type_form.html"

    def get_object(self, queryset=None):
        return super().get_object(queryset) if self.pk_url_kwarg in self.kwargs else None


class TypeDeleteView(SettingsTypeMixin, DeleteView):
    template_name = "deviations/type_confirm_delete.html"

    def get_context_data(self, **kwargs):
        question = self.delete_question % {self.model._meta.model_name: self.object}
        return super().get_context_data(delete_question=question, **kwargs)

    def get_success_url(self):
        if message := getattr(self, "delete_message", ""):
            messages.info(self.request, message.format(type=self.object))
        return super().get_success_url()


def type_urls(list_view, update_view, delete_view):
    prefix = list_view.model._meta.model_name
    return [
        path("", list_view.as_view(), name=f"{prefix}_list"),
        path("create/", update_view.as_view(), name=f"{prefix}_create"),
        path("<int:pk>/", update_view.as_view(), name=f"{prefix}_edit"),
        path("<int:pk>/delete/", delete_view.as_view(), name=f"{prefix}_delete"),
    ]
