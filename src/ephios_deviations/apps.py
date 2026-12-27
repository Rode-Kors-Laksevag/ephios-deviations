from django.utils.translation import gettext_lazy as _

from ephios.core.plugins import PluginConfig


class PluginApp(PluginConfig):
    name = "ephios_deviations"
    label = "deviations"

    class EphiosPluginMeta:
        name = _("Deviation Reporting")
        author = "Laksevåg Røde Kors"
        description = _("This plugin lets you report and follow up deviations.")

    def ready(self):
        from . import signals  # noqa: F401
