from django.contrib import admin
from django.urls import path, include
from django.views.generic import TemplateView
from rest_framework import permissions
from drf_yasg import openapi
from drf_yasg.views import get_schema_view

from apps.files.views import FileResolveView, FileShareResolveView
from apps.files.crm_attachments import CRMAttachmentView, CRMAttachmentCompleteView
from apps.files.eoffice_archive import EOfficeArchiveView
from apps.files.event_media import (
    EventMediaDownloadView,
    EventMediaGrantCreateView,
    EventMediaGrantRevokeView,
    EventMediaUploadCompleteView,
    EventMediaUploadCreateView,
    EventMediaUploadDeleteView,
)
from apps.authn.health import LiveView, ReadyView

schema_view = get_schema_view(
    openapi.Info(
        title="File Manager API",
        default_version="v1",
        description="ArnaTech File Manager Service",
    ),
    public=True,
    permission_classes=(permissions.AllowAny,),
)


urlpatterns = [
    path("health/live", LiveView.as_view(), name="health-live"),
    path("health/ready", ReadyView.as_view(), name="health-ready"),
    path("", TemplateView.as_view(template_name="landing.html"), name="landing"),
    path("admin/", admin.site.urls),
    path("api/schema.json", schema_view.without_ui(cache_timeout=0), name="schema-json"),
    path("swagger", schema_view.with_ui("swagger", cache_timeout=0), name="swagger-ui"),
    path("redoc", schema_view.with_ui("redoc", cache_timeout=0), name="redoc"),
    path("api/", include("apps.files.urls")),
    path("api/v1/", include("apps.files.urls")),
    path("api/v1/eoffice-archive/<uuid:organization_id>/<uuid:tenant_id>/<uuid:artifact_id>",
         EOfficeArchiveView.as_view(), name="eoffice-archive"),
    path("api/v1/crm-attachments/<uuid:organization_id>/<uuid:tenant_id>/<uuid:attachment_id>",
         CRMAttachmentView.as_view(), name="crm-attachment"),
    path("api/v1/crm-attachments/<uuid:organization_id>/<uuid:tenant_id>/<uuid:attachment_id>/complete",
         CRMAttachmentCompleteView.as_view(), name="crm-attachment-complete"),
    path("api/v1/event-media/grants", EventMediaGrantCreateView.as_view(), name="event-media-grants"),
    path("api/v1/event-media/grants/<uuid:grant_id>", EventMediaGrantRevokeView.as_view(), name="event-media-grant"),
    path("api/v1/event-media/grants/<uuid:grant_id>/uploads",
         EventMediaUploadCreateView.as_view(), name="event-media-uploads"),
    path("api/v1/event-media/grants/<uuid:grant_id>/uploads/<uuid:upload_id>",
         EventMediaUploadDeleteView.as_view(), name="event-media-upload"),
    path("api/v1/event-media/grants/<uuid:grant_id>/uploads/<uuid:upload_id>/complete",
         EventMediaUploadCompleteView.as_view(), name="event-media-complete"),
    path("api/v1/event-media/grants/<uuid:grant_id>/uploads/<uuid:upload_id>/download",
         EventMediaDownloadView.as_view(), name="event-media-upload-download"),
    path("api/v1/event-media/grants/<uuid:grant_id>/files/<uuid:file_id>/download",
         EventMediaDownloadView.as_view(), name="event-media-file-download"),
    path("s/<str:token>", FileShareResolveView.as_view(), name="file-share-resolve"),
    path("<uuid:file_id>", FileResolveView.as_view(), name="file-resolve"),
]
