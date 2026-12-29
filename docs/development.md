# Home Agent 开发手册

## 先判断数据归属

**OpenViking 是唯一记忆系统。** 以[架构设计中的记忆与业务状态边界](design.md#记忆与业务状态的边界)为准。开发前先写清楚谁可以读、谁负责更新、撤回后哪些入口必须同步消失。

| 要回答的问题 | 读取位置 | 实现入口 |
|---|---|---|
| “我上周私聊发的附件里有什么？” | 本人的个人空间，仅在本人授权范围内使用 | 个人助手 |
| “麦克，听写我共享的错题”“那份通知怎么说？” | 家庭 OpenViking 的 `resources/family-notes/` | [FamilyNotes](../src/home_agent/family_notes.py)、[home-mcp](../src/home_agent/home_mcp.py) 和本机管理页 |
| “家里平时喜欢去哪？” | 家庭 OpenViking 的长期记忆 | 麦克原生记忆。免唤醒收录使用 [OpenVikingAutoMemoryClient](../src/home_agent/auto_capture.py) |
| “今天几点接孩子？”“买菜清单还有什么？” | SQLite 中当前生效的业务状态 | [HouseholdStore](../src/home_agent/home_store.py) |

即使把错题拆成题干、答案、科目，也不能把它变成 SQLite 业务表。判断方法是断开 OpenViking 后，应用能否从其他存储拼出这份记忆。如果能，就存在第二份可用于回答的副本。检查范围包括历史表、审计字段、JSON、检索索引和持久缓存。

## 实现和评审

1. **确认共享范围。** 在本人微信私聊中，只提炼明确供家庭使用的内容。范围不明先问，明确私存则不共享。需要补录时只找本人指定的资料。禁止整库同步和扫描历史私聊。访客模式下客厅停止共享资料读写和自动收录。
2. **使用家庭连接。** 复用 [FamilyOpenViking](../src/home_agent/family_openviking.py) 解析 `homeagent.ovConfig` 并核对服务返回的身份。不要拼接固定用户、尝试个人助手配置或另设默认服务。读、写、撤回都要检查目标目录。
3. **让各入口看到同一版本。** 共享资料通过 `save_family_notes(shareable=true)`、`find_family_notes` 和 `delete_family_note` 操作。检索命中后回读现有正文。更正或撤回前重新核对编号和版本，遇到冲突先重新查询。撤回后不能从个人原件、旧对话或旧索引恢复答案。
4. **区分资料与执行结果。** 学校通知有明确安排时，一次提交 `notes` 和 `school_changes`。先校验，再写入并回读家庭资料，最后在 SQLite 事务中更新日程和课表。资料失败时不执行安排。安排失败时返回已保存的资料编号与失败原因，按原内容重试，避免重复排程。仅撤回通知摘要会保留已生效的安排。
5. **处理故障。** 记忆不可用时明确提示，不能返回假成功或伪装成查无记录。独立业务可以继续。免唤醒收录默认关闭，开启后软记忆只写家庭 `memories/<类别>/auto-capture/`。SQLite 仅记编号、类别、URI、时间和状态。管理页按需回读，删除确认后才标为已撤回。批量操作分别统计成功和失败，失败项可以重试。

旧版自动收录审计行可能含有历史文本。新代码忽略这些内容，不自动清理。旧版共享资料表的[迁移步骤](config-guide.md#家庭共享资料连接和升级)仅适用于 `family_notes`。迁移和部署不属于回归测试。

## 记忆回归测试

在仓库根目录使用 Python 3.11。下列测试只需标准库，使用临时 SQLite 和模拟的 OpenViking HTTP 接口。

```bash
PYTHONPATH=src:tests python3 -B -S -m unittest \
  test_family_notes_mcp test_family_notes_concurrency test_migrate_family_notes \
  test_auto_capture_memory test_home_mcp_setup test_weixin_review test_household_intake
```

[GitHub Actions](../.github/workflows/memory.yml) 在推送和拉取请求时运行这一组。测试覆盖微信和客厅共享、更正与撤回、常规操作不访问旧 SQLite 表、通知与日程分离、服务故障与身份不符、自动收录不复制正文、撤回失败后重试。新增记忆入口时要补上相同的行为测试。

涉及学校联动、管理页或语音收录时，在项目虚拟环境中补跑以下测试。完整测试命令见 [README](../README.md#开发与测试)。

```bash
PYTHONPATH=src:tests HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  .venv/bin/python -B -m unittest test_school_notice test_school_dismissal test_auto_capture test_admin_web
```

提交前核对故障提示、数据库实际内容和各入口的查询结果。测试中使用虚构资料，不把真实家庭资料、密钥或服务配置提交到仓库。
