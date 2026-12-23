# Windows / MuMu 本地离线运行手册

本页记录 2026-12-23 在本机完成的本地私服联调结果：不经过作者服务器与公网 CDN，
由 Windows 上的 `server/app.py`、本地 `cdn/bundles` 和一份重新改包的 APK 组成闭环。
本页只适用于本机归档 `F:\Anados Private`，不修改上游的部署说明。

## 已验证结果（2026-12-23 上午定稿）

- 环境：Windows + MuMu 模拟器实例 1（Android 12），ADB `127.0.0.1:16416`，Unity 6 / IL2CPP 客户端。
- 客户端包名 `com.fancx.anadosr`，最终安装包 `dist/AnotherEidos-local.apk`，180,429,999 字节，
  SHA-256 `066647b2384643a9bd5f23678a5b4b5ac91c07d5ac62080ecbe184a9210ac2ae`。
- 服务端：Python 启动 `server-runtime/app.py`，HTTP 2088 + HTTPS 2089，SQLite 位于 `server-runtime/data/ae.db`。
- 测试账号 `test@b.com` / `abcd123456`（年满 18 岁，生日年份选 1986）。
- 清数据冷启动 → 标题 → 登录 → 下载/读取本地 catalog 与 bundle → 主页 → 编组界面显示五名角色。
- HUD 已修复：把 `launcherUrl` 单独改到 `http://lnch.local.gd:2088/`，不再与 API 主机同为
  `aaaa.local.gd`（同址会让客户端 `callbackConnectComplete` 跳过 `UpdatePlayer`，主页停在 Lv1/金币 0）。
  重建、重装后等级与资源按服务端数据显示，抽卡和强化后的余额也会刷新。
- 抽卡已在模拟器中逐项实点：票券单抽得到角色「馬古利特」；票券十连扣 10 张并下发 10 名角色；
  钻石单抽、钻石十连（显示 4 / 40 钻并实际扣 `player.dvs`）、确认弹窗、招募演出和结果页均正常。
- 交换所：列表可读，实际兑换成功，服务端按表扣素材并发奖，剩余次数更新。
- 装备强化：按 `master_equipment_exps` 的累计经验表重算等级；实点强化后
  `player_equipments.experience`、等级、素材库存与金币均按预览变化。随后绿色经验素材等测试库存已补回。
- 好感度 / 送礼：服务端按礼物 `master_items.param` 加好感并封顶 100，按 `param2` 兼容旧数据。
  在模拟器以好感 60 的角色打开橙色礼盒并点 MAX → 确认：界面与数据库均变为 100（封顶生效），
  橙色礼盒由 99 扣为 98，其它礼盒数量不变。截图 `dist/continue-85-gift-orange-result.png`。
- 关卡：主页活动横幅进入「任務」地图 →「安珀敦城」→ MB-11「別離開我啊，我的龍 3」→ 出擊 →
  編組（test 队）→ 出擊；实际进入战斗画面（Life 3、Enemy 000/033、Cost 23）。未部署角色
  导致失败，结算页显示 LOSE、MB-11、退還精力 24。这验证了关卡下发、进入战斗与失败结算；
  模拟器里手操胜利、三星、掉落与新任务解锁仍未验证（服务端结算逻辑有契约测试覆盖）。
- 自建本地 CA 后重建脚本重启服务与客户端，客户端自动登录并再次到达主页，logcat 无证书/网络异常。
- 契约测试：`C:\Python315\python.exe server\tests\test_contract.py` 为 141/143。两项失败为
  `wgacha banners resolve in catalog` 与 `equipment_gacha list ships x1+x10 per housing`；
  已存基线同样失败，仓库缺少 `docs/catalog-keys.txt`，与本地服务改动无关。两份 `app.py` 均通过 `py_compile`。
- 未在模拟器逐项验证：手操战斗胜利/三星/掉落/解锁、装备突破与技能强化、好感阈值 CG 解锁的独立实测
  （后者的服务端分支由契约测试覆盖）。UI 实测已消耗测试号的票券、钻石、部分礼盒、强化素材与金币，
  `server-runtime\data\ae.db` 为实测后的状态。

## 组成

| 组件 | 位置（归档根目录 = `F:\Anados Private`） | 说明 |
|---|---|---|
| 私服 | `server-runtime\app.py` + `data\ae.db` | 仓库 `server/app.py` 的运行副本；静态数据 `master-bundle.json`、`gacha_up.json`、`bundle-sizes.json` |
| 资源 | `cdn\bundles\` | 14,230 个官方 Addressables bundle，`AE_BUNDLE_DIR` 指向这里 |
| catalog | `cdn\catalog_2.9.4.bin` / `.hash` | 与上述 bundle 同代；运行副本在 `server-runtime` 内 |
| 构建脚本 | `tools\build_local_apk.py` | 基于 `releases\v1.6-direct` 原改包，换入归档 catalog 并重定地址，输出未签名 APK |
| 签名 | `tools\android-sign\ae-local.keystore`、`android-15\lib\apksigner.jar` | 本地测试签名；JDK 使用 `tools\android-sign\jre17\...` |
| 首次初始化 | `server-runtime\ops\make_test_account.py` | 对已有账号发全资源；不是空库建号脚本 |
| 启动器 | `tools\Start-LocalServer.ps1`、`Stop-LocalServer.ps1` | 证书、服务、MuMu root、CA 挂载、ADB reverse、启动客户端 |
| 本地 CA | `server-runtime\certs\ae-local\` | `ensure_local_tls.py` 生成/轮换，本地根 CA 10 年、叶证书约 13 个月 |
| 补丁清单 | `dist\local-patch-manifest.json` | 四个被替换条目的长度、SHA-256、地址与 catalog hash |
| 验证截图 | `dist\final-*.png`、`dist\local-ca-*.png`、`dist\run-*.png`、`dist\continue-*.png` | 登录、岁数门、主页、编组、抽卡、战斗、强化、兑换与送礼等 |

## 客户端改包

`build_local_apk.py` 从 `releases\v1.6-direct\AnotherEidos-private-test.apk` 出发，保留 `libil2cpp.so`
与其余资源，仅替换四个 ZIP 条目（共 919 项，保留原压缩方式与属性）：

1. `assets/bin/Data/20c84405fdec08e4ab96bdf2671d41f9`：Unity `BuildConfiguration`（488 字节），
   两个 API 基址改为 `http://aaaa.local.gd:2088/`，`launcherUrl` 改为 `http://lnch.local.gd:2088/`
   （必须与 API 不同主机，否则首页 HUD 不刷新），四个 GM 地址为 `http://aaaa.local.gd:2088/gm`。
2. `assets/aa/settings.json`：Addressables 远端 catalog 地址改为
   `http://aaaa.local.gd:2088/addressable/catalog_2.9.4.hash`。
3. `assets/aa/catalog.bin`：换入与归档 bundle 匹配的 `cdn\catalog_2.9.4.bin`，并把
   `api-cf.anothereidos-r.net` 等长替换为 `x.localhost.direct:2089/c`（bundle 走 HTTPS）。
4. `assets/aa/catalog.hash`：对改后 catalog 重新计算 Unity `SpookyHash128(seed=0)`，小端十六进制，
   内容为 `ae60680b0163c63e15c7472abe519028`。

完成后用 zipalign（4 字节页对齐）与 apksigner（v1 关闭，v2/v3 开启）签名，产物
`dist\AnotherEidos-local.apk`，大小 180,429,999 字节，SHA-256
`066647b2384643a9bd5f23678a5b4b5ac91c07d5ac62080ecbe184a9210ac2ae`，签名证书 SHA-256
`36d6fb6ffb93d763979d24a67f45cfc3076a0ae016c265b2b6a5f70f39fea689`。
它覆盖安装到既有 `com.fancx.anadosr`（与归档 v1.6 同签名），也可在卸载旧包后全新安装。

地址分三段：API、GM 与 catalog 走模拟器 loopback 的 HTTP `aaaa.local.gd:2088`；登录启动地址用
HTTP `lnch.local.gd:2088`；bundle 主机走 HTTPS `x.localhost.direct:2089`，因此仍需让客户端信任本地 HTTPS 证书。

## 本地 HTTPS 与 Android 信任

旧方案借用 `localhost.direct` 公网证书，证书将于 2026-12-25 过期，不可作为长期归档。现在由
`tools\ensure_local_tls.py` 生成独立根 CA 与叶证书：

- 根 CA：`CN=Anados Private Local Root CA`，RSA 3072，有效期约 10 年；仅放在本机归档，不提交到仓库。
- 叶证书：CN `*.localhost.direct`，SAN 含 `*.localhost.direct`、`localhost.direct`、`x.localhost.direct`、
  `aaaa.local.gd`、`127.0.0.1`，RSA 2048，约 397 天；`server.crt` 为叶证书 + 根证书链。
- 生成器用 `cryptography` 库（主）与 `C:\Program Files\Git\usr\bin\openssl.exe`（校验/备用）检查
  签发链、到期日与 SAN，根 CA 余寿不足 365 天或叶证书余寿不足 30 天会重建。

MuMu 的 `/system` 是只读分区，不能直接写入。启动器用 `adb root`（MuMu 允许 adbd 以 root 运行），
把根 CA 复制到 `/data/local/tmp/ae-cacerts/`，文件名按 Android 系统证书规则取主题哈希
`<hash>.0`，再 `mount --bind` 覆盖 `/system/etc/security/cacerts`。此挂载只对本次开机有效，重开
模拟器后需重新运行启动器；启动器会先探测是否已存在。

## 日常使用

先在 MuMu 中启动实例 1 并确认客户端已安装，然后在 PowerShell 中执行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "F:\Anados Private\tools\Start-LocalServer.ps1"
```

启动器依次完成：校验运行目录中的 catalog/hash → 检查/轮换证书 → 若 2088 未监听则启动 `app.py`
（设置 `AE_PORT=2088`、`AE_TLS_PORT=2089`、`AE_TLS_CERT`、`AE_TLS_KEY`、`AE_BUNDLE_DIR`）→
读取 `MuMuManager info -v 1` 获取 ADB 地址 → `adb root` → 重建被清掉的 2088/2089 反向隧道 →
安装本地 CA → 用系统 `curl`（不加 `-k`）校验 HTTPS → 启动 `com.fancx.anadosr`。

常用参数：

```powershell
# 重启本地 Python 服务（会先核对 PID/命令行，只停止 app.py）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "F:\Anados Private\tools\Start-LocalServer.ps1" -Restart
# 只保证服务端在线，不动模拟器/客户端
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "F:\Anados Private\tools\Start-LocalServer.ps1" -NoEmulator -NoApp
# 停止本地服务并关闭游戏进程（MuMu 保持运行）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "F:\Anados Private\tools\Stop-LocalServer.ps1" -StopApp
```

服务日志：`server-runtime\server.out.log` 与 `server.err.log`。停止脚本只结束命令行匹配
`app.py` 且可执行文件为 Python 的进程，端口被其他程序占用时会发出警告而不杀。

## 冷启动与登录

清数据后首次进入需要从本地 bundle 源校验并拉取资源到模拟器存储，实际耗时随磁盘而变。
登录步骤：标题页点击开始 → 输入 `test@b.com` → 输入密码 `abcd123456` 后点输入法“确定”收起键盘
（不要用返回键，会清空密码字段）→ 生日年份列表向下滚到 1986 并点选 → 登录。账号已存在时
`adb install -r` 覆盖安装或 `pm clear` 后第一次会下载资源。

## 排除故障

| 现象 | 检查 |
|---|---|
| HTTPS 自检失败/证书不受信 | 重新运行启动器让 CA 挂载；确认 `meta.json` 中主题哈希与模拟器内文件一致；`adb reverse` 在 `adb root` 后是否仍在 |
| 卡标题或提示网络错误 | `adb -s 127.0.0.1:16416 reverse --list` 应有 2088/2089；`netstat` 查本机监听；看服务日志与 logcat 的 `SSLHandshakeException` / `CertPathValidatorException` |
| 卡资源/黑屏 | 看 `server.err.log` 是否缺 bundle；核对 `cdn\bundles` 文件数与 `remote-bundles-manifest.json`（应 14,230 项、校验通过） |
| 登录失败 | 密码区分大小写；数据库默认账号为 `test@b.com`、uuid `ukm0oOdf`；年份必须 ≤ 2008 |
| 页面停在 Lv1/0 金币或余额不刷新 | 确认安装的是本次 180,429,999 字节的包；`BuildConfiguration` 的 `launcherUrl` 必须是 `lnch.local.gd`，API 为 `aaaa.local.gd`，两者不能同址 |

## 边界

这是留在 `F:\Anados Private` 的保全与本地测试方案：不要把私钥、keystore 或 root CA 提交到
公开仓库，不把本地服务对公网开放。本页不包含任何签名口令。
