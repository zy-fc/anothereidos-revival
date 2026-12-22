# AnotherEidos 私服复活（AnaDos Private Revival）

官方客户端改包 + 自建后端私服。目标：官方停服后仍可游玩的保全与复活方案。

## 快速开始（模拟器测试）

1. 安装改包 APK：见本仓库 Releases 附件 `AnotherEidos-private-test.apk`，或直链
   https://dl.slayyou.cv:2089/anothereidos/client/AnotherEidos-private-test.apk
   （SHA-256 d2d105f73368474ff714cf2adf6de316f593c5c098f63306ba31a13890ff03fb）
   注意：与官方版签名不同，装前先卸载官方版；改包之间覆盖安装可保留数据。
2. 打开游戏，登录框填测试账号：`test@b.com` / `abcd123456`（全解锁存档：全关卡三星、全角色、全装备）。
   生日选成年年份即可（本地年龄门，不上传）。
3. 首次进入会下载资源（经 dl.slayyou.cv 代理按需拉取，约几百 MB 起），下载时转圈请耐心等；
   若卡在 75% 黑屏，重启游戏但不要清缓存。
4. 待测清单：队伍界面、抽卡（banner 显示+十连）、交换所、送礼、进关卡 1001001 出击打一局结算。

## 架构

- 后端：`server/app.py`（Python 标准库单文件 + SQLite），部署在 192.255.175.5:2088/2089，systemd `anothereidos-server`。
- 客户端改包：BuildConfiguration URL → 私服；Addressables catalog 的 bundle host → `dl.slayyou.cv:2089/cdn/aa`；
  catalog hash = Unity SpookyHash128 反转算法。配置文件在 `client-config/`。
- 资源 CDN：官方全量镜像 14,230 个 bundle（9.98 GiB）在 Cloudflare R2 公开桶
  `https://pub-38dbe19f8ef54ca9a1c509ed3497afec.r2.dev/anothereidos/cdn/`，
  清单 `cdn/remote-bundles-manifest.json`；私服代理缓存按需回源。
- Master 数值表：`master/master-bundle.json`；自动拉取工具 `scripts/master_pull_server.py`。
- 抽卡权重：`server/gacha_up.json`（304 池，248 官方精确 / 26 近似 / 30 推断）。

## 文档

- `docs/HANDOFF-ASTRA.md` — 交接与注意事项（先看这个）
- `docs/api-spec.md` — 逆向协议规格
- `docs/bug-scan-2026-12-21.md` — 历次修复记录
- `docs/private-server-plan.md` — 复活计划与巡检留档

## 本地跑服务端

```bash
cd server && python3 app.py   # 默认 2088 端口，GM 后台 /gm
python3 tests/test_contract.py  # 契约测试
```

Windows + MuMu 12 的完整离线闭环（本地根 CA、ADB root 挂载信任、ADB reverse、改包与自建 bundle 源）
见 `docs/windows-local-runbook.md`。该手册对应本机归档 `F:\Anados Private` 中的运行副本，上游仓库
本身仍只提供 Python 服务端。

## 边界

私服仅作保全与测试，不公开运营；官方服务仍在运行。仓库内不含任何密码/令牌（keystore 密码、GM 令牌、官方账号凭据均不在仓库中）。
