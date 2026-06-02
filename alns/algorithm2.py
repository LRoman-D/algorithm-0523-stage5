# -*- coding: utf-8 -*-

"""
联合优化版ALNS (Adaptive Large Neighborhood Search)
在每次解评估时嵌入航速优化，实现"耦合调度 + 航速联合优化"

核心思想：
- ALNS只搜索"任务序列/插入结构"
- 在每一次解评估（objective计算）时，嵌入航速优化
- 对当前solution生成schedule → 对受影响船舶的空载+重载航段枚举多档速度
- 在满足时间连续性与earliest_departure约束下选取最低燃油成本
- 用"调速后的真实最小成本"作为ALNS的objective
"""

import copy
import random
import math
import numpy as np
from collections import defaultdict
import time
try:
    from tqdm import tqdm
except ImportError:
    class tqdm:
        def __init__(self, *args, **kwargs):
            pass
        def update(self, n=1):
            pass
        def set_postfix(self, **kwargs):
            pass
        def close(self):
            pass

from config import SchedulingMode
from alns import operators as alns_operators
from data_loader import record_default_value_usage
from evaluator import _resolve_fuel_price

# 距离查表失败时的兜底值（海里）。仅在港口组合未登记时生效。
DEFAULT_SEGMENT_DISTANCE = 150


class AlgorithmJointSpeed:
    """联合优化版ALNS优化器 - 耦合调度 + 航速联合优化"""

    def __init__(self, vessels, tasks, ports, distances, initial_schedule, draft_data=None):
        self.vessels = vessels
        self.tasks = tasks
        self.ports = ports
        self.distances = distances
        self.draft_data = draft_data
        self.all_tasks = {task.id: task for task in tasks}
        self.scheduling_mode = SchedulingMode.MIN_COST  # 仅支持最小成本目标
        self.vessel_codes = [v.code for v in self.vessels]
        self._preload_task_ports()
        # 港口映射
        from utils import create_port_to_navigation_mark_mapping
        self.port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

        # ALNS参数
        self.destroy_operators = []
        self.repair_operators = []
        self.operator_weights = {}
        self.operator_usage = {}
        self.operator_scores = {}

        # 模拟退火参数
        self.initial_temperature = 1000
        self.cooling_rate = 0.99
        self.min_temperature = 0.1
        self.temperature = self.initial_temperature
        self.cooling_interval = 80
        # 注意：algorithm2 不支持 MAX_TCE 模式，无需调整温度

        # 权重更新参数
        self.weight_decay = 0.8
        self.weight_update_frequency = 50
        self.iteration_since_update = 0

        # 分数设置
        self.score_best = 100
        self.score_better = 50
        self.score_accepted = 20
        self.score_rejected = 1

        # 当前和最优解
        self.current_solution = None
        self.best_solution = None
        self.current_objective = float('inf')
        self.best_objective = float('inf')

        # 航速优化参数
        self.speed_step = 0.25  # 航速搜索步长（节）

        # 初始化
        self._initialize_operators()
        self._set_initial_solution(initial_schedule)

    def _preload_task_ports(self):
        """预加载所有任务相关的港口信息"""
        for task in self.tasks:
            self._get_port_with_default(task.load_port)
            self._get_port_with_default(task.unload_port)

    def _get_port_with_default(self, port_name):
        """获取港口信息，如果不存在则创建默认港口"""
        if port_name in self.ports:
            return self.ports[port_name]

        for stored_key in self.ports.keys():
            if port_name in stored_key or stored_key in port_name:
                return self.ports[stored_key]

        from utils import create_default_port
        default_port = create_default_port(port_name, self.vessel_codes)
        self.ports[port_name] = default_port
        return default_port

    def _initialize_operators(self):
        """初始化destroy和repair操作符"""
        self.destroy_operators = [
            self._destroy_random,
            self._destroy_worst_cost,
            self._destroy_related_routes,
            self._destroy_time_window,
            self._destroy_by_vessel,
            self._destroy_unscheduled_only
        ]

        self.repair_operators = [
            self._repair_best_position,
            self._repair_regret
        ]

        all_operators = self.destroy_operators + self.repair_operators
        for op in all_operators:
            self.operator_weights[op.__name__] = 1.0
            self.operator_usage[op.__name__] = 0
            self.operator_scores[op.__name__] = 0

    def _set_initial_solution(self, initial_schedule):
        """设置初始解"""
        self.current_solution = self._convert_schedule_to_solution(initial_schedule)
        # 初始化时进行全量航速优化
        optimized_init_solution = self._optimize_speeds_in_solution(copy.deepcopy(self.current_solution))
        self.current_solution = optimized_init_solution
        self.best_solution = copy.deepcopy(optimized_init_solution)
        # 解包元组：_calculate_objective返回(cost, optimized_solution)
        self.current_objective, _ = self._calculate_objective(optimized_init_solution)
        self.best_objective = self.current_objective

        print(f"联合优化ALNS初始化完成，初始目标函数值: {self.current_objective:.2f}")
        print(f"初始解状态: 已分配 {self._count_scheduled_tasks(self.current_solution)} 个任务, "
              f"未分配 {len(self.current_solution.get('unscheduled', []))} 个任务")

    def _convert_schedule_to_solution(self, schedule):
        """将调度转换为解表示"""
        solution = {}
        scheduled_tasks = set()

        for vessel_code, plans in schedule.items():
            solution[vessel_code] = []
            for plan in plans:
                solution[vessel_code].append(plan)
                scheduled_tasks.add(plan['task_id'])

        unscheduled = []
        for task in self.tasks:
            if task.id not in scheduled_tasks:
                unscheduled.append(task.id)

        solution['unscheduled'] = unscheduled
        return solution

    def _calculate_objective(self, solution, affected_vessel_codes=None):
        """计算目标函数值（嵌入航速优化）
        
        Args:
            solution: 待评估的解
            affected_vessel_codes: 受影响的船舶代码列表，None表示优化所有船舶
        
        Returns:
            (cost, optimized_solution): 成本值和优化后的解
        """
        # 对solution进行航速优化（局部或全量）
        optimized_solution = self._optimize_speeds_in_solution(
            copy.deepcopy(solution), 
            affected_vessel_codes=affected_vessel_codes
        )
        
        # 然后计算优化后的成本
        from evaluator import (
            calculate_task_cost,
            calculate_actual_scheduling_period_hours,
            refresh_region_adaptation_metrics,
        )

        SCHEDULING_PERIOD_HOURS = calculate_actual_scheduling_period_hours(optimized_solution, self.vessels)

        total_task_cost = 0
        post_task_idle_cost_total = 0
        pre_task_idle_cost_total = 0
        unused_vessel_idle_cost_total = 0

        # MAX_TCE模式额外需要的变量
        total_revenue = 0
        total_variable_cost = 0
        total_voyage_days = 0

        used_vessels = 0
        scheduled_vessel_codes = {code for code in optimized_solution.keys() if code != 'unscheduled'}

        # 处理未使用的船舶
        for vessel in self.vessels:
            if vessel.code not in scheduled_vessel_codes or not optimized_solution.get(vessel.code, []):
                period_start = max(0, vessel.eta if vessel.eta else 0)
                idle_hours = SCHEDULING_PERIOD_HOURS - period_start
                if idle_hours > 0:
                    idle_days = idle_hours / 24
                    idle_consumption = vessel.ballast_idle_cons * idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    unused_vessel_idle_cost_total += idle_consumption * fuel_price

        for vessel_code, plans in optimized_solution.items():
            if vessel_code == 'unscheduled':
                continue

            vessel = next(v for v in self.vessels if v.code == vessel_code)

            if plans:
                used_vessels += 1

                # 计算第一个任务的前置等待成本
                first_task_departure = plans[0]['departure_time']
                period_start = max(0, vessel.eta if vessel.eta else 0)
                if first_task_departure > period_start:
                    pre_task_idle_hours = first_task_departure - period_start
                    pre_task_idle_days = pre_task_idle_hours / 24
                    pre_task_idle_consumption = vessel.ballast_idle_cons * pre_task_idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    pre_task_idle_cost_total += pre_task_idle_consumption * fuel_price

                # 计算月末等待成本
                last_task_end = plans[-1]['completion_time']
                if last_task_end < SCHEDULING_PERIOD_HOURS:
                    post_task_idle_hours = SCHEDULING_PERIOD_HOURS - last_task_end
                    post_task_idle_days = post_task_idle_hours / 24
                    post_task_idle_consumption = vessel.ballast_idle_cons * post_task_idle_days
                    fuel_price = _resolve_fuel_price(vessel)
                    post_task_idle_cost_total += post_task_idle_consumption * fuel_price

            for i, plan in enumerate(plans):
                cost_result = calculate_task_cost(plan, self.ports, self.vessel_codes)
                task_cost = cost_result['task_cost']
                region_bonus = refresh_region_adaptation_metrics(
                    plan, score_anchor=cost_result['task_cost']
                )
                task_cost -= region_bonus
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
                    if i == 0:
                        voyage_start = max(0, vessel.eta if vessel.eta else 0)
                    else:
                        voyage_start = plans[i - 1]['completion_time']
                    voyage_days = (plan['completion_time'] - voyage_start) / 24
                    total_voyage_days += voyage_days

        # 计算所有船舶的固定成本（按实际调度周期）
        actual_period_days = SCHEDULING_PERIOD_HOURS / 24
        total_daily_fixed_cost = 0
        for vessel in self.vessels:
            vessel_daily_fixed_cost = vessel.daily_fixed_cost * actual_period_days
            total_daily_fixed_cost += vessel_daily_fixed_cost

        total_cost = (total_task_cost + total_daily_fixed_cost +
                     pre_task_idle_cost_total + post_task_idle_cost_total +
                     unused_vessel_idle_cost_total)

        # 未调度任务的惩罚
        unscheduled_penalty = 0
        for task_id in optimized_solution.get('unscheduled', []):
            task = self.all_tasks[task_id]
            if task.task_type == 'marine':
                unscheduled_penalty += 10000000000
            elif task.task_type == 'client':
                unscheduled_penalty += 8000000000
            elif task.task_type == 'yuanhaijingcheng':
                unscheduled_penalty += 8000000000
            elif task.task_type == 'product_oil':
                unscheduled_penalty += 8000000000

        # 根据调度模式返回不同的目标值
        if self.scheduling_mode == SchedulingMode.MAX_TCE:
            if total_voyage_days > 0:
                fleet_tce = (total_revenue - total_variable_cost) / total_voyage_days
            else:
                fleet_tce = 0
            return -fleet_tce + unscheduled_penalty, optimized_solution

        return total_cost + unscheduled_penalty, optimized_solution

    def _optimize_speeds_in_solution(self, solution, affected_vessel_codes=None):
        """对solution中的plan进行航速优化（局部或全量）
        
        Args:
            solution: 待优化的解
            affected_vessel_codes: 受影响的船舶代码列表，None表示优化所有船舶
        """
        # 确定需要优化的船舶
        vessels_to_optimize = affected_vessel_codes if affected_vessel_codes is not None else None
        
        for vessel_code, plans in solution.items():
            if vessel_code == 'unscheduled' or not plans:
                continue
            
            # 如果指定了受影响的船舶，只优化这些船舶
            if vessels_to_optimize is not None and vessel_code not in vessels_to_optimize:
                continue

            vessel = next((v for v in self.vessels if v.code == vessel_code), None)
            if vessel is None:
                continue

            # 对每个plan进行航速优化
            for i, plan in enumerate(plans):
                # 确定最早出发时间（用于空载段优化和等待字段计算）
                if i == 0:
                    earliest_departure = vessel.eta
                    earliest_start = vessel.eta
                else:
                    prev_plan = plans[i - 1]
                    earliest_departure = prev_plan['completion_time']
                    earliest_start = prev_plan['completion_time']

                # 优化空载段航速
                optimized_plan = self._optimize_empty_segment_speed(
                    vessel, plan, earliest_departure
                )

                # 优化重载段航速
                optimized_plan = self._optimize_loaded_segment_speed(
                    vessel, optimized_plan
                )
                
                # 重新计算等待类字段（使用正确的earliest_start）
                # 检查是否有航段被优化
                is_empty_optimized = 'optimized_empty_speed' in optimized_plan
                is_loaded_optimized = 'optimized_loaded_speed' in optimized_plan
                if is_empty_optimized or is_loaded_optimized:
                    optimized_plan = self._recalculate_waiting_fields(
                        vessel, optimized_plan, earliest_start=earliest_start,
                        is_empty_optimized=is_empty_optimized,
                        is_loaded_optimized=is_loaded_optimized
                    )
                    
                    # 更新总燃油成本和消耗（使用重算后的等待字段）
                    optimized_plan['total_fuel_cost'] = (
                        optimized_plan.get('empty_fuel_cost', 0) +
                        optimized_plan.get('loaded_fuel_cost', 0) +
                        optimized_plan.get('loading_fuel_cost', 0) +
                        optimized_plan.get('unloading_fuel_cost', 0) +
                        optimized_plan.get('ballast_waiting_cost', 0) +
                        optimized_plan.get('laden_waiting_cost', 0) +
                        optimized_plan.get('load_departure_waiting_cost', 0) +
                        optimized_plan.get('completion_waiting_cost', 0) +
                        optimized_plan.get('heating_fuel_cost', 0) +
                        optimized_plan.get('inter_voyage_waiting_cost', 0)
                    )
                    
                    optimized_plan['total_fuel_consumption'] = (
                        optimized_plan.get('empty_fuel_consumption', 0) +
                        optimized_plan.get('loaded_fuel_consumption', 0) +
                        optimized_plan.get('loading_fuel_consumption', 0) +
                        optimized_plan.get('unloading_fuel_consumption', 0) +
                        optimized_plan.get('ballast_waiting_consumption', 0) +
                        optimized_plan.get('laden_waiting_consumption', 0) +
                        optimized_plan.get('load_departure_waiting_consumption', 0) +
                        optimized_plan.get('completion_waiting_consumption', 0) +
                        optimized_plan.get('heating_fuel_consumption', 0) +
                        optimized_plan.get('inter_voyage_waiting_consumption', 0)
                    )
                    
                    optimized_plan['variable_cost'] = (
                        optimized_plan['total_fuel_cost'] + 
                        optimized_plan.get('port_cost', 0)
                    )

                # 更新plan
                plans[i] = optimized_plan

        return solution

    def _plan_conflicts_with_unavailability(self, vessel, plan):
        """检查计划是否与船舶不可用时段冲突。"""
        if vessel is None or not getattr(vessel, 'unavailable_periods', None):
            return False
        return vessel.is_unavailable_during(
            plan.get('departure_time'),
            plan.get('completion_time')
        )

    def _optimize_empty_segment_speed(self, vessel, plan, earliest_departure):
        """优化空载段航速"""
        # 获取空载航行距离
        from utils import get_navigation_mark_name
        from_port = plan.get('start_location')
        to_port = plan['load_port']

        from_mark = get_navigation_mark_name(from_port, self.port_to_mark_mapping, from_port)
        to_mark = get_navigation_mark_name(to_port, self.port_to_mark_mapping, to_port)

        distance = self.distances.get((from_mark, to_mark))
        if distance is None:
            distance = self.distances.get((to_mark, from_mark))
        if distance is None:
            distance = DEFAULT_SEGMENT_DISTANCE
            record_default_value_usage(
                '距离', f"{from_port}->{to_port}",
                '空载航行距离(海里)', DEFAULT_SEGMENT_DISTANCE,
            )

        # 目标到达时间（到达装货港时间）
        target_arrival_time = plan['arrival_at_load']

        # 当前航速和成本
        current_speed = vessel.ballast_speed
        current_travel_time = distance / current_speed
        current_departure_time = target_arrival_time - current_travel_time

        # 检查当前方案是否可行
        if current_departure_time < earliest_departure:
            return plan  # 不可行，返回原plan

        current_fuel_consumption = self._calculate_fuel_consumption(
            vessel, current_speed, current_travel_time, is_loaded=False
        )
        current_fuel_cost = current_fuel_consumption * vessel.fuel_price

        # 搜索最优航速
        best_speed = current_speed
        best_fuel_cost = current_fuel_cost
        best_travel_time = current_travel_time
        best_departure_time = current_departure_time

        # 枚举多档速度
        for test_speed in np.arange(vessel.min_speed, vessel.max_speed + 0.1, self.speed_step):
            test_travel_time = distance / test_speed
            test_departure_time = target_arrival_time - test_travel_time

            # 检查时间约束
            if test_departure_time < earliest_departure:
                continue

            # 计算燃油成本
            test_fuel_consumption = self._calculate_fuel_consumption(
                vessel, test_speed, test_travel_time, is_loaded=False
            )
            if test_fuel_consumption <= 0:
                continue
            test_fuel_cost = test_fuel_consumption * vessel.fuel_price

            if test_fuel_cost < best_fuel_cost:
                best_speed = test_speed
                best_fuel_cost = test_fuel_cost
                best_travel_time = test_travel_time
                best_departure_time = test_departure_time

        # 如果找到更优解，更新plan
        if abs(best_speed - current_speed) > 0.01:
            updated_plan = copy.deepcopy(plan)
            
            # 重新计算最优燃油消耗
            best_fuel_consumption = self._calculate_fuel_consumption(
                vessel, best_speed, best_travel_time, is_loaded=False
            )
            
            # 更新空载段相关字段
            # 关键：固定arrival_at_load，只更新departure_time和空载段相关字段
            # 禁止对后续时间节点做time_shift，保持到港时间一致性
            updated_plan['optimized_empty_speed'] = best_speed
            updated_plan['empty_travel_time'] = best_travel_time
            updated_plan['departure_time'] = best_departure_time
            updated_plan['empty_fuel_cost'] = best_fuel_cost
            updated_plan['empty_fuel_consumption'] = best_fuel_consumption
            
            # 验证：arrival_at_load = departure_time + empty_travel_time
            # 关键：固定arrival_at_load，departure_time = arrival_at_load - empty_travel_time
            # 如果计算出的expected_arrival与plan['arrival_at_load']不一致，说明原plan有问题
            # 但为了保持到港时间一致性，我们使用plan['arrival_at_load']作为目标，重新计算departure_time
            expected_arrival = best_departure_time + best_travel_time
            if abs(expected_arrival - plan['arrival_at_load']) > 0.01:
                # 如果差异较大，说明原plan可能有问题
                # 为了保持到港时间一致性，我们重新计算departure_time = arrival_at_load - best_travel_time
                # 但需要确保新的departure_time >= earliest_departure
                recalculated_departure = plan['arrival_at_load'] - best_travel_time
                if recalculated_departure >= earliest_departure:
                    updated_plan['departure_time'] = recalculated_departure
                else:
                    # 如果重新计算后的departure_time < earliest_departure，说明无法满足约束
                    # 返回原plan
                    return plan
            
            # 重新计算等待类字段（核心修复）
            # earliest_start 是传入的 earliest_departure（上一任务completion_time或vessel.eta）
            updated_plan = self._recalculate_waiting_fields(
                vessel, updated_plan, earliest_start=earliest_departure,
                is_empty_optimized=True, is_loaded_optimized=False
            )
            
            # 更新总燃油成本（使用重算后的等待字段）
            updated_plan['total_fuel_cost'] = (
                best_fuel_cost +
                updated_plan.get('loaded_fuel_cost', 0) +
                updated_plan.get('loading_fuel_cost', 0) +
                updated_plan.get('unloading_fuel_cost', 0) +
                updated_plan.get('ballast_waiting_cost', 0) +
                updated_plan.get('laden_waiting_cost', 0) +
                updated_plan.get('load_departure_waiting_cost', 0) +
                updated_plan.get('completion_waiting_cost', 0) +
                updated_plan.get('heating_fuel_cost', 0) +
                updated_plan.get('inter_voyage_waiting_cost', 0)
            )
            
            # 更新总燃油消耗（使用重算后的等待字段）
            updated_plan['total_fuel_consumption'] = (
                best_fuel_consumption +
                updated_plan.get('loaded_fuel_consumption', 0) +
                updated_plan.get('loading_fuel_consumption', 0) +
                updated_plan.get('unloading_fuel_consumption', 0) +
                updated_plan.get('ballast_waiting_consumption', 0) +
                updated_plan.get('laden_waiting_consumption', 0) +
                updated_plan.get('load_departure_waiting_consumption', 0) +
                updated_plan.get('completion_waiting_consumption', 0) +
                updated_plan.get('heating_fuel_consumption', 0) +
                updated_plan.get('inter_voyage_waiting_consumption', 0)
            )
            
            # 更新可变成本
            updated_plan['variable_cost'] = (
                updated_plan['total_fuel_cost'] + 
                updated_plan.get('port_cost', 0)
            )

            # 调速后必须复检不可用时段，若冲突则放弃本次调速。
            if self._plan_conflicts_with_unavailability(vessel, updated_plan):
                return plan
            
            return updated_plan

        return plan

    def _optimize_loaded_segment_speed(self, vessel, plan):
        """优化重载段航速"""
        # 获取重载航行距离
        from utils import get_navigation_mark_name
        from_port = plan['load_port']
        to_port = plan['unload_port']

        from_mark = get_navigation_mark_name(from_port, self.port_to_mark_mapping, from_port)
        to_mark = get_navigation_mark_name(to_port, self.port_to_mark_mapping, to_port)

        distance = self.distances.get((from_mark, to_mark))
        if distance is None:
            distance = self.distances.get((to_mark, from_mark))
        if distance is None:
            distance = DEFAULT_SEGMENT_DISTANCE
            record_default_value_usage(
                '距离', f"{from_port}->{to_port}",
                '重载航行距离(海里)', DEFAULT_SEGMENT_DISTANCE,
            )

        # 目标到达时间（到达卸货港时间）
        target_arrival_time = plan['arrival_at_unload']

        # 当前航速和成本
        current_speed = vessel.laden_speed
        current_travel_time = distance / current_speed
        current_departure_time = target_arrival_time - current_travel_time

        # 最早出发时间（离开装货港时间）
        # 关键：禁止修改港口作业节点，使用loading_end_time作为最早出发时间
        loading_end_time = plan.get('loading_end_time', plan.get('load_departure_time', 0))
        earliest_departure = loading_end_time

        # 检查当前方案是否可行
        # 如果current_departure_time < earliest_departure，说明无法在loading_end_time之前到达
        # 这种情况下，返回原plan
        if current_departure_time < earliest_departure:
            return plan  # 不可行，返回原plan

        current_fuel_consumption = self._calculate_fuel_consumption(
            vessel, current_speed, current_travel_time, is_loaded=True, cargo_weight=plan['volume']
        )
        current_fuel_cost = current_fuel_consumption * vessel.fuel_price

        # 搜索最优航速
        best_speed = current_speed
        best_fuel_cost = current_fuel_cost
        best_travel_time = current_travel_time
        best_departure_time = current_departure_time

        # 枚举多档速度
        for test_speed in np.arange(vessel.min_speed, vessel.max_speed + 0.1, self.speed_step):
            test_travel_time = distance / test_speed
            test_departure_time = target_arrival_time - test_travel_time

            # 检查时间约束
            if test_departure_time < earliest_departure:
                continue

            # 计算燃油成本
            test_fuel_consumption = self._calculate_fuel_consumption(
                vessel, test_speed, test_travel_time, is_loaded=True, cargo_weight=plan['volume']
            )
            if test_fuel_consumption <= 0:
                continue
            test_fuel_cost = test_fuel_consumption * vessel.fuel_price

            if test_fuel_cost < best_fuel_cost:
                best_speed = test_speed
                best_fuel_cost = test_fuel_cost
                best_travel_time = test_travel_time
                best_departure_time = test_departure_time

        # 如果找到更优解，更新plan
        if abs(best_speed - current_speed) > 0.01:
            updated_plan = copy.deepcopy(plan)
            
            # 重新计算最优燃油消耗
            best_fuel_consumption = self._calculate_fuel_consumption(
                vessel, best_speed, best_travel_time, is_loaded=True, cargo_weight=plan['volume']
            )
            
            # 更新重载段相关字段
            # 关键：禁止修改港口作业节点（load_departure_time / loading_end_time / unload_start_time / completion_time）
            # 重载段航速优化只允许更新：
            # - loaded_travel_time
            # - loaded_fuel_cost / loaded_fuel_consumption
            # - optimized_loaded_speed
            # 注意：以arrival_at_unload固定回推load_departure_time，但若回推值 < loading_end_time，则已在上方跳过
            updated_plan['optimized_loaded_speed'] = best_speed
            updated_plan['loaded_travel_time'] = best_travel_time
            updated_plan['loaded_fuel_cost'] = best_fuel_cost
            updated_plan['loaded_fuel_consumption'] = best_fuel_consumption
            
            # 验证：arrival_at_unload = load_departure_time + loaded_travel_time
            # 关键：禁止修改load_departure_time，所以必须满足：
            # arrival_at_unload == load_departure_time + loaded_travel_time (±1e-6)
            # 如果best_departure_time与plan['load_departure_time']不一致，说明该速度不可行
            # 因为用户要求禁止修改load_departure_time
            expected_arrival = plan['load_departure_time'] + best_travel_time
            if abs(expected_arrival - plan['arrival_at_unload']) > 1e-6:
                # 如果差异较大，说明约束冲突，返回原plan
                return plan
            
            # 额外验证：best_departure_time应该等于plan['load_departure_time']（因为禁止修改）
            # 但实际上，best_departure_time = arrival_at_unload - best_travel_time
            # 而plan['load_departure_time']可能不等于arrival_at_unload - best_travel_time
            # 所以这里只验证arrival_at_unload的一致性
            
            # 注意：重载段优化不改变departure_time，所以等待字段的计算应该在_optimize_speeds_in_solution中统一处理
            # 这里不调用_recalculate_waiting_fields，因为earliest_start信息不在这里
            # 等待字段的计算将在_optimize_speeds_in_solution中统一处理
            
            # 更新总燃油成本（不包括等待字段，等待字段将在_optimize_speeds_in_solution中统一更新）
            updated_plan['total_fuel_cost'] = (
                updated_plan.get('empty_fuel_cost', 0) +
                best_fuel_cost +
                updated_plan.get('loading_fuel_cost', 0) +
                updated_plan.get('unloading_fuel_cost', 0) +
                updated_plan.get('ballast_waiting_cost', 0) +
                updated_plan.get('laden_waiting_cost', 0) +
                updated_plan.get('load_departure_waiting_cost', 0) +
                updated_plan.get('completion_waiting_cost', 0) +
                updated_plan.get('heating_fuel_cost', 0) +
                updated_plan.get('inter_voyage_waiting_cost', 0)
            )
            
            # 更新总燃油消耗（不包括等待字段，等待字段将在_optimize_speeds_in_solution中统一更新）
            updated_plan['total_fuel_consumption'] = (
                updated_plan.get('empty_fuel_consumption', 0) +
                best_fuel_consumption +
                updated_plan.get('loading_fuel_consumption', 0) +
                updated_plan.get('unloading_fuel_consumption', 0) +
                updated_plan.get('ballast_waiting_consumption', 0) +
                updated_plan.get('laden_waiting_consumption', 0) +
                updated_plan.get('load_departure_waiting_consumption', 0) +
                updated_plan.get('completion_waiting_consumption', 0) +
                updated_plan.get('heating_fuel_consumption', 0) +
                updated_plan.get('inter_voyage_waiting_consumption', 0)
            )
            
            # 更新可变成本
            updated_plan['variable_cost'] = (
                updated_plan['total_fuel_cost'] + 
                updated_plan.get('port_cost', 0)
            )
            
            return updated_plan

        return plan

    def _calculate_fuel_consumption(self, vessel, speed, travel_time, is_loaded=False, cargo_weight=0):
        """计算燃油消耗"""
        if is_loaded:
            # 重载油耗公式：A*(空载排水量+载重)^(2/3)*V^3+B*V^2+C*V
            fuel_consumption_rate = (
                vessel.fuel_a * ((vessel.ballast_disp + cargo_weight) ** (2 / 3)) * (speed ** 3) +
                vessel.fuel_b * (speed ** 2) +
                vessel.fuel_c * speed
            )
        else:
            # 空载油耗公式：A*空载排水量^(2/3)*V^3+B*V^2+C*V
            fuel_consumption_rate = (
                vessel.fuel_a * (vessel.ballast_disp ** (2 / 3)) * (speed ** 3) +
                vessel.fuel_b * (speed ** 2) +
                vessel.fuel_c * speed
            )

        travel_time_days = travel_time / 24
        total_fuel_consumption = fuel_consumption_rate * travel_time_days
        return total_fuel_consumption

    def _recalculate_waiting_fields(self, vessel, plan, earliest_start, is_empty_optimized=False, is_loaded_optimized=False):
        """重新计算等待类字段（核心修复）
        
        对每条被调速的任务（空载/重载任一发生变化），重新计算并覆盖：
        - inter_voyage_waiting_time / cost / consumption
        - ballast_waiting_cost / laden_waiting_cost
        - load_departure_waiting_cost
        - completion_waiting_cost
        
        等待时间一律由更新后的时间节点差值推导，不得沿用旧plan中的waiting字段。
        
        Args:
            vessel: 船舶对象
            plan: 待更新的plan
            earliest_start: 最早开始时间（上一任务completion_time或vessel.eta）
            is_empty_optimized: 空载段是否已优化
            is_loaded_optimized: 重载段是否已优化
        """
        # 如果没有任何航段被优化，不需要重算
        if not is_empty_optimized and not is_loaded_optimized:
            return plan
        
        updated_plan = copy.deepcopy(plan)
        
        # 1. 计算航次间等待（inter_voyage_waiting）
        # inter_voyage_waiting_time = max(0, plan['departure_time'] - earliest_start)
        departure_time = plan.get('departure_time', 0)
        inter_voyage_waiting_time = max(0, departure_time - earliest_start)
        if inter_voyage_waiting_time > 0:
            inter_voyage_waiting_days = inter_voyage_waiting_time / 24
            inter_voyage_waiting_consumption = inter_voyage_waiting_days * vessel.ballast_idle_cons
            inter_voyage_waiting_cost = inter_voyage_waiting_consumption * vessel.fuel_price
        else:
            inter_voyage_waiting_consumption = 0
            inter_voyage_waiting_cost = 0
        
        updated_plan['inter_voyage_waiting_time'] = inter_voyage_waiting_time
        updated_plan['inter_voyage_waiting_cost'] = inter_voyage_waiting_cost
        updated_plan['inter_voyage_waiting_consumption'] = inter_voyage_waiting_consumption
        
        # 2. 计算装货港等待（ballast_waiting）
        # ballast_waiting_time = load_start_time - arrival_at_load
        arrival_at_load = plan.get('arrival_at_load', 0)
        load_start_time = plan.get('load_start_time', 0)
        if load_start_time > arrival_at_load:
            ballast_waiting_time = load_start_time - arrival_at_load
            ballast_waiting_days = ballast_waiting_time / 24
            ballast_waiting_consumption = ballast_waiting_days * vessel.ballast_idle_cons
            ballast_waiting_cost = ballast_waiting_consumption * vessel.fuel_price
        else:
            ballast_waiting_time = 0
            ballast_waiting_consumption = 0
            ballast_waiting_cost = 0
        
        updated_plan['ballast_waiting_time'] = ballast_waiting_time
        updated_plan['ballast_waiting_consumption'] = ballast_waiting_consumption
        updated_plan['ballast_waiting_cost'] = ballast_waiting_cost
        
        # 3. 计算装货港离港等待（load_departure_waiting）
        # load_departure_waiting = load_departure_time - loading_end_time
        loading_end_time = plan.get('loading_end_time', 0)
        load_departure_time = plan.get('load_departure_time', 0)
        if load_departure_time > loading_end_time:
            load_departure_waiting_time = load_departure_time - loading_end_time
            load_departure_waiting_days = load_departure_waiting_time / 24
            load_departure_waiting_consumption = load_departure_waiting_days * vessel.laden_idle_cons
            load_departure_waiting_cost = load_departure_waiting_consumption * vessel.fuel_price
        else:
            load_departure_waiting_time = 0
            load_departure_waiting_consumption = 0
            load_departure_waiting_cost = 0
        
        updated_plan['load_departure_waiting_time'] = load_departure_waiting_time
        updated_plan['load_departure_waiting_consumption'] = load_departure_waiting_consumption
        updated_plan['load_departure_waiting_cost'] = load_departure_waiting_cost
        
        # 4. 计算卸货港等待（laden_waiting）
        # laden_waiting_time = unload_start_time - arrival_at_unload
        arrival_at_unload = plan.get('arrival_at_unload', 0)
        unload_start_time = plan.get('unload_start_time', 0)
        if unload_start_time > arrival_at_unload:
            laden_waiting_time = unload_start_time - arrival_at_unload
            laden_waiting_days = laden_waiting_time / 24
            laden_waiting_consumption = laden_waiting_days * vessel.laden_idle_cons
            laden_waiting_cost = laden_waiting_consumption * vessel.fuel_price
        else:
            laden_waiting_time = 0
            laden_waiting_consumption = 0
            laden_waiting_cost = 0
        
        updated_plan['laden_waiting_time'] = laden_waiting_time
        updated_plan['laden_waiting_consumption'] = laden_waiting_consumption
        updated_plan['laden_waiting_cost'] = laden_waiting_cost
        
        # 5. 计算卸货港离港等待（completion_waiting）
        # completion_waiting = completion_time - unloading_end_time
        unloading_end_time = plan.get('unloading_end_time', 0)
        completion_time = plan.get('completion_time', 0)
        if completion_time > unloading_end_time:
            completion_waiting_time = completion_time - unloading_end_time
            completion_waiting_days = completion_waiting_time / 24
            completion_waiting_consumption = completion_waiting_days * vessel.ballast_idle_cons
            completion_waiting_cost = completion_waiting_consumption * vessel.fuel_price
        else:
            completion_waiting_time = 0
            completion_waiting_consumption = 0
            completion_waiting_cost = 0
        
        updated_plan['completion_waiting_time'] = completion_waiting_time
        updated_plan['completion_waiting_consumption'] = completion_waiting_consumption
        updated_plan['completion_waiting_cost'] = completion_waiting_cost
        
        # 6. 计算总等待时间
        total_waiting_time = (ballast_waiting_time + load_departure_waiting_time + 
                             laden_waiting_time + completion_waiting_time)
        updated_plan['total_waiting_time'] = total_waiting_time
        
        return updated_plan

    def _count_scheduled_tasks(self, solution):
        """统计已分配任务数量"""
        return sum(len(plans) for vessel_code, plans in solution.items() if vessel_code != 'unscheduled')

    # =================== DESTROY 操作符 ===================
    def _destroy_random(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_random(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    def _destroy_worst_cost(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_worst_cost(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    def _destroy_related_routes(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_related_routes(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    def _destroy_time_window(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_time_window(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    def _destroy_by_vessel(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_by_vessel(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    def _destroy_unscheduled_only(self, solution, destroy_size, protection_threshold=3):
        return alns_operators.destroy_unscheduled_only(
            solution, destroy_size, protection_threshold, optimizer=self
        )

    # =================== REPAIR 操作符 ===================
    def _repair_best_position(self, solution, tasks_to_repair):
        return alns_operators.repair_best_position(
            solution, tasks_to_repair, optimizer=self
        )

    def _repair_regret(self, solution, tasks_to_repair):
        return alns_operators.repair_regret(
            solution, tasks_to_repair, optimizer=self
        )

    # =================== 辅助方法 ===================
    def _is_vessel_suitable(self, vessel, task):
        """检查船舶是否适合任务"""
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            assigned_vessels = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；', ',').replace(';', ',').split(',')
            assigned_vessels = [v.strip() for v in assigned_vessels if v.strip()]
            for assigned in assigned_vessels:
                if vessel.name == assigned or vessel.code == assigned:
                    return True
            return False

        if vessel.dwt < task.volume:
            return False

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

        if self.draft_data:
            from utils import get_max_cargo_by_draft_limit
            if load_port and hasattr(load_port, 'max_draft') and load_port.max_draft:
                try:
                    port_max_draft = float(load_port.max_draft)
                    max_cargo_at_load = get_max_cargo_by_draft_limit(vessel.type, port_max_draft, self.draft_data)
                    if max_cargo_at_load < task.volume:
                        return False
                except (ValueError, TypeError):
                    pass

            if unload_port and hasattr(unload_port, 'max_draft') and unload_port.max_draft:
                try:
                    port_max_draft = float(unload_port.max_draft)
                    max_cargo_at_unload = get_max_cargo_by_draft_limit(vessel.type, port_max_draft, self.draft_data)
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

        self._get_port_with_default(task.load_port)
        self._get_port_with_default(task.unload_port)

        options = []

        if not current_plans:
            available_time = vessel.eta
            location = vessel.eta_terminal

            plan = calculate_optimal_departure_time_from_location(
                vessel, self.vessel_codes, task, self.ports,
                self.distances, location, available_time, None,
                port_to_navigation_mark_mapping=self.port_to_mark_mapping
            )

            if plan:
                # earliest_start = vessel.eta（空船舶情况）
                earliest_start = vessel.eta
                cost, optimized_plan = self._calculate_insertion_cost(vessel, plan, earliest_start, has_existing_tasks=False)
                # 不可用时段精确校验：用优化后的 plan（速度可能被调过，影响 completion_time）
                if getattr(vessel, 'unavailable_periods', None) and vessel.is_unavailable_during(
                    optimized_plan.get('departure_time'), optimized_plan.get('completion_time')
                ):
                    return options  # 该船不可用，返回空
                options.append({
                    'position': 0,
                    'plan': optimized_plan,  # 使用优化后的plan
                    'cost': cost
                })
        else:
            for pos in range(len(current_plans) + 1):
                insertion_option = self._validate_insertion_at_position(vessel, task, current_plans, pos)
                if insertion_option:
                    # 确定earliest_start：插入位置对应的"上一段结束时间"
                    if pos == 0:
                        earliest_start = vessel.eta
                    else:
                        prev_plan = current_plans[pos - 1]
                        earliest_start = prev_plan['completion_time']
                    
                    adjusted_cost, optimized_plan = self._calculate_insertion_cost(
                        vessel, insertion_option['plan'], earliest_start, has_existing_tasks=True
                    )
                    insertion_option['cost'] = adjusted_cost
                    insertion_option['plan'] = optimized_plan  # 使用优化后的plan替换原始plan
                    options.append(insertion_option)

        return options

    def _validate_insertion_at_position(self, vessel, task, current_plans, position):
        """验证在指定位置插入任务的完整可行性"""
        from evaluator import calculate_optimal_departure_time_from_location

        test_plans = current_plans.copy()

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

        test_plans.insert(position, new_plan)

        adjusted_plans = []
        current_location = vessel.eta_terminal
        current_time = vessel.eta

        for i, plan in enumerate(test_plans):
            if i == position:
                adjusted_plans.append(plan)
                current_location = plan['final_location']
                current_time = plan['completion_time']
            else:
                original_plan = plan

                original_empty_travel = original_plan.get('empty_travel_time', 0)
                original_loaded_travel = original_plan.get('loaded_travel_time', 0)

                if (original_plan.get('start_location') != current_location or
                        original_plan['departure_time'] < current_time):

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

                    if original_plan.get('start_location') == current_location:
                        if abs(recalculated_plan['empty_travel_time'] - original_empty_travel) > 0.01:
                            pass  # 允许空载时间变化

                    if abs(recalculated_plan['loaded_travel_time'] - original_loaded_travel) > 0.01:
                        recalculated_plan['loaded_travel_time'] = original_loaded_travel

                    adjusted_plans.append(recalculated_plan)
                    current_location = recalculated_plan['final_location']
                    current_time = recalculated_plan['completion_time']
                else:
                    adjusted_plans.append(original_plan)
                    current_location = original_plan['final_location']
                    current_time = original_plan['completion_time']

        for i in range(1, len(adjusted_plans)):
            prev_plan = adjusted_plans[i - 1]
            curr_plan = adjusted_plans[i]

            if curr_plan['departure_time'] < prev_plan['completion_time']:
                return None

            if curr_plan.get('start_location') != prev_plan['final_location']:
                return None

        # 计算新插入plan的成本并获取优化后的plan
        # 确定earliest_start：插入位置对应的"上一段结束时间"
        if position == 0:
            earliest_start = vessel.eta
        else:
            prev_plan = current_plans[position - 1]
            earliest_start = prev_plan['completion_time']

        total_cost, optimized_new_plan = self._calculate_insertion_cost(vessel, new_plan, earliest_start)

        # 更新adjusted_plans中的新plan为优化后的版本
        for i, adjusted_plan in enumerate(adjusted_plans):
            if i == position:
                adjusted_plans[i] = optimized_new_plan
            elif i != position:
                original_plan = current_plans[i if i < position else i - 1]
                if adjusted_plan != original_plan:
                    additional_cost = (adjusted_plan.get('total_waiting_time', 0) -
                                       original_plan.get('total_waiting_time', 0))
                    total_cost += additional_cost

        # 不可用时段精确校验：新插入 + 重算/优化后的每个任务都不能与不可用段重叠
        # （必须放在 optimized_new_plan 替换之后，因为速度优化可能改变 completion_time）
        if getattr(vessel, 'unavailable_periods', None):
            for plan in adjusted_plans:
                if vessel.is_unavailable_during(
                    plan.get('departure_time'), plan.get('completion_time')
                ):
                    return None

        return {
            'position': position,
            'plan': optimized_new_plan,  # 使用优化后的plan
            'cost': total_cost,
            'adjusted_plans': adjusted_plans  # adjusted_plans中已包含优化后的新plan
        }

    def _calculate_insertion_cost(self, vessel, plan, earliest_start, has_existing_tasks=False):
        """计算插入成本（使用航速优化后的成本，保证与最终objective一致）
        
        方案：对候选插入的plan进行快速航速优化，用优化后的成本作为插入评分
        
        Args:
            vessel: 船舶对象
            plan: 待评估的plan
            earliest_start: 最早开始时间（上一任务completion_time或vessel.eta），不能使用plan['departure_time']
            has_existing_tasks: 是否有现有任务
        
        Returns:
            (base_cost, optimized_plan): 成本值和优化后的plan
        """
        from evaluator import calculate_task_cost, refresh_region_adaptation_metrics
        
        # 对plan进行快速航速优化（仅优化该plan，不优化整个solution）
        optimized_plan = copy.deepcopy(plan)
        
        # 确定最早出发时间（用于空载段优化）
        # 注意：earliest_start是传入的参数，不能使用plan['departure_time']
        earliest_departure = earliest_start
        
        # 优化空载段航速
        optimized_plan = self._optimize_empty_segment_speed(
            vessel, optimized_plan, earliest_departure
        )
        
        # 优化重载段航速
        optimized_plan = self._optimize_loaded_segment_speed(
            vessel, optimized_plan
        )
        
        # 重新计算等待类字段（保证等待字段与更新时间节点一致）
        # 使用传入的earliest_start，不能使用plan['departure_time']
        is_empty_optimized = 'optimized_empty_speed' in optimized_plan
        is_loaded_optimized = 'optimized_loaded_speed' in optimized_plan
        if is_empty_optimized or is_loaded_optimized:
            optimized_plan = self._recalculate_waiting_fields(
                vessel, optimized_plan, earliest_start=earliest_start,
                is_empty_optimized=is_empty_optimized, 
                is_loaded_optimized=is_loaded_optimized
            )
            
            # 更新总燃油成本和消耗（使用重算后的等待字段）
            optimized_plan['total_fuel_cost'] = (
                optimized_plan.get('empty_fuel_cost', 0) +
                optimized_plan.get('loaded_fuel_cost', 0) +
                optimized_plan.get('loading_fuel_cost', 0) +
                optimized_plan.get('unloading_fuel_cost', 0) +
                optimized_plan.get('ballast_waiting_cost', 0) +
                optimized_plan.get('laden_waiting_cost', 0) +
                optimized_plan.get('load_departure_waiting_cost', 0) +
                optimized_plan.get('completion_waiting_cost', 0) +
                optimized_plan.get('heating_fuel_cost', 0) +
                optimized_plan.get('inter_voyage_waiting_cost', 0)
            )
            
            optimized_plan['total_fuel_consumption'] = (
                optimized_plan.get('empty_fuel_consumption', 0) +
                optimized_plan.get('loaded_fuel_consumption', 0) +
                optimized_plan.get('loading_fuel_consumption', 0) +
                optimized_plan.get('unloading_fuel_consumption', 0) +
                optimized_plan.get('ballast_waiting_consumption', 0) +
                optimized_plan.get('laden_waiting_consumption', 0) +
                optimized_plan.get('load_departure_waiting_consumption', 0) +
                optimized_plan.get('completion_waiting_consumption', 0) +
                optimized_plan.get('heating_fuel_consumption', 0) +
                optimized_plan.get('inter_voyage_waiting_consumption', 0)
            )
            
            optimized_plan['variable_cost'] = (
                optimized_plan['total_fuel_cost'] + 
                optimized_plan.get('port_cost', 0)
            )
        
        # 使用优化后的plan计算成本
        cost_result = calculate_task_cost(optimized_plan, self.ports, self.vessel_codes)
        base_cost = cost_result['task_cost']
        base_cost -= refresh_region_adaptation_metrics(
            optimized_plan, score_anchor=cost_result['task_cost']
        )

        return base_cost, optimized_plan

    def _insert_task_in_solution(self, solution, vessel_code, task, option):
        """在解中插入任务（始终插入优化版plan）"""
        if vessel_code not in solution:
            solution[vessel_code] = []

        if 'adjusted_plans' in option:
            # adjusted_plans中已包含优化后的plan
            solution[vessel_code] = option['adjusted_plans']
        else:
            position = option['position']
            # option['plan']已经是优化后的plan（在_find_insertion_options中已替换）
            plan = option['plan']
            solution[vessel_code].insert(position, plan)

    def _validate_complete_solution(self, solution):
        """验证完整解的可行性（基于调速后的时间）
        
        验证内容：
        1. 时间连续性：任务之间时间不重叠
        2. 位置连续性：任务之间位置连续
        3. 时间逻辑：departure_time < arrival_at_load < load_departure_time < arrival_at_unload < completion_time
        4. 港口时间窗：arrival_at_load在任务时间窗内
        5. 航速一致性：arrival = departure + travel_time
        """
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

            # 检查每个任务的时间逻辑和约束
            for i, plan in enumerate(plans):
                task = self.all_tasks.get(plan['task_id'])
                if task is None:
                    continue
                
                # 1. 检查任务内部时间逻辑
                if plan['departure_time'] >= plan.get('arrival_at_load', plan['departure_time']):
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})时间逻辑错误：departure_time >= arrival_at_load"
                
                if plan.get('arrival_at_load', 0) >= plan.get('load_departure_time', 0):
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})时间逻辑错误：arrival_at_load >= load_departure_time"
                
                if plan.get('load_departure_time', 0) >= plan.get('arrival_at_unload', 0):
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})时间逻辑错误：load_departure_time >= arrival_at_unload"
                
                if plan.get('arrival_at_unload', 0) >= plan.get('completion_time', 0):
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})时间逻辑错误：arrival_at_unload >= completion_time"
                
                # 2. 检查港口时间窗
                arrival_at_load = plan.get('arrival_at_load', 0)
                if arrival_at_load < task.earliest_load_time or arrival_at_load > task.latest_load_time:
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})违反装货时间窗：{arrival_at_load:.1f}不在[{task.earliest_load_time:.1f}, {task.latest_load_time:.1f}]"

                if self._plan_conflicts_with_unavailability(vessel, plan):
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})执行区间与不可用时段冲突"

                is_window_valid, window_message = validate_plan_port_operation_constraints(
                    plan, self.ports, self.vessel_codes
                )
                if not is_window_valid:
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})违反港口靠离泊时间窗：{window_message}"
                
                # 3. 检查航速一致性（如果已优化）
                if 'optimized_empty_speed' in plan:
                    expected_arrival = plan['departure_time'] + plan.get('empty_travel_time', 0)
                    if abs(expected_arrival - plan.get('arrival_at_load', 0)) > 0.1:
                        return False, f"船舶{vessel_code}任务{i}({plan['task_id']})空载段时间不一致：departure+travel={expected_arrival:.1f} != arrival={plan.get('arrival_at_load', 0):.1f}"
                
                if 'optimized_loaded_speed' in plan:
                    expected_arrival = plan.get('load_departure_time', 0) + plan.get('loaded_travel_time', 0)
                    if abs(expected_arrival - plan.get('arrival_at_unload', 0)) > 1e-6:
                        return False, f"船舶{vessel_code}任务{i}({plan['task_id']})重载段时间不一致：departure+travel={expected_arrival:.1f} != arrival={plan.get('arrival_at_unload', 0):.1f}"
                
                # 4. 校验补强（不重算港口逻辑）
                # load_departure_time >= loading_end_time
                load_departure_time = plan.get('load_departure_time', 0)
                loading_end_time = plan.get('loading_end_time', 0)
                if load_departure_time < loading_end_time:
                    return False, f"船舶{vessel_code}任务{i}({plan['task_id']})违反港口作业逻辑：load_departure_time={load_departure_time:.1f} < loading_end_time={loading_end_time:.1f}"
                
                # arrival_at_unload == load_departure_time + loaded_travel_time (±1e-6)
                if 'optimized_loaded_speed' in plan or plan.get('loaded_travel_time', 0) > 0:
                    expected_arrival = load_departure_time + plan.get('loaded_travel_time', 0)
                    if abs(expected_arrival - plan.get('arrival_at_unload', 0)) > 1e-6:
                        return False, f"船舶{vessel_code}任务{i}({plan['task_id']})重载段时间不一致：load_departure+travel={expected_arrival:.6f} != arrival_at_unload={plan.get('arrival_at_unload', 0):.6f}"

            # 检查任务序列的连续性
            for i in range(1, len(plans)):
                prev_plan = plans[i - 1]
                curr_plan = plans[i]

                # 时间连续性
                if curr_plan['departure_time'] < prev_plan['completion_time']:
                    return False, f"船舶{vessel_code}任务{i}时间冲突：departure={curr_plan['departure_time']:.1f} < prev_completion={prev_plan['completion_time']:.1f}"

                # 位置连续性
                if curr_plan.get('start_location') != prev_plan['final_location']:
                    return False, f"船舶{vessel_code}任务{i}位置不连续：start={curr_plan.get('start_location')} != prev_final={prev_plan['final_location']}"

        return True, "解验证通过"

    # =================== ALNS主算法 ===================
    def optimize(self, max_iterations=1000, time_limit=300, unscheduled_tasks=None, protection_threshold=5):
        """ALNS主优化过程"""
        print(f"\n开始联合优化ALNS，最大迭代次数: {max_iterations}, 时间限制: {time_limit}秒")

        start_time = time.time()
        iteration = 0
        best_iteration = 0
        stagnation_count = 0
        max_stagnation = 1000000000
        invalid_solution_count = 0

        if unscheduled_tasks:
            if isinstance(unscheduled_tasks[0], str):
                additional_unscheduled = unscheduled_tasks
            else:
                additional_unscheduled = [task.id for task in unscheduled_tasks]

            if 'unscheduled' not in self.current_solution:
                self.current_solution['unscheduled'] = []

            existing_unscheduled = set(self.current_solution['unscheduled'])
            new_unscheduled = existing_unscheduled.union(set(additional_unscheduled))
            self.current_solution['unscheduled'] = list(new_unscheduled)

            # 初始化时进行全量航速优化
            optimized_init_solution = self._optimize_speeds_in_solution(copy.deepcopy(self.current_solution))
            self.current_solution = optimized_init_solution
            self.best_solution = copy.deepcopy(optimized_init_solution)
            self.current_objective, _ = self._calculate_objective(optimized_init_solution)
            self.best_objective = self.current_objective

        history = {
            'iterations': [],
            'current_objectives': [],
            'best_objectives': [],
            'temperatures': [],
            'accepted_count': 0,
            'improved_count': 0,
            'invalid_count': 0,
            'scheduling_mode': 'joint_speed',
        }

        pbar = tqdm(total=max_iterations, desc="联合优化ALNS", 
                   unit="iter", ncols=100, leave=True, initial=0)

        try:
            while (iteration < max_iterations and
                   time.time() - start_time < time_limit and
                   stagnation_count < max_stagnation and
                   self.temperature > self.min_temperature):

                iteration += 1
                self.iteration_since_update += 1

                destroy_op = self._select_operator(self.destroy_operators)
                repair_op = self._select_operator(self.repair_operators)

                scheduled_count = sum(len(plans) for vessel_code, plans in self.current_solution.items()
                                      if vessel_code != 'unscheduled')
                destroy_size = max(1, int(scheduled_count * random.uniform(0.2, 0.3)))

                destroyed_solution, removed_tasks = destroy_op(self.current_solution, destroy_size, protection_threshold)

                all_unscheduled_in_destroyed = destroyed_solution.get('unscheduled', [])

                if repair_op.__name__ == '_repair_best_position':
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)
                elif repair_op.__name__ == '_repair_regret':
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)
                else:
                    new_solution = repair_op(destroyed_solution, all_unscheduled_in_destroyed)

                # 先进行基础可行性验证（基于默认速度）
                is_valid, validation_msg = self._validate_complete_solution(new_solution)

                if not is_valid:
                    invalid_solution_count += 1
                    history['invalid_count'] += 1
                    pbar.update(1)
                    continue

                # 识别受影响的船舶（包含整条任务序列）
                # 1. 从removed_tasks中提取受影响的船舶（被移除任务的船舶）
                affected_vessel_codes = set()
                for task_id in removed_tasks:
                    # 从current_solution中找出该任务所在的船舶
                    for vc, plans in self.current_solution.items():
                        if vc == 'unscheduled':
                            continue
                        for plan in plans:
                            if plan['task_id'] == task_id:
                                affected_vessel_codes.add(vc)
                                break
                
                # 2. 从destroyed_solution和new_solution中找出变化的船舶（被插入任务的船舶）
                all_vessel_codes = set(destroyed_solution.keys()) | set(new_solution.keys())
                for vc in all_vessel_codes:
                    if vc == 'unscheduled':
                        continue
                    old_plans = destroyed_solution.get(vc, [])
                    new_plans = new_solution.get(vc, [])
                    if old_plans != new_plans:
                        affected_vessel_codes.add(vc)
                
                # 3. 扩展为整条任务序列：如果一个船舶受影响，其所有任务都需要重新优化
                # （因为一个任务的时间变化会影响同船后续任务的earliest_departure）
                # 注意：affected_vessel_codes已经包含了所有受影响的船舶，_optimize_speeds_in_solution
                # 会对这些船舶的所有plan进行优化，所以这里不需要额外扩展

                # 计算目标函数（局部优化受影响的船舶）
                new_objective, optimized_new_solution = self._calculate_objective(
                    new_solution, 
                    affected_vessel_codes=affected_vessel_codes if affected_vessel_codes else None
                )
                
                # 航速优化后必须做全量一致性校验
                is_valid_after_optimization, validation_msg_after = self._validate_complete_solution(optimized_new_solution)
                
                if not is_valid_after_optimization:
                    # 航速优化后不可行，回退（不接受该解）
                    invalid_solution_count += 1
                    history['invalid_count'] += 1
                    pbar.update(1)
                    continue

                accept = False
                score = self.score_rejected

                if new_objective < self.best_objective:
                    # 保存调速后的solution
                    self.best_solution = copy.deepcopy(optimized_new_solution)
                    self.best_objective = new_objective
                    self.current_solution = copy.deepcopy(optimized_new_solution)
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_best
                    best_iteration = iteration
                    stagnation_count = 0
                    history['improved_count'] += 1

                    new_scheduled = sum(len(plans) for vessel_code, plans in optimized_new_solution.items()
                                        if vessel_code != 'unscheduled')
                    new_unscheduled = len(optimized_new_solution.get('unscheduled', []))
                    pbar.set_postfix({
                        '最优': f'{new_objective:.0f}',
                        '已分配': new_scheduled,
                        '未分配': new_unscheduled
                    })

                elif new_objective < self.current_objective:
                    # 保存调速后的solution
                    self.current_solution = copy.deepcopy(optimized_new_solution)
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_better
                    stagnation_count = 0
                    history['improved_count'] += 1

                elif self._accept_solution(new_objective):
                    # 保存调速后的solution
                    self.current_solution = copy.deepcopy(optimized_new_solution)
                    self.current_objective = new_objective
                    accept = True
                    score = self.score_accepted

                if accept:
                    history['accepted_count'] += 1
                else:
                    stagnation_count += 1

                self._update_operator_stats(destroy_op.__name__, score)
                self._update_operator_stats(repair_op.__name__, score)

                if iteration % self.cooling_interval == 0:
                    self.temperature = max(
                        self.min_temperature,
                        self.temperature * self.cooling_rate
                    )

                history['iterations'].append(iteration)
                history['current_objectives'].append(self.current_objective)
                history['best_objectives'].append(self.best_objective)
                history['temperatures'].append(self.temperature)

                if self.iteration_since_update >= self.weight_update_frequency:
                    self._update_operator_weights()
                    self.iteration_since_update = 0

                pbar.update(1)
                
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

        final_scheduled = sum(len(plans) for vessel_code, plans in self.best_solution.items()
                              if vessel_code != 'unscheduled')
        final_unscheduled = len(self.best_solution.get('unscheduled', []))
        
        print(f"  联合优化ALNS完成: {iteration}次迭代, {total_time:.1f}秒, "
              f"最优解={self.best_objective:.0f} (第{best_iteration}次迭代), "
              f"已分配={final_scheduled}, 未分配={final_unscheduled}")

        # 确保最终返回的solution是已调速版本（再次全量优化以确保一致性）
        final_optimized_solution = self._optimize_speeds_in_solution(copy.deepcopy(self.best_solution))
        self.best_solution = final_optimized_solution
        
        final_valid, final_msg = self._validate_complete_solution(final_optimized_solution)
        if not final_valid:
                print(f"最优解验证失败: {final_msg}")

        history['best_iteration'] = best_iteration

        # 返回已调速的schedule
        return self._convert_solution_to_schedule(final_optimized_solution), history

    def _select_operator(self, operators):
        """基于权重选择操作符"""
        weights = [self.operator_weights[op.__name__] for op in operators]
        total_weight = sum(weights)

        if total_weight == 0:
            return random.choice(operators)

        r = random.uniform(0, total_weight)
        cumulative = 0

        for i, weight in enumerate(weights):
            cumulative += weight
            if r <= cumulative:
                return operators[i]

        return operators[-1]

    def _accept_solution(self, new_objective):
        """模拟退火接受准则"""
        if self.temperature <= 0:
            return False

        delta = new_objective - self.current_objective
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

            self.operator_usage[op_name] = 0
            self.operator_scores[op_name] = 0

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
