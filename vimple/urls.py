from django.contrib import admin
from django.urls import include, path

from accounts.views import (
    access,
    home,
    impersonate,
    impersonate_exit,
    members,
    organization_api_key,
    organization_api_key_copy,
    organization_delete,
    organization_settings,
    organization_setup,
    organization_switch,
    profile,
    profile_menu,
    profile_unread,
    set_app_access,
)
from inbox.views import inbox, inbox_mark_all_read, inbox_mark_read, inbox_mark_unread, inbox_reply
from meli.draft_views import (
    meli_combo_actions,
    meli_draft,
    meli_draft_ai,
    meli_draft_copy,
    meli_draft_fix,
    meli_draft_fix_apply,
    meli_draft_fix_remove,
    meli_draft_package,
    meli_draft_from_combo,
    meli_draft_from_product,
    meli_drafts,
    meli_listed,
    meli_listing_pick,
    meli_product_actions,
    meli_product_progress,
)
from meli.category_views import meli_categories
from meli.claim_views import mercadolibre_claims
from meli.import_views import catalog_import, catalog_new
from meli.flagged_views import meli_flagged, meli_listing_copy, meli_listing_variation
from meli.link_views import meli_draft_link, meli_listing_link
from meli.group_views import meli_group, meli_group_new, meli_group_pick
from meli.category_views import meli_variation_options
from meli.listing_views import meli_listing_history, meli_listing_row, meli_listings
from mercadopago.views import (
    mercadopago_callback,
    mercadopago_connect,
    mercadopago_disconnect,
    mercadopago_import,
    mercadopago_settings,
)
from meli.views import (
    mercadolibre_callback,
    mercadolibre_connect,
    mercadolibre_disconnect,
    mercadolibre_question_reply,
    mercadolibre_questions,
    mercadolibre_postsale_sync,
    mercadolibre_questions_sync,
    mercadolibre_settings,
    mercadolibre_token,
    mercadolibre_webhook,
)
from meli.prospect_api import router as meli_prospect_router
from meli.ready_views import meli_product_ready
from meli.model_description_views import meli_model_description
from meli.template_views import meli_template_stop, meli_templates
from meli.prospect_views import (
    meli_draft_fast,
    meli_draft_from_prospect,
    meli_draft_scraped_copy,
    meli_product_competitors,
)
from meli.token_api import router as meli_token_router
from mercadopago.token_api import router as mercadopago_token_router
from tasks.api import api

api.add_router("/meli", meli_token_router)
api.add_router("/mercadopago", mercadopago_token_router)
api.add_router("/meli", meli_prospect_router)
from tasks.views import (
    cashflow_csv,
    cashflow_drive_token,
    cashflow_list,
    cashflow_movement,
    cashflow_parser_key,
    cashflow_parser_run,
    cashflow_settings,
    health,
    redis_health,
)

admin.site.site_header = "Vimple"
admin.site.site_title = "Vimple"
admin.site.index_title = "Finances"

urlpatterns = [
    path("", home, name="home"),
    path("profile/", profile, name="profile"),
    path("profile/menu/", profile_menu, name="profile_menu"),
    path("profile/unread/", profile_unread, name="profile_unread"),
    path("organization/setup/", organization_setup, name="organization_setup"),
    path("organization/", organization_settings, name="organization"),
    path("organization/members/", members, name="members"),
    path("organization/switch/", organization_switch, name="organization_switch"),
    path("organization/delete/", organization_delete, name="organization_delete"),
    path("organization/api-key/", organization_api_key, name="organization_api_key"),
    path("organization/api-key/copy/", organization_api_key_copy, name="organization_api_key_copy"),
    path("cashflow/", cashflow_list, name="cashflow"),
    path("cashflow/export.csv", cashflow_csv, name="cashflow_csv"),
    path("cashflow/settings/", cashflow_settings, name="cashflow_settings"),
    path("cashflow/settings/run/", cashflow_parser_run, name="cashflow_parser_run"),
    path("cashflow/settings/key/", cashflow_parser_key, name="cashflow_parser_key"),
    path("cashflow/settings/drive-token/", cashflow_drive_token, name="cashflow_drive_token"),
    path("cashflow/movements/<str:pk>/", cashflow_movement, name="cashflow_movement"),
    path("catalog/meli/", meli_listings, name="meli_listings"),
    path("catalog/meli/flagged/", meli_flagged, name="meli_flagged"),
    path("catalog/meli/templates/", meli_templates, name="meli_templates"),
    path("catalog/meli/templates/<int:pk>/stop/", meli_template_stop, name="meli_template_stop"),
    path("catalog/meli/listings/<int:pk>/copy/", meli_listing_copy, name="meli_listing_copy"),
    path("catalog/meli/listings/<int:pk>/variation/", meli_listing_variation, name="meli_listing_variation"),
    path("catalog/meli/listings/<int:pk>/link/", meli_listing_link, name="meli_listing_link"),
    path("catalog/meli/new/<int:pk>/link/", meli_draft_link, name="meli_draft_link"),
    path("catalog/meli/groups/new/", meli_group_new, name="meli_group_new"),
    path("catalog/meli/groups/pick/", meli_group_pick, name="meli_group_pick"),
    path("catalog/meli/groups/<int:pk>/", meli_group, name="meli_group"),
    path("catalog/meli/variation-options/", meli_variation_options, name="meli_variation_options"),
    path("catalog/meli/history/<str:item_id>/", meli_listing_history, name="meli_listing_history"),
    path("catalog/meli/row/<int:pk>/", meli_listing_row, name="meli_listing_row"),
    path("catalog/import/", catalog_import, name="catalog_import"),
    path("catalog/new/", catalog_new, name="catalog_new"),
    path("catalog/meli/new/", meli_drafts, name="meli_drafts"),
    path("catalog/meli/new/scraped/<int:pk>/", meli_draft_from_prospect, name="meli_draft_from_prospect"),
    path("catalog/meli/new/scraped/<int:pk>/fast/", meli_draft_fast, name="meli_draft_fast"),
    path("catalog/meli/new/<int:pk>/scraped/", meli_draft_scraped_copy, name="meli_draft_scraped_copy"),
    path("catalog/meli/new/pick/", meli_listing_pick, name="meli_listing_pick"),
    path("catalog/meli/listed/", meli_listed, name="meli_listed"),
    path("catalog/meli/new/<int:pk>/", meli_draft, name="meli_draft"),
    path("catalog/meli/new/<int:pk>/ai/", meli_draft_ai, name="meli_draft_ai"),
    path("catalog/meli/new/<int:pk>/copy/", meli_draft_copy, name="meli_draft_copy"),
    path("catalog/meli/new/<int:pk>/fix/", meli_draft_fix, name="meli_draft_fix"),
    path("catalog/meli/new/<int:pk>/fix/apply/", meli_draft_fix_apply, name="meli_draft_fix_apply"),
    path("catalog/meli/new/<int:pk>/fix/remove/", meli_draft_fix_remove, name="meli_draft_fix_remove"),
    path("catalog/meli/new/<int:pk>/package/", meli_draft_package, name="meli_draft_package"),
    path("catalog/meli/products/<uuid:pk>/", meli_product_actions, name="meli_product_actions"),
    path("catalog/meli/products/<uuid:pk>/progress/", meli_product_progress, name="meli_product_progress"),
    path("catalog/meli/products/<uuid:pk>/competitors/", meli_product_competitors, name="meli_product_competitors"),
    path("catalog/meli/models/<int:pk>/description/", meli_model_description, name="meli_model_description"),
    path("catalog/meli/products/<uuid:pk>/ready/", meli_product_ready, name="meli_product_ready"),
    path("catalog/meli/products/<uuid:pk>/draft/", meli_draft_from_product, name="meli_draft_from_product"),
    path("catalog/meli/combos/<int:pk>/", meli_combo_actions, name="meli_combo_actions"),
    path("catalog/meli/categories/", meli_categories, name="meli_categories"),
    path("catalog/meli/combos/<int:pk>/draft/", meli_draft_from_combo, name="meli_draft_from_combo"),
    path("catalog/", include("catalog.urls")),
    path("purchases/", include("purchasing.urls")),
    path("inventory/", include("inventory.urls")),
    path("access/", access, name="access"),
    path("access/<int:user_id>/", set_app_access, name="set_app_access"),
    path("accounts/", include("allauth.urls")),
    path("health/", health, name="health"),
    path("health/redis/", redis_health, name="redis_health"),
    path("support/", include("support.urls")),
    path("inbox/", inbox, name="inbox"),
    path("inbox/<uuid:conversation_id>/reply/", inbox_reply, name="inbox_reply"),
    path("inbox/<uuid:conversation_id>/read/", inbox_mark_read, name="inbox_mark_read"),
    path("inbox/<uuid:conversation_id>/unread/", inbox_mark_unread, name="inbox_mark_unread"),
    path("inbox/read-all/", inbox_mark_all_read, name="inbox_mark_all_read"),
    path("meli/", mercadolibre_settings, name="mercadolibre_settings"),
    path("mercadopago/", mercadopago_settings, name="mercadopago_settings"),
    path("mercadopago/connect/", mercadopago_connect, name="mercadopago_connect"),
    path("mercadopago/callback/", mercadopago_callback, name="mercadopago_callback"),
    path("mercadopago/disconnect/", mercadopago_disconnect, name="mercadopago_disconnect"),
    path("mercadopago/import/", mercadopago_import, name="mercadopago_import"),
    path("meli/claims/", mercadolibre_claims, name="mercadolibre_claims"),
    path("meli/questions/", mercadolibre_questions, name="mercadolibre_questions"),
    path(
        "meli/questions/sync/",
        mercadolibre_questions_sync,
        name="mercadolibre_questions_sync",
    ),
    path(
        "meli/questions/<str:question_id>/reply/",
        mercadolibre_question_reply,
        name="mercadolibre_question_reply",
    ),
    path(
        "meli/postsale/sync/",
        mercadolibre_postsale_sync,
        name="mercadolibre_postsale_sync",
    ),
    path("meli/token/", mercadolibre_token, name="mercadolibre_token"),
    path("meli/connect/", mercadolibre_connect, name="mercadolibre_connect"),
    path("meli/callback/", mercadolibre_callback, name="mercadolibre_callback"),
    path("meli/disconnect/", mercadolibre_disconnect, name="mercadolibre_disconnect"),
    path("meli/webhooks/<str:secret>/", mercadolibre_webhook, name="mercadolibre_webhook"),
    path("admin/impersonate/exit/", impersonate_exit, name="impersonate_exit"),
    path("admin/impersonate/<int:user_id>/", impersonate, name="impersonate"),
    path("admin/", admin.site.urls),
    path("api/", api.urls),
]
