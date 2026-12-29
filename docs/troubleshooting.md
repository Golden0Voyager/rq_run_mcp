# 常见问题排查

## 工具列表里没有 rqrun

1. 确认配置里的 `command` 是**绝对路径**，指向 `.venv/bin/python`
2. 手动跑一次，看有没有报错：

```bash
/绝对路径/rqrun-mcp/.venv/bin/python /绝对路径/rqrun-mcp/rq_mcp.py status
```

3. 有输出 `❌ 未登录` 说明服务端本身是好的，只是没登录
4. 改完配置后**重启客户端**（多数客户端只在启动时读配置）

## 工具怎么调（agent/脚本常见坑）

工具在客户端里的完整路径是「客户端前缀 + 工具名」，服务端内部没有再分层的命名空间：

- 各客户端注册名是 `rqrun`，调用时前缀随客户端而异（如 `mcp__rqrun_get_activity`），
  但工具名本身始终是 `list_activities`、`get_activity` 这类，**没有 `lite` 之类的中间层**
- MCP 协议要求工具参数是对象：`get_activity` 必须传 `{"activity_id": "116773131"}`，
  传裸字符串会被客户端在协议层拦下（`Expected object`），传 `{"id": ...}` 则报缺少 `activity_id`
- 记录 id 是**字符串**（用 `list_activities` 先查到 `id` 字段）

## 返回值怎么取

所有数据工具同时返回两种内容，**等价**：

- `structuredContent`：已是解析好的对象，支持 structured output 的客户端直接取字段，无需 `JSON.parse`
- text 内容：同一份数据的 JSON 字符串（兜底，任何客户端都能读）

如果你的客户端把结果暴露成 `{"result": "<JSON 字符串>"}`，那是客户端对 text 内容的包装，
取 `result` 后再 `JSON.parse` 一次即可；新版服务端已同时提供 structuredContent 可免掉这一步。

## 提示「尚未登录或登录已过期」

在对话里说「登录 RQrun」（会调用 `login` 工具弹窗），或者：

```bash
./.venv/bin/python rq_mcp.py login
```

## 登录窗口打不开 / 一闪而过

- 确认装了任一 Chromium 内核浏览器：Chrome / Edge / Chromium / Brave
  - macOS 在 `/Applications/` 下查找；Linux 查 `PATH`；Windows 查 `Program Files` 与 `LocalAppData`
  - 装在非常规位置时，设置环境变量 `RQ_CHROME_PATH=/完整路径/浏览器` 指定
- macOS 首次运行可能提示「无法验证开发者」：右键 → 打开
- 上次的浏览器没退干净时会报「调试端口未就绪」，重启电脑或手动关掉对应进程

## 登录窗口里的页面自己刷新 / 变空白

你按了 F12 或打开了开发者工具。RQrun 有反调试脚本会自毁页面。
**重新跑一次 login，别开 DevTools** 即可。

## 更新到新版本

```bash
./.venv/bin/python rq_mcp.py update
```

会 `git pull --ff-only` 并同步依赖；之后重启 AI 客户端。查看当前版本：`./.venv/bin/python rq_mcp.py version`。

## 手动登录（自动登录失败 / 没装浏览器）

```bash
./.venv/bin/python rq_mcp.py login --manual
```

按提示从浏览器复制 `RQWEBSESSID` 的值粘贴进去。

## 图表里中文变成方块

系统缺少中文字体。目前会按顺序尝试：

```
/System/Library/Fonts/STHeiti Medium.ttc
/System/Library/Fonts/Hiragino Sans GB.ttc
```

字体按下面顺序自动查找，装了任意一个即可：

```
macOS:   STHeiti Medium / Hiragino Sans GB
Linux:   Noto Sans CJK（apt install fonts-noto-cjk）
Windows: 微软雅黑（系统自带）
```

都没有时会退化成 Pillow 内置字体（中文变成方块）。

## 安装依赖失败

- 需要 **Python 3.11+**（`websockets 17` / `pillow 13` 的硬性要求），推荐 3.11–3.13
- 3.14 实测可用，但生态较新；遇到编译问题换 3.12
- 公司网络需要代理时，先 `export https_proxy=...` 再跑 `./install.sh`

## Apple Silicon 与 Intel

同一份代码通用。`install.sh` 会优先挑 3.11–3.13 的 Python 来建虚拟环境。

## 数据看起来不对

- 距离单位是公里、时长是 `时:分:秒`，配速是 `分'秒"`
- 室内跑步机记录**没有 GPS**，爬升和轨迹为空是正常的
- 时序数据（字段 `时序数据`）默认按约 30 秒时间间隔重采样；单次最多 2000 点，
  超过时会报错并给出应调大的 `resolution_sec`（例如全马原始 1 秒数据会建议改成约 6 秒）
- `list_activities` 的 `limit` 范围为 1~200；更多记录请用日期范围分批查询
- 步幅/垂直振幅/触地时间已按实际单位换算（米 / 厘米 / 毫秒），只对跑步/徒步输出；
  游泳使用划频、划水距离、SWOLF，配速单位为分/100米；骑行使用踏频，不输出跑步的跑力/步幅
- 源数据用 0 表示未测到的字段会省略，不再输出 `跑力: 0`、`步频: 0` 等伪值
- GPX/TCX 的训练开始时间按 RQ 的东八区本地时间解析，不受运行机器时区影响
- 记录 id 在所有工具里统一为字符串
