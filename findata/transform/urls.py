from django.urls import path

from . import rule_views, views
from .workspaces import gate

app_name = "transform_data"
urlpatterns = [
    path("", views.home, name="home"),
    path("upload/", views.upload, name="upload"),
    path("upload/preview/", views.upload_preview, name="upload_preview"),
    path("upload/load/", views.upload_load, name="upload_load"),
    path("upload/fix/", views.upload_fix, name="upload_fix"),
    path("source/db/connect/", views.db_connect, name="db_connect"),
    path("source/db/load/", views.db_load, name="db_load"),
    path("source/api/fetch/", views.api_fetch, name="api_fetch"),
    path("source/company/", views.company_list, name="company_list"),
    path("source/company/load/", views.company_load, name="company_load"),
    path("table/remove/", views.remove_table, name="remove_table"),
    path("table/profile/", views.table_profile, name="table_profile"),
    path("columns/note/", views.column_note_save, name="column_note_save"),
    path("start-over/", views.start_over, name="start_over"),
    path("step/pick/", views.step_picker, name="step_picker"),
    path("step/form/", views.step_form, name="step_form"),
    path("step/save/", views.step_save, name="step_save"),
    path("step/undo/", views.step_undo, name="step_undo"),
    path("steps/clear/", views.steps_clear, name="steps_clear"),
    path("formula/check/", views.formula_check, name="formula_check"),
    path("ai/", views.ai_dialog, name="ai_dialog"),
    path("ai/test/", views.ai_test, name="ai_test"),
    path("ai/model/", views.ai_model, name="ai_model"),
    path("ai/forget/", views.ai_forget, name="ai_forget"),
    path("ai/ask/", views.ai_ask, name="ai_ask"),
    path("ai/chat/new/", views.ai_new_chat, name="ai_new_chat"),
    path("ai/discard/", views.ai_discard, name="ai_discard"),
    path("ai/step/remove/", views.ai_step_remove, name="ai_step_remove"),
    path("ai/step/setting/", views.ai_step_setting, name="ai_step_setting"),
    path("ai/step/form/", views.ai_step_form, name="ai_step_form"),
    path("ai/step/save/", views.ai_step_save, name="ai_step_save"),
    path("ai/accept/", views.ai_accept, name="ai_accept"),
    path("download/", views.download, name="download"),
    path("reconcile/download/", views.reconcile_download, name="reconcile_download"),
    path("recipe/save/", views.recipe_save, name="recipe_save"),
    path("recipe/load/", views.recipe_load, name="recipe_load"),
    path("recipe/open/", views.recipe_open, name="recipe_open"),
    path("recipe/template/", views.recipe_template, name="recipe_template"),
    path("rules/", rule_views.rules_panel, name="rules_panel"),
    path("rules/new/", rule_views.rule_new, name="rule_new"),
    path("rules/new/check/", rule_views.rule_check_form, name="rule_check_form"),
    path("rules/new/formula/", rule_views.rule_formula_check, name="rule_formula_check"),
    path("rules/new/preview/", rule_views.rule_preview, name="rule_preview"),
    path("rules/new/ask/", rule_views.rule_ask, name="rule_ask"),
    path("rules/new/save/", rule_views.rule_save, name="rule_save"),
    path("rules/remove/", rule_views.rule_remove, name="rule_remove"),
    path("host/return/", views.host_return, name="host_return"),
    path("host/cancel/", views.host_cancel, name="host_cancel"),
]
# Saved workspaces: each view opens the page's workspace first, and saves after a change.
for pattern in urlpatterns:
    pattern.callback = gate(pattern.callback, pattern.name)
