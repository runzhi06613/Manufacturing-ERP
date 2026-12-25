# 部署工厂 ERP 到 erp.example.com

目标地址为 https://erp.example.com/，工厂 ERP 首页提供工厂端和客户端入口。检查时该域名已由 Nginx 提供 HTTPS 服务。先按下方「复用现有 Nginx」完成本机上游验收，确认切换方式后再动现有站点配置。

## 复用现有 Nginx

1. 在服务器的独立目录安装 ERP，并按「新装」在服务器生成密钥。保留现有 Nginx 站点配置和证书。
2. 在 ERP 的 `.env` 设置 `ERP_LOCAL_PORT=8767`、`ERP_ALLOWED_HOSTS=127.0.0.1,localhost,erp.example.com`、`ERP_CSRF_TRUSTED_ORIGINS=https://erp.example.com` 和 `ERP_SECURE_HTTPS=1`。若 8767 已被占用，选空闲端口，同时调整 Nginx 上游。
3. 从 ERP 目录执行 `docker compose up -d --build --wait`。在服务器运行 `curl -f http://127.0.0.1:8767/health/` 验证数据库连接。
4. 确认这个域名应切到新 ERP 后，将 [Nginx 上游示例](deploy/nginx-domain-location.conf) 合并到对应 HTTPS 虚拟主机。检查该虚拟主机中的现有 PHP、静态文件和 location 规则，确保 ERP 的完整路径转给新上游。运行 `sudo nginx -t` 通过后再 reload。上线失败时，恢复备份的站点配置并重新检查、reload。

若要同时保留两个系统，先给新 ERP 分配独立子域名，沿用对应的证书和互相独立的上游配置。

## 在空服务器上用 Caddy

## 准备服务器和 DNS

1. 在服务器安装 Docker Engine 和 Compose 插件。确认 `docker compose version` 能运行。
2. 在 `example.com` 的 DNS 管理页面，把主机记录 `shuerp` 的 A 记录指到部署主机的公网 IPv4。只有服务器的 IPv6 也能访问时才配置 AAAA。保留其他子域名记录。已有反向代理或隧道的 CNAME 时，先确认接入目标再变更。
3. 打开服务器的 TCP 80 和 443。数据库 5432 以及应用内部端口 8000 无需对外开放。Caddy 会申请和续期证书。

## 新装

上传 ERP 源码到服务器。排除本机的 `.env`、`.env.wechat`、`backup-data/` 和媒体目录。全新部署在服务器生成密钥。

```sh
sh scripts/init-env.sh
```

使用 Caddy 时，在该目录的 `.env` 末尾加一行 `ERP_DOMAIN=erp.example.com`。复用已有 Nginx 时使用上方的环境变量。如需 AI，在同一文件配置新的 API Key。保持文件权限为 600。新装 Caddy 场景下执行以下命令启动并创建管理员。复用 Nginx 时，下列命令去掉两个 `-f` 参数及文件名。管理员密码在终端交互输入。

```sh
docker compose -f compose.yaml -f compose.domain.yaml up -d --build --wait
docker compose -f compose.yaml -f compose.domain.yaml exec web python manage.py createsuperuser
```

## 迁移已有数据

如果要把当前 Mac 的正式订单、账号及商品图片迁到服务器，先确定服务器也获准存放这些数据。约好停写窗口，在源端生成一个备份并核对恢复报告，再把同批数据库和媒体包经受保护的传输渠道迁移。使用目标端的隔离环境先恢复并核对订单数、库存占用、流水和图片，再切换生产。新装的空库不包含现有订单。

源机已有同机自动备份。在源机 ERP 目录可按需执行以下命令。恢复校验使用临时数据库。

```sh
docker compose exec -T backup sh /backup-scripts/backup.sh once
docker compose run --rm restore-check
```

## AI 开关与限额

`ERP_AI_ENABLED=0` 可以停用外部 AI。默认每账号每小时最多 60 次、按北京时间每天最多 100 次，可在 `.env` 通过 `ERP_AI_PER_HOUR` 和 `ERP_AI_PER_DAY` 调整。达到 `ERP_AI_DAILY_TOKEN_ALERT` 的配置值时会写入应用日志。送货单默认本机识别。只有设置 `ERP_RECEIPT_CLOUD_AI=1`，且员工明确勾选同意后才提交文字。

对公网开放前，由管理员更换曾经共享过的正式密码和 AI Key。新建的客户账号使用临时密码，首次登录时自行修改。

## 上线验收

```sh
docker compose -f compose.yaml -f compose.domain.yaml ps
docker compose -f compose.yaml -f compose.domain.yaml logs --tail=50 domain-gateway
curl -I http://erp.example.com/
curl -I https://erp.example.com/
```

HTTP 应跳到 HTTPS，HTTPS 应显示双端入口。用两种角色分别登录核对权限、图片和订单导出。再用手机蜂窝网络从微信打开该地址，并登录客户端完成一次验证。确认首份自动备份健康后再交给客户使用。
