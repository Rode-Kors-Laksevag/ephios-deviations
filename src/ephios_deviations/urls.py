from django.urls import path

from ephios_deviations.views import (
    DeviationAttachmentDownloadView,
    DeviationBulkDeleteView,
    DeviationBulkUpdateView,
    DeviationCreateView,
    DeviationDetailView,
    DeviationListView,
    DeviationTypeCreateView,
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
    path("deviations/types/", DeviationTypeListView.as_view(), name="deviationtype_list"),
    path(
        "deviations/types/create/",
        DeviationTypeCreateView.as_view(),
        name="deviationtype_create",
    ),
    path(
        "deviations/types/<int:pk>/",
        DeviationTypeUpdateView.as_view(),
        name="deviationtype_edit",
    ),
    path(
        "deviations/types/<int:pk>/delete/",
        DeviationTypeDeleteView.as_view(),
        name="deviationtype_delete",
    ),
    path("deviations/bulk/", DeviationBulkUpdateView.as_view(), name="deviation_bulk"),
    path(
        "deviations/bulk/delete/", DeviationBulkDeleteView.as_view(), name="deviation_bulk_delete"
    ),
    path("deviations/<int:pk>/", DeviationDetailView.as_view(), name="deviation_detail"),
]
