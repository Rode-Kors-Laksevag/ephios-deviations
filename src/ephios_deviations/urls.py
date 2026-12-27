from django.urls import include, path

from ephios_deviations._compat import type_urls
from ephios_deviations.views import (
    DeviationAttachmentDownloadView,
    DeviationBulkDeleteView,
    DeviationBulkUpdateView,
    DeviationCreateView,
    DeviationDetailView,
    DeviationListView,
    DeviationTypeDeleteView,
    DeviationTypeFieldsView,
    DeviationTypeListView,
    DeviationTypeUpdateView,
)

app_name = "deviations"
urlpatterns = [
    path("deviations/", DeviationListView.as_view(), name="deviation_list"),
    path("deviations/create/", DeviationCreateView.as_view(), name="deviation_create_untyped"),
    path("deviations/create/<int:type>/", DeviationCreateView.as_view(), name="deviation_create"),
    path(
        "deviations/fields/<slug:type>/",
        DeviationTypeFieldsView.as_view(),
        name="deviation_type_fields",
    ),
    path(
        "deviations/attachments/<int:pk>/",
        DeviationAttachmentDownloadView.as_view(),
        name="attachment_download",
    ),
    path(
        "deviations/types/",
        include(type_urls(DeviationTypeListView, DeviationTypeUpdateView, DeviationTypeDeleteView)),
    ),
    path("deviations/bulk/", DeviationBulkUpdateView.as_view(), name="deviation_bulk"),
    path(
        "deviations/bulk/delete/", DeviationBulkDeleteView.as_view(), name="deviation_bulk_delete"
    ),
    path("deviations/<int:pk>/", DeviationDetailView.as_view(), name="deviation_detail"),
]
