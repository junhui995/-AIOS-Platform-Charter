# 流程处理人矩阵（flow-handler-matrix）

在一个页面上查看 OA 所有流程的所有处理人，并按条件批量替换处理人配置。**只修改设计态流程定义 `flows/*.json`，不改数据库，不影响在途流程实例。**

- 每个流程一张矩阵表：**每行 = 一条流程分支**，**每列 = 一个处理节点**，**单元格 = 该节点的处理人配置**（固定人选 / 脚本 / 发起人 / 表单字段）。
- 批量替换：按流程范围 + 类型 + 关键词/节点名匹配 `handlerGroups`，预览 diff → 写入本地快照（自动备份 + 审计）→ 二次确认后推送生产（推送前自动备份远端旧 JSON，并同步设计器源文件与刷新缓存）。
- 纯 Python 标准库服务 + 单文件 vanilla HTML，无构建链、无 CDN。

## 目录结构

```
tools/flow-handler-matrix/
├── server.py            # 本地 HTTP 服务（仅监听 127.0.0.1）
├── flow_model.py        # 分支枚举 / handlerGroups 归一化 / 匹配替换
├── form_meta.py         # 表单字段元数据提取 / 条件表达式中文注解
├── sync_flows.py        # SFTP 拉取与推送 flows/*.json + 设计器源同步 + 缓存刷新（需 paramiko）
├── static/index.html    # 单页 UI
├── tests/test_flow_model.py
└── data/                # 运行时数据（已 gitignore）
    ├── flows/           # 生产 flows/*.json 本地快照
    ├── manifest.json    # 拉取基线（sha256，用于判断本地是否已修改）
    ├── backups/         # 每次本地替换前的原文件 + report.json
    ├── push-results/    # 每次推送的结果摘要 JSON（huafu/设计器/缓存刷新）
    ├── users-cache.json # 远端 _user_infos 用户目录缓存（供姓名自动搜索，12 小时过期）
    ├── form-meta/       # 各表单模型字段元数据缓存（条件注解用，12 小时过期）
    └── audit.log.jsonl  # 替换 / 推送审计日志
```

## 快速开始

```powershell
cd D:\AIOS\-AIOS-Platform-Charter\tools\flow-handler-matrix

# 1. 拉取生产流程定义到本地快照（需要 paramiko）
$env:OA_SSH_PASS = '<SSH 密码>'
python sync_flows.py pull

# 2. 启动本地服务（访问 http://127.0.0.1:8787）
python server.py
```

SSH 连接信息也可用环境变量 `OA_SSH_HOST` / `OA_SSH_PORT` / `OA_SSH_USER` / `OA_SSH_PASS`，
或通过 `OA_SSH_CONFIG` 指向包含 `host / port / user_name / password` 的 JSON 文件。
**不要把密码写进仓库或脚本。**

## 使用流程

1. 左侧选择流程（可搜索/按「已修改 / 含脚本 / 有分支 / 无效」筛选），右侧查看矩阵表：
   - 行标签为条件分支（如 `发起节点: flag==1`），悬停/小字显示完整节点路径；
   - 条件中的 `formData.xxx` 会自动加中文注解：字段中文名、选项字典值、员工姓名，例如
     `产品工程师: formData.type_id(类型) != 4(新需求)`、`formData.creator_id(发起人ID) == 1996234418(胡海东)`；
     字段/选项来自设计器页面配置 `pages/<modelKey>/pc-item.json`（本地缓存到 `data/form-meta/`），员工姓名来自用户目录；
   - 不在该分支上的节点以斜纹空单元格显示；
   - 脚本处理人 chip 显示脚本名与参数（来自 `inputParams` 的名称/取值）。
2. 点击「批量替换处理人」：
   - **流程范围**：全部流程 / 当前流程 / 自选流程；
   - **匹配条件**：类型（固定人选/发起人/脚本/表单字段/未设置）+ 节点名包含 + 关键词（在人名/ID/脚本名/参数/节点名/流程名中匹配，空格 = 且）；
   - **替换为**：固定人选（输入姓名/工号/部门/岗位即自动搜索远端用户目录，点击搜索结果后按顺序自动填充用户 ID 与名称；也可手填 ID 或点常用人选追加）/ 脚本处理人（从现有流程中的脚本模板选择并按 `inputParams` 填参数）/ 发起人 / 表单字段。
3. 点击「预览影响」查看匹配处数与逐条 before → after；再点「确认应用（仅写本地快照并自动备份）」。
4. 写入本地 `data/flows` 前，原文件备份到 `data/backups/<时间戳>/flows/`，同时保存 `report.json` 并追加 `data/audit.log.jsonl`。应用时会校验预览时的匹配数量和流程内容哈希，若期间文件变化会返回 409 要求重新预览。
5. 右上角「推送到生产」：列出本地已修改的流程，勾选并输入 `PUSH` 确认后调用 `sync_flows.py push --yes`：
   - 远端旧文件先备份到 `/home/projects/huafu/flows_backup/flow-handler-matrix/<时间戳>/`（设计器源备份在 `.../studio/<时间戳>/`）；
   - 再写入临时文件并通过 SFTP `posix_rename` 原子替换 `/home/projects/huafu/flows/<key>.json`；
   - 同步新 VS Next 设计器设计态源文件 `/root/studio-server-docker/volumes/products/flows/local/<key>.flow.json`：
     - 若设计器源与推送前 huafu 内容语义一致（无其它差异），整文件同步为本地快照；
     - 若设计器源与 huafu 存在既有漂移（例如设计器源较旧、图谱不同），**不整文件覆盖**，只对本次变更节点定向更新 `handlerGroups`，并保留设计器里的其它差异；
   - 调用 OA 运行端 `http://127.0.0.1:80/api/flow/resetFlow` 与设计器后端 `http://127.0.0.1:3456/studio-server/api/flow/resetFlow`，清理两边的流程内存缓存；
   - 推送成功后更新本地 manifest 基线；本次同步结果写入 `data/push-results/<时间戳>.json` 并记入审计日志。

> 生产写入必须由用户确认：不要绕过界面或手工直接执行 `push --yes`。

## 命令行同步

```powershell
python sync_flows.py pull                          # 下载全部 flows/*.json 并生成 manifest.json
python sync_flows.py push --keys KEY1,KEY2 --yes   # 推送指定流程（需 OA_SSH_PASS；同步设计器源 + 刷新缓存）
python sync_flows.py push --diff --yes             # 只推本地与远端语义不同的文件（仍会同步设计器源 + 刷新缓存）
python -m unittest discover -s tests -v            # 运行测试
```

## 处理人配置解析口径

依据生产 200 个 `flows/*.json` 的 `nodeMap`（设计态）：

| 类型 | 判定 | 展示 |
|---|---|---|
| `user` 固定人选 | 无 `getHandlersMode` 且无脚本字段，有 `handlerIds`/`handlerNames` | `固定人选：姓名(ID)` |
| `creator` 发起人 | `getHandlersMode == "creator"`（优先于残留脚本字段） | `发起人` |
| `script` 脚本 | `getHandlersMode == "handlersFromScript"`，或存在 `handlersFromScriptKey`/旧字段 | `脚本：脚本名[参数名=显示值]` |
| `fields` 表单字段 | `getHandlersMode == "handlersFromModelFields"` 或 `handlersFromModelFields.fields` | `表单字段：字段名` |
| `empty` 未设置 | `getHandlersMode == "empty"` / 空 `{}` | `未设置` |

- 脚本只存 `scriptKey + inputParams + paramMap`，**不存任意可执行代码**。
- 替换时会清理与目标模式冲突的旧字段（例如脚本切固定人选会移除 `getHandlersMode`、`handlersFromScript*`、`handlersFromModelFields` 等），保留 `handlersFilterScriptParamMap` 等无关字段。
- 旧版流程（`bpmnType` 缺失、`handlerIds` 为数组）保留数组形态写入。

## 分支与边界说明

- 现代流程以 `bpmn:SequenceFlow` 为边，起点 `bpmn:StartEvent`、终点 `bpmn:EndEvent`；缺少开始/结束节点时按入度/出度推断。
- 旧版流程（9 个，`bpmnType` 缺失）以节点 `nextPaths` 为边，`$start` → `$end`。
- 会先剔除回退/驳回边（DFS 回边检测），再枚举「开始 → 结束」分支路径；同一对节点间的多条条件边视为不同条件分支。
- 单流程最多枚举 200 条分支（超出标记「分支已截断」），防护异常环/组合爆炸。
- 列顺序按去环后的拓扑序（同层按 `nodeMap` 顺序）。
- 生产快照现状：199 个有效流程 + `11.json` 内容为 `null`（页面显示「无法解析」，自动跳过替换）。
- 设计器界面（低代码流程设计器）读取的是 `/root/studio-server-docker/volumes/products/flows/local/<key>.flow.json`，不是 OA 运行端的 `/home/projects/huafu/flows/<key>.json`。推送会同步这两份设计态文件并刷新两边的内存缓存（`resetFlow`），但都不修改数据库。
- 运行态 `flow_procs.handler_ids` 等数据库记录不受影响，已在途实例按既有处理人生效。

## API（本地服务）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/flows` | 流程摘要列表、统计、manifest 时间、SSH 环境变量状态 |
| GET | `/api/flows/<key>` | 单流程矩阵数据（columns / branches / cells / warnings） |
| GET | `/api/options` | 现有脚本模板、固定人选、表单字段（供替换面板选择） |
| GET | `/api/users/search?q=姓名&limit=20` | 搜索用户（姓名/ID/部门/岗位）：优先读取远端 `_user_infos` 并本地缓存 12 小时；SSH/数据库不可用时回退到本地缓存或流程快照用户 |
| GET | `/api/users/resolve?ids=1,2` | 按精确 ID 解析员工姓名 |
| GET | `/api/form-meta/<flowKey>` | 流程对应表单的字段元数据（中文名/选项字典/是否用户字段），读取设计器页面配置并缓存 |
| POST | `/api/annotate-conditions` | 注解条件表达式：`{flow_key, texts: [...]}`，返回带中文注解的文本 |
| GET | `/api/changes` | 本地相对 manifest 已修改的流程 |
| GET | `/api/audit` | 最近 100 条审计日志 |
| POST | `/api/preview-replace` | 预览替换：`{filter, replacement}` |
| POST | `/api/apply-replace` | 写本地快照：`{filter, replacement, expected_count, flow_hashes}` |
| POST | `/api/push` | 推送生产：`{keys, confirm: "PUSH"}` |
