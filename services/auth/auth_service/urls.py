from django.urls import path
from . import views

urlpatterns = [
    path("health", views.health),
    path("sso/authorize", views.authorize_page),
    path("sso/session", views.browser_context),
    path("sso/assets/<path:name>", views.asset),
    path("sso/api/<str:action>", views.browser_api),
    path("v2/plugin/auth/state", views.new_ticket),
    path("v2/plugin/auth/token", views.poll_ticket),
    path("v2/plugin/auth/token/refresh", views.refresh),
    path("v2/plugin/auth/logout", views.sign_out),
    path("v2/plugin/login/account", views.account),
    path("v2/plugin/accounts", views.accounts),
    path("v2/plugin/profile", views.profile),
    path("v2/plugin/profile/update", views.update_profile),
    path("v2/plugin/login/enterprise", views.switch_personal),
    path("v2/plugin/login/enterprise/<str:enterprise_id>", views.switch_personal),
]
