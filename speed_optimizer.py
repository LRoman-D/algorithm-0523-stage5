# -*- coding: utf-8 -*-

"""
航速优化
优化船舶航速以降低燃油成本
"""

import copy
import numpy as np
from models import Vessel
from tqdm import tqdm

from data_loader import record_default_value_usage
from evaluator import get_distance_between_ports
from utils import create_port_to_navigation_mark_mapping

# 空载/重载距离查表失败时的兜底值（海里）。仅在港口组合未在距离表中登记时生效。
DEFAULT_EMPTY_DISTANCE = 250

class SpeedOptimizer:
    """船舶航速优化器
    优化逻辑：
    - 到达港区时间固定
    - 通过调整航速来优化燃油成本：
      航速低 → 油耗率低 → 燃油成本低（但航行时间长，出发时间早）
      航速高 → 油耗率高 → 燃油成本高（但航行时间短，出发时间晚）
    - 寻找燃油成本最低的航速

    """

    def __init__(self, vessels, ports, distances, port_to_mark_mapping=None):
        """初始化航速优化器

        Args:
            vessels: 船舶列表
            ports: 港口字典（键名可能是一级港口/二级港区/码头名称）
            distances: 距离字典（键是航标名称二元组）
            port_to_mark_mapping: 港口 → 航标名称的映射。若为空，将自动基于 ports 构建。
        """
        self.vessels = vessels
        self.ports = ports
        self.distances = distances
        if port_to_mark_mapping is None and ports:
            port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)
        self.port_to_mark_mapping = port_to_mark_mapping or {}
    
    def optimize_schedule_speeds(self, schedule):
        """对整个调度方案进行航速优化"""
        optimized_schedule = copy.deepcopy(schedule)
        optimization_summary = {
            'total_segments': 0,
            'optimized_segments': 0,
            'fuel_cost_savings': 0,
            'total_fuel_savings': 0,  #燃油消耗节约（吨）
            'speed_up_count': 0,  # 加速次数
            'slow_down_count': 0,  # 减速次数
            'avg_speed_change': 0  # 平均航速变化
        }

        all_speed_changes = []
        
        # 统计总航段数
        total_segments = sum(len(plans) for plans in optimized_schedule.values() if plans)
        
        # 创建进度条
        pbar = tqdm(total=total_segments, desc="航速优化", unit="航段", ncols=100, leave=True)

        for vessel_code, plans in optimized_schedule.items():
            if not plans:
                continue

            vessel = next((v for v in self.vessels if v.code == vessel_code), None)
            if vessel is None:
                continue

            for i, plan in enumerate(plans):
                optimization_result = self._optimize_single_voyage(vessel, plan, i, plans)

                if optimization_result['optimized']:
                    plans[i] = optimization_result['updated_plan']
                    optimization_summary['optimized_segments'] += 1
                    optimization_summary['fuel_cost_savings'] += optimization_result['fuel_cost_saving']
                    optimization_summary['total_fuel_savings'] += optimization_result['fuel_consumption_saving']

                    # 统计加速/减速
                    speed_change = optimization_result['optimal_speed'] - vessel.ballast_speed
                    all_speed_changes.append(speed_change)

                    if speed_change > 0.1:
                        optimization_summary['speed_up_count'] += 1
                    elif speed_change < -0.1:
                        optimization_summary['slow_down_count'] += 1

                optimization_summary['total_segments'] += 1
                pbar.update(1)
                
                # 更新进度条显示
                if optimization_summary['total_segments'] % 10 == 0:
                    pbar.set_postfix({
                        '已优化': optimization_summary['optimized_segments'],
                        '节约成本': f'{optimization_summary["fuel_cost_savings"]:,.0f}元'
                    })

        pbar.close()

        # 计算平均航速变化
        if all_speed_changes:
            optimization_summary['avg_speed_change'] = sum(all_speed_changes) / len(all_speed_changes)

        print(f"  航速优化完成: {optimization_summary['optimized_segments']}/{optimization_summary['total_segments']}个航段优化, "
              f"节约成本{optimization_summary['fuel_cost_savings']:,.0f}元")

        return optimized_schedule, optimization_summary

    def _plan_conflicts_with_unavailability(self, vessel, plan):
        """检查调速后的计划是否与船舶不可用时段冲突。"""
        if vessel is None or not getattr(vessel, 'unavailable_periods', None):
            return False
        return vessel.is_unavailable_during(
            plan.get('departure_time'),
            plan.get('completion_time')
        )
    
    def _optimize_single_voyage(self, vessel, plan, task_index, vessel_plans):
        """优化单个空载航段的航速"""
        # 获取时间约束
        if task_index == 0:
            earliest_departure = vessel.eta
        else:
            prev_plan = vessel_plans[task_index - 1]
            earliest_departure = prev_plan['completion_time']

        # 目标到达时间就是到达装货港时间
        target_arrival_time = plan['arrival_at_load']

        # 获取空载航行距离。必须通过港口 → 航标的映射查表，否则码头名会查不到真实距离
        start_location = plan['start_location']
        load_port = plan['load_port']
        distance = get_distance_between_ports(
            start_location, load_port, self.distances, self.port_to_mark_mapping
        )
        if distance is None:
            distance = DEFAULT_EMPTY_DISTANCE
            record_default_value_usage(
                '距离',
                f"{start_location}->{load_port}",
                '空载航行距离(海里)',
                DEFAULT_EMPTY_DISTANCE,
            )

        #计算当前方案的燃油成本
        current_speed = vessel.ballast_speed
        current_travel_time = distance / current_speed
        current_departure_time = target_arrival_time - current_travel_time

        #检查当前方案是否可行
        if current_departure_time < earliest_departure:
            return {'optimized': False, 'reason': 'current_plan_infeasible'}

        current_fuel_consumption = self._calculate_fuel_consumption(vessel, current_speed, current_travel_time)
        current_fuel_cost = current_fuel_consumption * vessel.fuel_price

        # 搜索最优航速
        best_speed = current_speed
        best_fuel_consumption = current_fuel_consumption
        best_fuel_cost = current_fuel_cost
        best_departure_time = current_departure_time
        best_travel_time = current_travel_time

        # 在航速范围内搜索
        for test_speed in np.arange(vessel.min_speed, vessel.max_speed + 0.1, 0.5):
            test_travel_time = distance / test_speed
            test_departure_time = target_arrival_time - test_travel_time  #固定到达时间，倒推出发时间

            # 检查出发时间是否可行（不能早于最早允许出发时间）
            if test_departure_time < earliest_departure:
                continue  # 不可行，出发时间太早

            # 计算新的燃油成本（航速低 → 油耗率低 → 燃油成本低）
            test_fuel_consumption = self._calculate_fuel_consumption(vessel, test_speed, test_travel_time)  #吨
            if test_fuel_consumption <= 0:
                continue  # 跳过会产生负油耗的航速
            test_fuel_cost = test_fuel_consumption * vessel.fuel_price

            #选择燃油成本最低的方案
            if test_fuel_cost < best_fuel_cost:
                best_fuel_consumption = test_fuel_consumption
                best_fuel_cost = test_fuel_cost
                best_speed = test_speed
                best_departure_time = test_departure_time
                best_travel_time = test_travel_time

        # 检查是否找到更优解
        if abs(best_speed - current_speed) > 0.1 and best_fuel_cost < current_fuel_cost:
            # 更新计划
            updated_plan = copy.deepcopy(plan)

            # 更新时间相关字段
            updated_plan['optimized_empty_speed'] = best_speed
            updated_plan['empty_travel_time'] = best_travel_time
            updated_plan['departure_time'] = best_departure_time

            # 更新燃油相关字段
            updated_plan['empty_fuel_cost'] = best_fuel_cost
            updated_plan['empty_fuel_consumption'] = best_fuel_consumption

            # 重新计算总燃油消耗（删除重复计算）
            updated_plan['total_fuel_consumption'] = (
                    best_fuel_consumption +  # 优化后的空载消耗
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

            # 重新计算总燃油成本
            updated_plan['total_fuel_cost'] = (
                    best_fuel_cost +  # 优化后的空载成本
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

            # 更新任务持续时间（只更新出发时间，其他时间节点保持相对位置不变）
            new_total_duration = updated_plan['completion_time'] - updated_plan['departure_time']
            updated_plan['task_duration_days'] = round(new_total_duration / 24, 2)

            # 更新总燃油成本后，同步更新可变成本
            updated_plan['variable_cost'] = updated_plan['total_fuel_cost'] + updated_plan.get('port_cost', 0)

            # 计算成本节约
            fuel_cost_saving = current_fuel_cost - best_fuel_cost
            fuel_consumption_saving = current_fuel_consumption - best_fuel_consumption
            departure_time_change = best_departure_time - current_departure_time

            # 调速后必须复检不可用时段，冲突则放弃本次调速。
            if self._plan_conflicts_with_unavailability(vessel, updated_plan):
                return {'optimized': False, 'reason': 'unavailable_period_conflict'}

            return {
                'optimized': True,
                'updated_plan': updated_plan,
                'optimal_speed': best_speed,
                'fuel_cost_saving': fuel_cost_saving,
                'fuel_consumption_saving': fuel_consumption_saving,
                'departure_time_change': departure_time_change,  # 出发时间变化（小时） 正值代表延迟出发，负值代表提前出发
                'travel_time_change': best_travel_time - current_travel_time  # 航行时间变化 正值代表航行时间增加，负值代表航行时间降低
            }
        else:
            return {'optimized': False, 'reason': 'no_fuel_savings_found'}
    
    def _calculate_fuel_consumption(self, vessel, speed, travel_time):
        """使用油耗公式计算燃油消耗"""
        # 油耗公式：油耗率 = A * 空载排水量^(2/3) * V^3 + B * V^2 + C * V
        fuel_consumption_rate = (vessel.fuel_a * (vessel.ballast_disp ** (2 / 3)) * (speed ** 3) +
                                 vessel.fuel_b * (speed ** 2) +
                                 vessel.fuel_c * speed)

        travel_time_days = travel_time / 24  # 将小时转换为天
        total_fuel_consumption = fuel_consumption_rate * travel_time_days  # 单位：吨
        return total_fuel_consumption

