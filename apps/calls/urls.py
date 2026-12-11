from django.urls import path

from . import views

urlpatterns = [
    path("", views.StartCallView.as_view(), name="call-start"),
    path("config/", views.CallConfigView.as_view(), name="call-config"),
    path("incoming/", views.IncomingCallView.as_view(), name="call-incoming"),
    path("<uuid:pk>/", views.CallDetailView.as_view(), name="call-detail"),
    path("<uuid:pk>/accept/", views.CallActionView.as_view(action="accept"), name="call-accept"),
    path("<uuid:pk>/decline/", views.CallActionView.as_view(action="decline"), name="call-decline"),
    path("<uuid:pk>/end/", views.CallActionView.as_view(action="end"), name="call-end"),
]
