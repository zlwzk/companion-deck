# CompanionDeck v0.7.0 优化方案（审计 + 实施清单）

> 状态：待确认后实施。本文基于对当前 `main`（v0.6.0）全量代码审计得出。

## 一、现状结论

CompanionDeck 是一个 FastAPI + WebSocket 的局域网伴侣操控台：手机浏览器/PWA 控制 PC 上的 Soundpad（原生管道）、系统媒体键、自定义热键方案三类适配器，支持 PTT 自动按键、分类树、随机播放、进度跳转、扫码连接、托盘驻留、开机自启、USB/热点/局域网多通道直连。

代码骨架清晰、适配器框架完整、测试覆盖主要 API。本次优化聚焦：**修阻断性 bug、补齐逻辑与体验缺口、重排 Web 页面、补齐打包与发版链路**。

## 二、审计发现的问题

### A. 阻断 / 打包链路（必修）

| # | 问题 | 位置 | 影响 |
| --- | --- | --- | --- |
| A1 | `companion-deck.spec` 被 `.gitignore` 排除且仓库内缺失，`build.bat` 却调用它 | 根目录 / build.bat | 干净克隆后无法打包 exe |
| A2 | 开机自启命令行拼接了 `--config` 参数，但 `cli.py` 未定义该参数；`--cwd` 解析后从未使用 | `autostart.py` / `cli.py` | 打包/开发态启用自启后命令行报错 |
| A3 | PyInstaller 打包需显式带上 `web/`、`assets/` 数据目录，否则 exe 启动后页面 404 | 待重建 spec | 打包产物缺静态资源 |

### B. 后端逻辑

| # | 问题 | 位置 | 处理方案 |
| --- | --- | --- | --- |
| B1 | `ServerApp._activate_initial` 直接读 `registry._adapters` 私有字典 | `server.py` / `registry.py` | 注册表补 `get(name)` / `names()` 公共方法，去掉私有访问 |
| B2 | PTT `before_play()` 在持锁状态下 `time.sleep(lead_ms/tap_ms)`，既阻塞锁又占用请求线程 | `ptt.py` | 锁内只做状态判断与按键 down，sleep 移出锁；tap 短按改为独立线程或非阻塞延时 |
| B3 | Soundpad 分类树的**嵌套子分类声音**未进入声音按钮构建（只取顶层 `cat.sounds`） | `adapters/soundpad.py` | 递归展开 subcategories，补全分类内位置与索引 |
| B4 | `_state()` 每 1.5s 推送都对适配器做一轮 `available/get_playback/get_volume/get_sounds/get_categories`，REST 轮询叠加时管道调用偏密 | `server.py` | 适配器状态做短 TTL 缓存（复用现有 5s 列表缓存思路），降低管道压力 |
| B5 | `api_sound_play` 仅在 `get_sounds()` 里按 id 查找；Tracks 列表点击传的是索引字符串，两条路径不一致 | `server.py` / `app.js` | 统一播放解析：id → SoundButton → 回退按索引/Track 匹配 |
| B6 | `api_profile` 持久化路径写死 `adapters.profile`，与适配器解耦性差 | `server.py` | 改为由适配器自行回写配置，或按适配器名取配置段 |
| B7 | `config.ui` 里的显示偏好字段前端完全未消费 | `config.py` / `app.js` | 前端读取可用偏好（二维码按钮/随机按钮显隐），或从配置中清理 |
| B8 | 适配器离线 / 动作失败时前端只改状态点，无可见提示 | `server.py` / `app.js` | 后端返回结构化错误；前端统一 toast 提示 |

### C. 前端页面与体验

| # | 问题 | 位置 | 处理方案 |
| --- | --- | --- | --- |
| C1 | 网页弹窗生成的二维码 URL **未带 token**，扫码后仍要手动输口令（终端二维码带了，Web 端漏了） | `app.js openQr` | 二维码地址拼接当前 token |
| C2 | 操作失败无可见反馈（`showError` 只改状态点 + 打 console） | `app.js` | 新增轻量 toast（顶部浮层，自动消失），动作失败/离线都走它 |
| C3 | Soundpad 同时声明 `tracks/sounds/categories`，导致「声音面板」网格与「声音列表」卡片重复展示 | `index.html` / `app.js` | 按能力去重：分类网格为主，扁平列表仅在无分类能力时出现 |
| C4 | 声音网格内没有搜索框，大分类下找声音困难 | `app.js` / `index.html` | 声音卡片顶部加当前分类内实时过滤输入框 |
| C5 | 嵌套子分类在 Tab 中不可见 | `app.js` | 分类条平铺可见一级，子分类以缩进/二级标签呈现（跟随 B3） |
| C6 | PWA manifest 仅 SVG 图标，缺 192/512 PNG，部分手机安装后无图标 | `manifest.json` / `assets` | 生成 PNG 图标并在 manifest 声明 |
| C7 | 进度条在不支持 seek 的适配器上仍可点击拖动 | `app.js` | 按能力隐藏/禁用进度条拖拽 |
| C8 | 分类切换后前端 `activeCatIdx` 与服务端选中分类可能漂移；`current_category()` 恒 None | `soundpad.py` / `app.js` | 维护本地选中态并在切换后回读服务端状态，刷新后以服务端为准 |
| C9 | 页面布局偏长，卡片堆叠；大按钮/间距/层级可再打磨 | `style.css` | 重排：控制对象 + 正在播放合并为顶部主卡片，传输/音量收窄，声音面板优先占满；暗色风格保持，修正 AI 默认配色套路 |
| C10 | WS 轻量合并时不更新 sounds/categories 全量，切适配器后偶发旧列表 | `app.js connectWs` | 适配器/版本变化时触发全量 refresh，其余字段走增量 |

### D. 功能补齐（建议纳入本次）

1. **声音面板搜索**：当前分类内实时过滤（C4）。
2. **错误/离线提示 toast**：动作失败、目标离线、口令错误都有可见反馈（C2/B8）。
3. **二维码带口令**：扫码即连，免输 token（C1）。
4. **分类嵌套展开**：子分类声音可点播（B3/C5）。
5. **声音列表刷新入口**：面板加手动刷新按钮，应对 Soundpad 列表变更。
6. **设置页补充信息**：展示当前访问地址、端口、口令（只读），方便手机扫码/手动输入。
7. **进度跳转能力门控**：不支持 seek 时进度条不可拖（C7）。
8. **配置偏好生效**：`ui.show_qr_button` / `show_random_button` 等开关真正作用于前端（B7）。

### E. 暂不纳入（Roadmap 保留）

- SMTC 系统媒体会话读取（需 winsdk 第三方依赖，与零依赖理念冲突，后续单独评估）。
- OBS / Spotify / VLC 等开箱适配器（属路径 3 扩展，本次不新增）。
- 多设备会话协同（现有 WS 已支持多连接，状态同源推送）。

## 三、实施计划

1. **后端修复**：B1–B8，补注册表公共方法、PTT 锁内去 sleep、嵌套分类展开、状态短缓存、播放解析统一、配置回写解耦、结构化错误。
2. **前端重做**：C1–C10，toast 体系、搜索框、能力门控、布局重排、图标与 manifest、WS 增量/全量策略。
3. **测试补齐**：为修复点补 pytest（嵌套分类、播放解析、自启命令行参数、token 二维码 URL），现有测试保持通过。
4. **打包链路**：重建 `companion-deck.spec`（含 web/assets 数据、单文件、控制台），修 `cli.py --config/--cwd` 与自启命令行；`build.bat` 对齐。
5. **版本与发版**：`__version__` 升至 `0.7.0`，更新 README 公告与变更说明；本地 PyInstaller 构建 exe → GitHub REST API 创建 Release（tag `v0.7.0`）并上传 `CompanionDeck.exe` 附件；现有 Gitee 镜像 workflow 自动同步。
6. **桌面快捷方式**：在桌面生成指向本次构建 exe 的 `CompanionDeck.exe` 快捷方式供测试。

## 四、验收标准

- `pytest` 全绿；本地 exe 双击启动，Web 面板各卡片按适配器能力正确显隐；扫码（Web 弹窗二维码）免口令直连；嵌套分类可点播；搜索/随机/进度/音量/PTT 测试按钮工作正常。
- GitHub Release `v0.7.0` 已发布并附 exe；桌面快捷方式可直接启动测试实例。
