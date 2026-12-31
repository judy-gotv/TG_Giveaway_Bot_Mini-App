# TG 转盘抽奖机器人（Mini App · 多群版）

一个机器人，谁都可以邀请到自己的群里办转盘抽奖。每个群一套独立配置，互不冲突。

## 功能

- **谁都能邀请**：私聊机器人点「把我加进群组」，或直接把机器人拉进群；机器人在群里发 `/lottery` 开启抽奖
- **多群隔离**：奖品、权重、库存、每人次数、指定必加频道、抽奖记录，全部按群 ID 分开存
- **管理员设置**：群管理员打开抽奖页，底部自动出现设置面板（普通成员看不到），可改：
  - 活动标题、每人可抽次数、活动开关、是否显示海报
  - 奖品名称 / 权重（越大越容易中）/ 库存（-1 = 不限）
  - **指定必加频道**：填 `@频道名` 后，成员必须先加入该频道才能抽奖
  - **自定义海报图**：管理员上传本群专属海报（自动压缩，每群独立），也可一键恢复默认图
  - 一键重置本群记录与库存
- **真验证**：身份用 Telegram Mini App 签名校验；抽奖前服务器查群成员 + 指定频道成员，不满足不能抽
- **防作弊**：中奖结果在服务器端产生并扣库存、记次数，前端改不了；同一人多设备共用次数（按 TG 账号计）

## 部署（Docker 镜像，推荐）

GitHub Actions 会在推送到 `main` 或打 `v*` 标签时，自动构建多架构镜像
（`linux/amd64` + `linux/arm64`）并推送到 GHCR：

```
ghcr.io/judy-gotv/tg_giveaway_bot_mini-app:latest
```

服务器上不用拉源码，直接用镜像跑（前提：一台有公网 HTTPS 域名的服务器，Mini App 必须 HTTPS）：

```bash
mkdir -p /opt/choujiang/data && cd /opt/choujiang
cat > .env <<'EOF2'
BOT_TOKEN=你的机器人Token
PUBLIC_URL=https://你的域名
MINI_APP_NAME=choujiang
PORT=19988
EOF2
cat > docker-compose.yml <<'EOF2'
services:
  tg-lottery:
    image: ghcr.io/judy-gotv/tg_giveaway_bot_mini-app:latest
    container_name: tg-lottery
    restart: unless-stopped
    env_file: .env
    ports:
      - "127.0.0.1:19988:19988"
    volumes:
      - /opt/choujiang/data:/data
EOF2
docker compose up -d
docker logs -f tg-lottery   # 看到 [bot] @xxx 开始轮询、[web] ... 即成功
# 更新版本：docker compose pull && docker compose up -d
```

如果拉镜像提示无权限：到 GitHub 仓库的 Packages 里把该镜像包的可见性设为 Public。

## 必须：在 BotFather 注册 Mini App

群里打开 Mini App 必须走直达链接，二选一：

**方式 A（简单）**：@BotFather → /mybots → 选机器人 → Bot Settings → Configure Mini App → Enable Mini App，URL 填 `https://你的域名/`。不用填 MINI_APP_NAME。

**方式 B**：注册独立应用：
@BotFather 发 `/newapp` → 选你的机器人 → 填标题/描述/图片 →
**Web App URL 填 `https://你的域名/`** → 短名填一个英文词（如 `choujiang`）。
然后把短名写进服务器 `.env` 的 `MINI_APP_NAME=choujiang`，重启容器。
之后群里 `/lottery` 发出的按钮就是 `t.me/<机器人>/<短名>?startapp=<群ID>`。

## 部署（Docker 本地构建）

前提：一台有公网 HTTPS 域名的服务器（Mini App 必须 HTTPS）。

```bash
# 1. 解压到服务器，进目录
cd tg-lottery-bot

# 2. 写配置（Token 只填在服务器上，不要发到聊天里）
cp .env.example .env
nano .env
#   BOT_TOKEN=你的机器人Token（泄露过就去 @BotFather 撤销重发）
#   PUBLIC_URL=https://你的域名
#   PORT=19988

# 3. 启动
docker compose up -d --build
docker logs -f tg-lottery   # 看到 [bot] @xxx 开始轮询、[web] ... 即成功
```

然后给域名配反向代理到 `127.0.0.1:19988`（宝塔：网站 → 反向代理 → 目标 http://127.0.0.1:19988，并开启 SSL；Caddy 一行 `reverse_proxy 127.0.0.1:19988`）。

## 部署（不用 Docker，systemd）

```bash
mkdir -p /opt/tg-lottery-bot && cp -r . /opt/tg-lottery-bot/
cp .env.example /opt/tg-lottery-bot/.env && nano /opt/tg-lottery-bot/.env
cp tg-lottery.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now tg-lottery
journalctl -u tg-lottery -f
```

只需 Python 3.10+，零第三方依赖，数据存在同目录 `lottery.db`（SQLite），备份拷走这个文件即可。
默认海报图内嵌在 `web/index.html` 里；各群管理员可在设置里上传本群专属海报，存在数据库里。

## 使用

1. 私聊机器人发 `/start`，点「把我加进群组」；或手动把机器人拉进群（建议设为管理员，查成员更稳）
2. 在群里发 `/lottery`，机器人发出抽奖按钮
3. 群管理员点按钮打开抽奖页，在底部设置本群奖品；要设必加频道就填 `@频道名`
   - **注意**：指定频道要把本机器人设为该频道管理员，否则 Telegram 不让查频道成员，验证会一直不通过
4. 成员点按钮打开：不在群 / 没加指定频道会被拦下并给出加入按钮，满足后才能转

## 说明与边界

- 抽奖页必须从 Telegram 里点机器人按钮打开；用普通浏览器打开只会提示去 TG 打开（拿不到身份，无法验证）
- 机器人用长轮询收消息，不需要给机器人配 webhook；但 Mini App 页面本身需要 HTTPS 域名
- 奖品兑奖不在本程序范围内：中奖记录在页面「最近中奖」和数据库 `draws` 表里，管理员凭记录发奖
