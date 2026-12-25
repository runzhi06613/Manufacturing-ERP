# 工厂 ERP 架构与文件索引

本版以现有的 Django 和 PostgreSQL 承载工厂、客户端及财务业务，迁移版本为 0036。业务文件按现有领域和端口定位，参考 RuoYi-Vue-Pro 将 ERP、仓储和财务分为独立业务模块的做法。[RuoYi-Vue-Pro（Gitee）](https://gitee.com/zhijiantianya/ruoyi-vue-pro)

三端 AI 助手、工厂入库和工厂出库共用扫码组件。组件使用随网站发布的 `html5-qrcode 2.3.9`，按需加载，支持摄像头和本地图片。摄像头可用性由浏览器和用户权限决定，界面同时保留图片识别和手动填写。[html5-qrcode 官方文档](https://scanapp.org/html5-qrcode-docs/docs/intro)

## 文件从哪里找

| 业务 | 代码位置 |
| --- | --- |
| 路由与角色 | [config/urls.py](config/urls.py) 分发工厂、客户和财务端口，各端路由在 `store/*_urls.py`，角色检查在 [store/access.py](store/access.py) |
| 商品、订单、库存、流水的数据定义 | [store/models.py](store/models.py)，库表变更记录在 [store/migrations/](store/migrations/) |
| 订单和库存写入 | [store/services.py](store/services.py) 管理订单和发货，[store/receiving.py](store/receiving.py) 管理入库，[store/stock_adjustment.py](store/stock_adjustment.py) 管理手工库存调整，[store/delivery_reconciliation.py](store/delivery_reconciliation.py) 管理收货数量核对 |
| 财务业务与导出 | [store/finance.py](store/finance.py)、[store/monthly_statements.py](store/monthly_statements.py)、[store/finance_exports.py](store/finance_exports.py) |
| 扫码 | [store/templates/store/scanner/](store/templates/store/scanner/) 提供共享界面和静态资源入口。[decoder.js](store/static/store/scanner/decoder.js) 加载解码库并管理相机与图片读取，[payload.js](store/static/store/scanner/payload.js) 按表单用途校验内容，[dialog.js](store/static/store/scanner/dialog.js) 和 [dialog.css](store/static/store/scanner/dialog.css) 管理交互和样式。固定版本解码库及许可证位于 [store/static/store/vendor/html5-qrcode/](store/static/store/vendor/html5-qrcode/) |
| 回归与恢复 | [store/tests/](store/tests/) 覆盖业务操作和并发行为，[deploy/](deploy/) 保存备份和还原脚本。静态源文件位于 `store/static/`，发布时由 Django 构建 `staticfiles/` |

## 订单和库存怎样保持一致

- 商品组保存页面资料，规格以唯一 SKU 标识。库存和占用使用整数，按箱销售的规格以箱记账。订单明细保存成交时的价格、规格，以及称重商品的实际磅数和结算金额。
- 提交订单、确认发货和确认入库由服务端事务更新库存与库存流水。每笔入库只有一条对应的入库流水，同一次发货事件对每个 SKU 只记一次库存变动。
- 出库表单携带订单版本。订单内容或发货批次变化后，旧页面需刷新再确认。原分批发货请求重试会返回已生成的发货单。
- 扫码将识别结果填入对应字段。订单、库存和财务数据沿用各自端口的表单校验、用户权限和提交确认。

## 备份和恢复

Docker 配置提供 PostgreSQL 备份、媒体归档和 SHA-256 校验。恢复工具先在临时数据库里验证订单折扣及实重金额、库存占用与流水，并检查数据库引用的图片。手动备份及复验命令见 [README](README.md#自动备份和恢复校验)。

宝塔正式站发布应沿用站点既有备份流程，保留代码和 PostgreSQL 备份。升级验证在独立数据库还原备份，核对订单、库存、流水，再分别启动新旧代码确认可访问。
