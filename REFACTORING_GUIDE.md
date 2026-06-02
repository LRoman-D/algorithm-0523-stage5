# 代码重构指南（已完成）

本项目已完成从单体脚本到模块化结构的重构，遵循：
- **不改动任何算法逻辑或参数**
- **数据与算法分离**
- **可读性/可维护性提升**

## 已完成模块

- ✅ `config.py`：全局配置参数（含 `SchedulingMode`）
- ✅ `models.py`：纯数据对象定义（`Vessel/Task/Port`）
- ✅ `utils.py`：通用工具函数
- ✅ `data_loader.py`：Excel 数据读取与预处理
- ✅ `evaluator.py`：成本计算与约束校验
- ✅ `initial_builder.py`：初始解生成
- ✅ `speed_optimizer.py`：航速优化
- ✅ `output_manager.py`：结果导出与可视化
- ✅ `alns/algorithm.py`：ALNS 主循环逻辑
- ✅ `alns/algorithm2.py`：联合优化版ALNS（耦合调度 + 航速联合优化）
- ✅ `alns/operators.py`：destroy/repair 算子（已从 `algorithm.py` 迁移集中管理）
- ✅ `main.py`：程序入口（智能排程 + ALNS + 航速优化 + 联合优化）
- ✅ `alns-api.py`：服务化接口（Flask）
- ✅ `experiment.py`：批量实验脚本（支持四种优化模式）

## 当前推荐入口

- **批处理/命令行**：运行 `code/main.py`
- **批量实验**：运行 `code/experiment.py`
- **服务接口**：运行 `code/alns-api.py`

## 清理说明

已删除旧单体文件（`initial_plan.py`、`ALNS_initial_plan.py`）以避免误用旧入口。

## 重构原则

1. **不改动任何算法逻辑或参数** - 所有函数实现必须保持原样
2. **数据与算法分离** - 数据对象在models.py，算法逻辑在各自模块
3. **提升可读性** - 通过模块化组织代码
4. **提升可更改性** - 各模块独立，便于修改

## 导入关系

```
main.py
├── data_loader.py (导入: models, utils, config)
├── evaluator.py (导入: models, utils, config)
├── initial_builder.py (导入: models, evaluator, utils, config)
├── speed_optimizer.py (导入: models, evaluator, utils, config)
├── output_manager.py (导入: models, evaluator, utils, config)
└── alns/
    ├── algorithm.py (导入: models, evaluator, initial_builder, config)
    ├── algorithm2.py (导入: models, evaluator, config, operators)
    └── operators.py (导入: models, evaluator, utils, config)
```

## 联合优化模式（joint_speed）

### 核心思想

在现有 ALNS 框架中新增第四类运行模式（与 min_cost / min_vessel / max_util 并列），实现"耦合调度 + 航速联合优化"。

**核心机制**：
- ALNS 仍只搜索"任务序列/插入结构"
- 在每一次解评估（objective 计算）时，嵌入航速优化
- 对当前 solution 生成 schedule → 对受影响船舶的空载 + 重载航段枚举多档速度
- 在满足时间连续性与 earliest_departure 约束下选取最低燃油成本
- 用"调速后的真实最小成本"作为 ALNS 的 objective

### 实现特性

1. **局部优化策略**
   - 记录 destroy/repair 阶段受影响的船舶代码
   - 仅对受影响船舶的相邻航段进行航速优化
   - 其余 plan 直接复用已有 speed/time，避免全量重算

2. **时间一致性保证**
   - 空载段调速时：固定 `arrival_at_load`，回推 `departure_time`
   - 同步更新所有后续时间节点（load_start → load_departure → arrival_unload → unload_start → completion_time）
   - 保证 plan 内部时间单调一致

3. **成本计算一致性**
   - `evaluator.calculate_travel_time_and_cost()` 优先使用 plan 中的 `optimized_empty_speed` / `optimized_loaded_speed`
   - 如果 plan 中已有燃油消耗和成本，直接使用（避免重复计算）
   - 确保 objective、KPI、导出结果口径一致

4. **解保存机制**
   - `_calculate_objective()` 返回 `(cost, optimized_solution)`
   - 在 accept/best 更新时，保存调速后的 solution
   - 最终返回的 schedule 确保是已调速版本

5. **时间限制调整**
   - 联合优化单次迭代包含航速优化，计算量更大
   - 在 `main.py` 中为 joint_speed 设置更长的 time_limit（默认2倍）
   - 保证与 min_cost 等模式具有可比的有效迭代次数

### 关键修复

1. ✅ **解保存问题**：确保保存的是调速后的 solution，而非原始 solution
2. ✅ **局部优化**：改为只优化受影响的船舶，避免每次全量优化导致迭代次数骤降
3. ✅ **时间同步**：空载调速时同步所有后续时间节点，保证 plan 内部时间链一致
4. ✅ **速度优先**：evaluator 优先使用 plan 中的优化速度，而非 vessel 默认速度
5. ✅ **导出一致性**：确保返回的 schedule 已包含最终 speed/travel_time/fuel_cost
6. ✅ **时间限制**：为 joint_speed 设置更长的 time_limit，保证搜索深度
7. ✅ **流程保证**：不再额外调用 SpeedOptimizer，speed_optimization_enabled=True 与实际行为一致

### 使用方式

在 `main.py` 中自动运行四种模式：
- `min_cost`：最小成本
- `min_vessels`：最少船舶
- `max_utilization`：最大利用率
- `joint_speed`：联合优化（耦合调度 + 航速联合优化）

在 `experiment.py` 中批量实验会自动包含联合优化模式的结果。

## 注意事项

- 所有迁移函数需要保持完全相同的实现（逻辑/参数不变）
- 需要更新所有导入语句
- 确保所有依赖关系正确
- 测试每个模块的功能是否正常
- 联合优化模式仅支持最小成本目标（min_cost）
