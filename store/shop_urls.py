from django.urls import path

from . import ai_views, cart_batch, cart_checkout, customer_statements, feedback, invoices, restock, shop
from .access import customer_required
from .models import FeedbackOrigin
from . import support_inbox, live_cart
from .purchase_summary import purchase_summary


app_name = "shop"

urlpatterns = [
    path("", shop.catalog, name="catalog"),
    path("products/<int:pk>/", shop.product_detail, name="product_detail"),
    path("restock/", restock.customer_board, name="restock_board"),
    path("restock/<int:pk>/withdraw/", restock.customer_withdraw, name="restock_withdraw"),
    path("restock/<int:pk>/", restock.customer_detail, name="restock_detail"),
    path("restock/<int:pk>/confirm/<int:offer_pk>/", restock.customer_confirm, name="restock_confirm"),
    path("cart/live/", live_cart.view, name="live_cart"),
    path("cart/", shop.cart, name="cart"),
    path("cart/add/", shop.cart_add, name="catalog_cart_add"),
    path("cart/batch/", cart_batch.batch, name="cart_batch"),
    path("cart/batch/confirm/", cart_batch.confirm, name="cart_batch_confirm"),
    path("cart/<int:pk>/add/", shop.cart_add, name="cart_add"),
    path("cart/<int:pk>/update/", shop.cart_update, name="cart_update"),
    path("cart/<int:pk>/remove/", shop.cart_remove, name="cart_remove"),
    path("checkout/", cart_checkout.review, name="checkout"),
    path("checkout/confirm/", cart_checkout.confirm, name="checkout_confirm"),
    path("checkout/direct/", shop.old_direct_checkout, name="direct_review"),
    path("checkout/direct/confirm/", shop.old_direct_checkout, name="direct_confirm"),
    path("orders/", shop.orders, name="orders"),
    path("orders/updates/", shop.order_history_updates, name="order_history_updates"),
    path("statement/", customer_statements.own_statement, name="statement"),
    path("orders/<int:pk>/invoice/", invoices.customer_invoice, name="invoice"),
    path("orders/summary/", purchase_summary, name="purchase_summary"),
    path("orders/<int:pk>/confirmed/", cart_checkout.receipt, name="receipt"),
    path("orders/<int:pk>/", shop.order_detail, name="order_detail"),
    path("orders/<int:pk>/updates/", shop.order_detail_updates, name="order_detail_updates"),
    path("orders/<int:pk>/cancel/", shop.order_cancel, name="order_cancel"),
    path("assistant/", ai_views.shop_assistant, name="assistant"),
    path("feedback/unread/", customer_required(support_inbox.counts), name="message_counts"),
    path("feedback/", customer_required(feedback.board), {"origin": FeedbackOrigin.CUSTOMER}, name="feedback"),
    path("feedback/new/", customer_required(feedback.new_thread), {"origin": FeedbackOrigin.CUSTOMER}, name="feedback_new"),
    path("feedback/images/<int:pk>/", customer_required(feedback.image), name="feedback_image"),
    path("feedback/<int:pk>/", customer_required(feedback.detail), {"origin": FeedbackOrigin.CUSTOMER}, name="feedback_detail"),
]
