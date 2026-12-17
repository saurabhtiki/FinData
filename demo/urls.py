from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("", RedirectView.as_view(url="/findata/", permanent=False)),
    path("pick-company/", views.pick_company, name="pick_company"),
    path("demo/api/ledgers/", views.sample_ledgers),  # a pretend ERP API
    path("demo/note/", views.note, name="demo_note"),  # a pretend host app for row actions
    path("demo/note/<int:number>/", views.note_detail, name="demo_note_detail"),
    path("admin/", admin.site.urls),  # add users, reset passwords, tick "Staff" for managers
    path("accounts/", include("findata.auth_urls")),  # login / logout / change password
    path("findata/", include("findata.urls")),
    path("transform/", include("findata.transform.urls")),
]
