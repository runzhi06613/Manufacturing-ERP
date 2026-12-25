from django.conf import settings
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_safe

from .access import is_admin
from .workspace_sessions import workspace_prefix


FEATURES = {
    "factory": (
        (_("工作台"), "factory:dashboard",
         _("查看待出库、在途和待结单情况，也可登记新批次或建立入库草稿。")),
        (_("商品与库存"), "factory:products",
         _("勾选商品可批量上架、下架或删除。下架和删除需要确认，可在「已删除」中恢复商品。展开商品可管理规格、价格和库存。")),
        (_("合并同款"), "factory:products",
         _("在「商品与库存」勾选至少两款商品，点「合并同款」，填写同款名称，选尺寸或型号，给每款填写不同的规格值。核对预览后点「确认合并」。勾选错放的商品可点「拆开同款」，也可展开商品点「拆开整组」，核对后确认。原 SKU、库存和订单保持不变。")),
        (_("库存分布"), "factory:inventory_report",
         _("按商品和规格查看库存、预留量与可售量，并导出筛选后的结果。")),
        (_("在途商品"), "factory:incoming_list",
         _("登记预计到仓的批次，查看到仓提醒，收到货后核对数量并确认入库。")),
        (_("入库草稿"), "factory:receipt_drafts",
         _("从工作台导入送货单文字、照片或表格，在草稿中逐行核对 SKU 和数量后入库。")),
        (_("订单与日志"), "factory:orders",
         _("查看订单、处理发货和取消记录，也可查找归档订单。")),
        (_("结单收款"), "factory:order_settlements",
         _("查看已发货未结单的订单。核对实际收款，再完成结单。")),
        (_("出入库统计"), "factory:order_stock_report",
         _("按日期和 SKU 核对实际入库、出库和库存调整记录，支持导出。")),
        (_("销量统计"), "factory:sales",
         _("按日期查看已完成订单的销量和金额，可按商品或规格查看趋势。")),
        (_("问题反馈"), "factory:feedback_internal",
         _("提交工厂端使用中遇到的问题，查看管理员的回复。")),
        (_("AI 助手"), "factory:assistant",
         _("用自然语言询问操作步骤，或查询当前账号有权访问的 ERP 数据。")),
    ),
    "shop": (
        (_("商品"), "shop:catalog",
         _("浏览已上架的商品，用分类、SKU 或 ASIN 查找商品，也可按编码批量加入购物车。")),
        (_("购物车"), "shop:cart",
         _("勾选要买的商品，进入核对页确认规格、数量和金额，再提交订单。")),
        (_("历史订单"), "shop:orders",
         _("查看自己的订单状态与明细，也可导出记录或取消符合条件的订单。")),
        (_("缺货需求"), "shop:restock_board",
         _("查看已提交的缺货需求和工厂回复，并确认或撤回可处理的需求。")),
        (_("消费合集"), "shop:purchase_summary",
         _("按日期汇总已完成的采购，核对商品和金额，也可导出。")),
        (_("客服部"), "shop:feedback",
         _("查看与工厂的沟通记录，并在会话中回复文字或图片。")),
        (_("问题反馈"), "shop:feedback_new",
         _("向工厂提交新问题或建议，可添加图片说明。")),
        (_("AI 助手"), "shop:assistant",
         _("查询自己的购物车和订单，也可用 SKU 或 ASIN 生成购物车加减清单，核对后确认更新。")),
    ),
    "finance": (
        (_("财务工作台"), "finance:dashboard",
         _("查看待收款与近期结单情况，按订单核对发货和收款记录。")),
        (_("近期流水"), "finance:ledger",
         _("按结单日期筛选美元流水，查看订单明细并导出 Excel 或 CSV。")),
        (_("AI 助手"), "finance:assistant",
         _("用自然语言询问操作步骤，或查询当前账号有权访问的 ERP 数据。")),
    ),
}

FACTORY_ADMIN_FEATURES = (
    (_("商品分类"), "factory:category_settings",
     _("新建或修改库存分类，按需要启用或停用。")),
    (_("业务操作日志"), "factory:audit_log",
     _("按时间或操作查阅业务记录，核对操作者与变更内容。")),
    (_("客户账号"), "factory:customers",
     _("开通客户账号，按需要调整账号状态或重置密码。")),
    (_("财务账号"), "factory:customer_finance_accounts",
     _("开通财务端账号，管理账号状态和登录密码。")),
    (_("客服处"), "factory:restock_board",
     _("查看客户的缺货需求，回复可供应的数量与后续安排。")),
    (_("客户接待"), "factory:feedback",
     _("收取客户反馈，并在会话中回复文字或图片。")),
)


@require_safe
def page(request, show_features=False):
    prefix = workspace_prefix(request.path_info)
    features = FEATURES[prefix]
    if prefix == "shop" and not settings.ERP_CUSTOMER_RESTOCK_ENABLED:
        features = tuple(card for card in features if card[1] != "shop:restock_board")
    if prefix == "factory" and is_admin(request.user):
        features += FACTORY_ADMIN_FEATURES
    return render(request, "store/workspace_settings.html", {
        "settings_base": f"{prefix}/base.html",
        "settings_active": True,
        "show_features": show_features,
        "features_route": f"{prefix}_features",
        "feature_cards": features,
    })
