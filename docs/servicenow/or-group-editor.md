# OR 组编辑（条件库）

在条件库里直接修改 OR 组：多加一个 OR 项、去掉一个 OR 项，不用回 ServiceNow 重配再用链接导入。背景和条件库本身见 [condition-composer.md](condition-composer.md)。

## 需求

ServiceNow 上配出来的组合条件（例如 `Assigned to is A / B / C …` 用 or 连起来）在项目里是一个 OR 组，原文形如 `assigned_to=<id1>^ORassigned_to=<id2>^ORassigned_to=<id3>`。以前多加或少加一项，只能回 ServiceNow 重配、再导入。现在可以在项目里改。只处理 OR 组，不涉及 AND。

## 第一期（已完成）

在条件库的 ✎ 编辑区，条件被拆成一行一项：

- 每行 ✕ 去掉这一项（至少保留一项；要删整个条件用条件库的删除）。
- 底部的输入框 + 「＋ 添加 OR 项」：
  - 输入**名字**（输入框有下拉提示）：从已经读到名称的人员 / 选项里匹配，匹配上就写入对应的 sys_id。字段取这个组里的字段；组里有多个字段时先在下拉里选字段。
  - 输入**条件项原文**，如 `assigned_to=<sys_id>`：直接加入（要以字段名开头并带运算符，不能含 `^`）。
- 已经在组里的项不能重复加。
- 改动后出现「已修改，还没保存」，保存方式有两种：
  - **替换原条件**（有链接在用时显示为 **替换并更新 N 条链接**）：条件库里的这个条件变成新的原文，名称和备注带过去；所有用到它的已保存链接同步改写，**链接 id 不变**，表格单元格和公式里的引用不会断。有链接受影响时会先确认并列出链接名。
  - **另存为新条件**：新原文作为一个新条件（来源「手动」）加入，原条件和链接都不变。
- 没改项时，「保存」只保存名称和备注，和以前一样。
- 新加入的人员如果在显示里还是 ID，点条件库里的「读取名称」即可。

### 规则细节

- 新原文必须是合法的单个条件或 OR 组（`is_valid_unit`），长度 ≤ 1000；链接改写后必须仍是 ServiceNow 链接且 ≤ 4000。**任何一条受影响的链接改写失败，就整体不保存**。
- 新原文和库里已有的条件相同时：替换会合并到已有条件（旧条目删除，链接改指向它）；另存为会提示「条件库里已经有这个条件」。
- 链接里同一个条件出现两次时，改写后去重。
- 来源：被替换的条件如果是「链接」来源且没有链接在用，替换后改为「手动」（不会被「清理未使用」删掉）；合并到已有条件时，保留非「链接」的来源。
- 名称按原文存：替换时旧原文的名称带到新原文，旧原文没有其他条目使用时删掉旧名称。
- 只改同一张表的链接；`^NQ` 链接本来就不参与拆分，不会被改。
- simplelist 链接只替换末尾的查询，主机、应用路径、列表标题不变，`^ORDERBY…` 等其他部分保留。**经典链接按标准格式重建**（和「组合」一致），会丢掉查询以外的额外参数（如自定义 `sysparm_view`），不影响记录数。

## 实现

| 位置 | 内容 |
|---|---|
| [app/core/sn_query.py](../../app/core/sn_query.py) | `unit_terms` / `join_terms`（OR 组和项列表互转）、`term_labels`（每一项的原文、字段、可读文字）、`replace_unit`（改写链接里的一个条件） |
| [app/routers/servicenow/links.py](../../app/routers/servicenow/links.py) | 条件库响应里每个条件多了 `terms`；`POST /api/servicenow/conditions/replace`（`mode` = `replace` / `copy`，带 `name`、`note`；返回新的库、新原文、改写的链接数）；`GET /api/servicenow/conditions/value-options?table=&field=`（该字段已读到名称的值，来自 `servicenow_value_names`） |
| `frontend/src/ConditionLibrary.jsx` | 编辑区的 `renderEditor`、`addTerm`、`applyTerms`；改写链接后调用 `onLinksChanged`（= `useSnLinks().reload`）刷新常用链接 |
| `frontend/src/ServiceNowTables.css` | `.sn-lib-terms*` 样式 |
| [test_sn_condition_edit.py](../../test_sn_condition_edit.py) | 项的互转、链接改写（simplelist / 经典 / 去重 / 不支持）、替换 / 另存 / 合并 / 失败不保存、值选项 |

测试：`.\.venv\Scripts\python.exe -m pytest test_sn_condition_edit.py -q`。

验证状态：后端和链接改写有自动测试，前端构建通过；**界面没有在浏览器里逐项点过**，上线前建议走一遍：打开 OR 组的 ✎、加一项、去一项、替换并更新链接、另存为新条件、输入未知名字时的提示。

## 第二期（待做）

目标：新加的人不用事先出现在任何条件里，也不用手抄 sys_id。

1. **按名字查人**：worker 增加一个子命令（参考 `names`，见 [servicenow_worker.py](../../servicenow_worker.py)），用已登录的 Edge 身份调 `/api/now/table/sys_user?sysparm_query=nameLIKE<关键字>&sysparm_fields=sys_id,name,user_name&sysparm_limit=20`，返回候选。字段是引用字段时，目标表取自 `/api/now/ui/meta/<表>` 的字段引用表（不一定是 `sys_user`，如 `assignment_group` 是 `sys_user_group`）。后端新增一个流式接口（类似 `/conditions/names/stream`），前端在「添加 OR 项」旁加「在 ServiceNow 里搜」，选中后写入 `field=<sys_id>`，并把名字存进 `servicenow_value_names`（`_store_value_names`），这样显示直接是名字。
2. **改某一项的值 / 运算符**：现在只能删了再加。可以让每一项可编辑：字段只读、运算符下拉（＝ / ≠ / 包含 …）、值用同样的查找。
3. **拖动排序**（可选）：OR 组项的顺序不影响结果，只影响显示，优先级低。
4. **前端自动化测试**：项目目前没有前端测试，可以先给 `joinTerms` / `addTerm` 抽成纯函数再测。

需要注意的约束：

- 条件的身份是「表 + 原文」，名称、备注、使用统计、勾选都按原文存，所以任何编辑都等于换原文，要走 `replace` / `copy` 这条路径，别直接改库里的 `raw`。
- 后端的校验一律用 `is_valid_unit`；一次最多 60 个条件、条件长度 ≤ 1000、链接 ≤ 4000。
- 值的名字只用于显示，不能参与条件原文的比较。
