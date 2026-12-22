# Windows / MuMu 本地离线运行手册

本页记录 2026-12-23 在本机完成的本地私服联调结果：不经过作者服务器与公网 CDN，
由 Windows 上的 `server/app.py`、本地 `cdn/bundles` 和一份重新改包的 APK 组成闭环。
本页只适用于本机归档 `F:\Anados Private`，不修改上游的部署说明。

## 已验证结果

- 环境：Windows + MuMu 模拟器实例 1（Android 12），ADB `127.0.0.1:16416`，Unity 6 / IL2CPP 客户端。
- 客户端包名 `com.fancx.anadosr`，安装包 `dist/AnotherEidos-local.apk`（SHA-256 `feedd6e9…f703fd2ec`）。
- 服务端：Python 启动 `server-runtime/app.py`，HTTP 2088 + HTTPS 2089，SQLite 位于 `server-runtime/data/ae.db`。
- 测试账号 `test@b.com` / `abcd123456`（年满 18 岁，生日年份选 1986）。
- 已实测：清数据冷启动 → 标题 → 登录 → 下载/读取本地 catalog 与 bundle → 主页 → 编组界面显示
  五名 Lv1 角色。测试账号在数据库中为 Lv100、全资源；客户端首页 HUD 显示 Lv1/金币 0 属已知
  界面显示差异（服务端接口与数据库数据正常），不影响进入内容。
- 抽卡：主页「挖角」→「高級挖角」→「票券挖角1次」→ 确认弹窗 → 招募演出 → 结果页显示
  角色「馬古利特」。随后返回主页正常，验证了抽卡请求、结果下发与角色展示链路。
- 关卡：主页活动横幅进入「任務」地图 →「安珀敦城」→ MB-11「別離開我啊，我的龍 3」→ 出擊 →
  編組（test 队）→ 出擊；实际进入战斗画面（Life 3、Enemy 000/033、Cost 23）。未部署角色
  导致失败，结算页显示 LOSE、MB-11、退還精力 24。这验证了战斗关卡下发与失败结算链路；
  胜利、三星、掉落与新任务解锁未验证。
- 自建本地 CA 后重建脚本重启服务与客户端，客户端自动登录并再次到达主页，logcat 无证书/网络异常。
- 未逐项验证：抽卡十连/钻石抽、交换所、送礼、装备强化。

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
| 验证截图 | `dist\final-*.png`、`dist\local-ca-*.png`、`dist\run-gacha-*.png`、`dist\run-quest-*.png` | 登录、岁数门、主页、编组、抽卡与战斗等 |

## 客户端改包

`build_local_apk.py` 从 `releases\v1.6-direct\AnotherEidos-private-test.apk` 出发，保留 `libil2cpp.so`
与其余资源，仅替换四个 ZIP 条目（共 919 项，保留原压缩方式与属性）：

1. `assets/bin/Data/20c84405fdec08e4ab96bdf2671d41f9`：Unity `BuildConfiguration`（488 字节），
   登录/API 基址改为 `http://aaaa.local.gd:2088/`，GM 地址为 `http://aaaa.local.gd:2088/gm`。
2. `assets/aa/settings.json`：Addressables 远端 catalog 地址改为
   `http://aaaa.local.gd:2088/addressable/catalog_2.9.4.hash`。
3. `assets/aa/catalog.bin`：换入与归档 bundle 匹配的 `cdn\catalog_2.9.4.bin`，并把
   `api-cf.anothereidos-r.net` 等长替换为 `x.localhost.direct:2089/c`（bundle 走 HTTPS）。
4. `assets/aa/catalog.hash`：对改后 catalog 重新计算 Unity `SpookyHash128(seed=0)`，小端十六进制，
   内容为 `ae60680b0163c63e15c7472abe519028`。

完成后用 zipalign（4 字节页对齐）与 apksigner（v1 关闭，v2/v3 开启）签名，产物
`dist\AnotherEidos-local.apk`，大小 180,520,310 字节，签名证书 SHA-256
`36d6fb6ffb93d763979d24a67f45cfc3076a0ae016c265b2b6a5f70f39fea689`。
它覆盖安装到既有 `com.fancx.anadosr`（与归档 v1.6 同签名），也可在卸载旧包后全新安装。

地址分两段：API 与 catalog 走模拟器 loopback 的 HTTP `aaaa.local.gd:2088`；bundle 主机走
HTTPS `x.localhost.direct:2089`，因此仍需让客户端信任本地 HTTPS 证书。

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
| 页面 Lv1/0 金币 | 客户端 HUD 显示与数据库不一致的已知现象；数据库等级 100、dollars 9,999,999、dvs 9,999,999 |

## 边界

这是留在 `F:\Anados Private` 的保全与本地测试方案：不要把私钥、keystore 或 root CA 提交到
公开仓库，不把本地服务对公网开放。本页不包含任何签名口令。
