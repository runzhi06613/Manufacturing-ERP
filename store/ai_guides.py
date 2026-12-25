import re

from django.utils.translation import gettext as _

from .access import is_admin, is_customer, is_factory, is_finance
from .ai_navigation import allowed_pages, open_erp_page


HELP = re.compile(
    r"怎么|怎麼|怎样|如何|哪里|哪裡|哪裏|(?<![现現])在哪|手填|能否|能不能|多久|要填什[么麼]|"
    r"怎樣|能.*吗|能.*嗎|什[么麼]时候|什[么麼]時候|\bhow (?:do|can|should|to)\b|\bwhere (?:do|can|should|to)\b",
    re.IGNORECASE,
)
DELEGATED_WRITE = re.compile(
    r"^(?:请|請)?(?:帮我|幫我|替我|直接)(?:给[^，。]{1,40})?(?:发邮件|發郵件|回复|回覆|发货|發貨|"
    r"整单退货|整單退貨|确认入库|確認入庫|确认结单|確認結單|取消订单|取消訂單|取消发货|取消發貨|确认实收|確認實收|确认送达|確認送達|下单|下單|收款)"
    r"|^(?:please )?(?:send (?:an |the )?e-?mail|ship|cancel|place|return (?:my |the )?(?:entire |full )?order)(?:\b|$)",
    re.IGNORECASE,
)
CUSTOMER_STOCK_COUNT = re.compile(
    r"(?:库存|庫存|存货|存貨).{0,15}(?:多少|几[件箱个盒]|幾[件箱個盒]|数量|數量)"
    r"|(?:多少|几[件箱个盒]|幾[件箱個盒]).{0,8}(?:库存|庫存|现货|現貨)"
    r"|(?:还有|還有|可下单|可下單|还能买|還能買)(?:多少|几[件箱个盒]|幾[件箱個盒])"
    r"|\b(?:stock quantity|inventory count|how many.{0,40}(?:in stock|available to order))\b",
    re.IGNORECASE,
)


# Match topics rather than exact wording. Keep more specific workflows before general ones.
CUSTOMER_DISCOUNT = (
    r"客户默认折数|客戶預設折數|(?:客户|客戶|customer)(?:(?!订单|訂單|下单|下單|order).)*(?:打折|折扣|折[数數]|discount)"
    r"|(?:折[数數]|折扣|discount).*(?:客户|客戶|customer)"
)
ITEM_DISCOUNT = (
    r"(?:商品|单品|單品|SKU|item|product).*(?:打折|折扣|折[数數]|discount)"
    r"|(?:折[数數]|折扣|discount).*(?:单品|單品|商品|SKU|item|product)"
)

SHIPPED_GUIDE = "未关单时，打开已发货订单。尚未核收可点「修改订单」改收货资料和备注。修改单价、实发或已核收数量请用「修正发货与收货」。客户未签收且不再配送时，点「取消订单」，填写实际退仓数量和原因。已核收后全退请用「整单退货」。"

UNRECEIVED_RETURN = (
    r"(?:未|[没沒]有?)(?:签收|簽收|核收|收[货貨]).*(?:退[货貨]|取消)|"
    r"(?:退[货貨]|取消).*(?:未|[没沒]有?)(?:签收|簽收|核收|收[货貨])|"
    r"(?:return|cancel).*(?:before (?:delivery|receipt)|not (?:yet )?received)|"
    r"(?:before (?:delivery|receipt)|not (?:yet )?received).*(?:return|cancel)"
)
RECEIVED_RETURN = (
    r"整[单單]退[货貨]|全退|全部退[货貨]|(?:签收|簽收|核收|收[货貨]).*(?:退[货貨]|取消)|"
    r"(?:退[货貨]|取消).*(?:签收|簽收|核收)|full (?:order )?return|return (?:the |my )?(?:entire|whole) order|"
    r"(?:return|cancel).*(?:after delivery|receipt|received)|(?:after delivery|receipt|received).*(?:return|cancel)"
)

FACTORY = (
    (UNRECEIVED_RETURN, "orders_shipped", SHIPPED_GUIDE),
    (RECEIVED_RETURN, "orders_shipped",
     "已核收部分或全部商品且尚未关单时，在订单详情点「整单退货」。逐行填写累计实际退仓数量，包含此前已退数量。填写客户可见的退货原因，勾选确认后点「确认整单退货」。只补回新增退仓数量，损耗不入库。订单取消，应收归零，账单同步更新。"),
    (r"打折|折扣|折[数數]|discount|实际收款|實際收款|应付款|應付款", "orders_pending",
     "在未关单的订单详情点「打折」，输入 0 至 10 的折数，8.5 折收取应付款的 85%。核对实际收款和税额后点「保存打折」。改价、改量或换客户后请重新核对。确认结单才入账，差额全部按折扣结清。"),
    (r"客户购物车|客戶購物車", "orders_pending",
     "在「订单与日志」打开「客户购物车」，按账号和客户名称查询。首次加购后 48 小时到期，商品保留，客户重新核对即可下单。"),
    (r"(?:[发發出]貨|[发出]货|已出[库庫]|shipped).*(?:修改|更改|改[单單价價]|折扣|取消[订訂][单單]|edit|cancel)|"
     r"(?:修改|更改|取消|edit|cancel).*(?:已[发發出][货貨]|shipped)", "orders_shipped",
     SHIPPED_GUIDE),
    (r"共享库存|共用库存|共用庫存|共享庫存|shared stock", "products",
     "在「商品与库存」展开商品，选择「共享库存」。选用同一单位的实物 SKU，核对后确认。销售 SKU 需零库存、零占用且无未结订单或在途记录，售价独立设置。"),
    (r"更换客户|更換客戶|订单转给|訂單轉給|change customer", "orders_pending",
     "在未拆发的待出库订单中点「更换客户」，预览价格，核对新客户的登录账号和名称后确认。原折扣、收货信息与备注会清除。"),
    (r"同款|合[并併].*商品|拆[开開].*商品|(?:group|split|merge) (?:similar )?products", "products",
     "在「商品与库存」勾选至少两款商品，点「合并同款」，填写同款名称，选尺寸或型号，给每款填写不同的规格值。核对预览后点「确认合并」。勾选错放的商品可点「拆开同款」，也可展开商品点「拆开整组」，核对后确认。原 SKU、库存和订单保持不变。"),
    (r"应税|應稅|税率|稅率|销售税设置|銷售稅設定|sales tax settings|tax rate", "sales_tax",
     "在工厂端打开「设置 → 销售税设置」，可填写默认税率，也可按 SKU 填写专属税率。已标记应税的 SKU 有专属税率时优先采用专属设置。新订单按折扣后金额逐行计税，未配置税率不会收取，历史商品行保留原税率。"),
    (r"收货核对|收貨核對|部分签收|部分簽收|核对实收|核對實收|核对收货|核對收貨|确认实收|確認實收|送达数量|送達數量|送达差异|送達差異|洒|灑|破损|破損|delivery receipt", "orders_shipped",
     "出货未满 48 小时且尚未关单时，首次核收点「收货核对」，填客户实收数量和实际退仓数量。已核收后改数量点「修正发货与收货」，全退点「整单退货」。损耗不补回库存。"),
    (r"拣货|揀貨|撿貨|称重|稱重|磅数|磅數|picking|weigh", "orders",
     "在「订单与日志」勾选订单查看或导出拣货单。按冻货和干货分区拣货。按磅计价的普通订单在「修改待出库订单」逐箱填实际磅数。补货转成的待出库订单，从订单详情点「录入实际磅数」。保存后再确认发货。"),
    (r"改[单單]|修改.*(?:订单|訂單)", "orders_pending",
     "打开待出库订单，点「修改待出库订单」，可更改商品、价格、收货资料、仓库备注。"),
    (r"自动关[单單]|自動關單|automatic.*clos", "orders_shipped",
     "订单实际出货满 48 小时后自动关单。未核对的货款仍可在「结单收款」中跟踪。"),
    (r"批量盘点|批量盤點|盘点差异|盤點差異|cycle count", "warehouse_stocktake",
     "在「仓储工作台」打开「批量盘点」，按 SKU 填实盘数量。留空则跳过，填 0 代表实盘为零。先核对账面数量和盘点差异，再点「确认盘点入账」。"),
    (r"仓储工作台|倉儲工作台|warehouse workbench", "warehouse",
     "打开「仓储工作台」，查看待确认入库、库存预警及待出库订单。点击对应记录进入收货、记库存或发货页面，也可以直接进入批量盘点。"),
    (r"送货单|送貨單|入库草稿|入庫草稿|receipt draft", "receipt_drafts",
     "打开「AI 入库草稿」，粘贴送货单文字或上传照片（最多 10 MB），也可上传 Excel/CSV。生成草稿后逐行核对 SKU、实际数量、单位、批号和有效期，最后点「确认收货并入库」。"),
    (r"结单.*提醒|結單.*提醒|到期订单|到期訂單|settlement.*remind", "order_settlements",
     "实际发货后开始倒计时，满 15 天提醒收款。到期未结单的数量会显示在「订单与日志」和「结单收款」旁的红色角标。点「查看到期订单」，核对货款后点「确认结单」。"),
    (r"在途|到仓|到倉|进仓|進倉|inbound", "incoming",
     "在工厂工作台的「在途商品」卡片点「新增在途商品」，也可从「入库在途」点「登记入库在途」。填写商品名称、图片、规格与变体、各行数量及预计到仓时间。已有规格用「添加变体」继续加行。新增规格时可手填商品名称，点「填写规格」，填写 SKU 和售价。新商品只填一次商品 ASIN，已有商品沿用档案的 ASIN。多个新规格可从「配置多规格」生成组合。实际收货时点「确认入库」，填写实际到仓时间并核对商品 ASIN 和规格 SKU。"),
    (r"分批发货|分批發貨|split shipment", "orders_pending",
     "在待出库订单里打开订单号，点「分批发货」，填各 SKU 的本批数量并确认。系统生成本批发货单，只扣本批实物库存和占用，剩余商品留在原订单，可继续分批发货。"),
    (r"(?:取消|撤回)(?:发货|發貨)|cancel.*shipment", "orders_pending",
     "从「订单与日志」打开已发货且未收款、也未自动关单的订单。确认货物仍在仓库或已退回，点「取消发货」并确认。该订单回到待出库，实物库存恢复并重新预留给本单。"),
    (r"发货|發貨|待出库.*扣|待出庫.*扣|出库.*结单|出庫.*結單", "orders_pending",
     "在「订单与日志」点订单号进入详情。客户提交后先占用库存；点「发货」扣减实物库存并释放相应占用。已出库的历史订单沿用原扣库记录。发货后核对货款，再点「确认结单」。"),
    (r"出入[库庫]|每日汇总|每日匯總|逐笔|逐筆|stock movement", "stock_report",
     "打开「订单与日志 → 出入库统计」，选日期和商品后应用筛选。点「导出每日汇总 Excel」或「导出逐笔明细 Excel」分别下载。点列表中的日期可看当天明细，自选范围最多 365 天。"),
    (r"批量.*(?:上架|下架|删除|刪除)|(?:上架|下架|删除|刪除).*批量|bulk (?:list|unlist|delete)", "products",
     "在「商品与库存」勾选要操作的商品，可在同一筛选条件下跨页勾选。点击「批量上架」「批量下架」或「批量删除」。下架和删除需要在确认页核对名单后确认，只处理勾选商品，保留订单和库存记录。删除后的商品可在「已删除」里恢复。"),
    (r"(?:临近缺货|臨近缺貨|缺货标记|缺貨標記|缺货专区|缺貨專區|low.stock alert)", "stock_alerts",
     "在「商品与库存」打开「缺货与临近缺货」。可下单库存为 0 的 SKU 归为缺货，1 至 100 件时自动标记为临近缺货。每行可直接点「记库存」，也可手动标记、取消标记或恢复自动判断。"),
    (r"统一|統一|库存.*(?:增加|减少|減少|批量)|(?:增加|减少|減少).*库存|adjust .*stock", "products",
     "在「商品与库存」展开商品，点「统一增减库存」，勾选要调整的 SKU，填共同增减数量并确认。单独调整一个 SKU 时，从对应规格进入「记库存」。"),
    (r"库存明细|庫存明細|库存.*导出|庫存.*匯出|inventory.*export", "inventory",
     "打开「库存明细分布」，设置筛选后点「导出」生成 CSV。之前生成的文件可在「导出记录」下载。"),
    (r"销售[曲趨]|銷售[曲趨]|销量统计|銷量統計|sales (?:trend|chart|export)", "sales",
     "打开「销量统计」，选日期和 SKU，对应行最右侧显示销售曲线，按北京时间结单日统计完成件数。导出时可勾选多个 SKU，再点「导出所选日期销量（Excel）」。"),
    (r"下架|删除.*商品|刪除.*商品|商品.*(?:删除|刪除)|已删除|已刪除|(?:重新|已有.*)上架|\bunlist\b|(?:delete|restore).*product", "products",
     "展开「商品与库存」中的商品，点「上架」让全部规格可见，或点「下架」后确认。点「删除」并确认会移入「已删除」，库存和订单记录会保留。在「上架状态」筛选「已删除」可恢复商品。"),
    (r"上架|新增商品|多规格|多規格|主图|主圖|add (?:a )?product", "product_new",
     "点「新增商品」，填写名称和商品 ASIN，可上传主图。单规格直接填写 SKU、美元售价和库存。多规格先添加主题和规格值，生成组合，再逐个填写。修改后点「保存编辑」。"),
    (r"工作[台臺]|dashboard|待办事项|待辦事項", "dashboard",
     "在「工厂工作台」的「待办事项」查看待出库、已出库待发货和待确认入库。管理员还可以打开待跟进补货。点待办可进入已筛选的处理清单。"),
)

ADMIN = (
    (r"下单时段|下單時段|截止时间|截止時間|order cutoff", "order_window",
     "在「系统管理」打开「下单时段」，设置工厂时区、每日开始与截止时间并保存。超过截止时间仍可加购，取消启用可恢复全天接单。"),
    (r"工厂端性能|工廠端效能|页面卡顿|頁面卡頓|P75|P95|page performance", "performance",
     "管理员可在「设置」打开「工厂端性能」，按板块、设备和网络筛选。P95 表示 95% 的样本耗时不超过此值。仅统计当前进程近 24 小时内最近 2000 条匿名计时，重启后清空。"),
    (r"操作日志|操作日誌|audit log", "audit_log",
     "从业务导航的「系统管理」打开「操作日志」。可组合筛选操作者、操作类型、对象类型、对象编号和日期。日期使用美国太平洋时间。展开一条记录可查看变更前后。"),
    (r"(?:客户|客戶).*(?:价格|價格|折扣).*(?:导出|匯出|核查)|(?:导出|匯出|核查).*(?:客户|客戶).*(?:价格|價格|折扣)|customer.*price.*(?:review|export)", "customer_price_review",
     "从工厂端商品详情查看各客户的最终售价、加减价、折扣和成本差额。打开「客户价格核查」，按商品、账号或成本风险筛选后导出 Excel。"),
    (r"(?:隐藏|隱藏|解锁|解鎖|恢复|恢復).*(?:分类|分類|商品|规格|規格)|hide.*(?:categor|product)|(?:unlock|restore).*categor", "customers",
     "在「客户账号 → 商品折扣与可见范围」查看已隐藏的分类，搜索并勾选多个分类，可批量锁定或解锁。核对分类并输入客户的登录账号确认。解锁整类后，单独隐藏的规格仍需在该分类内或勾选商品解除隐藏。整类规则适用于分类当前及后来加入的商品。"),
    (CUSTOMER_DISCOUNT + r"|专属(?:价格|售价|折扣)|專屬(?:價格|售價|折扣)|客户折扣|客戶折扣|可见范围|可見範圍|指定.*(?:可见|可見)|共享库存|共享庫存|customer.*price", "customers",
     "在「客户账号」核对登录账号和客户名称，打开「商品折扣与可见范围」，填写「客户默认折数」并保存。8.5 折收取原价的 85%。单独定价或设置可见范围时，按规格核对加减价、折数和成本，输入登录账号确认。专属价优先，其次为客户默认折扣，再次为单品折扣，优惠不叠加。"),
    (ITEM_DISCOUNT, "products",
     "管理员在「商品与库存」展开商品，找到对应 SKU，点「单品折扣」。填写「单品折数」并保存，8.5 折收取原价的 85%，10 折取消优惠，0 折免费。专属价和客户默认折扣优先，优惠不叠加。"),
    (r"财务.*(?:开通|账号)|(?:開通|帳號).*財務|財務.*帳號|finance account", "finance_accounts",
     "在「客户账号 → 财务账号」新增独立的只读账号。财务人员从财务端登录，可看近期流水和货款期限。"),
    (r"分类|分類|categor", "categories",
     "在「商品与库存 → 分类设置」新增商品分类，再打开商品的「管理变体」，选该分类后保存。客户端会显示已上架商品所属的启用分类。"),
    (r"客户.*(?:账号|密码)|客戶.*(?:帳號|密碼)|customer account", "customers",
     "在「客户账号」点「新增客户」开通。已有账户点进客户详情，再选重设密码。"),
    (r"缺货需求|缺貨需求|客户.*(?:缺货|补货)|客戶.*(?:缺貨|補貨)|restock request", "restock",
     "在「客服处」打开客户提交的缺货需求，填写本批可发数量、预计发货日及剩余数量的预计发货日，然后发送回复。"),
    (r"接待|会话|會話|客服|回复.*图片|回覆.*圖片|support", "feedback",
     "从右上角点「客户接待」，可先筛「待回复」。打开客户会话，输入文字、点「添加图片」选择手机相册或电脑中的图片，然后点「发送回复」。"),
)

CUSTOMER = (
    (UNRECEIVED_RETURN, "orders",
     "已发货但尚未签收的订单，客户端无法直接取消。请在「历史订单」找到订单号并联系工厂客服。"),
    (RECEIVED_RETURN, "orders",
     "已签收后如需退货，请在「历史订单」找到订单号，联系工厂客服说明要退的商品及数量。仓库办妥整单退货后，订单详情会显示已取消，应收归零。"),
    (r"核对实收|核對實收|实收数量|實收數量|送达差异|送達差異|洒|灑|破损|破損|delivery receipt", "orders",
     "从「历史订单」打开对应订单，可查看工厂确认的实收数量和差异原因。若有少送或破损，请联系工厂客服核对。"),
    (r"\binvoice\b|发票|發票|单张账单|單張帳單", "orders",
     "从「历史订单」打开自己的已出货订单，点「Invoice 单张账单」查看或打印。"),
    (r"月结|月結|对账|對帳|account statement", "customer_statement",
     "打开「月结单」选择月份，查看美元计价的期初欠款、出货、收款和期末欠款，也可以打印或导出 Excel。"),
    (r"(?:历史|歷史|已有|之前|原有).*(?:缺货|缺貨|补货|補貨)|(?:existing|past) restock", "restock",
     "打开「历史缺货需求」查看之前提交的申请、工厂回复和发货安排。已有可确认的配送方案可在记录详情里处理。"),
    (r"缺货|缺貨|补货|補貨|库存不够|庫存不夠|分批(?:配送|发货|發貨)|restock|split delivery", "feedback",
     "有额外采购需求时，可在「客服部」留言，说明商品、规格、所需数量和期望收货日。"),
    (r"客服|留言|相册|相簿|feedback|support", "feedback",
     "在右上角语言选择旁点「客服部」，点「写留言」。填主题和文字，再点「添加图片」从手机相册或电脑选图，提交后可在原会话看回复。要发邮件，可在客服部点「写邮件」，由本机邮件应用打开。"),
    (r"消费合集|消費合集|purchase (?:summary|export)", "purchase_summary",
     "打开「消费合集」，按北京时间结单日选近 7 天、近 30 天或自选起止日期，再点「导出 Excel」。文件包含该期间本人已完成订单的商品汇总和规格明细，自选范围最多 365 天。"),
    (r"(?:订单|訂單|订单状态|訂單狀態).*(?:自动|自動|刷新|重新整理)|(?:自动|自動|刷新|重新整理).*(?:订单|訂單)|order status.*(?:automatic|refresh)", "orders",
     "打开客户端的「历史订单」或订单详情，页面会每 5 秒检查状态。工厂发货后会自动显示「已发货」。状态暂时无法更新时，右上角会显示红点。"),
    (r"取消.*订[单單]|取消.*訂單|退[货貨]|cancel.*order|return.*order", "orders",
     "从「历史订单」打开本人的待出库订单，点「取消订单」并确认。详情会显示「已取消」，并释放该订单的占用库存。订单发货后，如需取消，请电话联系工厂客服。"),
    (r"商品详情|商品詳情|直接(?:下单|买)|直接(?:下單|買)|order directly", "catalog",
     "打开商品详情，选规格和数量，点「加入购物车」，可在右下角购物车中调整数量，再点「核对订单」，核对金额后确认下单。"),
    (r"批量.*(?:加购|加購|购物车|購物車|加减|加減|SKU|ASIN)|(?:SKU|ASIN).*(?:加购|加購|购物车|購物車)|bulk.*(?:cart|SKU|ASIN)", "cart_batch",
     "从商品页点「AI 批量添加商品」可粘贴含 SKU 和数量表头的清单。在 AI 助手点「批量加减购物车」，每行写明操作，例如「A01 青瓷浅碗 +2」「牛奶 -1」或「移除 牛奶」。有多个规格时请选择对应规格，核对数量后确认更新购物车。"),
    (r"购物车|購物車|\bcart\b", "cart",
     "打开右下角「购物车」，用加减按钮改数量，勾选要结算的商品。点「核对订单」，核对规格、数量、美元单价和合计金额，再点「确认下单」。"),
)

FINANCE = (
    (r"销售报表|銷售報表|免税|免稅|应税|應稅|销售税|銷售稅|sales report", "finance_sales",
     "打开「销售报表」按出货月查看数据。可按客户筛选，统计应税、非应税及税类待确认金额，再导出 Excel。销售税按出货月列示，实收税金按实际收款月另列。"),
    (r"客户.*对账|客戶.*對帳|账单.*客户|帳單.*客戶|account statement", "finance_statement",
     "打开「客户对账单」，选择客户和月份。核对期初欠款、本月出货、已确认收款和期末欠款后，打印或导出。"),
    (r"月结|月結|税金|稅金|销售税|銷售稅|monthly statement|sales tax", "finance_monthly",
     "打开「月结单」，选择结单月份和客户，查看商品小计、折扣、实收税金和结单总额，也可导出 Excel。"),
    (r"账单|帳單|流水|导出|匯出|invoice|ledger|export", "finance_ledger",
     "打开「近期流水」，按北京时间结单日选起止日期。可选择账单汇总或订单商品明细，点「导出流水」，格式有 Excel 和 CSV。自选范围最多 365 天。"),
    (r"到期|收款|应收|應收|receivable|deadline", "finance_due",
     "在「财务工作台」的待收货款点「查看到期订单」。截止日按实际发货时间加 15 天计算。点订单号可核对商品明细，由工厂端有权限的人员核对货款并结单。"),
)


def workflow_guide(user, question):
    def guide(answer, destination=None):
        sources = open_erp_page(user, {"destination": destination})[1] if destination else []
        return answer, sources

    if is_customer(user) and CUSTOMER_STOCK_COUNT.search(question):
        return guide(_("商品页会显示能否下单。选好规格和数量后，可加入购物车核对。"), "catalog")
    if DELEGATED_WRITE.search(question):
        if re.search(r"邮件|郵件|e-?mail", question, re.IGNORECASE) and not is_finance(user):
            return guide(_("AI 助手只能查阅 ERP 和提供操作指引。请从反馈页面点「写邮件」，在邮件应用核对收件人和内容后发送。"),
                         "feedback_internal" if is_factory(user) else "feedback")
        return guide(_("AI 助手只能查阅 ERP 和提供操作指引。请在有权限的页面核对并提交这项操作。"))
    if not HELP.search(question):
        return None
    if re.search(r"语言|語言|繁體中文|简体中文|簡體中文|\blanguage\b", question, re.IGNORECASE):
        return guide(_("在右上角打开语言选择，点「简体中文」「繁體中文」或 English。"))
    if is_factory(user):
        if not is_admin(user) and re.search(CUSTOMER_DISCOUNT + "|" + ITEM_DISCOUNT, question, re.IGNORECASE):
            return guide(_("只有工厂管理员可以设置客户默认折数或单品折数。单张订单可在关单前从订单详情点「打折」。"))
        if not is_admin(user) and re.search(r"客户.*账号|客戶.*帳號|customer account", question, re.IGNORECASE):
            return guide(_("只有工厂管理员可以开通客户账号。"))
        groups = (*ADMIN, *FACTORY) if is_admin(user) else FACTORY
    elif is_finance(user):
        groups = FINANCE
    elif is_customer(user):
        groups = CUSTOMER
    else:
        return None
    for topic, destination, answer in groups:
        if re.search(topic, question, re.IGNORECASE):
            if destination == "restock" and destination not in allowed_pages(user):
                continue  # Fall through to customer support when the history page is hidden.
            if destination == "incoming" and not re.search(r"确认|確認|提醒|倒计时|倒計時|实际|實際", question):
                destination = "incoming_new"
            return guide(_(answer), destination)
    return None
