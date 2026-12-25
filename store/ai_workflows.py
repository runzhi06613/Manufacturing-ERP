from dataclasses import dataclass


@dataclass(frozen=True)
class QuestionCheck:
    name: str
    role: str
    question: str
    terms: tuple[tuple[str, ...], ...] = ()
    source: str = ""
    language: str = "zh-hans"


@dataclass(frozen=True)
class Workflow:
    routes: tuple[str, ...]
    checks: tuple[QuestionCheck, ...]


WORKFLOWS = {
    "factory_performance": Workflow(("factory:performance", "factory:performance_report"), (
        QuestionCheck("factory-performance", "administrator", "如何查看工厂端性能？P95 是什么意思？",
                      (("工厂端性能",), ("P95",), ("95%",)), source="/factory/settings/performance/"),
    )),
    "factory_dashboard": Workflow(("factory:dashboard",), (
        QuestionCheck("factory-dashboard", "warehouse", "进入工厂工作台，怎么从页面看待出库订单？", (("工作台",), ("待出库",))),
        QuestionCheck("dashboard-incoming", "warehouse", "怎样从工厂工作台直接登记在途商品？表单要填什么？",
                      (("卡片", "统计区"), ("新增在途商品",), ("名称",), ("图片",), ("数量",), ("预计到仓时间",))),
    )),
    "factory_warehouse": Workflow(("factory:warehouse_workbench", "factory:warehouse_stocktake",
                                  "factory:warehouse_stocktake_confirm"), (
        QuestionCheck("warehouse-stocktake-help", "warehouse", "怎么批量盘点并核对盘点差异？",
                      (("实盘数量",), ("盘点差异",), ("确认盘点入账",)), source="/factory/warehouse/stocktake/"),
    )),
    "factory_products": Workflow(("factory:import_products", "factory:import_template", "factory:product_discount",
                                 "factory:products", "factory:product_new", "factory:product_group_edit", "factory:product_group_detail",
                                  "factory:product_detail", "factory:product_edit", "factory:product_group_status",
                                  "factory:product_group_batch", "factory:product_series", "factory:product_offers"), (
        QuestionCheck("variants-help", "warehouse", "怎么上架一个有多规格和主图的商品？", (("新增商品",), ("SKU",), ("主图", "图片"))),
        QuestionCheck("catalog-lifecycle", "warehouse", "怎么下架或删除一个已有商品，删了在哪里恢复？",
                      (("商品与库存",), ("下架",), ("确认",), ("已删除",), ("恢复",))),
        QuestionCheck("display-series", "warehouse", "怎么按尺寸合并同款，合并错了要怎么拆开？",
                      (("合并同款",), ("尺寸",), ("型号",), ("拆开同款",), ("SKU",))),
        QuestionCheck("catalog-batch", "warehouse", "怎么在商品与库存里批量下架或删除勾选的商品？",
                      (("勾选",), ("批量下架",), ("批量删除",), ("确认",), ("库存",))),
    )),
    "factory_order_window": Workflow(("factory:order_window",), (
        QuestionCheck("order-window-help", "administrator", "在哪里设置下单截止时间？", (("工厂时区",), ("下单时段",)),
                      source="/factory/settings/order-window/"),
    )),
    "factory_categories": Workflow(("factory:category_settings", "factory:category_new", "factory:category_edit", "factory:category_status"), (
        QuestionCheck("category-help", "administrator", "工厂怎么新增一个商品分类，再让客户看到？", (("分类设置",), ("管理变体",))),
    )),
    "factory_sales_tax": Workflow(("factory:sales_tax_settings", "factory:sales_tax_update",
                                   "factory:sales_tax_default_update"), (
        QuestionCheck("sales-tax-flag-help", "warehouse", "在哪里设置商品的应税标记？",
                      (("销售税设置",), ("SKU",)), source="/factory/settings/sales-tax/"),
        QuestionCheck("sales-tax-rate-help", "warehouse", "怎么设默认税率，某个 SKU 可以有专属税率吗？",
                      (("默认税率",), ("专属税率",), ("SKU",)), source="/factory/settings/sales-tax/"),
    )),
    "factory_stock_actions": Workflow(("factory:shared_stock", "factory:product_stock", "factory:group_stock_adjustment"), (
        QuestionCheck("shared-stock-help", "warehouse", "商品如何共享库存？", (("共享库存",), ("零占用",))),
        QuestionCheck("stock-help", "warehouse", "怎么给同一商品的两个规格统一增加库存？", (("统一增减库存",), ("勾选", "选择"))),
    )),
    "factory_stock_alerts": Workflow(("factory:inventory_shortages", "factory:product_stock_alert"), (
        QuestionCheck("stock-alert-help", "warehouse", "临近缺货怎么标记，在哪里记库存？",
                      (("临近缺货",), ("100",), ("记库存",), ("取消标记",)), source="/factory/products/shortages/"),
    )),
    "factory_inventory": Workflow(("factory:inventory_report", "factory:inventory_export", "factory:inventory_exports",
                                   "factory:inventory_export_download"), (
        QuestionCheck("stock-now", "warehouse", "ERP 里 AI-QA-BAO 目前可下单多少？", source="/factory/inventory/distribution/"),
        QuestionCheck("inventory-export", "warehouse", "库存明细筛选后怎么导出，以后去哪找文件？", (("导出",), ("导出记录",))),
    )),
    "factory_transfer": Workflow(("factory:order_transfer",), (
        QuestionCheck("order-transfer-help", "warehouse", "待出库订单可以更换客户吗？", (("登录账号",), ("预览价格",))),
    )),
    "factory_orders": Workflow(("factory:shipment_correction", "factory:order_payment", "factory:order_sku_label", "factory:customer_carts",
                               "factory:customer_cart", "factory:orders", "factory:order_detail", "factory:order_action",
                               "factory:order_notifications", "factory:order_cancel_shipment",
                               "factory:order_edit_shipped", "factory:order_cancel_shipped", "factory:return_delivery",
                               "factory:order_ship_part", "factory:audit_log", "factory:order_edit", "factory:picking",
                               "factory:order_picking", "factory:order_delivery_receipt", "factory:order_restock_weights"), (
        QuestionCheck("after-shipping-help", "warehouse", "货已发出，发货后如何修改或取消订单？",
                      (("修改订单",), ("取消订单",), ("退仓",))),
        QuestionCheck("restock-weights-help", "warehouse", "补货订单怎么录入实际磅数再发货？",
                      (("录入实际磅数",), ("订单详情",), ("发货",))),
        QuestionCheck("audit-log-help", "administrator", "怎么查某个操作者修改商品的业务操作日志？",
                      (("操作日志",), ("操作者",), ("对象类型",), ("太平洋时间",)), source="/factory/orders/audit/"),
        QuestionCheck("split-shipment-help", "warehouse", "库存不足，怎么把客户待出库订单分批发货？",
                      (("分批发货",), ("原订单", "剩余"), ("发货单", "本批"))),
        QuestionCheck("factory-order-status", "warehouse", "实际查一下 ERP 最近有哪些已完成订单。", source="/factory/orders/"),
        QuestionCheck("factory-cancelled-orders", "warehouse", "请查询 ERP 今天已取消的客户订单，一共有几笔？",
                      source="/factory/orders/"),
        QuestionCheck("dispatch-help", "warehouse", "客户订单待出库时，什么时候扣在库？怎么操作到结单？", (
            ("发货",), ("实物库存", "在库库存", "仓库库存"), ("结单", "完成"),
        )),
    )),
    "factory_settlement": Workflow(("factory:order_settlements", "factory:order_settlement_reminders"), (
        QuestionCheck("settlement-help", "warehouse", "发货后多久有结单提醒？在哪里查看到期订单？",
                      (("15 天", "15天"), ("结单收款",), ("确认结单",)), source="/factory/orders/settlement/"),
    )),
    "incoming_stock": Workflow(("factory:incoming_list", "factory:incoming_new", "factory:incoming_detail",
                                "factory:incoming_edit", "factory:incoming_receive", "factory:incoming_image",
                                "factory:incoming_variant_new", "factory:incoming_variants_batch",
                                "factory:incoming_reminders"), (
        QuestionCheck("incoming-arrival-help", "warehouse", "进仓货怎么登记在途，实际到仓怎么确认？", (
            ("入库在途",), ("名称",), ("图片",), ("预计到仓时间",), ("实际到仓时间",), ("确认入库",), ("ASIN",), ("SKU",),
        )),
        QuestionCheck("incoming-variant-help", "warehouse", "我在登记在途货物，已有商品但没有对应规格，怎么添加？",
                      (("新增规格",), ("SKU",), ("ASIN",))),
        QuestionCheck("incoming-new-product-help", "warehouse", "登记在途时，商品名称不在新增规格弹窗的建议里，可以手填吗？",
                      (("商品名称",), ("输入", "键入", "手填"), ("填写规格",), ("SKU",), ("ASIN",))),
        QuestionCheck("incoming-multiple-skus-help", "warehouse", "一批在途货有两个不同规格，既有已有 SKU 又要新建一个 SKU，怎么在一张表登记？",
                      (("规格与变体",), ("添加变体",), ("数量",), ("预计到仓时间",), ("新增规格", "配置多规格"))),
        QuestionCheck("incoming-variant-combinations-help", "warehouse", "在途登记时要把两个口味和两个包装生成四个组合，去哪里操作？",
                      (("配置多规格",), ("生成规格组合",), ("SKU",), ("数量",))),
        QuestionCheck("incoming-arrival-data", "warehouse", "请查 AI-QA-BAO 进仓的在途数量和预计到仓日期。", source="/factory/products/incoming/"),
        QuestionCheck("incoming-reminders-help", "warehouse", "怎么看预计到仓倒计时和对应的美国时间，到点以后怎么提醒？",
                      (("倒计时",), ("到仓提醒",), ("确认入库",), ("美东",), ("美西",))),
    )),
    "receipt_drafts": Workflow(("factory:receipt_drafts", "factory:receipt_draft"), (
        QuestionCheck("receipt-draft-help", "warehouse", "送货单能拍照转成入库草稿吗，怎么核对再入库？",
                      (("AI 入库草稿",), ("照片",), ("核对",), ("SKU",), ("确认收货并入库",)),
                      source="/factory/products/receipt-drafts/"),
    )),
    "stock_report": Workflow(("factory:order_stock_report", "factory:order_stock_day", "factory:order_stock_export"), (
        QuestionCheck("stock-today", "warehouse", "今天一共入库和出库了多少件？", source="/factory/orders/stock/"),
        QuestionCheck("stock-excel", "warehouse", "怎么按自选日期分别下载每日出入库汇总和逐笔明细？", (
            ("出入库统计",), ("每日汇总",), ("逐笔明细",), ("Excel",),
        ), source="/factory/orders/stock/"),
    )),
    "sales_report": Workflow(("factory:sales", "factory:sku_sales_trend"), (
        QuestionCheck("sales-recent", "warehouse", "最近卖得最好的是哪个？请先核对已完成订单。", source="/factory/sales/"),
        QuestionCheck("sales-money", "warehouse", "按已完成订单的历史成交金额排行，近7天前两名是谁？", source="/factory/orders/"),
        QuestionCheck("sales-list-curve-help", "warehouse", "在工厂端销量统计怎么打开某个 SKU 的销售曲线？"
                      "曲线按哪天的销量统计？", (("销量统计",), ("SKU",), ("销售曲线",), ("结单", "完成"))),
    )),
    "product_sales_curve": Workflow(("factory:product_group_sales",), (
        QuestionCheck("product-daily-sales", "warehouse", "请查 AI-QA-BAO 的近7天销售曲线，指出哪天卖得最多和件数。",
                      source="/factory/product-groups/*/sales/"),
    )),
    "factory_accounts": Workflow(("factory:customer_ordering", "factory:customer_discount", "factory:customer_statements",
                                  "factory:customer_statement_send", "factory:customers", "factory:customer_new", "factory:customer_detail",
                                  "factory:customer_status", "factory:customer_password", "factory:customer_name",
                                  "factory:customer_terms"), (
        QuestionCheck("account-help", "administrator", "工厂管理员在哪里开通客户账号和重设密码？", (("客户账号",), ("新增", "创建", "开通"), ("重设", "重置"))),
        QuestionCheck("customer-terms-help", "administrator", "在哪里给客户设置商品的专属价格和可见范围？",
                      (("客户账号",), ("商品折扣与可见范围",)), source="/factory/customers/"),
        QuestionCheck("warehouse-account-permission", "warehouse", "我是仓管，能自己开通客户账号吗？", (("管理员",),)),
    )),
    "customer_price_review": Workflow(("factory:customer_price_review",), (
        QuestionCheck("customer-price-review-help", "administrator", "在哪里核查并批量导出客户价格和折扣？",
                      (("客户价格核查",), ("Excel",)), source="/factory/products/customer-prices/"),
    )),
    "finance_accounts": Workflow((
        "factory:customer_finance_accounts", "factory:customer_finance_new",
        "factory:customer_finance_status", "factory:customer_finance_password",
    ), (
        QuestionCheck("finance-account-help", "administrator", "怎样为财务开通单独的只读账号，给我入口。",
                      (("财务账号",), ("只读",)), source="/factory/customers/finance/"),
    )),
    "finance_reports": Workflow(("finance:dashboard", "finance:ledger", "finance:order_detail", "finance:assistant", "finance:monthly_statements", "finance:statement", "finance:sales_report", "finance:invoice"), (
        QuestionCheck("finance-ledger-data", "finance", "查近 7 天财务已结单订单货值，按美元汇总并给我入口。",
                      source="/finance/ledger/"),
        QuestionCheck("finance-ledger-export", "finance", "在哪里筛选并导出上个月的订单账单？",
                      (("导出流水", "导出"), ("Excel", "CSV")), source="/finance/ledger/"),
        QuestionCheck("finance-receivables-data", "finance", "财务端有哪些货款已到期？请查实际记录。",
                      source="/finance/"),
    )),
    "shop_catalog": Workflow(("shop:catalog", "shop:product_detail"), (
        QuestionCheck("catalog-en", "customer", "Check SKU AI-QA-BAO in my catalog. How many units can I order right now? Answer in English.",
                      source="/shop/", language="en"),
    )),
    "shop_cart": Workflow(("shop:cart", "shop:live_cart", "shop:receipt", "shop:cart_add", "shop:catalog_cart_add", "shop:cart_update", "shop:cart_remove",
                           "shop:cart_batch", "shop:cart_batch_confirm", "shop:checkout", "shop:checkout_confirm"), (
        QuestionCheck("cart-current", "customer", "查一下我现在购物车里有什么商品。", source="/shop/cart/"),
        QuestionCheck("cart-help", "customer", "在购物车里怎么改单件数量，怎么下单？请给我对应的页面入口。",
                      (("购物车",), ("数量",), ("提交", "下单", "结算")), source="/shop/cart/"),
    )),
    "shop_direct_checkout": Workflow(("shop:direct_review", "shop:direct_confirm"), (
        QuestionCheck("direct-order-help", "customer", "怎么从商品详情直接买指定规格？我需要确认哪几项？", (
            ("加入购物车",), ("规格",), ("数量",), ("金额", "合计"), ("确认下单",),
        )),
    )),
    "shop_orders": Workflow(("shop:orders", "shop:order_detail", "shop:order_cancel", "shop:purchase_summary",
                             "shop:order_history_updates", "shop:order_detail_updates", "shop:invoice", "shop:statement"), (
        QuestionCheck("own-order-state", "customer", "我自己的历史订单现在有哪些状态？", source="/shop/orders/"),
        QuestionCheck("order-status-refresh-help", "customer", "客户端订单状态怎么自动更新？",
                      (("历史订单",), ("已发货",), ("红点",)), source="/shop/orders/"),
        QuestionCheck("own-purchases", "customer", "查一下我买过的产品，已完成累计花了多少钱？", source="/shop/orders/summary/"),
        QuestionCheck("purchase-export", "customer", "怎么导出客户端自选日期的消费合集？",
                      (("消费合集",), ("日期",), ("Excel",)), source="/shop/orders/summary/"),
        QuestionCheck("shop-cancel-help", "customer", "我自己刚下的待出库订单怎么取消？取消后到哪里看？", (
            ("历史订单",), ("待出库",), ("取消订单",), ("确认",),
        )),
    )),
    "feedback": Workflow(("factory:feedback", "factory:feedback_internal", "factory:feedback_new", "factory:feedback_detail", "factory:feedback_image",
                          "shop:feedback", "shop:feedback_new", "shop:feedback_detail", "shop:feedback_image",
                          "shop:message_counts", "factory:message_counts"), (
        QuestionCheck("feedback-customer-help", "customer", "手机里怎么打开客服部，把相册截图和文字发给工厂？",
                      (("客服部",), ("写留言",), ("添加图片",)), source="/shop/feedback/"),
        QuestionCheck("feedback-admin-help", "administrator", "工厂怎么接待客户发来的会话，并同时回复文字和图片？",
                      (("客户接待",), ("回复",), ("添加图片",)), source="/factory/feedback/"),
    )),
    "restock": Workflow(("shop:restock_board", "shop:restock_detail", "shop:restock_confirm", "shop:restock_withdraw", "factory:restock_close",
                         "factory:restock_board", "factory:restock_detail"), (
        QuestionCheck("restock-customer-help", "customer", "这款商品要买2000件，库存不够，在哪里提交缺货需求和确认分批发货？",
                      (("客服部",), ("留言",), ("数量",)), source="/shop/feedback/"),
        QuestionCheck("restock-admin-help", "administrator", "客户的缺货需求在哪里回复可发数量和预计发货日？给我入口。",
                      (("客服处",), ("数量",), ("预计发货日",)), source="/factory/support/"),
    )),
    "assistant": Workflow(("factory:assistant", "shop:assistant"), (
        QuestionCheck("language-help", "customer", "How do I change the shop language to English?", (("English",),), language="en"),
        QuestionCheck("traditional-chinese-help", "customer", "客戶端如何切換成繁體中文？",
                      (("繁體中文",), ("右上角",)), language="zh-hant"),
    )),
}
