from django.contrib.auth.views import LogoutView
from django.urls import path

from . import views

urlpatterns = [
    path("", views.home), path("register/", views.account, {"register": True}), path("login/", views.account),
    path("logout/", LogoutView.as_view()), path("mine/", views.mine), path("publish/", views.publish),
    path("handoff/", views.handoff), path("bots/<uuid:publication_id>/", views.publication),
    path("s/<uuid:share_id>/", views.detail, name="community-share"),
    path("s/<uuid:share_id>/reshare/", views.reshare),
    path("s/<uuid:share_id>/install/", views.install), path("s/<uuid:share_id>/package/", views.package),
    path("api/install/resolve/", views.ticket_api), path("api/install/confirm/", views.ticket_api, {"confirm": True}),
    path("assets/<str:name>", views.asset),
]
