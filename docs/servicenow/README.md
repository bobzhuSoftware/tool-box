# ServiceNow 数据表（记录数采集）

通过 Edge 自动化会话读取 DSV ServiceNow 列表的记录数，按行/列填入表格，可一键刷新并复制。支持多个互相独立的登录身份。

文档目录：

- 本文：功能、文件、接口、取数方式、测试。
- [authentication.md](authentication.md)：登录链路、会话与浏览器状态如何保存、登录身份、排查与重置。
- [experiments.md](experiments.md)：所有实验的过程与结果（含已被证伪的假设），改动登录相关代码前先看这篇。
- 本目录文档基于旧平台 `dsv.service-now.com`。新平台 `servicecentral.dsv.com` 的探测与适配见 [../servicenow-servicecentral/README.md](../servicenow-servicecentral/README.md)。

## 文件

| 部分 | 文件 |
|---|---|
| Worker（Playwright 子进程） | `servicenow_worker.py` |
| 后端路由 | `app/routers/servicenow.py`（在 `app/main.py` 注册） |
| 前端页面 | `frontend/src/ServiceNowTables.jsx` / `.css`；入口卡片在 `HomePage.jsx`，路由在 `App.jsx`（tool id `servicenow`） |
| 常用链接、公式、组合条件 | `frontend/src/ServiceNowLinks.jsx`、`LinkCellInput.jsx`、`LinkComposer.jsx`、`ConditionLibrary.jsx`、`useSnLinks.js`、`formula.js`；后端 `app/core/sn_query.py` |

## 功能

- **表格**：定义按软件用户保存在 `UserSetting`（key `servicenow_tables`）：标题、行名、列名，以及 `"行,列" -> 列表 URL`。默认表格 `All`：行 `Blue/Red`，列 `Opened/Unassigned Requested/Unassigned Pre-Sales`，仅 `(0,0)` 配了链接（`Cases Received in past 7 days Blue`）。
- **刷新数据**：只读取当前表格里有链接的单元格；结果通过 SSE 逐个返回并实时填入。数字可点击，在 ServiceNow 打开对应列表；失败的格显示 `⚠ 原因`，工具栏出现“重试失败项”。
- **复制结果**：同时写入 HTML 和制表符文本，可粘贴到 Excel / Outlook / Teams。
- **编辑内容**：只作用于当前表格，可改表格标题、行名、列名和各格列表 URL（格式不对会标红，刷新时跳过）。没有“保存”按钮，改动停止输入约 0.6 秒后自动保存，工具栏显示保存状态，失败可点击重试。切换表格或点刷新会退出编辑态。
- **表格管理**：标签旁的 `⋯` 菜单（重命名、复制一份、删除），双击标签也可重命名；新建表格先输入名称（默认自动编号，如“新表格 2”），默认 2×2，直接进入编辑。删除含链接的行或列会先确认。
- **常用链接**：登录身份栏下面一条默认折叠的收藏列表（`🔖 常用链接 (N)`），按软件用户保存（key `servicenow_links`），每条有名称、链接、备注和可选的缩写。可打开、复制、编辑、删除。
- **排除客户**：表格下方的折叠栏 `🚫 排除客户 (N)`，按软件用户保存（key `servicenow_exclusions`：开关、名单、上次导入前的名单、人工修正），默认预置 Focus / Tech 两份客户名单共 39 个。刷新时对**所有**单元格生效：先用原条件的 REST 计数，再通过 table 接口取回记录（编号 + short description），取 short description 以 `_` 分隔的**第二段**作为客户，与名单匹配，数字 = 保留的条数。第二段不存在的记录保留。
  - 名单是一张表格，每行一个客户：类别（flagship / focus / strategic，彩色下拉）、客户名、别名。别名里蓝色的是手动加的（可 × 删除、`＋ 别名` 输入，逗号可一次加多个），灰色的是自动生成的（悬停看来源）：括号内外、`/` 两侧、去掉 Corp./Inc./Company 等后缀的写法、开头的缩写（`TSMC Taiwan …`）、首字母缩写。工具栏有类别筛选、搜索、`＋ 添加客户`、`⇪ 导入新名单`、`📝 文本模式`（一行 `名字 | 别名 | @类别`，也可粘贴 Excel 两列，用于批量编辑）、`↶ 撤销上次导入`。改动先留在页面上，底部固定条点「保存」才生效。重名、过短或过于通用的别名、同一写法指向两个客户，会在行内提示。保存时按类别、名字排序。
  - 匹配召回优先，分三档（不区分大小写和标点）：**命中**名字/别名（≤4 个字符的名字和缩写要求是独立的词）= 排除；**待复核**（多词名字的所有词都在但顺序不同，或拼写相近，如 `Ericsoon`）= 也排除；**疑似**（多词名字只共有一个有区分度的词，如 `Western Union` 对 `Western Digital`；Global、Digital 等通用词不算）= 不排除，只提示。
  - 「导入新名单并对比」（弹窗）：粘贴新名单（可带类别，Excel 两列直接复制），把同一客户的不同写法配成一对（如 `Google` ↔ `Alphabet (Google)`），分「同一客户 / 新增 / 删除」三个页签，逐项勾选后应用并保存；旧写法保留为别名，「撤销上次导入」可恢复。
  - 数字旁的 `−N` 打开复核列表：「已排除」「已保留」两页，客户段高亮，待复核/疑似的排在最前并说明依据，可一键「加为某客户的别名」（疑似的同时排除）；勾选「误筛，恢复计入」/「漏筛，强制排除」按 ticket 编号保存人工修正（保留 90 天），数字立即更新，下次刷新仍然有效。
  - 数字来自页面读取（REST 读不到的条件，如 `sys_tags`）、记录数超过 5000、或读到的记录少于统计数时，无法排除：显示原数字加 ⚠ 并说明原因，不参与合计。
  - 栏里的「试一试」可以粘贴 short description，按文本框里的名单（未保存也行）看结果，不需要连接 ServiceNow。
  - 匹配逻辑在 `app/core/sn_exclusions.py`，测试 `test_sn_exclusions.py`。导入/导出（迁移）暂不包含排除名单。
- **单元格引用与公式**：编辑内容时，单元格可以填普通 URL，也可以引用常用链接：输入 `=` 开头的公式 `=[PB]+[PR]`（`[缩写]` 是链接上设置的缩写，支持加法、括号、整数；带 `"文本"` 时按拼接，如 `=[BURE] + "+" + [RURE]` 显示 `12+7`），或用 🔖 按钮整格引用某条链接。设计见 [link-references.md](link-references.md)。
- **组合条件**：常用链接里的「组合」可以把几条链接的筛选条件勾选后重组成新链接，经典或 simplelist 格式任选，见 [condition-composer.md](condition-composer.md)。条件库里的 OR 组可以直接增删项，见 [or-group-editor.md](or-group-editor.md)（含第二期计划）。
- **导入 / 导出（迁移）**：标签栏的「⇅ 迁移」可把统计表、常用链接、条件库导出成一个 JSON 文件，在另一台电脑上导入（也可直接把文件拖进页面），说明见 [migrate.md](migrate.md)。
- **数字来源与可信度**：数字悬停显示来源（REST 接口 / 页面）。REST 返回 0、页面又没能确认时显示橙色的 `0 ⚠`，说明见 [count-consistency-check.md](count-consistency-check.md)。
- **登录身份**：页面顶部的下拉框。每个身份有独立的 Edge 数据目录和 cookie 文件，可添加、重命名、删除、清除登录状态、重新检查登录，并显示当前登录的用户名。数字缓存（浏览器 `localStorage`，key `sn_counts:<身份id>`）按身份分开。表格定义（链接）在各身份之间共用。
- 目前**所有身份实际都会以运行服务那台电脑的 Windows 用户登录**，见 [authentication.md](authentication.md) 的“登录身份的限制”。

## Worker 协议

```
python servicenow_worker.py count <url> [<url> ...]
python servicenow_worker.py count --file <json 列表，或 {"urls": [...], "exclusion_terms": [...]}>   # 后端使用
python servicenow_worker.py login                        # 只登录并读取身份
```

环境变量（后端按身份设置）：`VT_EDGE_AUTOMATION_DIR`（该身份的 Edge 数据目录）、`VT_SN_SESSION_FILE`（该身份的 cookie 文件）、`VT_EDGE_PROFILE`（只决定从哪个真实 Edge profile 复制初始配置文件）。

stdout：

- `STATUS:<文本>`：进度。
- `STAGE:check|window|working`：阶段标记，后端转成 SSE `stage` 事件。`check` 是用已保存的登录静默检查，`window` 是需要用户在弹出的 Edge 窗口里登录，`working` 是已登录。前端只在 `window` 阶段显示“请在 Edge 窗口中登录”的提示。
- `RESULT:{url,count,source[,unconfirmed][,error]}`：每个 URL 一条；`count` 为 `null` 表示该格失败，`source` 为 `rest` 或 `dom`；`unconfirmed` 为 `true` 表示 REST 返回 0 而页面没能确认。带排除名单时还有 `exclusion`（`applied`/`skipped`）、`note`、`total`（排除前条数）、`items`（`[{number, short_description, customer, matched, excluded}]`，最多 1000 条），此时 `count` 是保留的条数。
- `IDENTITY:{user_name,display_name}`：当前会话登录的用户。
- `DONE:{...}`：结束。`ERROR:<文本>`：整体失败。

## 后端接口

表格：

- `GET/POST /api/servicenow/config`：读取/保存表格定义。
- `GET/POST /api/servicenow/exclusions`：读取/保存排除客户 `{enabled, entries:[{name, aliases, category}], previous_entries, overrides:[{number, action: keep|exclude, at}]}`，响应多一个 `analysis`（与 `entries` 同序，每项 `{auto_aliases:[{text, why}], warnings}`）；旧版保存的 `terms` 文本行在首次读取时自动转成 `entries`。`POST …/preview {entries}`：编辑中的自动别名和提示；`POST …/parse {text}`：文本模式转条目；`POST …/test {entries, samples}`：只做匹配，不连 ServiceNow；`POST …/import {entries, text}`：新名单与当前名单对比，返回 `{matched, added, removed}`；`POST …/alias {name, alias}`：给某个客户加别名。worker 的 `exclusion_terms` 是 `[{name, aliases, category}]`，`items` 每条多了 `confidence`（`high`/`review`/`suspect`/null）、`reason`、`category`。

常用链接：

- `GET/POST /api/servicenow/links`：读取/保存收藏列表 `{links:[{id,name,url,note,alias}]}`。只接受 `https://*.service-now.com`，最多 200 条；缩写只能含字母、数字、下划线、不以数字开头、最长 20 位，同一用户下不区分大小写、不能重复。
- `GET /api/servicenow/migrate/export`、`POST /api/servicenow/migrate/preview`、`POST /api/servicenow/migrate/import`：迁移，见 [migrate.md](migrate.md)。
- `POST /api/servicenow/migrate/rehost/preview`、`POST /api/servicenow/migrate/rehost`：把旧域名的链接迁移到新平台域名，见 [../servicenow-servicecentral/README.md](../servicenow-servicecentral/README.md)。
- `POST /api/servicenow/links/distinct {url, field}`：把链接改写成“按字段去重计数”（在 query 末尾加 `^GROUPBY<field>`，`field` 为空则去掉），返回 `{url, field}`。详见下面“去重计数”。
- `GET /api/servicenow/links/conditions`、`POST /api/servicenow/links/build`、`POST /api/servicenow/links/condition-names`，以及条件库的 `/api/servicenow/conditions`（含 `/delete`、`/cleanup`、`/replace`、`/value-options`、`/import/preview`、`/import`）：组合条件与条件库，见 [condition-composer.md](condition-composer.md)。

登录身份（均按当前软件用户隔离）：

- `GET /api/servicenow/accounts`：`{selected, accounts:[{id,name,user_name,display_name,logged_in}]}`。第一次访问会把旧版的 cookie 文件迁移给“默认”身份，且只迁移给最早创建的软件用户。
- `POST /api/servicenow/accounts {name}`：新建并选中。
- `POST /api/servicenow/accounts/select {id}`：切换。
- `PUT /api/servicenow/accounts/{id} {name}`：重命名。
- `DELETE /api/servicenow/accounts/{id}`：删除身份及其磁盘数据（至少保留一个；有任务运行时返回 409）。
- `POST /api/servicenow/accounts/{id}/logout`：清除该身份的登录状态和 Edge 数据。
- `POST /api/servicenow/accounts/{id}/login/stream`：SSE，执行 `login`，事件 `status` / `stage` / `identity` / `done` / `error`。

读取：

- `POST /api/servicenow/run/stream`，请求体 `{urls:[...], account?}`（不填 `account` 用当前选中的身份），SSE 事件 `status` / `stage` / `result` / `identity` / `done` / `error`。
  - 只接受 `https://*.service-now.com`，其它返回 400；最多 200 个链接，重复链接会去重。
  - 同一时间只允许一个任务（登录、读取、删除、清除互斥），否则 409。最后的 `done`/`error` 事件在 worker 退出、锁释放之后才发送，所以收到后可以立刻发起下一个操作。

## 取数方式

URL 形如 `.../x/dsva2/<app>/simplelist/<表名>/params/list-title/<标题>/query/<encoded query>`，或经典链接 `.../classic/params/target/<表名>_list.do%3Fsysparm_query%3D...`（解析规则见 [filters.md](filters.md)）。

1. 解析出表名和 encoded query（URL 解码后即可使用）。
2. 在已登录页面内调用 `/api/now/stats/<表名>?sysparm_count=true&sysparm_query=<查询>`，带页面自己的 `X-UserToken`。`javascript:gs.beginningOfLast7Days()` 这类写法服务端可直接解析。
3. REST 失败，**或返回 0** 时，读页面自己显示的数字：经典页读 `gsft_main` 里列表表格的 `grand_total_rows`；simplelist 优先取页面自己的 GraphQL 响应（`nowRecordListConnected` 的 `layoutQuery.count`），取不到再读列表标题后面的数字徽章（会穿透 shadow DOM，对页面改版较脆弱）。REST 返回 0 也要确认，是因为 query 含 `sys_tags` 等 REST 不可读的字段时，stats 接口会静默返回 0（见 [filters.md](filters.md)、[count-consistency-check.md](count-consistency-check.md)）。

已验证：REST 结果 13，与页面徽章一致。

### 去重计数（按字段去重）

默认数的是记录行数。例如 EDIC Task 表里一行是一个 EDIT，同一个 EDIC 有多行。链接 query 带 `^GROUPBY<字段>`（如 `^GROUPBYedi_case`）时，改数这个字段的**不同值个数**：

- 在“常用链接”的添加/编辑里填“去重字段”，或手动在 query 末尾加 `^GROUPBYedi_case`；直接填进表格单元格的链接同样生效，公式 `[别名]` 引用的链接也一样。
- worker 把 `^GROUPBY` 从 query 里拿出来，改用 `/api/now/stats/<表>?sysparm_count=true&sysparm_group_by=<字段>&sysparm_query=…`，每个值一行，数行数；字段为空的记录不计入。结果多一个 `distinct: <字段>`。
- REST 返回 0 或失败时，页面上的数字是记录数，不能用来确认去重数：页面显示有记录就报错“无法去重”，显示 0 才按 0。
- 开了客户排除时，先取回记录（含该字段）再排除，数的是“没被排除的记录里该字段的不同值个数”。这时不提供复核明细（`items`），也没法按工单号纠正，`note` 里写了被排除的记录数。
- 多条链接在公式里相加时，每条链接各自去重，同一个值同时出现在两条链接里会被算两次。
- 去重在条件库里是一个**条件**，和 `state=1` 一样：`GROUPBY<字段>`，显示为“按 EDI Case 去重计数”，归在“去重计数”分组，有勾选框和“被哪些链接使用”。勾上它生成的链接就带 `^GROUPBY<字段>`，不勾就是普通计数；每次只能选一个，选另一个会替换。“组合条件”(⊞) 里同样列出这个条件，链接已启用的是勾上的，取消勾选再保存就关掉去重。
- 从链接导入时，Workspace 里设的 Group by（链接里的 `^GROUPBY`）会作为这个条件出现在导入列表里，只有分组、没有筛选条件的链接也能导入。条件库里点“新增条件”输入 `GROUPBYedi_case` 也可以。
- 常用链接的添加/编辑里的“去重字段”是同一件事的快捷方式，直接改这条链接。

当前用户通过 `/api/now/ui/user/current_user` 读取（返回 `user_name`、`user_display_name`），见 [experiments.md](experiments.md)。

## 测试

- 开发：`npm run dev`（后端 8000，前端 5173）；或 `npm run app`（桌面窗口）。
- 首页点“ServiceNow 数据表” → “刷新数据”。首次会弹出 Edge 窗口，登录完成后自动继续。
- 直接跑 worker：见 [authentication.md](authentication.md) 的“重置与诊断”。
- 不依赖前端测后端：用 `fastapi.testclient.TestClient`，设置 `app.dependency_overrides[require_user]`；要测迁移和 `_is_first_user`，需要用数据库里真实存在的最早用户 id。`httpx` 不在项目 venv 里，可以装到临时目录再加入 `sys.path`。
- 临时测试脚本放 `$env:TEMP`，不要放仓库目录，否则 `uvicorn --reload` 会重启服务。
- 控制台输出中文时设置 `PYTHONIOENCODING=utf-8`，并注意 PowerShell 重定向会生成 UTF-16 文件。

## 后续扩展

- Sub phase 等筛选、经典链接适配与合计需求见 [filters.md](filters.md)：Workspace 页面里改筛选器不会写入 URL，建议改用经典列表链接（筛选直接体现在 URL）；选项字段用内部值（Pre-Sales=1，Requests=2）。
- 取数口径不同的格子，只要给出对应的 ServiceNow 列表 URL 即可；如果不是 `simplelist` 页面，需要扩展 `parse_list_url`，或改成直接填表名 + encoded query。
- 同事（不同账号）的身份登录尚未实现，方案和已知事实见 [authentication.md](authentication.md) 的“未实现：用别人的账号登录”。
- 若要完全脱离浏览器，可向 ServiceNow 管理员申请只读 API 账号（OAuth）。
