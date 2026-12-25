from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from .access import is_admin, is_customer, is_factory, is_finance
from .workspace_sessions import workspace_route


FACTORY_PAGES = {
    "dashboard": ("factory:dashboard", _("工作台")),
    "warehouse": ("factory:warehouse_workbench", _("仓储工作台")),
    "warehouse_stocktake": ("factory:warehouse_stocktake", _("批量盘点")),
    "products": ("factory:products", _("商品与库存")),
    "stock_alerts": ("factory:inventory_shortages", _("缺货与临近缺货")),
    "product_new": ("factory:product_new", _("新增商品")),
    "sales_tax": ("factory:sales_tax_settings", _("销售税设置")),
    "inventory": ("factory:inventory_report", _("库存明细分布")),
    "inventory_exports": ("factory:inventory_exports", _("导出记录")),
    "incoming": ("factory:incoming_list", _("入库在途")),
    "incoming_new": ("factory:incoming_new", _("登记入库在途")),
    "receipt_drafts": ("factory:receipt_drafts", _("AI 入库草稿")),
    "incoming_due": ("factory:incoming_list", _("到仓提醒"), {"status": "due"}),
    "sales": ("factory:sales", _("销量统计")),
    "stock_report": ("factory:order_stock_report", _("出入库统计")),
    "orders": ("factory:orders", _("订单与日志")),
    "change_password": ("change_password", _("修改密码")),
    "orders_archive": ("factory:orders", _("归档订单"), {"archive": "1"}),
    "orders_pending": ("factory:orders", _("待出库订单"), {"status": "pending"}),
    "orders_shipped": ("factory:orders", _("已发货订单"), {"status": "transit"}),
    "order_settlements": ("factory:order_settlements", _("结单收款")),
    "order_settlements_due": ("factory:order_settlements", _("查看到期订单"), {"due": "1"}),
    "orders_closed": ("factory:orders", _("已完成订单"), {"status": "closed"}),
    "orders_cancelled": ("factory:orders", _("已取消订单"), {"status": "cancelled"}),
    "feedback": ("factory:feedback_internal", _("问题反馈")),
    "feedback_internal": ("factory:feedback_internal", _("问题反馈")),
    "feedback_new": ("factory:feedback_new", _("写留言")),
}
ADMIN_PAGES = {
    "order_window": ("factory:order_window", _("下单时段")),
    "performance": ("factory:performance_report", _("工厂端性能")),
    "categories": ("factory:category_settings", _("分类设置")),
    "customers": ("factory:customers", _("客户账号")),
    "customer_price_review": ("factory:customer_price_review", _("客户价格核查")),
    "audit_log": ("factory:audit_log", _("业务操作日志")),
    "customer_new": ("factory:customer_new", _("开通客户账号")),
    "finance_accounts": ("factory:customer_finance_accounts", _("财务账号")),
    "feedback": ("factory:feedback", _("客户接待")),
    "restock": ("factory:restock_board", _("客服处")),
}
CUSTOMER_PAGES = {
    "catalog": ("shop:catalog", _("商品")),
    "cart_batch": ("shop:cart_batch", _("批量加减购物车"), {"source": "assistant"}),
    "cart": ("shop:cart", _("购物车")),
    "orders": ("shop:orders", _("历史订单")),
    "change_password": ("change_password", _("修改密码")),
    "customer_statement": ("shop:statement", _("客户对账单")),
    "purchase_summary": ("shop:purchase_summary", _("消费合集")),
    "feedback": ("shop:feedback", _("客服部")),
    "feedback_new": ("shop:feedback_new", _("写留言")),
    "restock": ("shop:restock_board", _("历史缺货需求")),
}
FINANCE_PAGES = {
    "finance_dashboard": ("finance:dashboard", _("财务工作台")),
    "finance_receivables": ("finance:dashboard", _("待收货款"), {}, "receivables"),
    "finance_due": ("finance:dashboard", _("查看到期订单"), {"due": "1"}, "receivables"),
    "finance_sales": ("finance:sales_report", _("销售报表")),
    "finance_statement": ("finance:statement", _("客户对账单")),
    "finance_monthly": ("finance:monthly_statements", _("月结单")),
    "finance_ledger": ("finance:ledger", _("近期流水"), {}, "flow"),
    "change_password": ("finance_change_password", _("修改密码")),
}
PAGE_KEYS = tuple(dict.fromkeys((*FACTORY_PAGES, *ADMIN_PAGES, *CUSTOMER_PAGES, *FINANCE_PAGES)))


def allowed_pages(user):
    if is_admin(user):
        return {**FACTORY_PAGES, **ADMIN_PAGES}
    if is_factory(user):
        return FACTORY_PAGES
    if is_finance(user):
        return FINANCE_PAGES
    if not is_customer(user):
        return {}
    if not settings.ERP_CUSTOMER_RESTOCK_ENABLED:
        return {key: page for key, page in CUSTOMER_PAGES.items() if key != "restock"}
    return CUSTOMER_PAGES


def source_link(name, label, *, args=None, query=None, fragment=None):
    route = reverse(name, args=args, query={key: value for key, value in (query or {}).items()
                                           if value not in (None, "")}, fragment=fragment)
    return {"label": str(label), "url": route}


def open_erp_page(user, args):
    key = args.get("destination")
    if not key:
        raise ValueError("Choose an ERP destination.")
    page = allowed_pages(user).get(key)
    if page is None:
        raise PermissionDenied
    route, label, *filters = page
    if route == "change_password":
        route = workspace_route(route, "factory" if is_factory(user) else "shop")
    link = source_link(route, label, query=filters[0] if filters else None,
                       fragment=filters[1] if len(filters) > 1 else None)
    return {"destination": key, "page": link["label"]}, [link]
