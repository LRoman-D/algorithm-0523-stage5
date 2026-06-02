# -*- coding: utf-8 -*-

"""
完整的ALNS (Adaptive Large Neighborhood Search) 优化船舶调度系统
基于原有的智能排程算法，使用ALNS进行进一步优化

说明：本文件内容从 `ALNS_initial_plan.py` 复制而来，仅做导入路径调整，不改动算法逻辑/参数。
"""

import copy
import random
import math
from collections import defaultdict
import time
import matplotlib.pyplot as plt
try:
    from tqdm import tqdm  # pyright: ignore[reportMissingModuleSource]
except ImportError:
    # 如果tqdm未安装，创建一个简单的占位符
    class tqdm:
        def __init__(self, *args, **kwargs):
            pass
        def update(self, n=1):
            pass
        def set_postfix(self, **kwargs):
            pass
        def close(self):
            pass

from config import SchedulingMode  # 导入调度方案类
from alns import operators as alns_operators


class LexObjective:
    """字典序目标值。

    按优先级从高到低排列三个分量：
        1. marine_unsched：未排的海洋油订单数量（硬约束，数量越少越好）
        2. other_unsched ：未排的其他订单数量（准硬约束，数量越少越好）
        3. cost          ：不含漏排惩罚的调度目标值（越小越好）

    比较规则：标准字典序。使用本类取代"巨额惩罚加总"的做法，
    可以避免 cost 维度被 1000× 量级的漏排惩罚压垮，让 ALNS 在迭代中
    真正优化 cost，同时保持"marine/其他订单尽量排上"的硬/准硬约束语义。

    - 用于 `__format__`/`__float__` 时暴露的是 cost 分量（便于绘图/日志）。
    - 用于 `<`, `<=`, `==` 等比较时走字典序。
    """

    __slots__ = ('marine_unsched', 'other_unsched', 'cost')

    def __init__(self, marine_unsched, other_unsched, cost):
        self.marine_unsched = marine_unsched
        self.other_unsched = other_unsched
        self.cost = cost

    @classmethod
    def worst(cls):
        """初始化/占位用的最差值。"""
        return cls(float('inf'), float('inf'), float('inf'))

    def _key(self):
        return (self.marine_unsched, self.other_unsched, self.cost)

    def __lt__(self, other):
        if isinstance(other, LexObjective):
            return self._key() < other._key()
        return NotImplemented

    def __le__(self, other):
        if isinstance(other, LexObjective):
            return self._key() <= other._key()
        return NotImplemented

    def __gt__(self, other):
        if isinstance(other, LexObjective):
            return self._key() > other._key()
        return NotImplemented

    def __ge__(self, other):
        if isinstance(other, LexObjective):
            return self._key() >= other._key()
        return NotImplemented

    def __eq__(self, other):
        if isinstance(other, LexObjective):
            return self._key() == other._key()
        return NotImplemented

    def __hash__(self):
        return hash(self._key())

    def __float__(self):
        return float(self.cost)

    def __format__(self, spec):
        # 支持 f'{obj:.0f}' 这类对 cost 的格式化
        if spec == '' or spec == 's':
            return self.__repr__()
        return format(float(self.cost), spec)

    def __repr__(self):
        return (f"Lex(m={self.marine_unsched},o={self.other_unsched},"
                f"cost={self.cost:.0f})")


class ALNSOptimizer:
    """ALNS优化器"""

    def __init__(self, vessels, tasks, ports, distances, initial_schedule, scheduling_mode=SchedulingMode.MIN_COST, draft_data=None):
        self.vessels = vessels
        self.tasks = tasks
        self.ports = ports
        self.distances = distances
        self.draft_data = draft_data
        self.all_tasks = {task.id: task for task in tasks}
        self.scheduling_mode = scheduling_mode
        self.vessel_codes = [v.code for v in self.vessels]
        self._preload_task_ports()
        # 港口映射
        from utils import create_port_to_navigation_mark_mapping
        self.port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

        # ALNS参数
        self.destroy_operators = []   #破环算子
        self.repair_operators = []   #修复算子
        self.operator_weights = {}   #算子权重
        self.operator_usage = {}   #算子使用次数
        self.operator_scores = {}   #算子得分

        # 模拟退火参数（MAX_TCE模式目标函数量级较小，需要降低温度以匹配信号强度）
        if scheduling_mode == SchedulingMode.MAX_TCE:
            self.initial_temperature = 50
            self.min_temperature = 0.01
        else:
            self.initial_temperature = 1000
            self.min_temperature = 0.1
        self.cooling_rate = 0.99
        self.temperature = self.initial_temperature
        self.cooling_interval = 80

        # 权重更新参数
        self.weight_decay = 0.8
        self.weight_update_frequency = 50
        self.iteration_since_update = 0

        # 分数设置
        self.score_best = 100  # 找到新的最优解
        self.score_better = 50  # 找到更好的解
        self.score_accepted = 20  # 解被接受但不是更好的
        self.score_rejected = 1  # 解被拒绝

        # 当前和最优解
        self.current_solution = None
        self.best_solution = None
        self.current_objective = LexObjective.worst()
        self.best_objective = LexObjective.worst()

        # 初始化
        self._initialize_operators()
        self._set_initial_solution(initial_schedule)
    def _preload_task_ports(self):
        """预加载所有任务相关的港口信息"""
        for task in self.tasks:
            # 确保装货港和卸货港都已加载
            self._get_port_with_default(task.load_port)
            self._get_port_with_default(task.unload_port)

    def _get_port_with_default(self, port_name):
        """获取港口信息，如果不存在则创建默认港口"""
        if port_name in self.ports:
            return self.ports[port_name]

        # 尝试模糊匹配
        for stored_key in self.ports.keys():
            if port_name in stored_key or stored_key in port_name:
                return self.ports[stored_key]

        # 都匹配不上才创建默认港口
        from utils import create_default_port
        default_port = create_default_port(port_name, self.vessel_codes)
        self.ports[port_name] = default_port
        return default_port

    def _initialize_operators(self):
        """初始化destroy和repair操作符"""
        # Destroy操作符
        self.destroy_operators = [
            self._destroy_random,
            self._destroy_worst_cost,
            self._destroy_related_routes,
            self._destroy_time_window,
            self._destroy_by_vessel,
            self._destroy_unscheduled_only  # 专门处理未分配任务
        ]
        # MAX_TCE模式：增加定向破坏算子，拆除TCE最低的船舶
        if self.scheduling_mode == SchedulingMode.MAX_TCE:
            self.destroy_operators.append(self._destroy_worst_tce_vessel)

        # Repair操作符
        self.repair_operators = [
            self._repair_best_position,
            self._repair_regret,
            self._repair_with_ejection_chain,
        ]

        # 初始化权重和统计
        all_operators = self.destroy_operators + self.repair_operators
        for op in all_operators:
            self.operator_weights[op.__name__] = 1.0
            self.operator_usage[op.__name__] = 0
            self.operator_scores[op.__name__] = 0

    def _set_initial_solution(self, initial_schedule):
        """设置初始解"""
        self.current_solution = self._convert_schedule_to_solution(initial_schedule)
        self.best_solution = copy.deepcopy(self.current_solution)
        self.current_objective = self._calculate_objective(self.current_solution)
        self.best_objective = self.current_objective

        print(f"ALNS初始化完成，初始目标: cost={self.current_objective.cost:.2f} "
              f"(marine漏排={self.current_objective.marine_unsched}, "
              f"其他漏排={self.current_objective.other_unsched})")
        print(f"初始解状态: 已分配 {self._count_scheduled_tasks(self.current_solution)} 个任务, "
              f"未分配 {len(self.current_solution.get('unscheduled', []))} 个任务")

    def _convert_schedule_to_solution(self, schedule):
        """将调度转换为解表示"""
        solution = {}
        scheduled_tasks = set()

        # 转换已分配的任务
        for vessel_code, plans in schedule.items():
            solution[vessel_code] = []
            for plan in plans:
                solution[vessel_code].append(plan)
                scheduled_tasks.add(plan['task_id'])

        # 记录未调度的任务
        unscheduled = []
        for task in self.tasks:
            if task.id not in scheduled_tasks:
                unscheduled.append(task.id)

        solution['unscheduled'] = unscheduled
        return solution

    def _calculate_objective(self, solution):
        """计算目标函数值 (总成本 + 未分配任务惩罚)"""
        from evaluator import (
            calculate_task_cost,
            calculate_actual_scheduling_period_hours,
            refresh_region_adaptation_metrics,
        )

        from evaluator import _resolve_fuel_price
        SCHEDULING_PERIOD_HOURS = calculate_actual_scheduling_period_hours(solution, self.vessels)

        total_task_cost = 0
        post_task_idle_cost_total = 0
        pre_task_idle_cost_total = 0
        unused_vessel_idle_cost_total = 0

        # MAX_TCE模式额外需要的变量
        total_revenue = 0
        total_variable_cost = 0
        total_voyage_days = 0

        #统计船舶使用情况
        used_vessels = 0
        vessel_task_counts = {}

        # 获取所有已调度的船舶代码
        scheduled_vessel_codes = {code for code in solution.keys() if code != 'unscheduled'}

        # 处理未使用的船舶（空船）
        for vessel in self.vessels:
            if vessel.code not in scheduled_vessel_codes or not solution.get(vessel.code, []):
                # 空船：计算整个周期的空闲燃油消耗
                period_start = max(0, vessel.eta if vessel.eta else 0)
                idle_hours = SCHEDULING_PERIOD_HOURS - period_start
                if idle_hours > 0:
                    idle_days = idle_hours / 24
                    idle_consumption = vessel.ballast_idle_cons * idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    unused_vessel_idle_cost_total += idle_consumption * fuel_price

        for vessel_code, plans in solution.items():
            if vessel_code == 'unscheduled':
                continue

            vessel = next(v for v in self.vessels if v.code == vessel_code)

            if plans: #船舶有任务
                used_vessels += 1
                vessel_task_counts[vessel_code] = len(plans)

                # 计算第一个任务的前置等待成本（从周期开始或船舶可用时间到第一个任务开始）
                first_task_departure = plans[0]['departure_time']
                period_start = max(0, vessel.eta if vessel.eta else 0)
                if first_task_departure > period_start:
                    pre_task_idle_hours = first_task_departure - period_start
                    pre_task_idle_days = pre_task_idle_hours / 24
                    pre_task_idle_consumption = vessel.ballast_idle_cons * pre_task_idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    pre_task_idle_cost_total += pre_task_idle_consumption * fuel_price

                # 计算月末等待成本（使用 ballast_idle_cons）
                last_task_end = plans[-1]['completion_time']
                if last_task_end < SCHEDULING_PERIOD_HOURS:
                    post_task_idle_hours = SCHEDULING_PERIOD_HOURS - last_task_end
                    post_task_idle_days = post_task_idle_hours / 24
                    post_task_idle_consumption = vessel.ballast_idle_cons * post_task_idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    post_task_idle_cost_total += post_task_idle_consumption * fuel_price

            for i, plan in enumerate(plans):
                # 成本计算
                cost_result = calculate_task_cost(plan, self.ports, self.vessel_codes)
                task_cost = cost_result['task_cost']
                region_bonus = refresh_region_adaptation_metrics(
                    plan, score_anchor=cost_result['task_cost']
                )
                task_cost -= region_bonus
                # 对于第一个任务，减去其 inter_voyage_waiting_cost，因为我们已经用前置等待成本替代了
                if i == 0:
                    first_task_inter_voyage_cost = plan.get('inter_voyage_waiting_cost', 0)
                    if first_task_inter_voyage_cost > 0:
                        task_cost -= first_task_inter_voyage_cost
                total_task_cost += task_cost

                # MAX_TCE模式：累计收入和航次天数
                if self.scheduling_mode == SchedulingMode.MAX_TCE:
                    total_revenue += plan.get('task_revenue', 0)
                    total_variable_cost += max(
                        0,
                        plan.get('variable_cost', cost_result['task_cost']) - region_bonus
                    )
                    # 航次天数：当前航次结束时间 - 上一航次结束时间
                    if i == 0:
                        # 第一个航次：从船舶可用时间（或0）到任务完成时间
                        voyage_start = max(0, vessel.eta if vessel.eta else 0)
                    else:
                        # 后续航次：从上一航次结束时间开始
                        voyage_start = plans[i - 1]['completion_time']
                    voyage_days = (plan['completion_time'] - voyage_start) / 24
                    total_voyage_days += voyage_days

        # 计算所有船舶的固定成本（按实际调度周期）
        actual_period_days = SCHEDULING_PERIOD_HOURS / 24
        total_daily_fixed_cost = 0
        for vessel in self.vessels:
            vessel_daily_fixed_cost = vessel.daily_fixed_cost * actual_period_days
            total_daily_fixed_cost += vessel_daily_fixed_cost

        # 总成本 = 任务相关成本 + 所有船舶固定成本 + 前置等待成本 + 月末等待成本 + 空船空闲成本
        total_cost = (total_task_cost + total_daily_fixed_cost + 
                     pre_task_idle_cost_total + post_task_idle_cost_total + 
                     unused_vessel_idle_cost_total)

        # 未调度任务按类型分组统计（用于字典序目标）
        #   - marine 漏排：硬约束维度（必须排上）
        #   - other 漏排 ：准硬约束维度（client/yuanhaijingcheng/product_oil/sporadic 等）
        marine_unsched = 0
        other_unsched = 0
        for task_id in solution.get('unscheduled', []):
            task = self.all_tasks[task_id]
            if task.task_type == 'marine':
                marine_unsched += 1
            else:
                other_unsched += 1

        # 根据调度模式计算 cost 分量（不再加漏排惩罚——漏排由字典序前两维承载）
        if self.scheduling_mode == SchedulingMode.MIN_COST:
            # 总成本最低
            cost = total_cost

        elif self.scheduling_mode == SchedulingMode.MIN_VESSELS:
            # 使用船舶最少：最小化使用的船舶数量，同时考虑成本
            vessel_penalty = used_vessels * 10000000
            cost = vessel_penalty + total_cost

        elif self.scheduling_mode == SchedulingMode.MAX_UTILIZATION:
            # 船舶利用率最高：最大化使用船舶数量，同时考虑成本
            vessel_bonus = -used_vessels * 10000000
            cost = vessel_bonus + total_cost

        elif self.scheduling_mode == SchedulingMode.MAX_TCE:
            # 船队TCE最高：最大化 (总收入 - 总变动成本) / 总航次天数
            if total_voyage_days > 0:
                fleet_tce = (total_revenue - total_variable_cost) / total_voyage_days
            else:
                fleet_tce = 0
            # ALNS最小化目标，取负值使其最大化TCE
            cost = -fleet_tce

        else:
            cost = total_cost

        return LexObjective(marine_unsched, other_unsched, cost)

    def _count_scheduled_tasks(self, solution):
        """统计已分配任务数量"""
        return sum(len(plans) for vessel_code, plans in solution.items() if vessel_code != 'unscheduled')

    def _is_task_protected(self, task_id, protection_threshold=3):
        """判断任务是否需要保护（可用船舶数量少于阈值）"""
        return alns_operators.is_task_protected(self, task_id, protection_threshold)

    def _filter_protected_tasks(self, task_list, protection_threshold=3):
        """从任务列表中过滤掉受保护的任务"""
        return alns_operators.filter_protected_tasks(self, task_list, protection_threshold)


    # =================== DESTROY 操作符 ===================

    def _destroy_random(self, solution, destroy_size, protection_threshold=3):
        """随机移除任务"""
        return alns_operators.destroy_random(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_worst_cost(self, solution, destroy_size, protection_threshold=3):
        """移除成本最高的任务"""
        return alns_operators.destroy_worst_cost(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_related_routes(self, solution, destroy_size, protection_threshold=3):
        """移除相关路线的任务"""
        return alns_operators.destroy_related_routes(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_time_window(self, solution, destroy_size, protection_threshold=3):
        """移除特定时间窗口的任务"""
        return alns_operators.destroy_time_window(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_by_vessel(self, solution, destroy_size, protection_threshold=3):
        """移除特定船舶的所有任务"""
        return alns_operators.destroy_by_vessel(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_worst_tce_vessel(self, solution, destroy_size, protection_threshold=3):
        """移除单船TCE最低的船舶的所有任务（MAX_TCE专用）"""
        return alns_operators.destroy_worst_tce_vessel(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )

    def _destroy_unscheduled_only(self, solution, destroy_size, protection_threshold=3):
        """专门处理未分配任务的操作符，不移除已分配任务"""
        return alns_operators.destroy_unscheduled_only(
            solution, destroy_size, protection_threshold,
            optimizer=self
        )


    # =================== REPAIR 操作符 ===================

    def _repair_best_position(self, solution, tasks_to_repair):
        """最佳位置修复：优先处理指定船舶任务，然后处理非指定船舶任务"""
        return alns_operators.repair_best_position(
            solution, tasks_to_repair,
            optimizer=self
        )

    def _sort_vessels_by_mode(self, vessels, current_solution):
        # 根据调度模式对船舶进行排序
        return alns_operators.sort_vessels_by_mode(self, vessels, current_solution)

    def _repair_regret(self, solution, tasks_to_repair):
        """遗憾修复：优先处理指定船舶任务，然后用遗憾算法处理非指定船舶任务"""
        return alns_operators.repair_regret(
            solution, tasks_to_repair,
            optimizer=self
        )

    def _repair_with_ejection_chain(self, solution, tasks_to_repair):
        """Ejection chain 修复：贪心修复 + 为漏排的 marine 任务执行驱逐链。
        允许驱逐非 marine 任务为 marine 腾出位置，确保 marine 尽可能被排上。
        链深度默认 2（保守），可通过修改 max_chain_depth 参数调整。
        """
        return alns_operators.repair_with_ejection_chain(
            solution, tasks_to_repair,
            optimizer=self,
            max_chain_depth=2
        )

    # =================== 辅助方法 ===================

    def _is_vessel_suitable(self, vessel, task):
        """检查船舶是否适合任务"""
        # 1.如果指定了船舶，跳过所有可行性检查，直接判断是否为指定船舶
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            # 支持多个指定船舶（用逗号、分号等分隔）
            assigned_vessels = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；', ',').replace(
                ';', ',').split(',')
            assigned_vessels = [v.strip() for v in assigned_vessels if v.strip()]

            # 如果当前船舶在指定船舶列表中，直接返回True，跳过所有其他检查
            for assigned in assigned_vessels:
                if vessel.name == assigned or vessel.code == assigned:
                    return True
            return False  # 不在指定船舶列表中

        # 2.非指定船舶的常规检查
        if vessel.dwt < task.volume:
            return False

        # 检查任务是否允许该船舶类型
        if hasattr(task, 'allowed_vessels') and task.allowed_vessels:
            if vessel.code not in task.allowed_vessels:
                return False

        load_port = self._get_port_with_default(task.load_port)
        unload_port = self._get_port_with_default(task.unload_port)

        if load_port and load_port.allowed_vessels:
            if vessel.code not in load_port.allowed_vessels:
                return False

        if unload_port and unload_port.allowed_vessels:
            if vessel.code not in unload_port.allowed_vessels:
                return False

        if hasattr(task, 'allowed_vessels') and task.allowed_vessels:
            if vessel.code not in task.allowed_vessels:
                return False

        # 添加水深限制检查
        if self.draft_data:
            from utils import get_max_cargo_by_draft_limit
            # 检查装货港水深限制
            if load_port and hasattr(load_port, 'max_draft') and load_port.max_draft:
                try:
                    port_max_draft = float(load_port.max_draft)
                    max_cargo_at_load = get_max_cargo_by_draft_limit(vessel.type, port_max_draft,
                                                                     self.draft_data)
                    if max_cargo_at_load < task.volume:
                        return False
                except(ValueError, TypeError):
                    pass

            # 检查卸货港水深限制
            if unload_port and hasattr(unload_port, 'max_draft') and unload_port.max_draft:
                try:
                    port_max_draft = float(unload_port.max_draft)
                    max_cargo_at_unload = get_max_cargo_by_draft_limit(vessel.type, port_max_draft,
                                                                       self.draft_data)
                    if max_cargo_at_unload < task.volume:
                        return False
                except (ValueError, TypeError):
                    pass

        # 新增：检查空载距离是否超过300海里
        try:
            from evaluator import get_distance_between_ports, MAX_EMPTY_DISTANCE
            # 获取船舶当前位置
            vessel_available_time, vessel_location = vessel.get_available_time_at(task.earliest_load_time - 150)

            empty_distance = get_distance_between_ports(
                vessel_location, task.load_port, self.distances, self.port_to_mark_mapping
            )
            if empty_distance is not None and empty_distance > MAX_EMPTY_DISTANCE:
                return False
        except Exception:
            pass  # 如果计算失败，不因此拒绝

        # 不可用时段保守剪枝（与 evaluator.is_vessel_suitable 第 7 项等价）
        if getattr(vessel, 'unavailable_periods', None):
            if vessel.is_window_fully_inside_unavailable(
                task.earliest_load_time, task.latest_load_time
            ):
                return False

        return True

    def _find_insertion_options(self, vessel, task, current_plans):
        """找到任务在船舶中的所有可行插入位置"""
        from evaluator import calculate_optimal_departure_time_from_location

        # 确保任务的港口信息已加载
        self._get_port_with_default(task.load_port)
        self._get_port_with_default(task.unload_port)

        options = []

        # 如果船舶没有任务，直接计算
        if not current_plans:
            available_time = vessel.eta
            location = vessel.eta_terminal

            plan = calculate_optimal_departure_time_from_location(
                vessel, self.vessel_codes, task, self.ports,
                self.distances, location, available_time, None,
                port_to_navigation_mark_mapping=self.port_to_mark_mapping
            )

            if plan:
                # 不可用时段精确校验：[departure_time, completion_time] 与任一不可用段严格重叠则拒绝
                if getattr(vessel, 'unavailable_periods', None) and vessel.is_unavailable_during(
                    plan.get('departure_time'), plan.get('completion_time')
                ):
                    return options  # 该船不可用，返回空
                cost = self._calculate_insertion_cost_with_mode(vessel, plan, has_existing_tasks=False)
                options.append({
                    'position': 0,
                    'plan': plan,
                    'cost': cost
                })
        else:
            # 尝试在每个位置插入
            for pos in range(len(current_plans) + 1):
                insertion_option = self._validate_insertion_at_position(vessel, task, current_plans, pos)
                if insertion_option:
                    #根据调度模式调整成本
                    adjusted_cost = self._calculate_insertion_cost_with_mode(vessel, insertion_option['plan'], has_existing_tasks=True)
                    insertion_option['cost'] = adjusted_cost
                    options.append(insertion_option)

        return options

    def _validate_insertion_at_position(self, vessel, task, current_plans, position):
        """验证在指定位置插入任务的完整可行性"""
        from evaluator import calculate_optimal_departure_time_from_location

        # 创建测试计划序列
        test_plans = current_plans.copy()

        # 1. 计算新任务的执行计划
        if position == 0:
            start_time = vessel.eta
            start_location = vessel.eta_terminal
        else:
            prev_plan = current_plans[position - 1]
            start_time = prev_plan['completion_time']
            start_location = prev_plan['final_location']

        vessel_codes = [v.code for v in self.vessels]
        new_plan = calculate_optimal_departure_time_from_location(
            vessel, self.vessel_codes, task, self.ports,
            self.distances, start_location, start_time, None,
            port_to_navigation_mark_mapping=self.port_to_mark_mapping
        )

        if not new_plan:
            return None

        # 2. 插入新计划到测试序列
        test_plans.insert(position, new_plan)

        # 3. 验证并重新计算后续任务
        adjusted_plans = []
        current_location = vessel.eta_terminal
        current_time = vessel.eta

        for i, plan in enumerate(test_plans):
            if i == position:
                # 新插入的任务
                adjusted_plans.append(plan)
                current_location = plan['final_location']
                current_time = plan['completion_time']
            else:
                original_plan = plan

                # 保存原始的航行时间（这些不应该变）
                original_empty_travel = original_plan.get('empty_travel_time', 0)
                original_loaded_travel = original_plan.get('loaded_travel_time', 0)

                if (original_plan.get('start_location') != current_location or
                        original_plan['departure_time'] < current_time):

                    # 重新计算
                    task_obj = self.all_tasks.get(original_plan['task_id'])
                    # 锁定航次（货源拆分结果）不允许在前置任务变化后被重算
                    if task_obj is None or getattr(task_obj, 'is_prelocked', False):
                        return None
                    recalculated_plan = calculate_optimal_departure_time_from_location(
                        vessel, self.vessel_codes, task_obj, self.ports,
                        self.distances, current_location, current_time, None,
                        port_to_navigation_mark_mapping=self.port_to_mark_mapping
                    )

                    if not recalculated_plan:
                        return None

                    # 验证航行时间没有改变（除非起始位置改变）
                    if original_plan.get('start_location') == current_location:
                        # 起始位置没变，空载航行时间应该相同
                        if abs(recalculated_plan['empty_travel_time'] - original_empty_travel) > 0.01:
                            print(f"警告: 任务{original_plan['task_id']}空载航行时间异常变化")

                    # 重载航行时间永远不应该变（同样的装卸港）
                    if abs(recalculated_plan['loaded_travel_time'] - original_loaded_travel) > 0.01:
                        print(f"错误: 任务{original_plan['task_id']}重载航行时间不应该改变!")
                        print(f"  原始: {original_loaded_travel:.2f}h")
                        print(f"  重算: {recalculated_plan['loaded_travel_time']:.2f}h")
                        # 强制使用原始值
                        recalculated_plan['loaded_travel_time'] = original_loaded_travel

                    adjusted_plans.append(recalculated_plan)
                    current_location = recalculated_plan['final_location']
                    current_time = recalculated_plan['completion_time']
                else:
                    # 无需调整
                    adjusted_plans.append(original_plan)
                    current_location = original_plan['final_location']
                    current_time = original_plan['completion_time']

        # 4. 最终验证整个序列的时间连续性
        for i in range(1, len(adjusted_plans)):
            prev_plan = adjusted_plans[i - 1]
            curr_plan = adjusted_plans[i]

            # 检查时间冲突
            if curr_plan['departure_time'] < prev_plan['completion_time']:
                return None

            # 检查位置连续性
            if curr_plan.get('start_location') != prev_plan['final_location']:
                return None

        # 4b. 不可用时段精确校验：新插入 + 重算后的每个任务都不能与不可用段重叠
        if getattr(vessel, 'unavailable_periods', None):
            for plan in adjusted_plans:
                if vessel.is_unavailable_during(
                    plan.get('departure_time'), plan.get('completion_time')
                ):
                    return None

        # 5. 计算插入成本（包含对后续任务的影响）
        total_cost = self._calculate_insertion_cost_with_mode(vessel, new_plan)

        # 计算后续任务重新安排的额外成本
        for i, adjusted_plan in enumerate(adjusted_plans):
            if i != position:  # 排除新插入的任务
                original_plan = current_plans[i if i < position else i - 1]
                if adjusted_plan != original_plan:
                    # 有变化，计算额外成本
                    additional_cost = (adjusted_plan.get('total_waiting_time', 0) -
                                       original_plan.get('total_waiting_time', 0))
                    total_cost += additional_cost

        return {
            'position': position,
            'plan': new_plan,
            'cost': total_cost,
            'adjusted_plans': adjusted_plans  # 保存完整的调整后计划序列
        }

    def _calculate_insertion_cost_with_mode(self, vessel, plan, has_existing_tasks=False):
        """计算插入成本"""
        from evaluator import calculate_task_cost, refresh_region_adaptation_metrics

        #计算成本
        cost_result = calculate_task_cost(plan, self.ports, self.vessel_codes)
        base_cost = cost_result['task_cost']
        base_cost -= refresh_region_adaptation_metrics(plan, score_anchor=cost_result['task_cost'])

        #根据调度模式调整成本
        if self.scheduling_mode == SchedulingMode.MIN_VESSELS:
            if not has_existing_tasks:
                base_cost += 10000000

                # 高优先级船舶惩罚更大，低优先级船舶惩罚更小（优先使用低优先级船舶）
                vessel_priority = getattr(vessel, 'priority', 2)
                if vessel_priority == 1:  # 高优先级船舶
                    base_cost += 5000000  # 增加额外惩罚，让其更难被选择
                # priority=2的船舶保持原有惩罚，相对更容易被选择

        elif self.scheduling_mode == SchedulingMode.MAX_UTILIZATION:
            if not has_existing_tasks:
                base_cost -= 10000000

        return base_cost

    def _insert_task_in_solution(self, solution, vessel_code, task, option):
        """在解中插入任务，确保完整的序列更新"""
        if vessel_code not in solution:
            solution[vessel_code] = []

        # 使用验证过的完整计划序列
        if 'adjusted_plans' in option:
            # 替换整个船舶的计划序列
            solution[vessel_code] = option['adjusted_plans']
        else:
            # 简单插入（仅适用于空船舶）
            position = option['position']
            plan = option['plan']
            solution[vessel_code].insert(position, plan)

    def _validate_complete_solution(self, solution):
        """验证完整解的可行性"""
        from evaluator import validate_plan_port_operation_constraints

        for vessel_code, plans in solution.items():
            if vessel_code == 'unscheduled' or not plans:
                continue

            vessel = next(v for v in self.vessels if v.code == vessel_code)

            # 检查第一个任务
            first_plan = plans[0]
            if (first_plan.get('start_location') != vessel.eta_terminal or
                    first_plan['departure_time'] < vessel.eta):
                return False, f"船舶{vessel_code}第一个任务不可行"

            # 检查任务序列的连续性
            for i in range(1, len(plans)):
                prev_plan = plans[i - 1]
                curr_plan = plans[i]

                # 时间连续性
                if curr_plan['departure_time'] < prev_plan['completion_time']:
                    return False, f"船舶{vessel_code}任务{i}时间冲突"

                # 位置连续性
                if curr_plan.get('start_location') != prev_plan['final_location']:
                    return False, f"船舶{vessel_code}任务{i}位置不连续"

            for i, plan in enumerate(plans):
                is_window_valid, window_message = validate_plan_port_operation_constraints(
                    plan, self.ports, self.vessel_codes
                )
                if not is_window_valid:
                    return False, f"船舶{vessel_code}任务{i}违反港口靠离泊时间窗：{window_message}"

        return True, "解验证通过"

    # =================== ALNS主算法 ===================

    def optimize(self, max_iterations=1000, time_limit=300, unscheduled_tasks=None, protection_threshold=5):
        """ALNS主优化过程"""
        print(f"\n开始ALNS优化，最大迭代次数: {max_iterations}, 时间限制: {time_limit}秒")
        print(f"降温规则: 每{self.cooling_interval}次迭代降温一次，温度从{self.initial_temperature}降到{self.min_temperature}时停止")

        start_time = time.time()
        iteration = 0
        best_iteration = 0
        stagnation_count = 0
        max_stagnation = 10000000000000
        invalid_solution_count = 0

        # 初始化时将未分配任务加入到当前解的unscheduled列表中
        if unscheduled_tasks:
            if isinstance(unscheduled_tasks[0], str):
                # 如果已经是ID列表
                additional_unscheduled = unscheduled_tasks
            else:
                # 如果是Task对象列表，提取ID
                additional_unscheduled = [task.id for task in unscheduled_tasks]

            # 将初始未分配任务添加到当前解中（只在开始时做一次）
            if 'unscheduled' not in self.current_solution:
                self.current_solution['unscheduled'] = []

            # 合并并去重
            existing_unscheduled = set(self.current_solution['unscheduled'])
            new_unscheduled = existing_unscheduled.union(set(additional_unscheduled))
            self.current_solution['unscheduled'] = list(new_unscheduled)

            # 同步更新最优解
            self.best_solution = copy.deepcopy(self.current_solution)

            # 重新计算目标函数值
            self.current_objective = self._calculate_objective(self.current_solution)
            self.best_objective = self.current_objective

        history = {
            'iterations': [],
            # current_objectives/best_objectives 保存 cost 分量（标量），
            # 便于下游绘图与 JSON 序列化；漏排数单独用两列记录。
            'current_objectives': [],
            'best_objectives': [],
            'current_marine_unsched': [],
            'current_other_unsched': [],
            'best_marine_unsched': [],
            'best_other_unsched': [],
            'temperatures': [],
            'accepted_count': 0,
            'improved_count': 0,
            'invalid_count': 0,
            'scheduling_mode': self.scheduling_mode.value, #添加调度模式记录
        }

        # 创建进度条
        pbar = tqdm(total=max_iterations, desc=f"ALNS优化 [{self.scheduling_mode.value}]", 
                   unit="iter", ncols=100, leave=True, initial=0)

        try:
            while (iteration < max_iterations and
                   time.time() - start_time < time_limit and
                   stagnation_count < max_stagnation and
                   self.temperature > self.min_temperature):

                iteration += 1
                self.iteration_since_update += 1

                # 选择destroy和repair操作符
                destroy_op = self._select_operator(self.destroy_operators)
                repair_op = self._select_operator(self.repair_operators)

                # 确定destroy大小（20%-30%的已调度任务）
                scheduled_count = sum(len(plans) for vessel_code, plans in self.current_solution.items()
                                      if vessel_code != 'unscheduled')
                destroy_size = max(1, int(scheduled_count * random.uniform(0.2, 0.3)))

                # 执行destroy操作
                destroyed_solution, removed_tasks = destroy_op(self.current_solution, destroy_size, protection_threshold)

                # 获取当前解中需要重新分配的所有任务
                all_unscheduled_in_destroyed = destroyed_solution.get('unscheduled', [])

                # 执行repair操作 - 传递利润率参数
                if repair_op.__name__ == '_repair_best_position':
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)
                elif repair_op.__name__ == '_repair_regret':
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)
                else:
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)

                # 验证新解的可行性
                is_valid, validation_msg = self._validate_complete_solution(new_solution)

                if not is_valid:
                    # 解不可行，跳过这次迭代
                    invalid_solution_count += 1
                    history['invalid_count'] += 1
                    pbar.update(1)
                    continue  # 跳过此次迭代

                # 计算新解的目标函数值
                new_objective = self._calculate_objective(new_solution)

                # 判断是否接受新解
                accept = False
                score = self.score_rejected

                if new_objective < self.best_objective:
                    # 找到新的最优解
                    self.best_solution = copy.deepcopy(new_solution)
                    self.best_objective = new_objective
                    self.current_solution = new_solution
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_best
                    best_iteration = iteration
                    stagnation_count = 0
                    history['improved_count'] += 1

                    # 统计关键指标
                    new_scheduled = sum(len(plans) for vessel_code, plans in new_solution.items()
                                        if vessel_code != 'unscheduled')
                    new_unscheduled = len(new_solution.get('unscheduled', []))
                    pbar.set_postfix({
                        '最优': f'{new_objective:.0f}',
                        '已分配': new_scheduled,
                        '未分配': new_unscheduled
                    })

                elif new_objective < self.current_objective:
                    # 找到更好的解
                    self.current_solution = new_solution
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_better
                    stagnation_count = 0
                    history['improved_count'] += 1

                elif self._accept_solution(new_objective):
                    # 模拟退火接受
                    self.current_solution = new_solution
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_accepted

                if accept:
                    history['accepted_count'] += 1
                else:
                    stagnation_count += 1

                # 更新操作符统计
                self._update_operator_stats(destroy_op.__name__, score)
                self._update_operator_stats(repair_op.__name__, score)

                # 更新温度
                # 每 cooling_interval 代才降一次温
                if iteration % self.cooling_interval == 0:
                    self.temperature = max(
                        self.min_temperature,
                        self.temperature * self.cooling_rate
                    )

                # 记录历史（存 cost 分量，保持 JSON 可序列化；漏排分量单独记录）
                history['iterations'].append(iteration)
                history['current_objectives'].append(self.current_objective.cost)
                history['best_objectives'].append(self.best_objective.cost)
                history['current_marine_unsched'].append(self.current_objective.marine_unsched)
                history['current_other_unsched'].append(self.current_objective.other_unsched)
                history['best_marine_unsched'].append(self.best_objective.marine_unsched)
                history['best_other_unsched'].append(self.best_objective.other_unsched)
                history['temperatures'].append(self.temperature)

                # 定期更新权重
                if self.iteration_since_update >= self.weight_update_frequency:
                    self._update_operator_weights()
                    self.iteration_since_update = 0

                # 更新进度条
                pbar.update(1)
                
                # 更新进度条显示信息
                if iteration % 10 == 0:
                    current_scheduled = sum(len(plans) for vessel_code, plans in self.current_solution.items()
                                            if vessel_code != 'unscheduled')
                    current_unscheduled = len(self.current_solution.get('unscheduled', []))
                    elapsed = time.time() - start_time
                    pbar.set_postfix({
                        '当前': f'{self.current_objective:.0f}',
                        '最优': f'{self.best_objective:.0f}',
                        '已分配': current_scheduled,
                        '未分配': current_unscheduled,
                        '温度': f'{self.temperature:.1f}'
                    })

            total_time = time.time() - start_time
        finally:
            pbar.close()

        # 最终统计
        final_scheduled = sum(len(plans) for vessel_code, plans in self.best_solution.items()
                              if vessel_code != 'unscheduled')
        final_unscheduled = len(self.best_solution.get('unscheduled', []))
        
        print(f"  ALNS优化完成: {iteration}次迭代, {total_time:.1f}秒, "
              f"最优cost={self.best_objective.cost:.0f} "
              f"(marine漏排={self.best_objective.marine_unsched}, "
              f"其他漏排={self.best_objective.other_unsched}, "
              f"第{best_iteration}次迭代), "
              f"已分配={final_scheduled}, 未分配={final_unscheduled}")

        # 最终验证最优解
        final_valid, final_msg = self._validate_complete_solution(self.best_solution)
        if not final_valid:
                print(f"最优解验证失败: {final_msg}")

        # 将最优解的迭代次数添加到history中
        history['best_iteration'] = best_iteration

        return self._convert_solution_to_schedule(self.best_solution), history

    def _select_operator(self, operators):
        """基于权重选择操作符"""
        weights = [self.operator_weights[op.__name__] for op in operators]
        total_weight = sum(weights)

        if total_weight == 0:
            return random.choice(operators)

        # 轮盘赌选择
        r = random.uniform(0, total_weight)
        cumulative = 0

        for i, weight in enumerate(weights):
            cumulative += weight
            if r <= cumulative:
                return operators[i]

        return operators[-1]

    def _accept_solution(self, new_objective):
        """字典序模拟退火接受准则。

        本函数只会在 `new_objective >= current_objective`（字典序）时被调用
        （主循环已先行处理 "更优 / 新最优" 两种情形）。因此这里只需要判断
        "不更优"的三种恶化情况：

          1) marine 漏排数增加：硬约束不接受；
          2) other  漏排数增加：准硬约束不接受；
          3) marine/other 漏排数均与当前相同、仅 cost 变差：用 SA 概率接受。
        """
        if self.temperature <= 0:
            return False

        # 第一维恶化：marine 硬约束，永不接受
        if new_objective.marine_unsched > self.current_objective.marine_unsched:
            return False

        # 第二维恶化：其他订单漏排，作为准硬约束处理，永不接受
        if (new_objective.marine_unsched == self.current_objective.marine_unsched and
                new_objective.other_unsched > self.current_objective.other_unsched):
            return False

        # 第三维：漏排分量持平，按 cost 差做 SA
        delta = new_objective.cost - self.current_objective.cost
        if delta <= 0:
            return True
        probability = math.exp(-delta / self.temperature)
        return random.random() < probability

    def _update_operator_stats(self, operator_name, score):
        """更新操作符统计信息"""
        self.operator_usage[operator_name] += 1
        self.operator_scores[operator_name] += score

    def _update_operator_weights(self):
        """更新操作符权重"""
        for op_name in self.operator_weights.keys():
            if self.operator_usage[op_name] > 0:
                avg_score = self.operator_scores[op_name] / self.operator_usage[op_name]
                self.operator_weights[op_name] = (self.weight_decay * self.operator_weights[op_name] +
                                                  (1 - self.weight_decay) * avg_score)

            # 重置统计
            self.operator_usage[op_name] = 0
            self.operator_scores[op_name] = 0

        # 确保权重不为负
        for op_name in self.operator_weights.keys():
            self.operator_weights[op_name] = max(0.1, self.operator_weights[op_name])

    def _convert_solution_to_schedule(self, solution):
        """将解转换回调度格式"""
        schedule = {}

        for vessel_code, plans in solution.items():
            if vessel_code == 'unscheduled':
                continue
            schedule[vessel_code] = plans

        return schedule

    def print_operator_performance(self):
        """打印操作符性能统计"""
        print("\n操作符权重统计:")
        print("-" * 50)

        print("Destroy操作符:")
        for op in self.destroy_operators:
            weight = self.operator_weights[op.__name__]
            print(f"  {op.__name__}: {weight:.3f}")

        print("\nRepair操作符:")
        for op in self.repair_operators:
            weight = self.operator_weights[op.__name__]
            print(f"  {op.__name__}: {weight:.3f}")
