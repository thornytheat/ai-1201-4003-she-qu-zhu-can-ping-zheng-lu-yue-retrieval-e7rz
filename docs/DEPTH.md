# 业务模块与运行边界

## 功能模块

| 模块 | 业务模块 | 功能 | 核心代码 | 单元测试 |
|---|---|---|---|---|
| M1 | voucher_intake | 解析请求、约束与可检索词 | `src/mealrelay/voucher_intake/interpretation.py` | `tests/test_voucher_intake.py` |
| M2 | counter_feed | 按发布时钟选择当前版本 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py` |
| M3 | meal_channels | 编制候选与来源证据 | `src/mealrelay/meal_channels/ranking_signals.py` | `tests/test_meal_channels.py` |
| M4 | stock_withdrawals | 过滤不符合执行约束的记录 | `src/mealrelay/stock_withdrawals/restrictions.py` | `tests/test_stock_withdrawals.py` |
| M5 | lunch_mix | 择优与明确降级 | `src/mealrelay/lunch_mix/ordering.py` | `tests/test_lunch_mix.py` |
| M6 | handoff_board | 产出操作回执并汇总 | `src/mealrelay/handoff_board/outcome.py` | `tests/test_handoff_board.py` |
| M7 | dish_aliases | 别称档案、生效索引与事件时钟 | `src/mealrelay/dish_aliases/service.py` | `tests/test_dish_aliases.py` |

## 退化边界

| 边界 | 输入 | 风险 | 处理 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 组合字符、全角符号与 Emoji 混排 | 重写前后无法定位原文 | 保留原文 Unicode 区间 | `src/mealrelay/voucher_intake/service.py` | `tests/test_voucher_intake.py::TestRequest::test_unicode_offsets` |
| TRAP-42 | 未来记录已到达但还未生效 | 提前参与结果 | 在读视图和候选来源按事件时间裁剪 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_future_record_is_absent_at_query_time` |
| TRAP-26 | 旧游标与新游标竞争发布 | 覆盖当班变更 | 事务内对比游标并拒绝旧写入 | `src/mealrelay/counter_feed/service.py` | `tests/test_counter_feed.py::TestEdition::test_stale_publication_is_rejected` |
| TRAP-54 | 规则或档案切换后复用旧检索结果 | 用旧来源生成新回执 | 当前来源摘要与可见列表共同标识，发布和回滚重算 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_version_replay_restores_old_index` |
| TRAP-43 | 召回源空集 | 除零或误发一个兜底条目 | 明确零覆盖与空召回 | `src/mealrelay/meal_channels/service.py` | `tests/test_meal_channels.py::TestCandidate::test_empty_corpus_remains_defined` |
| TRAP-23 | 临时限制结束时刻 | 相邻窗口被重复禁用 | 使用半开窗口 | `src/mealrelay/stock_withdrawals/contracts.py` | `tests/test_stock_withdrawals.py::TestGate::test_half_open_control_window` |
| TRAP-19 | 全局和单记录限制同时命中 | 规则顺序改变处理结果 | 统一按阶段过滤并对结果归因 | `src/mealrelay/stock_withdrawals/service.py` | `tests/test_stock_withdrawals.py::TestGate::test_overlapping_rules_are_order_independent` |
| TRAP-53 | 长短和空查询混合批请求 | 候选统计相互影响 | 独立计算候选和排序证据 | `src/mealrelay/handoff_board/service.py` | `tests/test_handoff_board.py::TestWorkflow::test_online_and_separate_batch_agree` |
| TRAP-61 | 一个叫法可能指两道菜 | 只报一道会猜错，两道都报又挤掉点名菜 | 别称召回全部目标；择优阶段先保点菜名命中的菜，别称-only 候选只填补余位 | `src/mealrelay/lunch_mix/ordering.py` | `tests/test_dish_aliases.py::TestAmbiguousAlias` |
| TRAP-62 | 停用别称后到达旧 upsert | 已停用叫法被重新启用 | 增量按事件时钟去重，迟到旧记录隔离不改状态 | `src/mealrelay/dish_aliases/service.py` | `tests/test_dish_aliases.py::TestAliasLifecycle::test_withdrawn_alias_is_not_reactivated_by_late_old_delta` |
| TRAP-63 | 普通领餐人用别称检索专供菜 | 越权看到专供菜或匹配理由 | 别称自身按角色过滤，目标再按餐品可见性裁剪，匹配理由同源裁剪 | `src/mealrelay/dish_aliases/contracts.py` | `tests/test_dish_aliases.py::TestAliasAuthorization` |
| TRAP-64 | 来单声明不吃某个别称 | 指引仍推荐该叫法所指的菜 | 在准入阶段按生效别称展开回避目标并拒绝，停用/不可见别称不产生约束 | `src/mealrelay/stock_withdrawals/restrictions.py` | `tests/test_dish_aliases.py::TestAliasAvoidance` |

运营员可使用 inspect 查看切换前后的诊断。人工处理、禁售和权限缺失由服务使用同一套查询链路产生。
