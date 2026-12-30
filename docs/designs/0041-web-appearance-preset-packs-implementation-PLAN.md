# 0041：Web 外观预设包与资源数据化实施手册

> 长期 UI 规范与新增功能验收以 [Web UI 设计与交互契约](../architecture/web-ui-contract.md) 为准；本篇保留为阶段实施计划。

- 状态：**待实施**（本文只确定设计与验收标准，不代表代码已经落地）。
- 日期：2026-12-29
- 代码基线：d91f366001eb072ee83d59e9bf6787c1bff9dbb0；[GitHub CI](https://github.com/MGter/xStreamGent/actions/runs/52478921209) 五项全绿，Linux 2824 passed、Windows 281 passed、真实 Chromium 8 passed。
- 关联：[0040 W2 Web 可靠性实施手册](0040-web-reliability-implementation-PLAN.md) §9 CSS/体验；本专项只做有明确维护收益的外观资源归属收敛，不代替其余 W2 浏览器竞态回归，也不引入新的前端框架。

## 1. 目标与原则

用户应能够做到：
1. 新建皮肤：复制 JSON 或一个目录，修改名称、颜色和外观参数，即可在皮肤菜单选择，不修改 app.js、不编译前端。
2. 新增头像：把图片放在指定的用户头像组目录、补 manifest（或在界面生成），自动出现在对应分组；无需在 avatars.js 注册。
3. 多套皮肤、多个头像组同时存在，资源包能独立导入、导出、删除；用户选择的皮肤与头像相互独立，不由角色名或皮肤 ID 写死。
4. P5R 这样有统一视觉语言的特殊皮肤迁成一个可选择的数据包，复用受控漫画风格 variant；原样式、交互、无构建分发方式保持。
5. 内置资源与用户自定义资源分开存放，更新应用不覆盖用户资源；缺失、损坏、删除、旧版本和跨平台文件名都有明确行为。

**不是插件平台。** 皮肤、头像是静态可配置的数据与图片，而不是可以执行程序、修改应用业务 DOM、拓展权限的脚本。普通主题可以仅用参数定义；特殊布局和动画是应用本身提供的有限受控表现变体。新增普通皮肤、复用已有变体、增删头像组时不碰生产 JS；真正新增一种全新布局表现才是应用代码功能变更。

## 2. 基线实勘

源码路径相对于 src/xsgent/web/，行号会变化，以函数名和 selector 为准。

| 位置 | 当前事实 | 问题与迁移目标 |
|---|---|---|
| static/js/app.js（SKINS、SKIN_BY_ID、LEGACY_SKIN_MAP、setSkin/setTheme/openSkinMenu） | 7 套，nebula、aurora、dusk、jade、amethyst、p5r、prism；名称、简介、明暗、色卡硬编码。浏览器 store 持久化 skin/theme/skin-dark/skin-light | 资源目录是目录项唯一真源；选择逻辑收口到 skin 状态模块，保留四个旧键 |
| static/app.css 顶部 + P5R 后段 | 暗色默认及各皮肤变量，浅色 data-theme 规则；P5R 约从 4656 行起还覆盖漫画气泡、建议卡、背景等，大量 ID selector 跨组件 | 保留基础布局/安全交互，皮肤数据与受控表现变体独立，仅迁移明确相关规则；不能将 P5R 当单纯颜色替换 |
| static/js/chat.js（建议卡）、audit.js（renderChoiceRadarSvg/renderChoices）、app.js（choice_recorded） | 直接比较 dataset.skin 是否为 p5r，改变文案和 SVG 视觉 | 用统一 variant/受信任展示参数，业务逻辑保持不变；不让每套新皮肤增添 if/switch |
| static/js/terminal.js:setTheme、inspector.js:setTerminalTheme | 根据 data-theme 和 CSS 变量映射 xterm 已有主题 | 保留并在外观原子切换后刷新；不用再建终端皮肤系统 |
| static/js/avatars.js（defaults/presetGroups/cropToSquareDataUrl/openAvatarDialog） | 内置组名、图片名、路径写死；点击预设先 canvas 裁剪到 256×256，再 avatar.set | 组目录与 manifest 自动发现；保留裁剪和保存已选头像路径 |
| static/avatars/{p5r,ai-girls,ai-girls-q,plush,github} | 5 目录、32 张（6、9、9、2、6），部分内置为 SVG | 保留组织与图片，不再重复列一份 JS 名录；导出普通位图 |
| src/xsgent/persona.py:avatars_dir/avatar_file/save_avatar/delete_avatar | XSGENT_HOME/avatars 下 user/agent 两角色及其扩展名，2 MiB 检查和原子写入 | 当前头像是独立已选图片，不是预设库存；删除预设组不能清除已经选择的头像。继续复用现有 API |
| web/ops/settings.py:handle_avatar_set/clear、web/routes/files.py:avatar、web/ops/sessions.py:handle_hello | avatar.set/clear 广播；带版本 URL 的鉴权读取；hello 提供头像与 assetVersion | 新增资源目录 API 独立于头像当前值；不修改 identity.json、名字、SOUL.md/USER.md 或 Agent 能力 |
| web/server.py:create_app、_same_origin、_IPAccessControl、_SecurityHeaders | 统一认证、同源、IP 策略、CSP；/static 为内置静态资源目录 | 用户包不挂载为任意静态目录；受鉴权的专用只读资源路由；导入删除受现有同源/认证约束 |
| handle_hello | assetVersion 仅扫描根层 CSS、index.html、js/*.js | 若拆分嵌套内置资产需覆盖版本变化；用户 catalogRevision 独立，导入无需整页刷新 |

现时已支持自定义当前头像和皮肤切换，但并没有目录发现、皮肤导入导出或预设包生命周期。用户目前直接复制图片到目录不会自动出现在菜单；P5R 不能只靠更换 JSON 还原。上述目标是改进这些边界，不应误报已实现。

## 3. 最小目标结构

仓库内置资源（随 wheel/desktop 打包，只读）：

    src/xsgent/web/static/
      index.html
      app.css
      js/
        skin_state.js          # 纯逻辑：选择、默认映射、校验 UI projection
        appearance.js          # 管理 catalog、DOM 应用及事件，唯一全局外观投影
        avatars.js             # 当前头像与选择对话框，去掉 presetGroups 常量
      skins/
        nebula/manifest.json
        aurora/manifest.json
        dusk/manifest.json
        jade/manifest.json
        amethyst/manifest.json
        prism/manifest.json
        p5r/manifest.json
        variants/comic.css     # 仅随代码发布的受控表现变体，不接收用户上传 CSS
      avatars/
        p5r/manifest.json       # 保留现有文件夹
        p5r/joker-mask.png
        ai-girls/manifest.json
        ai-girls-q/manifest.json
        plush/manifest.json
        plush/nuonuo.png
        plush/phoebe.png
        github/manifest.json
        ...
    src/xsgent/web/
      presets.py               # 格式、加载、扫描、校验、导出、写事务
      routes/presets.py        # 数据及图片 HTTP endpoints
    tests/
      test_web_presets.py
      js/skin_state.test.mjs
      test_web_e2e_playwright.py

用户本地数据（实际根目录始终使用 xsgent_home()，默认 ~/.xsgent，不拼写用户具体绝对路径）：

    XSGENT_HOME/
      presets/
        skins/
          my-dark/
            manifest.json
        avatars/
          my-favorites/
            manifest.json
            cat.png
            fox.webp
        .staging/              # 导入中不可发现
        .trash/                # 删除或中断清理中不可发现
        .presets.lock          # 仅资源管理事务用
      avatars/
        user.png               # 当前选用的实际图像，沿用旧格式/路径
        agent.png
      identity.json
      SOUL.md
      USER.md

skins 与 avatars 是不同 kind，可同名 id；一个包只有一种 kind。默认主题与默认头像继续内置，只读保护。内置目录不从用户根加载，也不允许用户覆盖其中的包。用户导入的包全部存在独立 xsgent_home，升级不覆盖。初版无第三方商店、远程依赖、包运行生命周期、复杂继承图或插件注册中心。服务器资源目录共享，但每个浏览器皮肤选择仍是本地设置，用户/助手当前头像仍按既有全局角色语义广播。

## 4. Manifest v1（唯一真源）

### 4.1 共通字段

| 字段 | 要求 |
|---|---|
| schemaVersion | 整数 1；未知版本拒绝，避免静默误读 |
| kind | skin 或 avatars |
| id | 字符串，^[a-z0-9][a-z0-9_-]{0,47}$；目录名须完全相等。保留内置 ID 及 legacy aliases，不做 locale/case 自动替换 |
| name | 1–64 Unicode 字符，UTF-8；纯文本，无控制符 |
| description | 可选，0–256 字符，纯文本 |
| version | 可选，语义版本字符串（仅显示，不自带升级机制） |
| author/license | 可选的纯文本元数据，用户自己声明，不擅自将第三方资源视为授权 |
| order | 可选非负整数，默认 1000；组排序 order→id，图片排序保持 manifest 数组 |
| unknown keys | v1 明确声明的字段之外拒绝导入并给出可读提示，不静默让未知字段进入渲染 |

服务器返回 catalog 对象时另外附 origin（builtin/user）、revision 和受控的 assetUrl；这些不是可导入 manifest 中的可信字段。不能让上传方声明 builtin 或 privileged。v1 清理路径分隔符、Windows 设备名（CON/PRN/AUX/NUL/COM1–9/LPT1–9 等）、尾点/尾空格、大小写折叠冲突。ID 不需要支持任意 Unicode；UI 名称允许中文。

### 4.2 普通皮肤：纯 JSON 示例

    {
      "schemaVersion": 1,
      "kind": "skin",
      "id": "my-dark",
      "name": "我的深色主题",
      "description": "深色、青色强调、圆角",
      "mode": "dark",
      "variant": "standard",
      "order": 100,
      "swatches": ["#101114", "#22d3ee", "#a78bfa"],
      "tokens": {
        "bg": "#101114",
        "surface": "#181921",
        "fg": "#e7e8ed",
        "primary": "#22d3ee",
        "on-primary": "#081014",
        "radius": 8
      }
    }

mode 必填 dark/light；variant 为受控枚举 standard/comic（第一期仅两种，comic 从现有 P5R 落地），默认 standard；swatches 可选 1–6 个六位 hex，未填时从背景、主色、强调色派生。tokens 使用扁平、已知键；只对对应 CSS 变量映射，具体配置缺省值由应用提供的基底决定，不允许任意皮肤继承皮肤或引用文件。深/浅基础分别是内置 nebula/prism 的稳定 tokens；comic 再叠加应用自有变体缺省。普通皮肤完全允许只覆盖少量值。导出 manifest 可写出当前有效可配置 token，回导入得到相同视觉语义；基础版本差异明确由 schemaVersion/兼容说明承担。

### 4.3 tokens 验证与映射

初版用户可配置字段以最常修改的现有 CSS 变量为边界，开发者在 presets.py 维护一个明确的 allowlist（也可由该表生成前端类型或在编译时按契约测试）。命名不含 '--'，应用内部明确映射为 --name。

| 类别 | 可配置键举例 | 数据类型 / 安全范围 |
|---|---|---|
| 基础色 | bg/sidebar/surface/card-inner/boost/raised/inset | #RRGGBB，必要时部分背景声明可用结构化 RGBA，不能是任意 CSS 表达式 |
| 前景与导航 | fg/dim/primary/on-primary/accent/blue/purple/avatar-bg-user/bubble-assistant-bg/bubble-user-bg/bubble-user-fg | 同上；检查实际组合的正文和主要按钮对比度；默认文字/安全状态可独立保持内置 |
| 边框/阴影 | line/line-soft、shadow/bubble-shadow | 用受限结构，例如 color+alpha+offset+blur，或 v1 暂用基底；不要开放任意字符串 shadow |
| 圆角 | radius-xs/radius/radius-md/radius-card/radius-lg | 数值 px，0–24；代码格式化为 px |
| 氛围 | ambience（独立具名结构，可用 none/soft 及 1–3 个 hex、有限透明度） | 由受控 renderer 生成固定形状 gradient；v1 如不能等价保留内置细节可先保留内置氛围变体 |
| 安全状态 | red/green/yellow、权限提示、焦点、disabled、审计状态、z-index/控制尺寸 | 不对用户开放语义变更；已有内置主题值保留，固定高可读的安全语义显示，不仅依赖颜色 |
| 终端 | 读取现有 fg/inset/primary 等 | 沿用 terminal.js 的映射；不开放任意 xterm options |

具体实现先抽取七套现有生效 token 清单，区分基础/可编辑/仅内置。复杂内置 gradient、font stack、animation 等可以保留在可信 CSS 变体或基础 CSS 中，不能为了 JSON 化损失现有外观。用户字段不接受 url、var、calc、@import、selector、HTML、JS、外链、任意 CSS 文本。限定数值范围、拒绝 NaN/Infinity/隐式类型转换。仅 hex 的字段严格解析 hex，不使用宽泛正则验证 CSS。需要半透明时使用 {rgb:[0..255], alpha:0..1}，由应用生成 rgba。未知 token 拒绝，不能原样插到 CSS/style 属性。正文、按钮、批准/拒绝的颜色/可见性和键盘焦点保留工程护栏；有问题退回安全默认或拒绝导入，不因 UI 皮肤造成审批误触。

## 5. 特殊风格：P5R → comic 变体

P5R 不等同七套颜色之一。迁移要表达现有实际设计，不是将全部 CSS 字符串塞进 manifest。保留其 red/black、斜切、动态建议卡、星盘审计和文案。

    {
      "schemaVersion": 1,
      "kind": "skin",
      "id": "p5r",
      "name": "P5R 怪盗团",
      "mode": "dark",
      "variant": "comic",
      "tokens": {
        "bg": "#08080a",
        "surface": "#111114",
        "fg": "#fafafa",
        "primary": "#e60012",
        "accent": "#ffd60a"
      }
    }

示例为简写，迁移时须保留所有原 p5r 规则和实际生效基底，不能以示例取代原设计。

1. 所有 data-skin="p5r" 表现 selector 改为受控 data-variant="comic"；基础交互 selector 或业务状态不归变体。变量表达固定红色等，新增有限的内置 comic 缺省参数（例如 comic-ink、comic-paper、comic-accent），用已有计算结果对照。
2. 将该 variant 的可信 CSS 连续块提到 variants/comic.css，按原 cascade 顺序载入（必须处理 P5R 块之后还有通用规则的覆盖关系）；保留 vendor/xterm、app.css、session_tree.css 的加载关系，必要时先分连续 suffix 再减法。禁止用户上传 / 执行该 CSS；也不允许运行 manifest 指定的文件 path、JS 或外部 style。
3. app.js choice_recorded、chat.js suggestions、audit.js 雷达图/选择审计中移除直接皮肤 ID 判断。通过唯一的 appearance projection 或受控的文案/图表 variant 函数选已有 renderer（standard/comic）。颜色/文案从应用静态 mapping 或受限 tokens；业务方向、数据量、审批及反馈 payload 完全不变。同一个 comic renderer 可被多个新配色复用，不承诺支持任意自定义 DOM 布局。
4. 组件监听现有 xsgent:skin-change，兼容 detail.skin，增加 mode/variant；终端主题、建议卡、审计图刷新。外观事件不发布 Hub 状态、不更改 Session、不触发任务或弹出权限请求。
5. 减少动态效果 prefers-reduced-motion 必须继续生效；控制可见、焦点顺序、遮罩/层级和所有权限交互不能被任何 variant 或用户参数隐藏。保留 P5R 名称、旧 ID、默认色卡，现有用户无需重新选择。

## 6. 头像组：目录发现

    {
      "schemaVersion": 1,
      "kind": "avatars",
      "id": "plush",
      "name": "毛绒玩偶",
      "items": [
        {"id": "nuonuo", "label": "糯糯", "file": "nuonuo.png"},
        {"id": "phoebe", "label": "菲比啾比", "file": "phoebe.png"}
      ]
    }

items 1–128 项，id 同共通格式，在组内唯一；file 必须是单个 basename、规范小写 ASCII [a-z0-9_-] stem 加允许扩展名，不支持路径或 URL、无重复/大小写折叠冲突；label 1–64 字符。兼容初版已有文件名；保留项目默认的 GitHub 风格用户头像和 icon.svg 助手头像。

- 首批迁移五个现有目录，原图片与 label 保持，按现有 32 个条目对照，不在 JS 重写名字数组。图片顺序取 manifest，缺图/非法图视为明确包校验问题，其他组仍可用。
- 允许用户手工添加规范目录 + manifest；也提供简单的「从图片创建头像组」：用户选多张图片、输入组名，前端使用已有 processImageFile/裁剪生成安全尺寸 PNG/WebP、稳定 id 和 manifest 后走同一导入机制。无需编写 JSON 的使用路径。可提供纯图片目录生成 manifest 的小 helper（只在用户明确触发时生成，不静默写目录）；初版不要求 editor、复杂拖拽组管理。
- 选择预设仍经过 cropToSquareDataUrl 及 avatar.set(role, dataUrl)，按用户与助手分别持久化真实已选图片（当前 256×256 裁剪，服务端 2 MiB）。因此删除某组不应删除当前 user/agent 文件；恢复默认仍走 avatar.clear。
- 用户包只允许静态位图。PNG/JPEG/静态 WebP，单图 ≤2 MiB、宽高 1–2048、总像素 ≤4,194,304；服务器复用 sniff_image_media_type 和 probe_image_size，以真实文件类型匹配扩展名；拒绝 GIF、APNG/动画 WebP（能可靠识别静态格式时才允许）、SVG、HTML、字体和脚本。对无法解析或异常图片拒绝；可选 Pillow 解码如果引入须先单独评审依赖和资源限制，不能声称仅魔数/头部探测等于安全完整解码。浏览器选中前也校验 decode 成功。内置 SVG 是仓库审查过的静态资源，继续保留旧默认 URL；若导出 GitHub 组，实施迁移时为这 6 张可信 SVG 提供审核等价的静态 PNG 导出资产（只为兼容可导入位图格式，禁止上传任意 SVG），不把用户包 SVG 伪装成位图。

头像选择和角色设定必须独立：导入组不自动替换正在使用的头像，不包含身份姓名、人设、SOUL/USER.md、模型配置、token 或会话数据。

## 7. 资源发现及生命周期

### 7.1 目录扫描与校验

在 web/presets.py 用现有 Pydantic 或简单 dataclass + 严格校验实现两个内置根、两个用户根的直接子目录扫描。只扫描 kind 下一级目录及 manifest 引用的明确文件；不递归扫描 HOME、工作区或整个 static。使用 pathlib 跨平台，规范 id 后读取，检查目录/文件是否常规、拒绝 symlink/junction/reparse point、敏感设备和多硬链接（或通过有界复制形成独立受控文件），不能以 resolve 一次就断言不存在 TOCTOU。受信任内置目录也要由测试保证安全格式和完整性。手工新增目录的正常路径：复制→manifest 写完整→点击刷新 catalog 生效；不要求安装文件监听器。部分写入或者 manifest 解析失败只记该包诊断（限制内容和长度），其他包独立可用。不能用 user 包覆盖同 id 的内置包或 legacy alias。若基底 manifest 损坏，固定安全默认（现有 app.css 的 fallback）仍能打开登录及主界面；错误可诊断，而不是整个页面白屏。

catalog 是资源事实的投影，文件系统是唯一持久化事实；不再建立第二份 JSON 索引数据库。目录排序稳定；catalogRevision 使用规范 manifest 和实际已验证资源元数据/内容的确定性 hash，不能只对 max mtime（删除时不一定变）或用户传来的 version。可先在打开菜单、显式刷新、导入/删除后重扫；有上限例如内置+自定义按 kind 128 包，用户头像组总数量和存储预算受限制。IO 通过 asyncio.to_thread 或已有机制，不阻塞 Web event loop。若做 cache 按 revision+kind+完整 ID 绑定，失败无效化；不引入 file watcher 或长期轮询。用户管理目录面向同一信任级别的本机管理员；外部 Web 客户端不能将路径或只靠 URL 参数直接读任意文件。

### 7.2 导入格式与事务

v1 导入皮肤支持纯 JSON manifest；头像组用普通 ZIP（扩展名建议 .xsgent-preset.zip）。统一可移植 ZIP 格式：根层只有 manifest.json 与 manifest 引用的同级位图（skin ZIP 只有 manifest），不支持嵌套包、其他文件、隐藏文件、加密包、绝对路径、外链、ZIP symlink、重复 entry、Windows drive/UNC、二次解码/编码分隔符、控制字符、大小写折叠冲突。不使用 extractall；读 ZIP central directory 后逐项有界流式校验实际展开长度，再写受控 staging 目录。不能只信 ZIP 描述的 size；压缩比例异常或超过累计字节立即中止。

建议第一版门限：JSON 64 KiB，压缩请求 16 MiB，实际展开 24 MiB，每包 128 图片且每图 2 MiB，用户根总预设 256 MiB（不含正在使用的头像），每次导入限时，所有数值集中常量，错误明确。真实下载可采用普通 ZIP 不需要特殊二进制格式或 JS 压缩库，Python zipfile 已足够；导出用 server 生成规范 manifest 和受控资产。上传相同 ID 且已存在：返回 409，不自动覆盖；用户可改 ID，删除后重导入。v1 不做 replace/升级合并。内置同 ID 永远拒绝。

事务步骤：
1. HTTP 读 binary body 时按实际流计数限制，先保存在 XSGENT_HOME/presets/.staging 的随机临时目录；客户端中断/超限删除临时数据。
2. 解析并完整校验 manifest、所有资产类型/大小、命名、引用、权限与引用完整性；不得部分导入。安全检查失败不复制到正式目录。
3. 获取同一个本地、跨进程的 presets.lock（复用仓内实际跨平台排他锁原语，例如 agent/storage/locks.py 的 hold_io_lock 如层级允许；不可简单用 asyncio.Lock 代替跨进程锁，不引入 Core 依赖倒挂），在锁内重新核对 kind/id、目标不存在、quota 和目录身份。保证只允许打包后的完整目录一次性原子发布：同文件系统 staged rename 到不存在目录，Windows 不替换非空目标，失败保留之前状态。无需数据库。
4. 重新生成 catalogRevision 返回成功。锁内不能网络调用，不持锁执行浏览器解码或大数据读取；并发导入同 ID 只能一方成功，另一方明确 409。读侧快照/共享锁或有界复制读取到同版本，不在路径变化后用旧未验证文件。
5. 删除用户组必须明确确认（UI 展示被删除的组或主题）；后端按 kind/id 校验 + 锁内重新解析，只能删除 user origin。原子移至同根 .trash 或先确保读取者与写入互斥再删，目录外绝不触及；失败报告、不要吞异常。隐藏临时/垃圾目录，启动/管理操作时安全清理已知暂存且没有活跃 owner，避免误删除其他会话资源。
6. 若删除本浏览器正在使用的皮肤，回退同 mode 默认；修正 skin-dark/skin-light 存储中的失效 id，终端/图表同步；其他浏览器下次刷新/打开菜单/重连发现 revision 变化时也回退。可复用现有 WS broadcast 新增一个 catalog-invalidated 事件，但首版显式 refresh + reconnect 已足够，不要求实时文件监听。已经选择的 user/agent 位图独立保存，不受库存删除影响。

## 8. API 与前端接线（约定建议，实施以本节为准）

使用专用 HTTP routes/presets.py，create_app 增加一组 route handler，不加巨型闭包。使用现有 auth.allowed、_same_origin、IP middleware、SecurityHeaders/CSP，与其余文件/审计路由一致；用户根绝不 Mount 到 /static。选用普通 HTTP binary 请求，避免为该小功能引入 multipart、base64 巨大 WS 帧或重做 Hub RPC。

| 请求 | 响应/语义 |
|---|---|
| GET /api/presets | 200 JSON {schemaVersion:1, revision, skins: [...], avatarGroups: [...], warnings: [...] }；只返回已验证 manifest 投影、origin、删除能力和受控 assetUrl，不返回绝对路径 |
| GET /api/presets/avatars/{group_id}/{item_id}?v=assetDigest | 鉴权；按已验证 catalog id 查资产，真实 MIME、nosniff，用户资产 private/no-cache 或精确版本私有 immutable；未知/版本改变 404，不按用户任意 path 取文件 |
| POST /api/presets/import | application/json（skin）或 application/zip；有界流读取；成功 201 {kind,id,revision}，相同 ID 409，未知/不合格格式 400/415，超限 413，未认证 401/不同源 403；不自动激活 |
| GET /api/presets/{kind}/{id}/export | auth，attachment 文件名由已验证 id 生成；skin JSON，avatars ZIP（仅此包验证过的 manifest 和位图）；不返回环境、用户当前头像或配置；未知 404 |
| DELETE /api/presets/{kind}/{id} | auth + same-origin + UI 确认；仅 user 包；成功 200 {kind,id,revision}，builtin 403，未知 404；失败不假称已删；禁止接受任意目录路径 |

GET 内置图片可以继续使用既有 /static/avatars/...，但 GET user 图片必须仅走受控 endpoint；不要把 client 可控的路径拼进 FileResponse。静态文件服务端应先验证读取的真实来源，防止 symlink 等穿越。read 必须有界、严格同名目录/文件归属；不能把探测到的任意文件公开。ZIP 导出按固定、安全 entry 名称，发送 Content-Disposition attachment。错误 JSON 只返回必要原因、id 和字段，不回显本机路径、异常堆栈、原始压缩内容、用户秘密。若使用新 WS invalidation event，应从 web/protocol.py 单源生成 d.ts，不能手改声明；本方案 HTTP 响应的局部类型使用 JSDoc + 共享 schema fixture，待确认不必引入新 RPC。

### 8.1 浏览器目录与事务

appearance.js 持有 catalog snapshot、当前加载序号、当前皮肤投影，用 W2 已有 generation guard 思路：每次 fetch 固定 requestSeq，旧响应不得清空新列表或覆盖当前选择；导入/删除按钮按正在操作的包 single-flight，失败保留列表并明确错误；传输不明时 GET catalog 核对，不自动重发写操作。显式刷新按钮、打开菜单、重连可重新拉目录。登录页仍用安全默认，不加载需要登录的用户目录；应用先保持已有基础 CSS 和已知 fallback，hello 后取目录并应用已保存选项，避免首屏阻塞及未登录泄漏。添加慢/失败 catalog 的可用性测试。

skin_state.js 是纯逻辑，负责 catalog merge、alias/default、apply plan、选择是否有效、明暗默认/上次选择。appearance.js 只负责 DOM 数据属性和明确 token 映射，唯一写 data-skin、data-theme、data-variant 的位置（HTML 初始默认例外），先校验整套 plan，再清空旧的白名单变量、设置 base+variant+current override；不能让 dark→light 留下旧变量。同步应用一次再触发一个 xsgent:skin-change event；变化以 id+revision+有效 token fingerprint 判断，避免同 ID 内容更新时因旧 setSkin 快捷返回不刷新。只在用户明确选择后写 localStorage；兼容旧键：
- skin: 当前 id，theme: dark/light；
- skin-dark / skin-light: 各明暗模式上次 id；
- 保留 obsidian→nebula、forest→jade、charcoal→dusk、twilight→amethyst、oat/celadon→prism 的迁移。若未知/损坏选择回到 mode 默认，更新本地键，不回退到从目录读出的未知任意字符串。
- 内置 id 保护：nebula/prism 作为安全 fallback 以及所有七套内置资源，不可删除或被用户同名覆盖；catalog 不可用时选取代码内最小安全 fallback，不保存第二份完整内置数组。用户成功导入后明确提示「立即应用」按钮或在菜单中选择，而非自动更换当前外观。

avatars.js 使用相同 catalog 的 avatarGroups，按顺序渲染组、文本名称和受控图片 URL；预览 decode 失败给占位和禁用选择，不把错误图片当作已保存头像；当前 user/agent 画像仍使用已有头像 URL 和 avatar.set/clear 接口；不要让导入/删除操作进入角色名/人设保存事务。已有 settings_state 的 save barrier 与外观目录不互相写状态。外观菜单/设置可提供一个小「管理预设」弹窗：导入 JSON/ZIP、创建头像组、刷新、导出当前或所选、删除自定义。不要先开发全功能主题编辑器或资源商城。

## 9. 分阶段 PR 切片（每次独立可回退）

| 阶段 | 交付、修改范围 | 门禁 |
|---|---|---|
| 41-A 基线 | 补实际 7 套皮肤、头像 5 组的真实 Chromium smoke/选中/刷新截图与 computed CSS 关键值；建立 token 与 P5R selector/JS 判断台账 | 尚不改变生产行为，固定 fixture 与 viewport |
| 41-B 读取数据化 | 创建 manifest、presets.py 只读目录与 catalog 路由；内置 7+5 从唯一真源生成菜单，迁移动画/布局暂缓；新增纯 state 测试 | 无需改变运行时 CSS；旧菜单、头像 32 项、皮肤切换/历史存储全部一致 |
| 41-C 皮肤参数和变体 | 基础 token 表、受控应用、P5R → comic CSS/renderer；所有皮肤 ID 特判迁走；保留原视觉表现 | 对照 A 的 calculated styles、截图及真实审批/焦点/终端；同 variant 的第二个 id 不改 JS |
| 41-D 预设包事务 | 本地目录、受控资产读、导入 ZIP/JSON、导出和删除；安全校验、锁、原子 staging、配额、冲突/故障恢复 | traversal/symlink/zip bomb/图片异常/并发和 auth 测试；不接触原头像/身份文件 |
| 41-E 管理 UI | 管理菜单、从图片创建组、导入导出、独立选择/删除/回退、重连刷新，补实际 E2E | 用户无需编辑任何 JS；无构建依赖，浏览器/桌面操作闭环 |
| 41-F 分发与收尾 | 静态资源版本、wheel/desktop 包校验、文档和删除旧常量/遗留 ID 分支 | 五项 CI 全绿，安装态资产完备；检查新增复杂性是否有真实维护收益 |

A→B→C→D→E→F 顺序，D 的纯格式和校验可与 C 独立。一个 PR 若改多种组件，必须有可回退的测试和范围。C 的特殊样式先承诺视觉等价，不在同批重做所有 CSS；其余 W2-D 性能需要实际基准，不因为本专项就声明完成。任何真实审批、安全或消息一致性回归立即停止后续改动。

## 10. 实施中的明确测试矩阵

### 10.1 Python 目录、格式、HTTP

建议新增 tests/test_web_presets.py（纯 validation/文件 IO/API 分组，可拆），延续 tests/test_web_ui_upgrades.py 真实头像 lifecycle、HTTP/WS 广播；pytest 的 _isolated_xsgent_home 禁止触及用户家目录。复用 tests/test_web_contract.py 的 op/schema 约束及 tests/test_architecture_contracts.py。

- 正常：七套 manifest 与五组 32 图内容齐全、legacy ID 回退、目录名与 manifest ID 相符、中文 group name、稳定排序、空用户根、手工新建目录后 refresh 出现。不改仓库文件情况下测试临时用户目录。
- 单包损坏/缺图/重复 ID/未知 schema/未知 enum/未知 token/非法 Unicode 控制字符：不污染其他包和现有选择，诊断可读。
- tokens: 缺省值、0 px、超范围、NaN/Infinity、恶意 CSS url/var/@import/分号/转义、伪造 builtin/source/优先级，一律按 v1 契约拒绝；权限行为不依赖主题。
- ZIP：../、..、绝对路径、Windows 驱动器、反斜线、UNC、尾点/空格、设备名、alias/大小写重复、重复 entry、软链接、硬链接/目录链接、不可解析/加密/ZIP bomb/异常压缩比、超大小/数量、未声明文件、图片与扩展名不符、纯 SVG/HTML、巨图和动画；拒绝时目标根无半包且旁侧哨兵文件不变。测试 malformed ZIP、异常/取消时清理 staging，不能利用 Content-Length 绕过流限制。
- 事务：同 ID 并发导入只一方成功、跨进程锁；失败时不覆盖旧包；导出/删除与读图并发得到完整的正确版本或明确不存在。重复删除明确 404，误删保护内置、default 和非预设目录；验证真实活跃角色头像、identity.json 未修改。
- HTTP：未登录读用户 catalog/asset/export 与写入均拒绝；合法认证同源请求成功，跨源写入 403；资产 MIME/nosniff/Cache-Control、filename 安全，未知 id 和错误 revision 不读其他文件；导出 JSON/ZIP 验证再导入新的临时根，内容/manifest/有效 tokens 和资源 digest 一致。用户资源不在 /static 下。
- 跨平台：Windows 大小写冲突、reparse/junction、锁、rename 与文件正在读取的失败；Linux symlink/no-follow；两端 UTF-8、CRLF 可读、路径拼接与 zip entry 策略不依赖系统。

### 10.2 Node 和生产入口

skin_state.test.mjs：七套 catalog、深浅默认、alias、失效 id、同 id 新 revision、删除当前项、切换暗→浅清变量、错误目录下 fallback、两个 comic ID 共用 variant 逻辑；不持有 DOM 或网络。appearance 侧 UI 测试确保新模块真的被 app.js 使用，catalog seq/网络失败不会误删选项，不能只维护未使用的新模块。类型声明走已有 npm run check:web，把新纯模块加 tsconfig.web.json；依旧为 ESM，不改生产 package 依赖。

### 10.3 强制真实 Chromium（沿用 W2 fixture）

| ID | 浏览器操作及检查 |
|---|---|
| P01 | 逐个选择七套，刷新、切换明/暗、旧 alias 迁移；页面 label、dataset、关键 getComputedStyle 和 localStorage 对照；Term 颜色更新 |
| P02 | P5R 与新增另一个 comic id，建议卡、星盘、气泡外观一致语义，视觉参数随主题变化；验证不需增加 JS 分支 |
| P03 | 真实导入单 JSON 新皮肤，目录出现、手动应用、导出文件，再删当前皮肤；同 mode 默认接管，重新登录仍可交互 |
| P04 | 纯目录扫描添加/刷新；坏 manifest 不把页面变白，不能覆盖 builtin |
| P05 | 导入两个头像组、选择糯糯等实际位图，确定头像动作走现头像服务并落独立文件；删除该组后当前头像仍存在，恢复默认正常 |
| P06 | 导出并在另一独立临时目录导入包，保持 manifest 和资源一致（builtin SVG 预设使用受审 PNG 导出） |
| P07 | 错 ID/重复导入/非法包/网络断开或延迟响应，不误报成功，不重复写入；目录更新只采纳最新 revision |
| P08 | 桌面 1440×900、窄屏 390×844、dark/light/comic；审批按钮、提问、取消、焦点、Esc/Tab、禁用态和对比度可用；prefers-reduced-motion 下动画降级 |
| P09 | 用 W2 的真实批准/拒绝 marker 文件场景验证不同 variant 无法改变后端权限/执行结果；设置/审计界面可达，浏览器零意外错误 |
| P10 | 更新单一 nested manifest/CSS/图片 assetVersion 或 catalog revision 变化，正确刷新，不需要强制清缓存或重登账号 |

截图使用固定合成数据，记录必要的计算样式（文字、背景、面板圆角、建议卡、审批按钮、焦点、终端）和小范围视觉基准。不得以只有截图或 DOM 数量代替真实操作断言。浏览器测试在 CI XSGENT_E2E_REQUIRE=1 模式不得 skip；用户目录资源测试真实 HTTP 与现有 auth。

## 11. 打包、发布、回退

- 继续零生产前端构建；静态 assets 使用 hatch wheel 现有 src/xsgent 包收集，核对新增 manifest、variants/*.css、图片及 JS 在 wheel/desktop 使用的实际资源根下。不能把 XSGENT_HOME/presets 打入发行包。保留登录页 app.css、默认 icon 和现有 GitHub 默认头像 URL 兼容。
- 现有 handle_hello 的 assetVersion 对新增嵌套目录会漏扫描。改为限定第一方资产的版本 manifest/hash 或明确扫描 skins/、avatars/ 相关文件（排除 vendor 无关内容），增删改均可被识别；用户 catalogRevision 独立，用户操作不应触发整个页面资产版本重载。fix assetVersion 时保留已有未保存编辑/运行会话保护。
- Windows/macOS/Linux 同一验证规则、同一数据格式，不要求用户安装 npm 或 Node 才能加载 preset；Node/TypeScript 仅开发检查。
- 验收 wheel 使用独立临时 venv 安装并由实际 xsgent web 启动，从非 checkout cwd 访问全部预设；桌面包同样核实，若平台未验证，文档如实记录。默认内置资源版权/授权沿用作者决策，不新引入外部资源，不将无许可声明自动视为可开放分发。
- 普通 git revert 独立 PR 可以恢复旧前端；现有 user/agent 活跃图片、旧 localStorage keys、identity 不变。新增用户 presets 应保留在数据目录（旧版本不会识别，但不丢失）；不使用清空 XSGENT_HOME 或强推恢复。若迁移需要修改旧 ID，维持兼容映射与 fallback。

## 12. 开发命令与完成标准

在 master d91f366 的后续最新已确认干净基线上开分支，记录实际 SHA；先对实现前后资源数、视觉和现有测试作对照。下面命令基于仓库当前工具链；新增测试文件在对应 PR 建立后执行：

    uv sync --locked --dev --extra cpp --extra web --extra langs
    uv run ruff check .
    uv run pyright
    uv run python scripts/gen_web_protocol_dts.py --check
    npm ci --ignore-scripts --no-audit --no-fund
    npm run check:web
    node --test tests/js/*.test.mjs
    for f in src/xsgent/web/static/js/*.js; do node --check "$f" || exit 1; done
    uv run pytest -q tests/test_web_presets.py tests/test_web_ui_upgrades.py tests/test_web_contract.py tests/test_architecture_contracts.py
    uv run --with playwright==1.52.0 playwright install chromium
    XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py
    uv run pytest -n auto --dist worksteal -q
    uv build --wheel
    git diff --check

Linux CI 浏览器固定已有 ubuntu-24.04，使用 --with-deps；Windows PowerShell 先设 $env:XSGENT_E2E_REQUIRE="1"。保留官方五项 job，新增纯格式/安全测试纳入 Linux、跨平台目录/锁测试纳入 Windows 定向；不能为了本地容器环境问题给生产改权限或静默跳过正式浏览器项。每个切片记录 SHA、真实结果、失败及残余范围，同步 docs/current-status.md 和本手册。

- [ ] 七套皮肤和五个头像组全部从独立目录 manifest 发现，不再是业务 JS 常量。
- [ ] 新增普通皮肤、使用已有 comic 变体或加头像组，无需修改 JS/CSS 或重启编译链；用户可通过管理 UI 简单增删/导入导出。
- [ ] 当前 avatar.user/agent 独立保存与广播、名称/人设完全兼容；删除库存不删除当前图片。
- [ ] P5R 外观等价，多个 comic 主题同时存在，变体是受控应用机制，用户 JSON 不替换任何权限行为。
- [ ] 受限数据格式、无任意代码/CSS、路径/大小/原子事务/鉴权门禁、失联及默认降级全部有测试。
- [ ] 内置及安全默认不可删除、升级不丢用户资产、冷/热加载与窄屏可用、wheel 与真实运行入口检查。
- [ ] 官方五项 CI 全绿，正式安装态与跨平台验证结果透明，未做真实模型评测、不修改 Core。

完成后停止继续为外观资源引入通用插件平台。最终目标衡量标准是新增/删除一个实际预设所需的操作次数以及行为安全，而不是拆了多少 JS/CSS 文件。


## 41-B 实施记录（2026-12-29，基准 35618ea）

已完成读取子阶段：7 套内置皮肤和 5 个内置头像组（32 项）各自拥有 manifest；
Web 的皮肤菜单与头像预设网格读取同一个鉴权 catalog。用户目录按
`XSGENT_HOME/presets/{skins,avatars}/<id>/manifest.json` 发现资源；用户自定义头像可立即选择并沿用已存在的头像裁剪及独立保存流程。
用户皮肤 manifest 与参数在目录中完成校验，但 **41-C 之前不开放用户皮肤选择**，
避免菜单宣称生效而 CSS 参数实际没有应用。原有内置 CSS、P5R 特判、身份文件均保持不变。

审查修正：

- 对非法类型、重复 JSON 键、非法 Unicode、过大数值、坏包独立告警；拒绝符号链接、
  Windows 重解析点、多硬链接与非常规文件；有界读、打开前后身份对照、图片格式/尺寸/动画检查。
  这是可信本机管理目录的读取防护，不承诺抵抗拥有同目录写权限的任意并发宿主攻击；
  41-D 仍需原子发布和跨进程锁。
- 每组图片 24 MiB、每类扫描目录项 512、每个来源头像扫描预算 256 MiB；
  不把暂存目录纳入 catalog。41-D 的安装总配额仍需单独实现。
- 独立 catalogRevision 表示目录内容；用户头像 URL 的 v 使用该图片内容 digest，
  不因无关皮肤变化而失效。单个资产请求只重新核对目标组及目标图片，
  而非重新读全部预设；版本不符或读取中内容发生变化返回 404。
  读取仍会验证目标组全部资产；大组缓存及安装态资源版本列为 41-F 测量项。
- catalog 请求单飞并限时，失败保留已有目录；打开菜单、头像弹窗与重连重新拉取。
  深浅模式 fallback、legacy alias、角色草稿与目录刷新分离；变更不覆盖当前身份草案。
  尚无导入、导出、删除或跨客户端写入能力，也未完成 41-A 七套视觉截图基准。
- 新的实际 Chromium 路径覆盖七套菜单项、P5R/浅色切换、刷新持久、
  32 个内置头像项、手工新增目录后刷新发现并真实落盘当前头像。

下一步先补齐 41-A 的视觉等价基准，再推进 41-C 的实际 token 应用与 comic 变体；
保持 41-D/E/F 的独立验收，不将目录可见等同于外观包完整管理功能。

本地验证：Python 全量首跑 2849 passed / 16 skipped / 9 failed（均为既有
容器 IPC 禁止绑定及 /tmp 上层 Git 识别问题）；最后一轮目录、协议与架构专项
31 passed（含末尾补充的恶意输入、硬链接、目录链接与资源版本用例）。
Node 43 passed、局部 checkJs、Ruff、定向 Pyright 及协议生成检查通过。
Chromium 全套首跑 12 passed、1 failed（权限弹层测试在初始 session.open 尚未
结算就切换会话）；等待实际会话标题和 ID 后独立重跑 1 passed，保留权限真实
落盘断言。新增外观浏览器测试独立及全套运行均通过。正式 CI 待推送后验证。


## 41-C / 41-D 实施记录（2026-12-29，基准 6266798）

本批从累计补丁中只合入 C/D 增量，保留 41-B 已发布的严格 manifest 校验、
目录/硬链接防护、单图 digest、目录单飞和 UI 草稿保护。

### C：实际应用外观参数

- 七套内置 manifest 填充实际可编辑颜色；普通用户皮肤按 dark/light 基底加受控
  CSS token 覆盖，圆角明确转 px，切换前清除全部 allowlist 的旧值。
  内置首次加载与网络故障仍有可信 CSS 基底；内置特有渐变、阴影、语义色暂留
  在 CSS，导出只承诺可编辑参数的可移植性，不承诺复刻任意内置装饰细节。
- P5R 的布局与动效由应用自有 variants/comic.css 提供；app/chat/audit 依据
  data-variant 而非 P5R ID 选择表现；另一个 comic ID 可直接复用同一变体。
  目前 comic 明确限深色模式，保留 prefers-reduced-motion；主色填充面按
  on-primary 显示，对比度不足的显式组合拒绝，未指定 comic 文字色自动选黑/白。
- 前景和基础背景必须为不透明色；半透明只在允许的背景/边框令牌中接收结构化
  RGBA。正文/主要按钮部分显式组合做对比度守卫；red/green/yellow、
  增删提示色以及审批语义不开放用户覆盖。此守卫不是完整无障碍认证。
- 真 Chromium 检查旧版七套主题的 bg/primary 计算值、P5R 变体和实际自定义
  主色/布局、刷新恢复、切回浅色清除圆角覆盖、删除正在使用的皮肤后同模式
  回退。41-A 全部截图及逐组件样式快照仍未完成。

### D：可移植包 API

- GET catalog 和资产继续沿用既有鉴权；POST /api/presets/import 支持 JSON
  皮肤或 ZIP 包，GET /api/presets/{kind}/{id}/export 下载，DELETE 同路径删除
  用户包。写操作复用同源检查；禁止自动覆盖和删除内置/保留 ID；头像条目 ID
  export 保留以避免与下载路由冲突。
- 受控原始请求体、上传限时及两路并发限制；ZIP 根层仅 manifest 和合法图片名，
  store/deflate、无加密/非常规文件、无路径/链接/重复大小写/额外文件；
  读取前限制中央目录元数据、实际解压字节限制、单图大小/尺寸/格式/动画检查。
- manifest 导出把内部 CSS-ready RGBA 转回结构化对象，圆角与 ID/版本正向
  round-trip。内置 GitHub SVG 显示资源保持不变，使用六张由原受信任矢量图
  转出的 PNG 静态等价资源导出；用户 ZIP 仍一律拒绝 SVG。导出内置包后需改成
  非保留 ID 才能再导入；没有运行时图像转换或新增依赖。
- 用户预设根、类型目录、锁、暂存/回收目录拒绝链接/重解析点；跨进程锁有界
  等待，锁内暂存、计量现存包与残留文件、校验后同文件系统 rename 发布；
  删除原子移入 .trash，保留已选头像独立副本；故障残留计入配额而非静默放行。
  同 ID 并发仅一方成功，不覆盖另一方；仍不承诺抵抗能够任意改写本机预设目录
  的宿主进程在检查/打开之间的所有 TOCTOU。
- API 已实现，**41-E 管理弹窗尚未实施**。通过下一次打开菜单或重连刷新 catalog
  后选择新包/回退已删包；当前可手工复制目录或使用鉴权 API。41-F 的完整嵌套资源
  版本与实际发行包验证仍待落地，本批将新 variants/*.css 纳入既有 assetVersion。
  Windows CI 新增预设事务专项以验证跨平台锁、文件名与目录边界。

本地验证：首轮全量 2863 passed / 16 skipped / 10 failed，其中九项为既有
IPC 与 /tmp 上层 Git 环境限制，另一项为旧 P5R CSS 位置硬编码断言。
已将该守卫迁到 comic.css，并加强为用户与助手气泡都使用直线切角、
无 skewX；相关审计/预设专项重跑 41 passed。最终预设、协议、架构、
发行契约与工作流专项 59 passed，Node 46 passed，Ruff、JS 语法、
局部 checkJs、定向 Pyright（0 errors）和协议生成校验通过。
真实 Chromium 全套 12 场景及两项夹具 14 passed；最后四套非默认标准
皮肤颜色移除重复 CSS 后，自定义皮肤与七套原主题关键配色再验证 1 passed。
官方 Windows/完整 CI 待推送。

## 41-E / 41-F 实施记录（2026-12-29，基准 6470eb9）

- 管理 UI 已接通实际鉴权接口，皮肤菜单和头像弹窗均可进入；支持导入、手动
  应用、创建/裁剪头像组、导出、显式确认删除、刷新及目录告警。使用现有
  ES Module、图片裁剪与浏览器下载能力，不增加运行时依赖；STORE ZIP 有数量
  与请求字节上限，仍以服务端校验为最终权威。
- 同一管理弹窗串行操作，在途事务阻止误关闭；网络失联与不确定响应不报告
  成功，写后强制拉取新的目录，不能复用写前的在途 GET。目录不可确认时
  保留旧目录、禁止重复提交直到显式刷新。成功导入不自动应用，删除已选组
  不影响独立头像文件。
- hello 的 assetVersion 从最大 mtime 改成按相对路径排序的 SHA-256 内容摘要，
  覆盖静态 CSS/JS、内置图片与嵌套 skins/avatars/variants；同尺寸同 mtime
  替换、删除也可识别，排除 vendor、隐藏条目及用户数据目录；扫描移出事件循环。
- 实际 wheel 安装发现 uv 默认硬链接导致内置 manifest 被错误拒绝：仅可信
  发行目录允许普通文件硬链接，用户根与用户资产仍拒绝，符号链接/重解析点、
  文件类型/大小/目录边界与 digest 校验继续生效。增加模拟安装硬链接回归。
- 实际构建 wheel、默认硬链接安装，从独立临时工作目录启动安装态
  `python -m xsgent web`，验证登录、7 套皮肤、5 组 / 32 张头像全部鉴权读取，
  所有内置包导出以及新 JS/CSS 存在。未实际构建 Windows PyInstaller/NSIS
  安装包；现有 spec 的递归 data 收集契约和专项测试覆盖，不等于安装态实测。
- 仍待完整 41-A 视觉截图矩阵、各变体窄屏/焦点细节与 Windows 桌面发行包
  实机验证；不宣称 W2-D 或真实模型评测完成。

本地专项：预设、分层、协议、发行契约 61 passed；Node 55 passed，
Ruff、局部 checkJs、定向 Pyright（0 errors）、协议生成与 JS 语法校验通过。
真实 Chromium 14 场景 + 2 夹具单测全部通过；新增实际管理操作、丢失写入
响应后目录刷新门禁，窄屏及弹窗内操作反馈最终复测 2 passed。官方 CI
须待推送后验证。
本地全量首轮 2866 passed / 16 skipped / 11 failed；九项为已知 IPC
与 /tmp 上层 Git 环境限制，分支预算事件及 TUI 远端重连两项独立重跑
2 passed。发行硬链接回归另在上述 61 项专项中通过。
