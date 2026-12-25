from django.urls import path

from . import ai_views, customer_statements, finance, invoices, monthly_statements, sales_accounting

app_name = "finance"

urlpatterns = [
    path("", finance.dashboard, name="dashboard"),
    path("ledger/", finance.ledger, name="ledger"),
    path("sales/", sales_accounting.sales_report, name="sales_report"),
    path("statement/", customer_statements.finance_statement, name="statement"),
    path("orders/<int:pk>/invoice/", invoices.finance_invoice, name="invoice"),
    path("monthly/", monthly_statements.monthly_statements, name="monthly_statements"),
    path("orders/<int:pk>/", finance.detail, name="order_detail"),
    path("assistant/", ai_views.finance_assistant, name="assistant"),
]
