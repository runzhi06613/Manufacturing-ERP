# ERP 商品与订单搜索

## 直接在现有搜索框输入

| 所在页面 | 示例 | 查找内容 |
| --- | --- | --- |
| 客户端商品、工厂端商品与库存、库存报表 | `纸杯 12oz` | 同一款规格里同时出现“纸杯”和“12oz”，顺序不限 |
| 同上 | `name:"paper cup" spec:蓝` | 名称里有连续的英文短语“paper cup”，规格或型号里有“蓝” |
| 同上 | `sku:PACK-10` 或 `asin:B000000001` | 按 SKU 或 ASIN 的全部或部分文字筛选 |
| 客户端历史订单、工厂端订单与日志 | `SO-001234` 或 `SO-001234 纸杯` | 查订单号，或继续按下单时的商品名称、规格缩小范围 |
| 工厂端订单与日志 | `account:demo sku:PACK-101` | 登录账号含“demo”，且订单中有完整 SKU 为 PACK-101 的商品 |
| 客户端、工厂端 AI 助手 | `搜索商品 纸杯 大号` 或 `搜索商品 sku:PACK-101` | 按名称、规格或完整编码查询当前账号可见的商品 |

- 空格分开的条件必须同时匹配同一个 SKU 或同一条订单明细。分属不同规格的关键词不能拼成一条结果。用英文双引号或中文弯双引号搜索连续短语。
- 英文不区分大小写，支持全角和半角字符及常用繁简字，例如“紙杯”和“纸杯”。符号按原文查找，搜索框不执行正则表达式。
- 工厂端订单里的 `sku:` 和 `asin:` 需要输入完整编码。单独输入纯数字也可能匹配客户登录账号或完整编码，要精确定位订单可加 `SO-`。
- 客户端历史订单只按本人订单号、商品名称和规格查询。订单保留下单时的名称，商品改名后可用原名查找。财务端 AI 商品查询只在有权查看的历史明细中按名称和规格查找。

## 搜索如何运行

ERP 使用 [Sourcegraph Zoekt](https://github.com/sourcegraph/zoekt/tree/273b279f1963225e474de2225f1867f2d3d45393) 的 Go 库。Django 先按账号权限筛选，再通过本机管道分批发送检索所需的文本。搜索程序只在内存中保留最近一批索引，不访问业务数据库，不对外监听端口，也不向 Sourcegraph 上传数据。订单号等直接查询由数据库处理。

程序未安装、繁忙、超时或请求超限时，Django 使用相同的关键词条件在本地匹配。搜索结果仍受原有权限和页面筛选条件约束。单独运行下方验证可区分两种执行路径。

## 本地构建

在含 `manage.py` 的项目根目录执行。推荐使用与 Docker 一致的 Go 1.27.5 和项目的 Python 环境。首次下载依赖需要联网。依赖版本和校验值保存在 `searchengine/go.mod`、`searchengine/go.sum`，随程序分发时请保留 [第三方许可说明](searchengine/THIRD_PARTY_NOTICES.txt)。

### Windows PowerShell

```powershell
$env:CGO_ENABLED = '0'
go -C searchengine mod download
go -C searchengine mod verify
go -C searchengine test -mod=readonly -trimpath ./...
New-Item -ItemType Directory -Force -Path .\bin | Out-Null
go -C searchengine build -mod=readonly -trimpath -buildvcs=false -ldflags="-s -w" -o ../bin/erp-zoekt.exe .
```

### Linux 和 macOS

```sh
export CGO_ENABLED=0
go -C searchengine mod download
go -C searchengine mod verify
go -C searchengine test -mod=readonly -trimpath ./...
mkdir -p bin
go -C searchengine build -mod=readonly -trimpath -buildvcs=false -ldflags="-s -w" -o ../bin/erp-zoekt .
```

### 验证 ERP 确实调用了 Zoekt

下面的检查适用于三种系统，只使用两条样例数据，不连接数据库。如系统使用 `python3`，请替换命令开头的 `python`。

```sh
python -c "from store.search_engine import matching_indices, search_stats; hits=matching_indices(['paper cup','paper bag'],['paper','cup']); print(hits, search_stats()); assert hits == {0} and search_stats()['zoekt'] == 1"
```

预期输出为 `{0} {'zoekt': 1, 'fallback': 0}`。计数仅适用于当前 Python 进程。若 `fallback` 为 1，先核对系统架构、文件位置和执行权限。默认路径为项目内的 `bin/erp-zoekt`，Windows 为 `bin/erp-zoekt.exe`。自定义位置时，将服务环境变量 `ERP_ZOEKT_BIN` 设为可执行文件的绝对路径。要恢复默认路径，移除该变量并重启相应服务进程。

## Docker 构建与验证

项目采用 [Docker 多阶段构建](https://docs.docker.com/build/building/multi-stage/)。构建阶段运行 Go 测试，运行镜像只从该阶段复制编译好的程序，并使用 ERP 运行账号执行一次调用检查。宿主机的 `bin/` 不会进入构建上下文。

```sh
docker build -t erp-zoekt-local .
docker run --rm --network none erp-zoekt-local python -c "from store.search_engine import matching_indices, search_stats; hits=matching_indices(['paper cup','paper bag'],['paper','cup']); print(hits, search_stats()); assert hits == {0} and search_stats()['zoekt'] == 1"
```

运行时若用本机目录覆盖整个 `/app`，会同时遮住镜像内的程序。请保留 `/app/bin/erp-zoekt`，或将适合容器架构的 Linux 可执行文件挂载到其他位置并设置 `ERP_ZOEKT_BIN`。
