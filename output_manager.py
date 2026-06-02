# -*- coding: utf-8 -*-

"""
结果导出与可视化
包含KPI计算、结果打印、Excel导出、甘特图生成等功能
"""

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import json
import copy
from datetime import datetime, timedelta
import matplotlib.patches as mpatches
from openpyxl.styles import Font, PatternFill
from models import Vessel, Task
from evaluator import (
    calculate_task_cost, calculate_total_fixed_cost,
    calculate_task_revenue, calculate_fleet_tce,
    validate_schedule_consistency,
    calculate_optimal_departure_time_from_location,
    get_distance_between_ports,
    compute_global_infeasibility,
    calculate_actual_scheduling_period_hours,
    refresh_region_adaptation_metrics,
    _resolve_fuel_price,
    detect_vessel_type_overrides,
)
from data_loader import record_default_value_usage
from utils import (
    get_port_with_default,
    create_port_to_navigation_mark_mapping,
    get_port_operation_window,
    analyze_port_window_time,
    is_full_day_window,
)
from config import SCHEDULING_CONFIG, PLOT_CONFIG

# 设置matplotlib中文字体
plt.rcParams['font.sans-serif'] = PLOT_CONFIG['font_sans_serif']
plt.rcParams['axes.unicode_minus'] = PLOT_CONFIG['axes_unicode_minus']


def _get_vessel_report_code(vessel):
    return getattr(vessel, 'report_code', getattr(vessel, 'source_code', vessel.code))


def calculate_kpis(schedule, vessels, scheduled_tasks, unscheduled_tasks,
                   ports, distances, scheduling_mode=None):
    """计算关键绩效指标"""
    # 计算总船舶数量
    total_vessels = len(vessels)
    
    # 构造 vessel_codes 列表（用于 calculate_task_cost 函数）
    vessel_codes = [v.code for v in vessels]

    # 1. 计算实际调度周期的固定成本
    SCHEDULING_PERIOD_HOURS = calculate_actual_scheduling_period_hours(schedule, vessels)
    actual_period_days = SCHEDULING_PERIOD_HOURS / 24
    total_daily_fixed_cost = calculate_total_fixed_cost(vessels, actual_period_days)

    # 2. 计算任务相关成本和收益
    total_fuel_cost = 0
    total_port_cost = 0
    total_revenue = 0

    # 油耗成本
    ballast_sailing_cost_total = 0
    laden_sailing_cost_total = 0
    loading_operation_cost_total = 0
    unloading_operation_cost_total = 0
    ballast_waiting_cost_total = 0  # 装货港等待（空载）
    load_departure_waiting_cost_total = 0  # 装货港离港等待（重载）
    laden_waiting_cost_total = 0  # 卸货港等待（重载）
    completion_waiting_cost_total = 0  # 卸货港离港等待（空载）
    heating_fuel_cost_total = 0
    # 在计算详细油耗成本时，添加航次间等待成本统计
    inter_voyage_waiting_cost_total = 0  #航次间等待成本
    pre_idle_waiting_cost_total = 0   #航次前置等待成本
    post_idle_waiting_cost_total = 0   #航次后置等待成本
    pre_idle_waiting_consumption_total = 0   #航次前置等待油耗
    post_idle_waiting_consumption_total = 0   #航次后置等待成本油耗

    # SCHEDULING_PERIOD_HOURS 已在上方通过 calculate_actual_scheduling_period_hours 计算
    # 距离兜底（用于统计；真实成本使用 calculate_task_cost 不受此影响）
    DEFAULT_STAT_DISTANCE = 250  # 海里
    # 构造 port → 航标 映射，用于距离查表（避免码头名查不到真实距离）
    _port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports) if ports else None

    # 新增：月末等待成本统计
    post_task_idle_cost_total = 0
    post_task_idle_consumption_total = 0
    # 新增：前置等待成本统计（从周期开始到第一个任务开始）
    pre_task_idle_cost_total = 0
    pre_task_idle_consumption_total = 0
    # 新增：空船空闲成本统计
    unused_vessel_idle_cost_total = 0
    unused_vessel_idle_consumption_total = 0

    # 成本分析
    marine_cost = 0
    marine_revenue = 0
    client_revenue = 0
    client_cost = 0
    yuanhaijingcheng_revenue = 0
    yuanhaijingcheng_cost = 0
    product_oil_revenue = 0
    product_oil_cost = 0
    # sporadic_revenue = 0
    # sporadic_cost = 0

    # 航行距离和任务天数
    empty_distance = 0
    loaded_distance = 0
    total_task_days = 0
    vessel_working_days = {}

    # 遍历所有船舶（包括未使用的）
    all_vessel_codes = {v.code for v in vessels}
    scheduled_vessel_codes = set(schedule.keys())
    
    # 处理未使用的船舶（空船）
    for vessel in vessels:
        if vessel.code not in scheduled_vessel_codes or not schedule.get(vessel.code, []):
            # 空船：计算整个周期的空闲燃油消耗
            period_start = max(0, vessel.eta if vessel.eta else 0)
            idle_hours = SCHEDULING_PERIOD_HOURS - period_start
            if idle_hours > 0:
                idle_days = idle_hours / 24
                idle_consumption = vessel.ballast_idle_cons * idle_days
                fuel_price = _resolve_fuel_price(vessel)
                idle_cost = idle_consumption * fuel_price
                
                unused_vessel_idle_consumption_total += idle_consumption
                unused_vessel_idle_cost_total += idle_cost

    # 遍历所有执行的任务
    for vessel_code, plans in schedule.items():
        vessel = next(v for v in vessels if v.code == vessel_code)

        if plans:
            # 计算船舶实际连续工作时间（从可用时间到最后订单结束）
            first_task_start = vessel.eta
            last_task_end = plans[-1]['completion_time']
            vessel_working_days_actual = (last_task_end - first_task_start) / 24

            vessel_working_days[vessel_code] = vessel_working_days_actual
            total_task_days += vessel_working_days_actual

            # 计算第一个任务的前置等待成本（从周期开始或船舶可用时间到第一个任务开始）
            # 注意：inter_voyage_waiting_cost 已经包含在任务成本中，但为了统一口径，
            # 我们重新计算完整的前置等待成本，并在后面减去第一个任务的 inter_voyage_waiting_cost
            first_task_departure = plans[0]['departure_time']
            period_start = max(0, vessel.eta if vessel.eta else 0)
            if first_task_departure > period_start:
                pre_task_idle_hours = first_task_departure - period_start
                pre_task_idle_days = pre_task_idle_hours / 24
                pre_task_idle_consumption = vessel.ballast_idle_cons * pre_task_idle_days
                fuel_price = _resolve_fuel_price(vessel)
                pre_task_idle_cost = pre_task_idle_consumption * fuel_price

                pre_task_idle_consumption_total += pre_task_idle_consumption
                pre_task_idle_cost_total += pre_task_idle_cost

            # 计算月末等待成本（使用 ballast_idle_cons）
            if last_task_end < SCHEDULING_PERIOD_HOURS:
                post_task_idle_hours = SCHEDULING_PERIOD_HOURS - last_task_end
                post_task_idle_days = post_task_idle_hours / 24
                post_task_idle_consumption = vessel.ballast_idle_cons * post_task_idle_days
                fuel_price = _resolve_fuel_price(vessel)
                post_task_idle_cost = post_task_idle_consumption * fuel_price

                post_task_idle_consumption_total += post_task_idle_consumption
                post_task_idle_cost_total += post_task_idle_cost

        for i, plan in enumerate(plans):
            # 计算单个任务的成本
            cost_result = calculate_task_cost(plan, ports, vessel_codes)
            task_cost = cost_result['task_cost']
            fuel_cost = cost_result['fuel_cost']
            port_cost = cost_result['port_cost']
            fuel_breakdown = cost_result['fuel_cost_breakdown']

            # 累计总成本
            total_fuel_cost += fuel_cost
            total_port_cost += port_cost

            # 累计详细油耗成本
            ballast_sailing_cost_total += fuel_breakdown['ballast_sailing_cost']
            laden_sailing_cost_total += fuel_breakdown['laden_sailing_cost']
            loading_operation_cost_total += fuel_breakdown['loading_operation_cost']
            unloading_operation_cost_total += fuel_breakdown['unloading_operation_cost']
            ballast_waiting_cost_total += fuel_breakdown['ballast_waiting_cost']
            load_departure_waiting_cost_total += fuel_breakdown['load_departure_waiting_cost']
            laden_waiting_cost_total += fuel_breakdown['laden_waiting_cost']
            completion_waiting_cost_total += fuel_breakdown['completion_waiting_cost']
            heating_fuel_cost_total += fuel_breakdown.get('heating_fuel_cost', 0)
            # 累计详细油耗成本（添加航次间等待）
            # 对于第一个任务，inter_voyage_waiting_cost 会被前置等待成本替代，所以不累计
            if i > 0:  # 只累计非第一个任务的 inter_voyage_waiting_cost
                inter_voyage_waiting_cost_total += plan.get('inter_voyage_waiting_cost', 0)
            else:
                # 对于第一个任务，减去其 inter_voyage_waiting_cost，因为我们已经用前置等待成本替代了
                first_task_inter_voyage_cost = plan.get('inter_voyage_waiting_cost', 0)
                if first_task_inter_voyage_cost > 0:
                    total_fuel_cost -= first_task_inter_voyage_cost

            #统计航行距离（带航标映射 + 默认值记录）
            empty_dist = get_distance_between_ports(
                plan['start_location'], plan['load_port'], distances, _port_to_mark_mapping
            )
            if empty_dist is None:
                empty_dist = DEFAULT_STAT_DISTANCE
                record_default_value_usage(
                    '距离', f"{plan['start_location']}->{plan['load_port']}",
                    '空载航行距离(海里)', DEFAULT_STAT_DISTANCE,
                )
            loaded_dist = get_distance_between_ports(
                plan['load_port'], plan['unload_port'], distances, _port_to_mark_mapping
            )
            if loaded_dist is None:
                loaded_dist = DEFAULT_STAT_DISTANCE
                record_default_value_usage(
                    '距离', f"{plan['load_port']}->{plan['unload_port']}",
                    '重载航行距离(海里)', DEFAULT_STAT_DISTANCE,
                )
            empty_distance += empty_dist
            loaded_distance += loaded_dist

            # 计算收益
            task = next(t for t in scheduled_tasks if t.id == plan['task_id'])
            revenue = calculate_task_revenue(task)
            total_revenue += revenue

            # 按任务类型分类统计
            if plan['task_type'] == 'marine':
                marine_revenue += revenue
                marine_cost += task_cost
            elif plan['task_type'] == 'client':
                client_revenue += revenue
                client_cost += task_cost
            elif plan['task_type'] == 'yuanhaijingcheng':
                yuanhaijingcheng_revenue += revenue
                yuanhaijingcheng_cost += task_cost
            elif plan['task_type'] == 'product_oil':
                product_oil_revenue += revenue
                product_oil_cost += task_cost

    # 3. 计算总成本和净利润
    # 总任务成本 = 任务燃油成本 + 港口成本 + 前置等待成本 + 月末等待成本 + 空船空闲成本
    total_task_cost = (total_fuel_cost + total_port_cost + 
                      pre_task_idle_cost_total + post_task_idle_cost_total + 
                      unused_vessel_idle_cost_total)
    total_cost = total_daily_fixed_cost + total_task_cost
    net_profit = total_revenue - total_cost

    # 4. 其他KPI计算
    # 任务完成率（排除固定船舶订单，因为它们已经被排班，不参与完成率计算）
    all_tasks_for_kpi = scheduled_tasks + unscheduled_tasks
    # 排除固定船舶订单
    assignable_tasks_for_kpi = [t for t in all_tasks_for_kpi 
                                if not (hasattr(t, 'assigned_vessel') and t.assigned_vessel is not None)]
    
    # 将scheduled_tasks转换为集合以提高查找效率
    scheduled_tasks_set = set(scheduled_tasks)
    
    marine_tasks = [t for t in assignable_tasks_for_kpi if t.task_type == "marine"]
    client_tasks = [t for t in assignable_tasks_for_kpi if t.task_type == "client"]
    yuanhaijingcheng_tasks = [t for t in assignable_tasks_for_kpi if t.task_type == "yuanhaijingcheng"]
    product_oil_tasks = [t for t in assignable_tasks_for_kpi if t.task_type == "product_oil"]

    # 直接检查任务是否在scheduled_tasks列表中，而不是依赖is_scheduled标志
    marine_completed = len([t for t in marine_tasks if t in scheduled_tasks_set])
    client_completed = len([t for t in client_tasks if t in scheduled_tasks_set])
    yuanhaijingcheng_completed = len([t for t in yuanhaijingcheng_tasks if t in scheduled_tasks_set])
    product_oil_completed = len([t for t in product_oil_tasks if t in scheduled_tasks_set])

    marine_completion_rate = marine_completed / len(marine_tasks) if marine_tasks else 1.0
    client_completion_rate = client_completed / len(client_tasks) if client_tasks else 1.0
    yuanhaijingcheng_completion_rate = yuanhaijingcheng_completed / len(
        yuanhaijingcheng_tasks) if yuanhaijingcheng_tasks else 1.0
    product_oil_completion_rate = product_oil_completed / len(product_oil_tasks) if product_oil_tasks else 1.0

    # 船舶利用率 - 直接从schedule统计
    used_vessels = 0
    for vessel_code, plans in schedule.items():
        if plans and len(plans) > 0:  # 有任务的船舶
            used_vessels += 1

    vessel_utilization_rate = used_vessels / len(vessels) if vessels else 0

    # 平均载重利用率
    load_utilization = []
    for vessel_code, plans in schedule.items():
        if plans:
            vessel = next(v for v in vessels if v.code == vessel_code)
            avg_utilization = sum(plan['volume'] for plan in plans) / (len(plans) * vessel.dwt)
            load_utilization.append(avg_utilization)
    avg_load_utilization = sum(load_utilization) / len(load_utilization) if load_utilization else 0

    # 利润率计算
    marine_profit_rate = (marine_revenue - marine_cost) / marine_revenue if marine_revenue > 0 else 0.0
    client_profit_rate = (client_revenue - client_cost) / client_revenue if client_revenue > 0 else 0
    yuanhaijingcheng_profit_rate = (yuanhaijingcheng_revenue - yuanhaijingcheng_cost) / yuanhaijingcheng_revenue if yuanhaijingcheng_revenue > 0 else 0
    product_oil_profit_rate = (product_oil_revenue - product_oil_cost) / product_oil_revenue if product_oil_revenue > 0 else 0

    # 平均船舶任务数
    tasks_per_vessel = []
    for vessel in vessels:
        if vessel.is_used:
            tasks_per_vessel.append(len(vessel.schedule))
    avg_tasks_per_vessel = sum(tasks_per_vessel) / len(tasks_per_vessel) if tasks_per_vessel else 0

    # 5. KPI结果
    kpis = {
        'scheduling_mode': scheduling_mode,

        # 核心财务指标
        'total_cost': total_cost,
        'total_revenue': total_revenue,
        'net_profit': net_profit,

        # 成本结构明细
        'cost_breakdown': {
            'total_daily_fixed_cost': total_daily_fixed_cost,  # 所有船舶日固定成本
            'total_task_cost': total_task_cost,  # 任务相关成本
            'total_fuel_cost': total_fuel_cost,  # 总油耗成本
            'total_port_cost': total_port_cost,  # 总港使费

            # 详细油耗成本分解
            'ballast_sailing_cost': ballast_sailing_cost_total,  # 空载航行
            'laden_sailing_cost': laden_sailing_cost_total,  # 重载航行
            'loading_operation_cost': loading_operation_cost_total,  # 装载作业
            'unloading_operation_cost': unloading_operation_cost_total,  # 卸载作业
            'ballast_waiting_cost': ballast_waiting_cost_total,  # 装货港等待（空载）
            'load_departure_waiting_cost': load_departure_waiting_cost_total,  # 装货港离港等待（重载）
            'laden_waiting_cost': laden_waiting_cost_total,  # 卸货港等待（重载）
            'completion_waiting_cost': completion_waiting_cost_total,  # 卸货港离港等待（空载）
            'heating_fuel_cost': heating_fuel_cost_total,
            'inter_voyage_waiting_cost': inter_voyage_waiting_cost_total,
            'post_task_idle_cost': post_task_idle_cost_total,  # 月末空闲等待成本
        },

        # 完成率指标
        'marine_completion_rate': marine_completion_rate,
        'client_completion_rate': client_completion_rate,
        'yuanhaijingcheng_completion_rate': yuanhaijingcheng_completion_rate,
        'product_oil_completion_rate': product_oil_completion_rate,
        'vessel_utilization_rate': vessel_utilization_rate,
        'avg_load_utilization': avg_load_utilization,
        'avg_tasks_per_vessel': avg_tasks_per_vessel,

        # 任务统计
        'scheduled_tasks_count': len(scheduled_tasks),
        'unscheduled_tasks_count': len(unscheduled_tasks),
        'used_vessels': used_vessels,
        'total_task_days': total_task_days,

        # 航行距离统计
        'distance_breakdown': {
            'empty_distance': empty_distance,
            'loaded_distance': loaded_distance,
            'total_distance': empty_distance + loaded_distance
        },

        # 分类成本分析
        'revenue_cost_analysis': {
            'marine_revenue': marine_revenue,
            'marine_cost': marine_cost,
            'marine_profit': marine_revenue - marine_cost,
            'marine_profit_rate': marine_profit_rate,
            'client_revenue': client_revenue,
            'client_cost': client_cost,
            'client_profit': client_revenue - client_cost,
            'client_profit_rate': client_profit_rate,
            'yuanhaijingcheng_revenue': yuanhaijingcheng_revenue,
            'yuanhaijingcheng_cost': yuanhaijingcheng_cost,
            'yuanhaijingcheng_profit': yuanhaijingcheng_revenue - yuanhaijingcheng_cost,
            'yuanhaijingcheng_profit_rate': yuanhaijingcheng_profit_rate,
            'product_oil_revenue': product_oil_revenue,
            'product_oil_cost': product_oil_cost,
            'product_oil_profit': product_oil_revenue - product_oil_cost,
            'product_oil_profit_rate': product_oil_profit_rate,
        },

        # 任务类型统计
        'task_type_breakdown': {
            'marine_tasks_total': len(marine_tasks),
            'marine_tasks_completed': marine_completed,
            'client_tasks_total': len(client_tasks),
            'client_tasks_completed': client_completed,
            'yuanhaijingcheng_tasks_total': len(yuanhaijingcheng_tasks),
            'yuanhaijingcheng_tasks_completed': yuanhaijingcheng_completed,
            'product_oil_tasks_total': len(product_oil_tasks),
            'product_oil_tasks_completed': product_oil_completed,
        },

        #其他KPI
        'total_vessels': total_vessels,  # 总船舶数
        'vessel_working_days': vessel_working_days,  # 船舶工作天数字典
    }

    # 计算船队整体TCE指标和船型TCE指标
    fleet_total_revenue = 0
    fleet_total_variable_cost = 0
    fleet_total_voyage_days = 0

    # 按船型分组统计
    vessel_type_stats = {}  # {vessel_type: {task_count, revenue, variable_cost, voyage_days}}

    for vessel_code, plans in schedule.items():
        if not plans:
            continue
        vessel = next(v for v in vessels if v.code == vessel_code)
        v_type = vessel.type

        if v_type not in vessel_type_stats:
            vessel_type_stats[v_type] = {
                'task_count': 0, 'revenue': 0,
                'variable_cost': 0, 'voyage_days': 0
            }

        for i, plan in enumerate(plans):
            # 收入
            task = next((t for t in scheduled_tasks if t.id == plan['task_id']), None)
            plan_revenue = calculate_task_revenue(task) if task else plan.get('task_revenue', 0)
            # 变动成本
            plan_variable_cost = plan.get('variable_cost', 0)

            # 航次天数：当前航次结束时间 - 上一航次结束时间
            if i == 0:
                voyage_start = max(0, vessel.eta if vessel.eta else 0)
            else:
                voyage_start = plans[i - 1]['completion_time']
            voyage_days = (plan['completion_time'] - voyage_start) / 24

            fleet_total_revenue += plan_revenue
            fleet_total_variable_cost += plan_variable_cost
            fleet_total_voyage_days += voyage_days

            vessel_type_stats[v_type]['task_count'] += 1
            vessel_type_stats[v_type]['revenue'] += plan_revenue
            vessel_type_stats[v_type]['variable_cost'] += plan_variable_cost
            vessel_type_stats[v_type]['voyage_days'] += voyage_days

    # 船队整体TCE
    fleet_voyage_tce = (fleet_total_revenue - fleet_total_variable_cost) / fleet_total_voyage_days if fleet_total_voyage_days > 0 else 0

    # 船型TCE
    vessel_type_tce = {}
    for v_type, stats in vessel_type_stats.items():
        avg_tce = (stats['revenue'] - stats['variable_cost']) / stats['voyage_days'] if stats['voyage_days'] > 0 else 0
        vessel_type_tce[v_type] = {
            'task_count': stats['task_count'],
            'total_revenue': round(stats['revenue'], 2),
            'total_variable_cost': round(stats['variable_cost'], 2),
            'total_voyage_days': round(stats['voyage_days'], 2),
            'avg_tce': round(avg_tce, 2),
        }

    kpis['tce_analysis'] = {
        # 船队整体指标
        'fleet_total_revenue': round(fleet_total_revenue, 2),
        'fleet_total_variable_cost': round(fleet_total_variable_cost, 2),
        'fleet_net_earnings': round(fleet_total_revenue - fleet_total_variable_cost, 2),
        'fleet_total_voyage_days': round(fleet_total_voyage_days, 2),
        'fleet_voyage_tce': round(fleet_voyage_tce, 2),
        # 船型TCE指标
        'vessel_type_tce': vessel_type_tce,
    }

    return kpis

def print_schedule_summary(schedule, scheduled_tasks, unscheduled_tasks, kpis):
    """打印调度方案摘要"""
    print("\n" + "=" * 60)
    print("      改进的智能时间排程调度结果摘要          ")
    print("=" * 60)

    # 基本统计
    print(f"调度模式: {kpis.get('scheduling_mode', '未指定')}")

    print(f"\n任务安排情况:")
    print(f"  已安排任务: {len(scheduled_tasks)}个")
    print(f"  未安排任务: {len(unscheduled_tasks)}个")

    task_breakdown = kpis['task_type_breakdown']
    print(
        f"  海洋油任务: {task_breakdown['marine_tasks_completed']}个已安排, {task_breakdown['marine_tasks_total'] - task_breakdown['marine_tasks_completed']}个未安排")
    print(
        f"  大客户任务: {task_breakdown['client_tasks_completed']}个已安排, {task_breakdown['client_tasks_total'] - task_breakdown['client_tasks_completed']}个未安排")
    print(
        f"  远海景城任务: {task_breakdown['yuanhaijingcheng_tasks_completed']}个已安排, {task_breakdown['yuanhaijingcheng_tasks_total'] - task_breakdown['yuanhaijingcheng_tasks_completed']}个未安排")
    print(
        f"  成品油任务: {task_breakdown['product_oil_tasks_completed']}个已安排, {task_breakdown['product_oil_tasks_total'] - task_breakdown['product_oil_tasks_completed']}个未安排")

    print(f"\n完成率:")
    print(f"  海洋油任务完成率: {kpis['marine_completion_rate'] * 100:.1f}%")
    print(f"  大客户任务完成率: {kpis['client_completion_rate'] * 100:.1f}%")
    print(f"  远海景城任务完成率: {kpis['yuanhaijingcheng_completion_rate'] * 100:.1f}%")
    print(f"  成品油任务完成率: {kpis['product_oil_completion_rate'] * 100:.1f}%")

    subproblem_kpis = kpis.get('subproblem_kpis')
    if isinstance(subproblem_kpis, dict):
        print(f"\n独立核算摘要:")
        name_map = {
            'crude': '原油子问题',
            'product_oil': '成品油子问题',
        }
        for problem_key in ('crude', 'product_oil'):
            problem_kpi = subproblem_kpis.get(problem_key)
            if not isinstance(problem_kpi, dict):
                continue
            print(
                f"  {name_map.get(problem_key, problem_key)}: "
                f"总成本 {problem_kpi.get('total_cost', 0):,.0f}元, "
                f"总收益 {problem_kpi.get('total_revenue', 0):,.0f}元, "
                f"净利润 {problem_kpi.get('net_profit', 0):,.0f}元, "
                f"已安排 {problem_kpi.get('scheduled_tasks_count', 0)}个, "
                f"未安排 {problem_kpi.get('unscheduled_tasks_count', 0)}个, "
                f"使用船舶 {problem_kpi.get('used_vessels', 0)}/{problem_kpi.get('total_vessels', 0)}艘"
            )

    # 未完成订单详情
    if not unscheduled_tasks:
        print("  所有订单均已完成安排")
    else:
        print(f"  未完成订单详情:")

        # 按任务类型分组
        marine_unscheduled = [t for t in unscheduled_tasks if t.task_type == "marine"]
        client_unscheduled = [t for t in unscheduled_tasks if t.task_type == "client"]
        yuanhaijingcheng_unscheduled = [t for t in unscheduled_tasks if t.task_type == "yuanhaijingcheng"]
        product_oil_unscheduled = [t for t in unscheduled_tasks if t.task_type == "product_oil"]

        for task_type, tasks, type_name in [
            ("marine", marine_unscheduled, "海洋油"),
            ("client", client_unscheduled, "大客户"),
            ("yuanhaijingcheng", yuanhaijingcheng_unscheduled, "远海景城"),
            ("product_oil", product_oil_unscheduled, "成品油"),
        ]:
            if tasks:
                print(f"    {type_name}任务({len(tasks)}个):")
                for task in tasks:
                    print(f"      {task.id}: {task.load_port}→{task.unload_port}, {task.volume / 10000:.5f}万吨")

    # 核心财务指标
    # print(f"\n核心财务指标:")
    # print(f"  总收益: {kpis['total_revenue']:,.0f}元")
    # print(f"  总成本: {kpis['total_cost']:,.0f}元")
    # print(f"  净利润: {kpis['net_profit']:,.0f}元")

    # 成本结构分析
    # print(f"\n成本结构分析:")
    # cost_breakdown = kpis['cost_breakdown']
    # print(
    #     f"  日固定成本: {cost_breakdown['total_daily_fixed_cost']:,.0f}元 ({cost_breakdown['total_daily_fixed_cost'] / kpis['total_cost'] * 100:.1f}%)")
    # print(
    #     f"  任务相关成本: {cost_breakdown['total_task_cost']:,.0f}元 ({cost_breakdown['total_task_cost'] / kpis['total_cost'] * 100:.1f}%)")
    # print(f"    ├─ 总油耗成本: {cost_breakdown['total_fuel_cost']:,.0f}元")
    # print(f"    └─ 总港使费: {cost_breakdown['total_port_cost']:,.0f}元")

    #详细油耗成本分解
    # print(f"\n油耗成本详细分解")
    # print(f"  空载航行油耗: {cost_breakdown['ballast_sailing_cost']:,.0f}元")
    # print(f"  重载航行油耗: {cost_breakdown['laden_sailing_cost']:,.0f}元")
    # print(f"  装载作业油耗: {cost_breakdown['loading_operation_cost']:,.0f}元")
    # print(f"  卸载作业油耗: {cost_breakdown['unloading_operation_cost']:,.0f}元")
    # print(f"  空载等待油耗: {cost_breakdown['ballast_waiting_cost']:,.0f}元")
    # print(f"  重载等待油耗: {cost_breakdown['laden_waiting_cost']:,.0f}元")
    # print(f"  加温油耗: {cost_breakdown['heating_fuel_cost']:,.0f}元")
    # print(f"  航次间等待油耗: {cost_breakdown.get('inter_voyage_waiting_cost', 0):,.0f}元")
    # print(f"  月末空闲等待油耗: {cost_breakdown.get('post_task_idle_cost', 0):,.0f}元")

    # 分类收益分析
    # revenue_analysis = kpis['revenue_cost_analysis']
    # print(f"\n分类收益成本分析:")
    # if revenue_analysis['marine_cost'] > 0:
    #     print(f"  海洋油任务：")
    #     print(f"    收益: {revenue_analysis['marine_revenue']:,.0f}元")
    #     print(f"    成本: {revenue_analysis['marine_cost']:,.0f}元")
    #     print(f"    利润: {revenue_analysis['marine_profit']:,.0f}元")
    #     print(f"    利润率: {revenue_analysis['marine_profit_rate']:.1%}")

    # if revenue_analysis['client_cost'] > 0:
    #     print(f"  大客户任务:")
    #     print(f"    收益: {revenue_analysis['client_revenue']:,.0f}元")
    #     print(f"    成本: {revenue_analysis['client_cost']:,.0f}元")
    #     print(f"    利润: {revenue_analysis['client_profit']:,.0f}元")
    #     print(f"    利润率: {revenue_analysis['client_profit_rate']:.1%}")

    # if revenue_analysis['yuanhaijingcheng_cost'] > 0:
    #     print(f"  远海景城任务:")
    #     print(f"    收益: {revenue_analysis['yuanhaijingcheng_revenue']:,.0f}元")
    #     print(f"    成本: {revenue_analysis['yuanhaijingcheng_cost']:,.0f}元")
    #     print(f"    利润: {revenue_analysis['yuanhaijingcheng_profit']:,.0f}元")
    #     print(f"    利润率: {revenue_analysis['yuanhaijingcheng_profit_rate']:.1%}")

    # 资源利用情况
    # print(f"\n资源利用情况:")
    # print(f"  总任务天数: {kpis['total_task_days']:,.0f}天")
    # print(
    #     f"  船舶使用率: {kpis['vessel_utilization_rate'] * 100:.1f}% ({kpis['used_vessels']}/{kpis['total_vessels']}艘)")
    # print(f"  平均载重利用率: {kpis['avg_load_utilization'] * 100:.1f}% ")
    # print(f"  平均船舶任务数: {kpis['avg_tasks_per_vessel']:.1f} ")

    # 航行距离统计
    # print(f"\n航行距离统计:")
    # print(f"  空载航行距离: {kpis['distance_breakdown']['empty_distance']:,.0f}海里")
    # print(f"  重载航行距离: {kpis['distance_breakdown']['loaded_distance']:,.0f}海里")
    # print(f"  总航行距离: {kpis['distance_breakdown']['total_distance']:,.0f}海里")

    # 船舶使用详情
    # print(f"\n船舶使用详情:")
    # used_vessels = []
    # for vessel_code, plans in schedule.items():
    #     if plans:
    #         used_vessels.append((vessel_code, len(plans)))

    # used_vessels.sort(key=lambda x: x[1], reverse=True)
    # for vessel_code, task_count in used_vessels:
    #     working_days = kpis['vessel_working_days'].get(vessel_code, 0)
    #     print(f"  {vessel_code}: {task_count}个任务,工作{working_days:,.1f}天")

    # 显示位置连续性验证
    print(f"\n位置连续性验证:")
    validation_result = validate_schedule_consistency([], schedule)  # 传入空的vessels列表，使用schedule中的信息

    if validation_result['is_valid']:
        print(f"   所有船舶的位置连续性检查通过")
    else:
        print(f"    发现 {validation_result['position_errors']} 个位置连续性错误")
        print(f"    发现 {validation_result['time_conflicts']} 个时间冲突错误")

        # 显示详细的位置错误
        position_errors = [e for e in validation_result['detailed_errors'] if e['type'] == 'position_error']
        for error in position_errors[:5]:  # 只显示前5个
            print(
                f"   船舶{error['vessel']}: 任务{error['task']}期望从{error['expected']}开始, 实际从{error['actual']}开始")

    # TCE分析
    tce_analysis = kpis.get('tce_analysis', {})
    if tce_analysis:
        print(f"\nTCE分析（船队整体）:")
        print(f"  总收入: {tce_analysis.get('fleet_total_revenue', 0):,.2f}")
        print(f"  总变动成本: {tce_analysis.get('fleet_total_variable_cost', 0):,.2f}")
        print(f"  净收益: {tce_analysis.get('fleet_net_earnings', 0):,.2f}")
        print(f"  总航次天数: {tce_analysis.get('fleet_total_voyage_days', 0):,.2f}")
        print(f"  船队TCE: {tce_analysis.get('fleet_voyage_tce', 0):,.2f}")

        vessel_type_tce = tce_analysis.get('vessel_type_tce', {})
        if vessel_type_tce:
            print(f"\nTCE分析（按船型）:")
            for v_type, stats in vessel_type_tce.items():
                print(f"  {v_type}:")
                print(f"    任务数量: {stats['task_count']}")
                print(f"    累计收入: {stats['total_revenue']:,.2f}")
                print(f"    累计变动成本: {stats['total_variable_cost']:,.2f}")
                print(f"    累计执行天数: {stats['total_voyage_days']:,.2f}")
                print(f"    平均TCE: {stats['avg_tce']:,.2f}")

    print("=" * 60)

def create_gantt_chart(schedule, vessels, distances, reference_date=None, save_path=None):
    """创建甘特图"""
    fig, ax = plt.subplots(figsize=(20, 12))

    try:
        # 颜色定义
        colors = {
            'marine': '#2E8B57',  # 海绿 - 海洋油任务
            'client': '#4169E1',  # 蓝 - 大客户任务
            'yuanhaijingcheng': '#4169E1',  # 蓝 - 远海任务
            'product_oil': '#20B2AA',  # 青绿 - 成品油任务
            # 'sporadic': '#FF1493',  # 深粉 - 零星客源任务
            'travel': '#808080',  # 灰 - 航行
            'loading': '#FF6347',  # 红 - 装货
            'unloading': '#9370DB',  # 紫 - 卸货
            'port_waiting': '#FFD700',  # 金 - 港口等待
            'queue_waiting': '#FFA500',  # 橙 - 排队等泊
            'departure_waiting': '#FF69B4',  # 热粉 - 离港等待
            'idle': '#D3D3D3'  # 浅灰 - 闲置
        }

        # 基准时间
        base_date = reference_date

        def hours_to_date(hours):
            return base_date + timedelta(hours=hours)

        # 为每艘船绘制任务
        active_vessels = []  # 只显示有任务的船舶
        for vessel in vessels:
            if schedule[vessel.code]:
                active_vessels.append(vessel)

        if not active_vessels:
            print("没有船舶被安排任务")
            return fig

        y_positions = range(len(active_vessels))

        for i, vessel in enumerate(active_vessels):
            plans = schedule[vessel.code]
            y_pos = i


            for j, plan in enumerate(plans):
                # 任务基本信息
                task_type = plan['task_type']
                task_color = colors[task_type]

                # 1. 绘制前往装港的空载航行
                empty_travel_hours = plan.get('empty_travel_time', 0)
                if empty_travel_hours > 0:
                    ax.barh(y_pos, empty_travel_hours,
                            left=plan['departure_time'],
                            color=colors['travel'], alpha=0.4, height=0.6)

                    # 标记空载航行
                    if empty_travel_hours > 8:
                        ax.text(plan['departure_time'] + empty_travel_hours / 2, y_pos - 0.15,
                                f"空载→{plan['load_port']}", ha='center', va='center',
                                fontsize=7, style='italic', color='gray')

                # 2. 装货港等待
                # 2.1 港口关闭等待时间
                port_closed_waiting_load = plan.get('port_closed_waiting_load', 0)
                if port_closed_waiting_load > 0:
                    ax.barh(y_pos, port_closed_waiting_load,
                            left=plan['arrival_at_load'],
                            color=colors['port_waiting'], alpha=0.6, height=0.4)

                # 2.2 排队等泊时间
                queue_waiting_load = plan.get('queue_waiting_load', 0)
                queue_start = plan['arrival_at_load'] + port_closed_waiting_load
                if queue_waiting_load > 0:
                    ax.barh(y_pos, queue_waiting_load,
                            left=queue_start,
                            color=colors['queue_waiting'], alpha=0.8, height=0.5)

                # 3. 装货时间
                ax.barh(y_pos, plan['loading_time'],
                        left=plan['load_start_time'],
                        color=colors['loading'], height=0.8)

                # 4. 装货港离港等待时间
                load_departure_waiting = plan.get('load_departure_waiting', 0)
                if load_departure_waiting > 0:
                    ax.barh(y_pos, load_departure_waiting,
                            left=plan['loading_end_time'],
                            color=colors['departure_waiting'], alpha=0.7, height=0.4)

                # 5. 重载航行时间
                loaded_travel_time = plan.get('loaded_travel_time', 0)
                ax.barh(y_pos, loaded_travel_time,
                        left=plan['load_departure_time'],
                        color=colors['travel'], height=0.8)

                # 标记重载航行
                if loaded_travel_time > 8:
                    ax.text(plan['load_departure_time'] + loaded_travel_time / 2, y_pos + 0.15,
                            f"重载→{plan['unload_port']}", ha='center', va='center',
                            fontsize=7, style='italic', color='darkgreen')

                # 6. 卸货港详细等待时间显示
                # 6.1 港口关闭等待时间
                port_closed_waiting_unload = plan.get('port_closed_waiting_unload', 0)
                if port_closed_waiting_unload > 0:
                    ax.barh(y_pos, port_closed_waiting_unload,
                            left=plan['arrival_at_unload'],
                            color=colors['port_waiting'], alpha=0.6, height=0.4)

                # 6.2 排队等泊时间
                queue_waiting_unload = plan.get('queue_waiting_unload', 0)
                queue_start_unload = plan['arrival_at_unload'] + port_closed_waiting_unload
                if queue_waiting_unload > 0:
                    ax.barh(y_pos, queue_waiting_unload,
                            left=queue_start_unload,
                            color=colors['queue_waiting'], alpha=0.8, height=0.5)

                # 7. 卸货时间
                ax.barh(y_pos, plan['unloading_time'],
                        left=plan['unload_start_time'],
                        color=colors['unloading'], height=0.8)

                # 8. 卸货港离港等待时间
                completion_waiting = plan.get('completion_waiting', 0)
                if completion_waiting > 0:
                    ax.barh(y_pos, completion_waiting,
                            left=plan['unloading_end_time'],
                            color=colors['departure_waiting'], alpha=0.7, height=0.4)

                # 9. 任务标签
                task_duration = plan['completion_time'] - plan['departure_time']
                if task_duration > 12:
                    label_x = (plan['departure_time'] + plan['completion_time']) / 2
                    task_days = plan.get('task_duration_days', 1)
                    label_text = f"{plan['task_id']}\n从{plan['start_location']}\n出发:{plan['departure_time']:.0f}h\n({task_days:.1f}天)"
                    ax.text(label_x, y_pos, label_text,
                            ha='center', va='center', fontsize=6,
                            bbox=dict(boxstyle="round,pad=0.3", facecolor=task_color, alpha=0.8))

                # 10. 港口标签
                if plan['loading_time'] > 6:
                    ax.text(plan['load_start_time'] + plan['loading_time'] / 2, y_pos - 0.3,
                            f"装:{plan['load_port']}", ha='center', va='center', fontsize=6)

                if plan['unloading_time'] > 6:
                    ax.text(plan['unload_start_time'] + plan['unloading_time'] / 2, y_pos - 0.3,
                            f"卸:{plan['unload_port']}", ha='center', va='center', fontsize=6)

        # 设置坐标轴
        ax.set_yticks(y_positions)
        ax.set_yticklabels([f"{v.name}\n({_get_vessel_report_code(v)})" for v in active_vessels])

        # X轴设置
        max_time = 40 * 24  # 30天
        ax.set_xlim(0, max_time)

        # 设置X轴时间刻度
        time_ticks = list(range(0, max_time + 1, 24 * 2))  # 每2天一个刻度
        ax.set_xticks(time_ticks)

        # 时间标签
        time_labels = []
        for hours in time_ticks:
            date = hours_to_date(hours)
            time_labels.append(date.strftime('%m/%d'))
        ax.set_xticklabels(time_labels)

        # 添加网格
        ax.grid(True, axis='x', alpha=0.3)

        # 图例
        legend_elements = [
            mpatches.Patch(color=colors['marine'], label='海洋油任务'),
            mpatches.Patch(color=colors['client'], label='大客户任务'),
            mpatches.Patch(color=colors['yuanhaijingcheng'], label='远海景城任务'),
            mpatches.Patch(color=colors['product_oil'], label='成品油任务'),
            mpatches.Patch(color=colors['loading'], label='装货'),
            mpatches.Patch(color=colors['travel'], label='航行(重载)', alpha=0.8),
            mpatches.Patch(color=colors['travel'], label='航行(空载)', alpha=0.4),
            mpatches.Patch(color=colors['unloading'], label='卸货'),
            mpatches.Patch(color=colors['port_waiting'], label='等港口开放'),
            mpatches.Patch(color=colors['queue_waiting'], label='排队等泊'),
            mpatches.Patch(color=colors['departure_waiting'], label='离港等待')
        ]
        ax.legend(handles=legend_elements, loc='upper right', fontsize=10)

        # 标题和标签
        plt.title('智能排程船舶调度甘特图', fontsize=16, pad=20)
        plt.xlabel('时间 (日期)', fontsize=12)
        plt.ylabel('船舶', fontsize=12)

        plt.tight_layout()

        # 仅当调用方传入 save_path 时才保存（统一由 main/alns-api 控制输出目录）
        if save_path:
            import os
            parent_dir = os.path.dirname(os.path.abspath(save_path))
            if parent_dir and not os.path.exists(parent_dir):
                os.makedirs(parent_dir, exist_ok=True)
            try:
                fig.savefig(save_path, dpi=300, bbox_inches='tight')
            except Exception as e:
                pass

        return fig

    except Exception as e:
        print(f"生成甘特图时出错: {str(e)}")
        # 确保即使出错也释放资源
        plt.close(fig)
        raise


def _round1(value):
    """统一数值精度：保留1位小数"""
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return value


def _get_task_failure_summary(task, default_text='无法分配：缺少统一归因结果，请检查 failure_info 生成链路'):
    """导出原因只读 failure_info.summary，可附加候选信息。"""
    failure_info = getattr(task, 'failure_info', None)
    if not isinstance(failure_info, dict):
        return default_text

    summary = failure_info.get('summary') or default_text
    other_checks = failure_info.get('other_checks') or []
    candidate_parts = []
    for check in other_checks:
        if not isinstance(check, dict):
            continue
        if check.get('scope') != 'candidate':
            continue
        if check.get('reason_code') == 'validation_failed':
            vessel_id = check.get('candidate_vessel_id')
            pos = check.get('candidate_insert_position')
            msg = ((check.get('evidence') or {}).get('validation_msg')) or ''
            candidate_parts.append(f"校验失败(vessel={vessel_id}, pos={pos}, msg={msg})")
        else:
            candidate_parts.append(json.dumps(check, ensure_ascii=False))

    if candidate_parts:
        return summary + "；候选信息：" + candidate_parts[0]
    return summary


_TASK_TYPE_NAME_MAP = {
    'marine': '海洋油',
    'client': '大客户',
    'yuanhaijingcheng': '远海景城',
    'product_oil': '成品油',
}

_RELAX_SPEED_STEP = 0.5
_RELAX_SPEED_WINDOW = 2.0
_RELAX_BEAM_WIDTH = 4
_RELAX_CANDIDATES_PER_STATE = 6

_PLAN_COMPARE_FLOAT_KEYS = [
    'departure_time', 'arrival_at_load', 'load_port_open_time', 'load_start_time',
    'loading_end_time', 'load_departure_time', 'arrival_at_unload',
    'unload_port_open_time', 'unload_start_time', 'unloading_end_time',
    'completion_time', 'load_waiting_time', 'unload_waiting_time',
    'load_departure_waiting', 'completion_waiting', 'total_waiting_time',
    'variable_cost', 'total_fuel_cost', 'task_duration_days',
    'inter_voyage_waiting_time', 'load_operation_window_wait',
    'load_departure_window_wait', 'unload_operation_window_wait',
    'unload_departure_window_wait'
]

_PLAN_COMPARE_TEXT_KEYS = ['start_location', 'final_location']


def _format_window_hour(hour_value):
    """将小时数格式化为 H:MM。"""
    if hour_value is None or hour_value == '':
        return ''

    try:
        numeric_value = float(hour_value)
    except (TypeError, ValueError):
        return hour_value

    if abs(numeric_value - 24.0) < 1e-6:
        total_minutes = 24 * 60
    else:
        normalized_value = numeric_value % 24
        total_minutes = int(round(normalized_value * 60))

    hours = total_minutes // 60
    minutes = total_minutes % 60
    return f"{hours}:{minutes:02d}"


def _format_schedule_time(hour_value, reference_date):
    """导出时统一格式化时刻。"""
    if hour_value is None or hour_value == '':
        return ''

    if reference_date is None:
        return round(float(hour_value), 2)

    return reference_date + timedelta(hours=float(hour_value))


def _build_task_from_plan(plan):
    """用既有plan重建任务对象，便于沿用现有重算逻辑。"""
    volume = float(plan.get('volume', 0) or 0)
    task_revenue = float(plan.get('task_revenue', 0) or 0)
    freight_rate = task_revenue / volume if volume > 0 else 0

    temp_task = Task(
        id=plan.get('task_id'),
        task_type=plan.get('task_type'),
        load_port=plan.get('load_port'),
        unload_port=plan.get('unload_port'),
        volume=volume,
        earliest_load_time=float(plan.get('earliest_load_time', 0) or 0),
        latest_load_time=float(plan.get('latest_load_time', 720) or 720),
        freight_rate=freight_rate,
        allowed_vessels=None,
        assigned_vessel=plan.get('assigned_vessel'),
        heating_required=bool(plan.get('heating_required', False))
    )
    temp_task.oil_type = plan.get('oil_type', '')
    return temp_task


def _copy_non_timing_plan_fields(source_plan, target_plan):
    """保留重算前plan上的非时间类元数据。"""
    preserved_keys = [
        'optimized_empty_speed', 'optimized_loaded_speed', 'assigned_vessel',
        'order_code', 'oil_type', 'speed_optimization_summary'
    ]
    for key in preserved_keys:
        if key in source_plan and key not in target_plan:
            target_plan[key] = copy.deepcopy(source_plan[key])
    return target_plan


def _plans_are_different(base_plan, new_plan, tolerance=1e-2):
    """判断两个plan是否发生实质变化。"""
    if base_plan is None or new_plan is None:
        return True

    for key in _PLAN_COMPARE_TEXT_KEYS:
        if str(base_plan.get(key, '')) != str(new_plan.get(key, '')):
            return True

    for key in _PLAN_COMPARE_FLOAT_KEYS:
        base_value = float(base_plan.get(key, 0) or 0)
        new_value = float(new_plan.get(key, 0) or 0)
        if abs(base_value - new_value) > tolerance:
            return True

    return False


def _get_port_relaxation_id(port):
    """返回港口松弛分析使用的唯一码头标识。"""
    if port is None:
        return ''

    port_id = str(getattr(port, 'id', '')).strip()
    if port_id:
        return port_id

    parts = [
        str(getattr(port, 'port_name', '')).strip(),
        str(getattr(port, 'terminal_name', '')).strip(),
        str(getattr(port, 'wharf_name', '')).strip(),
    ]
    parts = [part for part in parts if part and part.lower() != 'nan']
    return "-".join(parts)


def _get_port_relaxation_label(port):
    """返回导出到Excel中的码头级展示名称。"""
    if port is None:
        return ''

    parts = [
        str(getattr(port, 'port_name', '')).strip(),
        str(getattr(port, 'terminal_name', '')).strip(),
        str(getattr(port, 'wharf_name', '')).strip(),
    ]
    parts = [part for part in parts if part and part.lower() != 'nan']
    if parts:
        return "-".join(parts)

    return _get_port_relaxation_id(port)


def _port_has_restrictive_window(port):
    """仅将非全天开放的码头纳入港口松弛分析。"""
    if port is None:
        return False

    window_start, window_end = get_port_operation_window(port)
    return not is_full_day_window(window_start, window_end)


def _get_plan_direct_port_window_impacts(plan, ports, vessel_codes):
    """提取plan中由码头靠离泊窗直接造成的等待。"""
    impacts = []
    port_mappings = [
        ('load_port', 'load_operation_window_wait', 'load_departure_window_wait'),
        ('unload_port', 'unload_operation_window_wait', 'unload_departure_window_wait'),
    ]

    for port_field, operation_wait_key, departure_wait_key in port_mappings:
        port = get_port_with_default(ports, plan.get(port_field, ''), vessel_codes)
        if not _port_has_restrictive_window(port):
            continue

        operation_wait = float(plan.get(operation_wait_key, 0) or 0)
        departure_wait = float(plan.get(departure_wait_key, 0) or 0)
        if operation_wait <= 1e-6 and departure_wait <= 1e-6:
            continue

        impacts.append({
            'port': port,
            'port_id': _get_port_relaxation_id(port),
            'port_label': _get_port_relaxation_label(port),
            'operation_wait': operation_wait,
            'departure_wait': departure_wait,
        })

    return impacts


def _plan_is_directly_affected_by_relaxed_port(plan, relaxed_port_id, ports, vessel_codes):
    """判断该plan是否被指定码头的靠离泊窗直接卡住。"""
    for impact in _get_plan_direct_port_window_impacts(plan, ports, vessel_codes):
        if impact['port_id'] == relaxed_port_id:
            return True
    return False


def _schedule_plan_touches_port(plan, relaxed_port_id, ports, vessel_codes):
    """判断plan是否涉及指定松弛码头。"""
    for port_field in ('load_port', 'unload_port'):
        port = get_port_with_default(ports, plan.get(port_field, ''), vessel_codes)
        if _get_port_relaxation_id(port) == relaxed_port_id:
            return True
    return False


def _calculate_vessel_total_cost_map(schedule, vessels, ports):
    """按现有Excel成本口径计算单船总成本。"""
    scheduling_period_hours = calculate_actual_scheduling_period_hours(schedule, vessels)
    actual_period_days = scheduling_period_hours / 24
    vessel_codes = [v.code for v in vessels]

    vessel_cost_map = {}
    for vessel in vessels:
        plans = schedule.get(vessel.code, [])
        fuel_price = _resolve_fuel_price(vessel)

        a2_fixed_cost = vessel.daily_fixed_cost * actual_period_days
        a3_pre_idle_cost = 0
        a4_post_idle_cost = 0
        a5_unused_idle_cost = 0
        a11_ballast_sailing_cost = 0
        a12_laden_sailing_cost = 0
        a13_loading_operation_cost = 0
        a14_unloading_operation_cost = 0
        a15_ballast_waiting_cost = 0
        a16_laden_waiting_cost = 0
        a17_load_departure_waiting_cost = 0
        a18_completion_waiting_cost = 0
        a19_heating_fuel_cost = 0
        a110_inter_voyage_waiting_cost = 0
        task_port_cost = 0

        if not plans:
            period_start = max(0, vessel.eta if vessel.eta else 0)
            idle_hours = scheduling_period_hours - period_start
            if idle_hours > 0:
                idle_days = idle_hours / 24
                idle_consumption = vessel.ballast_idle_cons * idle_days
                a5_unused_idle_cost = idle_consumption * fuel_price
        else:
            first_task_departure = plans[0]['departure_time']
            period_start = max(0, vessel.eta if vessel.eta else 0)
            if first_task_departure > period_start:
                pre_idle_hours = first_task_departure - period_start
                pre_idle_days = pre_idle_hours / 24
                pre_idle_consumption = vessel.ballast_idle_cons * pre_idle_days
                a3_pre_idle_cost = pre_idle_consumption * fuel_price

            last_task_end = plans[-1]['completion_time']
            if last_task_end < scheduling_period_hours:
                post_idle_hours = scheduling_period_hours - last_task_end
                post_idle_days = post_idle_hours / 24
                post_idle_consumption = vessel.ballast_idle_cons * post_idle_days
                a4_post_idle_cost = post_idle_consumption * fuel_price

            for i, plan in enumerate(plans):
                cost_result = calculate_task_cost(plan, ports, vessel_codes)
                fuel_breakdown = cost_result['fuel_cost_breakdown']
                task_port_cost += cost_result['port_cost']

                a11_ballast_sailing_cost += fuel_breakdown.get('ballast_sailing_cost', 0)
                a12_laden_sailing_cost += fuel_breakdown.get('laden_sailing_cost', 0)
                a13_loading_operation_cost += fuel_breakdown.get('loading_operation_cost', 0)
                a14_unloading_operation_cost += fuel_breakdown.get('unloading_operation_cost', 0)
                a15_ballast_waiting_cost += fuel_breakdown.get('ballast_waiting_cost', 0)
                a16_laden_waiting_cost += fuel_breakdown.get('laden_waiting_cost', 0)
                a17_load_departure_waiting_cost += fuel_breakdown.get('load_departure_waiting_cost', 0)
                a18_completion_waiting_cost += fuel_breakdown.get('completion_waiting_cost', 0)
                a19_heating_fuel_cost += fuel_breakdown.get('heating_fuel_cost', 0)
                a110_inter_voyage_waiting_cost += fuel_breakdown.get('inter_voyage_waiting_cost', 0)

                if i == 0:
                    a110_inter_voyage_waiting_cost -= max(0, plan.get('inter_voyage_waiting_cost', 0))

        a1_task_cost = (
            a11_ballast_sailing_cost + a12_laden_sailing_cost +
            a13_loading_operation_cost + a14_unloading_operation_cost +
            a15_ballast_waiting_cost + a16_laden_waiting_cost +
            a17_load_departure_waiting_cost + a18_completion_waiting_cost +
            a19_heating_fuel_cost + a110_inter_voyage_waiting_cost +
            task_port_cost
        )
        vessel_cost_map[vessel.code] = (
            a1_task_cost + a2_fixed_cost + a3_pre_idle_cost + a4_post_idle_cost + a5_unused_idle_cost
        )

    return vessel_cost_map


def _calculate_schedule_tce_metrics(schedule, vessels, reference_date, historical_tce_data):
    """计算船队与单船TCE。"""
    if historical_tce_data is not None and reference_date is not None:
        return calculate_fleet_tce(schedule, vessels, reference_date, historical_tce_data)

    vessel_tce_map = {}
    fleet_total_revenue = 0
    fleet_total_var_cost = 0
    fleet_total_voyage_days = 0

    for vessel in vessels:
        plans = schedule.get(vessel.code, [])
        if not plans:
            vessel_tce_map[vessel.code] = 0
            continue

        vessel_revenue = 0
        vessel_var_cost = 0
        vessel_voyage_days = 0
        for i, plan in enumerate(plans):
            prev_end = max(0, vessel.eta if vessel.eta else 0) if i == 0 else plans[i - 1]['completion_time']
            vessel_revenue += plan.get('task_revenue', 0)
            vessel_var_cost += plan.get('variable_cost', 0)
            vessel_voyage_days += max(0, plan['completion_time'] - prev_end) / 24

        vessel_tce = (
            (vessel_revenue - vessel_var_cost) / vessel_voyage_days
            if vessel_voyage_days > 0 else 0
        )
        vessel_tce_map[vessel.code] = vessel_tce
        fleet_total_revenue += vessel_revenue
        fleet_total_var_cost += vessel_var_cost
        fleet_total_voyage_days += vessel_voyage_days

    fleet_tce = (
        (fleet_total_revenue - fleet_total_var_cost) / fleet_total_voyage_days
        if fleet_total_voyage_days > 0 else 0
    )
    return fleet_tce, vessel_tce_map


def _clip_speed(vessel, speed):
    """将候选航速裁剪到船舶允许范围内。"""
    speed = float(speed)
    min_speed = float(getattr(vessel, 'min_speed', speed) or speed)
    max_speed = float(getattr(vessel, 'max_speed', speed) or speed)
    return max(min_speed, min(max_speed, speed))


def _generate_speed_candidates(vessel, base_speed):
    """围绕当前航速生成离散候选值。"""
    base_speed = float(base_speed)
    candidates = set()
    for delta in (-_RELAX_SPEED_WINDOW, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, _RELAX_SPEED_WINDOW):
        candidates.add(round(_clip_speed(vessel, base_speed + delta), 2))

    candidates.add(round(_clip_speed(vessel, getattr(vessel, 'min_speed', base_speed)), 2))
    candidates.add(round(_clip_speed(vessel, getattr(vessel, 'max_speed', base_speed)), 2))
    candidates.add(round(_clip_speed(vessel, base_speed), 2))
    return sorted(candidates)


def _build_relaxation_reference_plan(base_plan, empty_speed, loaded_speed, vessel, distances,
                                     port_to_mark_mapping):
    """为松弛后的单船启发式搜索构造参考plan。"""
    reference_plan = copy.deepcopy(base_plan)

    removable_keys = [
        'empty_fuel_consumption', 'empty_fuel_cost',
        'loaded_fuel_consumption', 'loaded_fuel_cost',
        'total_fuel_consumption', 'total_fuel_cost', 'variable_cost',
    ]
    for key in removable_keys:
        reference_plan.pop(key, None)

    reference_plan['optimized_empty_speed'] = float(empty_speed)
    reference_plan['optimized_loaded_speed'] = float(loaded_speed)

    empty_distance = get_distance_between_ports(
        base_plan.get('start_location', ''),
        base_plan.get('load_port', ''),
        distances,
        port_to_mark_mapping
    )
    loaded_distance = get_distance_between_ports(
        base_plan.get('load_port', ''),
        base_plan.get('unload_port', ''),
        distances,
        port_to_mark_mapping
    )

    if empty_distance is None:
        empty_distance = 150
    if loaded_distance is None:
        loaded_distance = 150

    reference_plan['empty_travel_time'] = (
        empty_distance / float(empty_speed) if float(empty_speed) > 1e-6 else base_plan.get('empty_travel_time', 0)
    )
    reference_plan['loaded_travel_time'] = (
        loaded_distance / float(loaded_speed) if float(loaded_speed) > 1e-6 else base_plan.get('loaded_travel_time', 0)
    )
    return reference_plan


def _generate_target_load_time_candidates(base_plan, current_time, empty_travel_time):
    """生成松弛后单航次的目标到装港时刻候选。"""
    candidates = []
    queue_waiting_load = float(base_plan.get('queue_waiting_load', 0) or 0)

    raw_candidates = [
        base_plan.get('arrival_at_load'),
        base_plan.get('load_port_open_time'),
        float(base_plan.get('load_start_time', 0) or 0) - queue_waiting_load,
        base_plan.get('load_start_time'),
        float(current_time) + float(empty_travel_time),
    ]

    seen = set()
    for value in raw_candidates:
        if value is None or value == '':
            continue
        try:
            numeric_value = round(float(value), 4)
        except (TypeError, ValueError):
            continue
        if numeric_value not in seen:
            seen.add(numeric_value)
            candidates.append(float(numeric_value))
    return candidates


def _candidate_respects_baseline_milestones(base_plan, candidate_plan, tolerance=1e-2):
    """松弛后的后优化只允许消化既有等待，不允许把关键作业节点拖晚于基准。"""
    milestone_fields = [
        'load_start_time',
        'load_departure_time',
        'unload_start_time',
        'completion_time',
    ]
    for field in milestone_fields:
        base_value = base_plan.get(field)
        candidate_value = candidate_plan.get(field)
        if base_value is None or candidate_value is None:
            continue
        if float(candidate_value) > float(base_value) + tolerance:
            return False
    return True


def _enumerate_relaxed_voyage_candidates(vessel, base_plan, current_location, current_time,
                                         relaxed_port_id, ports, distances, vessel_codes,
                                         port_to_mark_mapping):
    """枚举固定顺序下单航次的离散搜速候选。"""
    temp_task = _build_task_from_plan(base_plan)
    base_empty_speed = float(base_plan.get('optimized_empty_speed', vessel.ballast_speed) or vessel.ballast_speed)
    base_loaded_speed = float(base_plan.get('optimized_loaded_speed', vessel.laden_speed) or vessel.laden_speed)

    candidate_plans = []
    seen_signatures = set()

    for empty_speed in _generate_speed_candidates(vessel, base_empty_speed):
        empty_only_reference = _build_relaxation_reference_plan(
            base_plan, empty_speed, base_loaded_speed, vessel, distances, port_to_mark_mapping
        )
        target_load_times = _generate_target_load_time_candidates(
            base_plan, current_time, empty_only_reference.get('empty_travel_time', base_plan.get('empty_travel_time', 0))
        )

        for loaded_speed in _generate_speed_candidates(vessel, base_loaded_speed):
            reference_plan = _build_relaxation_reference_plan(
                base_plan, empty_speed, loaded_speed, vessel, distances, port_to_mark_mapping
            )
            for target_load_time in target_load_times:
                candidate_plan = calculate_optimal_departure_time_from_location(
                    vessel,
                    vessel_codes,
                    temp_task,
                    ports,
                    distances,
                    current_location,
                    current_time,
                    target_load_time,
                    port_to_mark_mapping,
                    reference_plan=reference_plan,
                    relaxed_port_names={relaxed_port_id},
                )
                if candidate_plan is None:
                    continue

                candidate_plan['optimized_empty_speed'] = float(empty_speed)
                candidate_plan['optimized_loaded_speed'] = float(loaded_speed)
                candidate_plan = _copy_non_timing_plan_fields(base_plan, candidate_plan)
                if not _candidate_respects_baseline_milestones(base_plan, candidate_plan):
                    continue

                signature = (
                    round(float(candidate_plan.get('departure_time', 0) or 0), 2),
                    round(float(candidate_plan.get('load_start_time', 0) or 0), 2),
                    round(float(candidate_plan.get('load_departure_time', 0) or 0), 2),
                    round(float(candidate_plan.get('arrival_at_unload', 0) or 0), 2),
                    round(float(candidate_plan.get('completion_time', 0) or 0), 2),
                    round(float(candidate_plan.get('variable_cost', 0) or 0), 2),
                    round(float(candidate_plan.get('optimized_empty_speed', 0) or 0), 2),
                    round(float(candidate_plan.get('optimized_loaded_speed', 0) or 0), 2),
                )
                if signature in seen_signatures:
                    continue
                seen_signatures.add(signature)
                candidate_plans.append(candidate_plan)

    if not candidate_plans:
        return []

    candidate_plans.sort(
        key=lambda plan: (
            float(plan.get('variable_cost', 0) or 0),
            float(plan.get('completion_time', 0) or 0),
        )
    )
    return candidate_plans[: max(_RELAX_CANDIDATES_PER_STATE, 1)]


def _evaluate_vessel_candidate_schedule(full_schedule, vessel_code, candidate_plans, vessels, ports,
                                        reference_date, historical_tce_data):
    """在全船队上下文中评估单船候选时间表的成本与TCE。"""
    test_schedule = copy.deepcopy(full_schedule)
    test_schedule[vessel_code] = copy.deepcopy(candidate_plans)
    vessel_cost_map = _calculate_vessel_total_cost_map(test_schedule, vessels, ports)
    fleet_tce, vessel_tce_map = _calculate_schedule_tce_metrics(
        test_schedule, vessels, reference_date, historical_tce_data
    )
    return {
        'fleet_total_cost': float(sum(vessel_cost_map.values()) or 0),
        'fleet_tce': float(fleet_tce or 0),
        'vessel_cost': float(vessel_cost_map.get(vessel_code, 0) or 0),
        'vessel_tce': float(vessel_tce_map.get(vessel_code, 0) or 0),
    }


def _select_best_relaxed_vessel_schedule(full_schedule, baseline_schedule, vessel, vessels, ports,
                                         distances, relaxed_port_id, first_affected_index,
                                         reference_date=None, historical_tce_data=None):
    """对单船受影响尾段做离散搜速+适当等待的简单启发式后优化。"""
    baseline_plans = baseline_schedule.get(vessel.code, [])
    if not baseline_plans:
        return []

    vessel_codes = [v.code for v in vessels]
    port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports) if ports else None

    prefix_plans = copy.deepcopy(baseline_plans[:first_affected_index])
    if first_affected_index == 0:
        initial_location = vessel.eta_terminal or baseline_plans[0].get('start_location', '')
        initial_time = float(vessel.eta if vessel.eta is not None else 0)
    else:
        prev_plan = prefix_plans[-1]
        initial_location = prev_plan.get('final_location', prev_plan.get('unload_port', ''))
        initial_time = float(prev_plan.get('completion_time', 0) or 0)

    beam = [{
        'plans': prefix_plans,
        'current_location': initial_location,
        'current_time': initial_time,
        'cumulative_variable_cost': sum(float(plan.get('variable_cost', 0) or 0) for plan in prefix_plans),
    }]

    for base_plan in baseline_plans[first_affected_index:]:
        expanded_states = []
        for state in beam:
            candidate_plans = _enumerate_relaxed_voyage_candidates(
                vessel,
                base_plan,
                state['current_location'],
                state['current_time'],
                relaxed_port_id,
                ports,
                distances,
                vessel_codes,
                port_to_mark_mapping,
            )
            for candidate_plan in candidate_plans:
                expanded_states.append({
                    'plans': state['plans'] + [candidate_plan],
                    'current_location': candidate_plan.get('final_location', candidate_plan.get('unload_port', '')),
                    'current_time': float(candidate_plan.get('completion_time', 0) or 0),
                    'cumulative_variable_cost': (
                        state['cumulative_variable_cost'] +
                        float(candidate_plan.get('variable_cost', 0) or 0)
                    ),
                })

        if not expanded_states:
            return copy.deepcopy(full_schedule.get(vessel.code, baseline_plans))

        deduped_states = {}
        for state in expanded_states:
            signature = (
                round(float(state['current_time']), 2),
                str(state['current_location']),
                len(state['plans']),
                round(float(state['plans'][-1].get('optimized_empty_speed', vessel.ballast_speed) or vessel.ballast_speed), 2),
                round(float(state['plans'][-1].get('optimized_loaded_speed', vessel.laden_speed) or vessel.laden_speed), 2),
            )
            best_state = deduped_states.get(signature)
            if best_state is None or state['cumulative_variable_cost'] < best_state['cumulative_variable_cost']:
                deduped_states[signature] = state

        beam = sorted(
            deduped_states.values(),
            key=lambda state: (state['cumulative_variable_cost'], state['current_time'])
        )[: max(_RELAX_BEAM_WIDTH, 1)]

    candidate_plan_sets = [state['plans'] for state in beam]
    candidate_plan_sets.append(copy.deepcopy(full_schedule.get(vessel.code, baseline_plans)))
    candidate_plan_sets.append(copy.deepcopy(baseline_plans))

    unique_candidates = []
    seen_signatures = set()
    for plans in candidate_plan_sets:
        signature = tuple(
            (
                round(float(plan.get('departure_time', 0) or 0), 2),
                round(float(plan.get('completion_time', 0) or 0), 2),
                round(float(plan.get('variable_cost', 0) or 0), 2),
            )
            for plan in plans
        )
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        unique_candidates.append(plans)

    best_plans = copy.deepcopy(baseline_plans)
    best_metrics = _evaluate_vessel_candidate_schedule(
        full_schedule, vessel.code, best_plans, vessels, ports, reference_date, historical_tce_data
    )

    for candidate_plans in unique_candidates:
        candidate_metrics = _evaluate_vessel_candidate_schedule(
            full_schedule, vessel.code, candidate_plans, vessels, ports, reference_date, historical_tce_data
        )
        if (
            candidate_metrics['fleet_total_cost'] < best_metrics['fleet_total_cost'] - 1e-2 or
            (
                abs(candidate_metrics['fleet_total_cost'] - best_metrics['fleet_total_cost']) <= 1e-2 and
                candidate_metrics['fleet_tce'] > best_metrics['fleet_tce'] + 1e-2
            ) or
            (
                abs(candidate_metrics['fleet_total_cost'] - best_metrics['fleet_total_cost']) <= 1e-2 and
                abs(candidate_metrics['fleet_tce'] - best_metrics['fleet_tce']) <= 1e-2 and
                candidate_metrics['vessel_cost'] < best_metrics['vessel_cost'] - 1e-2
            ) or
            (
                abs(candidate_metrics['fleet_total_cost'] - best_metrics['fleet_total_cost']) <= 1e-2 and
                abs(candidate_metrics['fleet_tce'] - best_metrics['fleet_tce']) <= 1e-2 and
                abs(candidate_metrics['vessel_cost'] - best_metrics['vessel_cost']) <= 1e-2 and
                candidate_metrics['vessel_tce'] > best_metrics['vessel_tce'] + 1e-2
            )
        ):
            best_plans = copy.deepcopy(candidate_plans)
            best_metrics = candidate_metrics

    return best_plans


def _post_optimize_relaxed_schedule(relaxed_schedule, baseline_schedule, touched_vessels,
                                    first_affected_indices, vessels, ports, distances,
                                    relaxed_port_id, reference_date=None, historical_tce_data=None):
    """对单码头松弛后的受影响船做启发式后优化。"""
    optimized_schedule = copy.deepcopy(relaxed_schedule)
    optimized_vessels = set()

    for vessel in vessels:
        if vessel.code not in touched_vessels:
            continue

        first_affected_index = first_affected_indices.get(vessel.code)
        if first_affected_index is None:
            continue

        best_plans = _select_best_relaxed_vessel_schedule(
            optimized_schedule,
            baseline_schedule,
            vessel,
            vessels,
            ports,
            distances,
            relaxed_port_id,
            first_affected_index,
            reference_date,
            historical_tce_data,
        )
        optimized_schedule[vessel.code] = best_plans
        optimized_vessels.add(vessel.code)

    return optimized_schedule, optimized_vessels


def _recalculate_schedule_for_relaxed_port(schedule, vessels, ports, distances, relaxed_port_id):
    """仅放松单个码头靠离泊窗，并重算相关船舶全链路时间表。"""
    vessel_codes = [v.code for v in vessels]
    port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports) if ports else None
    relaxed_schedule = copy.deepcopy(schedule)
    touched_vessels = set()
    first_affected_indices = {}

    for vessel in vessels:
        baseline_plans = schedule.get(vessel.code, [])
        if not baseline_plans:
            continue

        first_affected_index = None
        for index, plan in enumerate(baseline_plans):
            if _plan_is_directly_affected_by_relaxed_port(
                plan, relaxed_port_id, ports, vessel_codes
            ):
                first_affected_index = index
                break

        if first_affected_index is None:
            continue

        touched_vessels.add(vessel.code)
        first_affected_indices[vessel.code] = first_affected_index
        recalculated_plans = copy.deepcopy(baseline_plans[:first_affected_index])
        if first_affected_index == 0:
            current_location = vessel.eta_terminal or baseline_plans[0].get('start_location', '')
            current_time = vessel.eta if vessel.eta is not None else 0
        else:
            prev_plan = recalculated_plans[-1]
            current_location = prev_plan.get('final_location', prev_plan.get('unload_port', ''))
            current_time = float(prev_plan.get('completion_time', 0) or 0)

        for base_plan in baseline_plans[first_affected_index:]:
            temp_task = _build_task_from_plan(base_plan)
            reference_empty_travel = float(base_plan.get('empty_travel_time', 0) or 0)
            # 松弛后不再机械继承基准中的航次间等待，直接按当前最早可行动时刻推进；
            # 若后续订单时间窗仍然生效，则由 calculate_optimal_departure_time_from_location 内部继续约束。
            target_load_time = current_time + reference_empty_travel
            recalculated_plan = calculate_optimal_departure_time_from_location(
                vessel,
                vessel_codes,
                temp_task,
                ports,
                distances,
                current_location,
                current_time,
                target_load_time,
                port_to_mark_mapping,
                reference_plan=base_plan,
                relaxed_port_names={relaxed_port_id},
            )
            if recalculated_plan is None:
                return None, touched_vessels, first_affected_indices

            recalculated_plan = _copy_non_timing_plan_fields(base_plan, recalculated_plan)
            recalculated_plans.append(recalculated_plan)
            current_location = recalculated_plan['final_location']
            current_time = recalculated_plan['completion_time']

        relaxed_schedule[vessel.code] = recalculated_plans

    return relaxed_schedule, touched_vessels, first_affected_indices


def _build_event_window_context(plan, event_type, ports, vessel_codes):
    """构造事件记录表中的港口时间窗说明字段。"""
    context_mapping = {
        '到装港': ('load_port', 'arrival_at_load', 'port_closed_waiting_load'),
        '装货开始': ('load_port', 'load_start_time', 'load_operation_window_wait'),
        '装货完成': ('load_port', 'loading_end_time', 'load_departure_window_wait'),
        '离装港': ('load_port', 'load_departure_time', 'load_departure_window_wait'),
        '到卸港': ('unload_port', 'arrival_at_unload', 'port_closed_waiting_unload'),
        '卸货开始': ('unload_port', 'unload_start_time', 'unload_operation_window_wait'),
        '卸货完成': ('unload_port', 'unloading_end_time', 'unload_departure_window_wait'),
        '离卸港': ('unload_port', 'completion_time', 'unload_departure_window_wait'),
    }

    mapping = context_mapping.get(event_type)
    if mapping is None:
        return {
            'window_start': '',
            'window_end': '',
            'affected': '否',
            'boundary_diff': '',
            'direction': '',
        }

    port = get_port_with_default(ports, plan.get(mapping[0], ''), vessel_codes)
    window_start, window_end = get_port_operation_window(port)
    analysis = analyze_port_window_time(plan.get(mapping[1], 0), window_start, window_end)
    affected = float(plan.get(mapping[2], 0) or 0) > 1e-6

    return {
        'window_start': _format_window_hour(window_start),
        'window_end': _format_window_hour(window_end),
        'affected': '是' if affected else '否',
        'boundary_diff': (
            round(float(analysis['nearest_boundary_diff']), 2)
            if analysis['nearest_boundary_diff'] is not None else ''
        ),
        'direction': analysis['status'],
    }


def _build_port_negotiation_text(relaxed_port_id, relaxed_port_name, vessel, plan, relaxed_plan,
                                 event_type, ports, vessel_codes, reference_date):
    """为被软化的到港/离港事件生成与港口协商文本。"""
    if event_type not in ('到装港', '到卸港', '离装港', '离卸港'):
        return ''

    port_field = 'load_port' if event_type in ('到装港', '离装港') else 'unload_port'
    port = get_port_with_default(ports, plan.get(port_field, ''), vessel_codes)
    if _get_port_relaxation_id(port) != relaxed_port_id:
        return ''

    vessel_display = f"{vessel.name}（{_get_vessel_report_code(vessel)}）"

    if event_type == '到装港' and float(plan.get('load_operation_window_wait', 0) or 0) > 1e-6:
        arrive_text = _format_schedule_time(relaxed_plan.get('arrival_at_load', ''), reference_date)
        return f"建议与{relaxed_port_name}港口协商，争取{vessel_display}轮于{arrive_text}抵达后能够直接靠泊"

    if event_type == '到卸港' and float(plan.get('unload_operation_window_wait', 0) or 0) > 1e-6:
        arrive_text = _format_schedule_time(relaxed_plan.get('arrival_at_unload', ''), reference_date)
        return f"建议与{relaxed_port_name}港口协商，争取{vessel_display}轮于{arrive_text}抵达后能够直接靠泊"

    if event_type == '离装港' and float(plan.get('load_departure_window_wait', 0) or 0) > 1e-6:
        finish_text = _format_schedule_time(relaxed_plan.get('loading_end_time', ''), reference_date)
        return f"建议与{relaxed_port_name}港口协商，争取{vessel_display}于{finish_text}完货后能够离泊执行下一航次"

    if event_type == '离卸港' and float(plan.get('unload_departure_window_wait', 0) or 0) > 1e-6:
        finish_text = _format_schedule_time(relaxed_plan.get('unloading_end_time', ''), reference_date)
        return f"建议与{relaxed_port_name}港口协商，争取{vessel_display}于{finish_text}完货后能够离泊执行下一航次"

    return ''


def _make_event_row(relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, plan, relaxed_plan,
                    event_type, base_time_field, relaxed_time_field, ports, vessel_codes, reference_date):
    """生成单条事件记录。"""
    window_context = _build_event_window_context(plan, event_type, ports, vessel_codes)
    baseline_time = float(plan.get(base_time_field, 0) or 0)
    new_time = float(relaxed_plan.get(relaxed_time_field, 0) or 0)
    negotiation_text = _build_port_negotiation_text(
        relaxed_port_id, relaxed_port_name, vessel, plan, relaxed_plan,
        event_type, ports, vessel_codes, reference_date
    )

    return {
        '所属松弛港口': relaxed_port_name,
        '船舶编码': _get_vessel_report_code(vessel),
        '船型': vessel.type,
        '事件记录索引': record_index,
        '航次序号': voyage_index,
        '订单ID': plan.get('task_id', ''),
        '当前任务类型': _TASK_TYPE_NAME_MAP.get(plan.get('task_type', ''), plan.get('task_type', '')),
        '起始位置': plan.get('start_location', ''),
        '装货港': plan.get('load_port', ''),
        '卸货港': plan.get('unload_port', ''),
        '事件类型': event_type,
        '基准时刻': baseline_time,
        '松弛后时刻': new_time,
        '时间变化(小时)': round(new_time - baseline_time, 2),
        '港口允许开始时间': window_context['window_start'],
        '港口允许结束时间': window_context['window_end'],
        '是否受港口靠离泊窗约束影响': window_context['affected'],
        '与时间窗最近边界差值(小时)': window_context['boundary_diff'],
        '差值方向（窗内/早到/晚到）': window_context['direction'],
        '与港口协商文本': negotiation_text,
    }


def _build_event_rows_for_vessel(relaxed_port_id, relaxed_port_name, record_index, vessel, base_plans,
                                 relaxed_plans, ports, vessel_codes, distances, reference_date):
    """输出受影响船舶的全链条事件记录。"""
    event_rows = []

    if not base_plans or not relaxed_plans:
        return event_rows

    first_plan = base_plans[0]
    event_rows.append({
        '所属松弛港口': relaxed_port_name,
        '船舶编码': _get_vessel_report_code(vessel),
        '船型': vessel.type,
        '事件记录索引': record_index,
        '航次序号': 0,
        '订单ID': first_plan.get('task_id', ''),
        '当前任务类型': _TASK_TYPE_NAME_MAP.get(first_plan.get('task_type', ''), first_plan.get('task_type', '')),
        '起始位置': vessel.eta_terminal,
        '装货港': first_plan.get('load_port', ''),
        '卸货港': first_plan.get('unload_port', ''),
        '事件类型': '起始',
        '基准时刻': float(vessel.eta if vessel.eta is not None else 0),
        '松弛后时刻': float(vessel.eta if vessel.eta is not None else 0),
        '时间变化(小时)': 0,
        '港口允许开始时间': '',
        '港口允许结束时间': '',
        '是否受港口靠离泊窗约束影响': '否',
        '与时间窗最近边界差值(小时)': '',
        '差值方向（窗内/早到/晚到）': '',
        '与港口协商文本': '',
    })

    for voyage_index, (base_plan, relaxed_plan) in enumerate(zip(base_plans, relaxed_plans), start=1):
        event_rows.extend([
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '到装港', 'arrival_at_load', 'arrival_at_load',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '装货开始', 'load_start_time', 'load_start_time',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '装货完成', 'loading_end_time', 'loading_end_time',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '离装港', 'load_departure_time', 'load_departure_time',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '到卸港', 'arrival_at_unload', 'arrival_at_unload',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '卸货开始', 'unload_start_time', 'unload_start_time',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '卸货完成', 'unloading_end_time', 'unloading_end_time',
                ports, vessel_codes, reference_date
            ),
            _make_event_row(
                relaxed_port_id, relaxed_port_name, record_index, vessel, voyage_index, base_plan, relaxed_plan,
                '离卸港', 'completion_time', 'completion_time',
                ports, vessel_codes, reference_date
            ),
        ])

    last_plan = base_plans[-1]
    last_relaxed_plan = relaxed_plans[-1]
    event_rows.append({
        '所属松弛港口': relaxed_port_name,
        '船舶编码': _get_vessel_report_code(vessel),
        '船型': vessel.type,
        '事件记录索引': record_index,
        '航次序号': len(base_plans),
        '订单ID': '',
        '当前任务类型': '',
        '起始位置': last_plan.get('final_location', ''),
        '装货港': '',
        '卸货港': '',
        '事件类型': '结束',
        '基准时刻': float(last_plan.get('completion_time', 0) or 0),
        '松弛后时刻': float(last_relaxed_plan.get('completion_time', 0) or 0),
        '时间变化(小时)': round(
            float(last_relaxed_plan.get('completion_time', 0) or 0) -
            float(last_plan.get('completion_time', 0) or 0), 2
        ),
        '港口允许开始时间': '',
        '港口允许结束时间': '',
        '是否受港口靠离泊窗约束影响': '否',
        '与时间窗最近边界差值(小时)': '',
        '差值方向（窗内/早到/晚到）': '',
        '与港口协商文本': '',
    })

    return event_rows


def _build_port_relaxation_analysis(schedule, vessels, ports, distances, reference_date=None,
                                    historical_tce_data=None):
    """生成单码头松弛分析所需的汇总、明细和事件记录。"""
    if not ports or not distances:
        return [], [], []

    vessel_codes = [v.code for v in vessels]
    vessel_lookup = {v.code: v for v in vessels}
    baseline_cost_map = _calculate_vessel_total_cost_map(schedule, vessels, ports)
    baseline_total_cost = sum(baseline_cost_map.values())
    baseline_fleet_tce, baseline_vessel_tce_map = _calculate_schedule_tce_metrics(
        schedule, vessels, reference_date, historical_tce_data
    )

    candidate_port_metrics = {}
    for plans in schedule.values():
        for plan in plans:
            for impact in _get_plan_direct_port_window_impacts(plan, ports, vessel_codes):
                port_id = impact['port_id']
                if not port_id:
                    continue

                metrics = candidate_port_metrics.setdefault(port_id, {
                    'port': impact['port'],
                    'label': impact['port_label'],
                    'baseline_berth_wait': 0.0,
                    'baseline_depart_wait': 0.0,
                })
                metrics['baseline_berth_wait'] += impact['operation_wait']
                metrics['baseline_depart_wait'] += impact['departure_wait']

    summary_rows = []
    detail_rows = []
    selected_event_rows = []
    record_counter = 1
    best_event_port = None

    for relaxed_port_id, port_metrics in candidate_port_metrics.items():
        relaxed_port_label = port_metrics['label']
        baseline_berth_wait = port_metrics['baseline_berth_wait']
        baseline_depart_wait = port_metrics['baseline_depart_wait']
        relaxed_schedule, touched_vessels, first_affected_indices = _recalculate_schedule_for_relaxed_port(
            schedule, vessels, ports, distances, relaxed_port_id
        )
        if relaxed_schedule is None:
            relaxed_schedule = copy.deepcopy(schedule)
            touched_vessels = set()
            first_affected_indices = {}

        relaxed_cost_map = _calculate_vessel_total_cost_map(relaxed_schedule, vessels, ports)
        relaxed_fleet_tce, relaxed_vessel_tce_map = _calculate_schedule_tce_metrics(
            relaxed_schedule, vessels, reference_date, historical_tce_data
        )

        relaxed_total_cost = sum(relaxed_cost_map.values())
        current_event_rows = []

        affected_vessels = []
        affected_orders = set()
        for vessel_code in touched_vessels:
            base_plans = schedule.get(vessel_code, [])
            new_plans = relaxed_schedule.get(vessel_code, [])
            vessel_changed = False
            for base_plan, new_plan in zip(base_plans, new_plans):
                if _plans_are_different(base_plan, new_plan):
                    vessel_changed = True
                    task_id = base_plan.get('task_id')
                    if task_id:
                        affected_orders.add(task_id)

            if len(base_plans) != len(new_plans):
                vessel_changed = True
                for plan in base_plans:
                    task_id = plan.get('task_id')
                    if task_id:
                        affected_orders.add(task_id)

            baseline_vessel_cost = baseline_cost_map.get(vessel_code, 0)
            relaxed_vessel_cost = relaxed_cost_map.get(vessel_code, 0)
            baseline_vessel_tce = baseline_vessel_tce_map.get(vessel_code, 0)
            relaxed_vessel_tce = relaxed_vessel_tce_map.get(vessel_code, 0)

            if (
                vessel_changed or
                abs(relaxed_vessel_cost - baseline_vessel_cost) > 1e-2 or
                abs(relaxed_vessel_tce - baseline_vessel_tce) > 1e-2
            ):
                affected_vessels.append(vessel_code)
                if not vessel_changed:
                    for plan in base_plans:
                        task_id = plan.get('task_id')
                        if task_id:
                            affected_orders.add(task_id)

        for vessel_code in affected_vessels:
            record_index = f"R{record_counter:04d}"
            record_counter += 1
            vessel = vessel_lookup[vessel_code]
            detail_rows.append({
                '船舶编码': _get_vessel_report_code(vessel),
                '船型': vessel.type,
                '所属松弛港口': relaxed_port_label,
                '取消后单船成本(元)': round(relaxed_cost_map.get(vessel_code, 0), 2),
                '取消后单船成本变化(元)': round(
                    relaxed_cost_map.get(vessel_code, 0) - baseline_cost_map.get(vessel_code, 0), 2
                ),
                '取消后单船TCE(元/天)': round(relaxed_vessel_tce_map.get(vessel_code, 0), 2),
                '单船TCE变化(元/天)': round(
                    relaxed_vessel_tce_map.get(vessel_code, 0) - baseline_vessel_tce_map.get(vessel_code, 0), 2
                ),
                '时间表记录索引': record_index,
            })

            vessel_event_rows = _build_event_rows_for_vessel(
                relaxed_port_id,
                relaxed_port_label,
                record_index,
                vessel,
                schedule.get(vessel_code, []),
                relaxed_schedule.get(vessel_code, []),
                ports,
                vessel_codes,
                distances,
                reference_date,
            )
            current_event_rows.extend(vessel_event_rows)

        summary_row = {
            '港口名称': relaxed_port_label,
            '基准影响订单数': len(affected_orders),
            '基准影响船舶数': len(affected_vessels),
            '基准泊等待总时长(小时)': round(baseline_berth_wait, 2),
            '基准离泊等待总时长(小时)': round(baseline_depart_wait, 2),
            '取消后总成本(元)': round(relaxed_total_cost, 2),
            '总成本变化(元)': round(relaxed_total_cost - baseline_total_cost, 2),
            '取消后船队TCE(元/天)': round(relaxed_fleet_tce, 2),
            '船队TCE变化(元/天)': round(relaxed_fleet_tce - baseline_fleet_tce, 2),
        }
        summary_rows.append(summary_row)

        current_selector = (
            float(summary_row['船队TCE变化(元/天)']),
            -float(summary_row['总成本变化(元)']),
            str(relaxed_port_label),
        )
        if best_event_port is None or current_selector > best_event_port['selector']:
            best_event_port = {
                'selector': current_selector,
                'event_rows': current_event_rows,
            }

    if best_event_port is not None:
        selected_event_rows = best_event_port['event_rows']

    return summary_rows, detail_rows, selected_event_rows


def _write_split_report_sheet(writer, split_report):
    """将货源拆分报告写入Excel的独立sheet"""
    if not split_report:
        return

    rows = []
    for report in split_report:
        mother_id = report.get('mother_id', '')
        status = report.get('status', '')
        total_vol = report.get('total_volume', 0)

        if status == 'failed':
            rows.append({
                '母需求ID': mother_id,
                '拆分状态': '失败',
                '失败原因': report.get('reason', ''),
                '母需求总量(万吨)': f"{total_vol / 10000:.2f}",
                '航次数': '',
                '子任务ID': '',
                '船舶名称': '',
                '船舶代码': '',
                '船型': '',
                '装港': '',
                '分配货量(万吨)': '',
                '最大载量(万吨)': '',
                '装载利用率': '',
                '空驶距离(nm)': '',
            })
        else:
            for child in report.get('children', []):
                rows.append({
                    '母需求ID': mother_id,
                    '拆分状态': '成功',
                    '失败原因': '',
                    '母需求总量(万吨)': f"{total_vol / 10000:.2f}",
                    '航次数': report.get('n_voyages', ''),
                    '子任务ID': child.get('child_id', ''),
                    '船舶名称': child.get('vessel_name', ''),
                    '船舶代码': child.get('vessel_code', ''),
                    '船型': child.get('vessel_type', ''),
                    '装港': child.get('port', ''),
                    '分配货量(万吨)': f"{child.get('volume', 0) / 10000:.2f}",
                    '最大载量(万吨)': f"{child.get('max_cargo', 0) / 10000:.2f}",
                    '装载利用率': f"{child.get('utilization_rate', 0):.1f}%",
                    '空驶距离(nm)': f"{child.get('empty_distance', 0):.0f}",
                })

    if rows:
        df_split = pd.DataFrame(rows)
        df_split.to_excel(writer, index=False, sheet_name='货源拆分报告')


def export_schedule_to_excel(schedule, vessels, filename="improved_smart_schedule.xlsx",
                             reference_date=None, speed_optimization_enabled=False,
                             ports=None, unscheduled_tasks=None, historical_tce_data=None, distances=None,
                             default_value_records=None, subproblem_kpis=None, split_report=None,
                             draft_data=None):
    """导出调度结果到Excel"""
    import os
    import calendar

    # 支持传入带目录的 filename：自动创建父目录
    parent_dir = os.path.dirname(os.path.abspath(filename))
    if parent_dir and not os.path.exists(parent_dir):
        os.makedirs(parent_dir, exist_ok=True)

    export_data = []
    base_date = reference_date
    vessel_codes = [v.code for v in vessels]

    # 计算船队TCE
    fleet_tce = 0
    vessel_tce_dict = {}
    if historical_tce_data is not None and reference_date is not None:
        fleet_tce, vessel_tce_dict = calculate_fleet_tce(
            schedule, vessels, reference_date, historical_tce_data
        )

    # 预计算未指派订单归因（统一口径：仅 failure_info）
    unassigned_reason_records = []
    unassigned_reason_map = {}
    if unscheduled_tasks:
        port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports) if ports else None
        for task in unscheduled_tasks:
            if not isinstance(getattr(task, 'failure_info', None), dict):
                task.failure_info = compute_global_infeasibility(
                    task, vessels, ports, vessel_codes, distances, None, port_to_mark_mapping
                )
            fi = task.failure_info or {}
            reason_record = {
                'order_id': str(getattr(task, 'id', '')),
                'status': 'unassigned',
                'reason_code': fi.get('reason_code', 'other'),
                'summary': fi.get('summary', 'unassigned'),
                'summary_text': _get_task_failure_summary(task),
                'evidence': fi.get('evidence', {}),
                'other_checks': fi.get('other_checks', []),
                'example_vessel': fi.get('example_vessel')
            }
            unassigned_reason_records.append(reason_record)
            unassigned_reason_map[str(task.id)] = reason_record

    port_relax_summary_rows, port_relax_detail_rows, port_relax_event_rows = _build_port_relaxation_analysis(
        schedule, vessels, ports, distances, reference_date=reference_date,
        historical_tce_data=historical_tce_data
    )

    for vessel in vessels:
        plans = schedule.get(vessel.code, [])
        if not plans:
            continue

        for plan in plans:
            departure_time = base_date + timedelta(hours=plan.get('departure_time', 0))

            # 装货相关时间
            arrival_at_load = base_date + timedelta(hours=plan.get('arrival_at_load', plan.get('departure_time', 0)))
            load_start_time = base_date + timedelta(hours=plan.get('load_start_time', plan.get('departure_time', 0)))
            loading_end_time = base_date + timedelta(
                hours=plan.get('loading_end_time', plan.get('load_start_time', plan.get('departure_time', 0))))

            # 卸货相关时间
            arrival_at_unload = base_date + timedelta(
                hours=plan.get('arrival_at_unload', plan.get('loading_end_time', plan.get('departure_time', 0))))
            unload_start_time = base_date + timedelta(
                hours=plan.get('unload_start_time', plan.get('arrival_at_unload', plan.get('departure_time', 0))))
            completion_time = base_date + timedelta(
                hours=plan.get('completion_time', plan.get('unload_start_time', plan.get('departure_time', 0))))

            # 计算日固定成本
            task_days = plan.get('task_duration_days', 1)
            daily_fixed_cost = task_days * vessel.daily_fixed_cost
            refresh_region_adaptation_metrics(plan, score_anchor=plan.get('variable_cost', 0))

            row = {
                '船舶ID': vessel.id,
                '船舶名称': vessel.name,
                '船舶代码': _get_vessel_report_code(vessel),
                '船舶类型': vessel.type,
                '载重吨位': vessel.dwt,
                '日固定成本': vessel.daily_fixed_cost,
                '任务ID': plan['task_id'],
                '任务类型': plan['task_type'],
                '装货港': plan['load_port'],
                '卸货港': plan['unload_port'],
                '货盘优先级': '' if plan.get('cargo_priority') is None else plan.get('cargo_priority'),
                '装港可用船型': '',
                '装港水深限制(m)': '',
                '卸港可用船型': '',
                '卸港水深限制(m)': '',
                '货量(吨)': plan['volume'],
                '是否加温': plan.get('heating_required', ''),
                '指定船舶': plan.get('assigned_vessel', ''),
                '指定船型': '',
                '指定船型豁免约束': '',
                '航行区域倾向': plan.get('vessel_region_preferences_text', getattr(vessel, 'raw_region_preferences', '')),
                '装港区域': plan.get('load_port_region', ''),
                '卸港区域': plan.get('unload_port_region', ''),
                '区域适配说明': plan.get('region_adaptation_status', ''),
                '区域适配命中港口': plan.get('region_adaptation_matched_port_text', ''),
                '区域适配命中标签': plan.get('region_adaptation_matched_label_text', ''),
                '区域适配标识': plan.get('region_adaptation_flag', ''),
                '区域适配加分': f"{plan.get('region_adaptation_bonus', 0):.0f}",

                # === 详细的时间节点信息 ===
                '船舶空载开始日期': departure_time.strftime('%Y-%m-%d %H:%M'),
                '船舶装货等待开始日期': arrival_at_load.strftime('%Y-%m-%d %H:%M'),
                '船舶装货开始日期': load_start_time.strftime('%Y-%m-%d %H:%M'),
                '船舶重载开始日期': loading_end_time.strftime('%Y-%m-%d %H:%M'),
                '船舶卸货等待开始日期': arrival_at_unload.strftime('%Y-%m-%d %H:%M'),
                '船舶卸货开始日期': unload_start_time.strftime('%Y-%m-%d %H:%M'),
                '任务完成日期': completion_time.strftime('%Y-%m-%d %H:%M'),

                # === 持续时间信息 ===
                '任务持续天数': task_days,
                '空载航行(小时)': f"{plan['empty_travel_time']:.1f}",
                '装货时长(小时)': f"{plan['loading_time']:.1f}",
                '重载航行(小时)': f"{plan['loaded_travel_time']:.1f}",
                '卸货时长(小时)': f"{plan['unloading_time']:.1f}",

                # === 详细等待时间信息 ===
                '装货港等开放(小时)': f"{plan.get('port_closed_waiting_load', 0):.1f}",
                '装货港排队(小时)': f"{plan.get('queue_waiting_load', 0):.1f}",
                '装货港总等待(小时)': f"{plan.get('load_waiting_time', 0):.1f}",
                '装货港离港等待(小时)': f"{plan.get('load_departure_waiting', 0):.1f}",
                '卸货港等开放(小时)': f"{plan.get('port_closed_waiting_unload', 0):.1f}",
                '卸货港排队(小时)': f"{plan.get('queue_waiting_unload', 0):.1f}",
                '卸货港总等待(小时)': f"{plan.get('unload_waiting_time', 0):.1f}",
                '卸货港离港等待(小时)': f"{plan.get('completion_waiting', 0):.1f}",
                '加温时长(小时)': f"{(plan.get('unloading_end_time', 0) - plan.get('load_departure_time', 0)):.1f}" if plan.get(
                    'heating_required', False) else "0",
                '航次间等待(小时)': f"{plan.get('inter_voyage_waiting_time', 0):.1f}",
                '总等待时长(小时)': f"{plan.get('total_waiting_time', 0):.1f}",

                # === 效率指标 ===
                '载重利用率': f"{plan['volume'] / vessel.dwt * 100:.1f}%",

                # === 成本信息 ===
                '空载燃油成本': f"{plan.get('empty_fuel_cost', 0):.0f}",
                '重载燃油成本': f"{plan.get('loaded_fuel_cost', 0):.0f}",
                '装货燃油成本': f"{plan.get('loading_fuel_cost', 0):.0f}",
                '卸货燃油成本': f"{plan.get('unloading_fuel_cost', 0):.0f}",
                '装货港等待成本': f"{plan.get('ballast_waiting_cost', 0):.0f}",
                '装货港离港等待成本': f"{plan.get('load_departure_waiting_cost', 0):.0f}",
                '卸货港等待成本': f"{plan.get('laden_waiting_cost', 0):.0f}",
                '卸货港离港等待成本': f"{plan.get('completion_waiting_cost', 0):.0f}",
                '总燃油成本': f"{plan.get('total_fuel_cost', 0):.0f}",
                '港使费': f"{plan.get('port_cost', 0):.0f}",
                '加温成本': f"{plan.get('heating_fuel_cost', 0):.0f}",
                '航次间等待成本': f"{plan.get('inter_voyage_waiting_cost', 0):.0f}",
                '可变费用合计': f"{plan.get('variable_cost', 0):.0f}",
                '本任务日固定成本': f"{daily_fixed_cost:.0f}",

                # # === 收益信息 ===
                '任务收入': f"{plan.get('task_revenue', 0):.0f}",

                # === 燃油消耗信息 ===
                '装货燃油消耗(吨)': f"{plan.get('loading_fuel_consumption', 0):.2f}",
                '卸货燃油消耗(吨)': f"{plan.get('unloading_fuel_consumption', 0):.2f}",
                '装货港等待消耗(吨)': f"{plan.get('ballast_waiting_consumption', 0):.2f}",
                '装货港离港等待消耗(吨)': f"{plan.get('load_departure_waiting_consumption', 0):.2f}",
                '卸货港等待消耗(吨)': f"{plan.get('laden_waiting_consumption', 0):.2f}",
                '卸货港离港等待消耗(吨)': f"{plan.get('completion_waiting_consumption', 0):.2f}",
                '加温油耗(吨)': f"{plan.get('heating_fuel_consumption', 0):.2f}",
                '航次间等待消耗(吨)': f"{plan.get('inter_voyage_waiting_consumption', 0):.2f}",
                '总燃油消耗(吨)': f"{plan.get('total_fuel_consumption', 0):.2f}",

                # === 位置信息 ===
                '起始位置': plan['start_location'],
                '结束位置': plan['final_location'],

                # 添加船舶月度TCE
                '船舶月度TCE': f"{vessel_tce_dict.get(vessel.code, 0):.1f}",
            }
            # 获取港口约束信息
            if ports:
                load_port_obj = ports.get(plan['load_port'])
                unload_port_obj = ports.get(plan['unload_port'])

                if load_port_obj:
                    row['装港可用船型'] = ', '.join(
                        load_port_obj.allowed_vessels) if load_port_obj.allowed_vessels else '所有船型'
                    row['装港水深限制(m)'] = f"{load_port_obj.max_draft:.1f}"

                if unload_port_obj:
                    row['卸港可用船型'] = ', '.join(
                        unload_port_obj.allowed_vessels) if unload_port_obj.allowed_vessels else '所有船型'
                    row['卸港水深限制(m)'] = f"{unload_port_obj.max_draft:.1f}"

            # 指定船型豁免标记：事后推断该船派给该订单时，因"指定船型"绕过了哪些原本会拦截的约束
            # 用 is_vessel_type_specified 区分"算例真的指定了"vs"未指定但默认填成全集"
            task_obj = plan.get('task')
            if task_obj is not None and getattr(task_obj, 'is_vessel_type_specified', False):
                row['指定船型'] = ', '.join(task_obj.allowed_vessels or [])
                overrides = detect_vessel_type_overrides(
                    task_obj, vessel, ports, vessel_codes, draft_data
                )
                if overrides:
                    row['指定船型豁免约束'] = '; '.join(overrides)

            # 如果启用了航速优化，添加航速优化相关信息
            if speed_optimization_enabled:
                # 空载段航速优化信息
                optimized_empty_speed = plan.get('optimized_empty_speed', vessel.ballast_speed)
                empty_speed_optimized = abs(optimized_empty_speed - vessel.ballast_speed) > 0.1
                empty_speed_change = optimized_empty_speed - vessel.ballast_speed
                
                # 重载段航速优化信息
                optimized_loaded_speed = plan.get('optimized_loaded_speed', vessel.laden_speed)
                loaded_speed_optimized = abs(optimized_loaded_speed - vessel.laden_speed) > 0.1
                loaded_speed_change = optimized_loaded_speed - vessel.laden_speed
                
                # 判断是否进行了航速优化（空载或重载任一优化即认为已优化）
                speed_optimized = empty_speed_optimized or loaded_speed_optimized

                # 添加航速优化列
                row.update({
                    '是否航速优化': '是' if speed_optimized else '否',
                    # 空载段航速信息
                    '原始空载航速(节)': f"{vessel.ballast_speed:.1f}",
                    '优化后空载航速(节)': f"{optimized_empty_speed:.1f}",
                    '空载航速变化(节)': f"{empty_speed_change:+.1f}",
                    '空载优化策略': ('加速' if empty_speed_change > 0.1 else
                                    ('减速' if empty_speed_change < -0.1 else '保持')),
                    # 重载段航速信息
                    '原始重载航速(节)': f"{vessel.laden_speed:.1f}",
                    '优化后重载航速(节)': f"{optimized_loaded_speed:.1f}",
                    '重载航速变化(节)': f"{loaded_speed_change:+.1f}",
                    '重载优化策略': ('加速' if loaded_speed_change > 0.1 else
                                    ('减速' if loaded_speed_change < -0.1 else '保持')),
                    # 船舶航速范围
                    '船舶最小航速(节)': f"{getattr(vessel, 'min_speed', vessel.ballast_speed * 0.7):.1f}",
                    '船舶最大航速(节)': f"{getattr(vessel, 'max_speed', vessel.ballast_speed * 1.3):.1f}"
                })

            export_data.append(row)

    # 处理未完成订单
    if unscheduled_tasks:
        print(f"\n添加 {len(unscheduled_tasks)} 个未完成订单到Excel...")

        for task in unscheduled_tasks:
            load_port_obj = get_port_with_default(ports, task.load_port, vessel_codes) if ports else None
            unload_port_obj = get_port_with_default(ports, task.unload_port, vessel_codes) if ports else None
            unscheduled_row = {
                '船舶ID': '未分配',
                '船舶名称': '未分配',
                '船舶代码': '未分配',
                '船舶类型': '未分配',
                '载重吨位': '',
                '日固定成本': '',
                '任务ID': task.id,
                '任务类型': task.task_type,
                '装货港': task.load_port,
                '卸货港': task.unload_port,
                '货量(吨)': task.volume,
                '是否加温': getattr(task, 'heating_required', ''),
                '指定船舶': getattr(task, 'assigned_vessel', ''),
                '航行区域倾向': '',
                '装港区域': getattr(load_port_obj, 'region', '') if load_port_obj else '',
                '卸港区域': getattr(unload_port_obj, 'region', '') if unload_port_obj else '',
                '区域适配说明': '未分配船舶',
                '区域适配命中港口': '',
                '区域适配命中标签': '',
                '区域适配标识': '',
                '区域适配加分': '',
                '未完成原因': unassigned_reason_map.get(str(task.id), {}).get(
                    'summary_text',
                    _get_task_failure_summary(task)
                ),
                '时间窗口': f"{task.earliest_load_time:.1f}h - {task.latest_load_time:.1f}h",
                '货量(万吨)': f"{task.volume / 10000:.2f}",
                '运价': getattr(task, 'freight_rate', ''),

                # 其他字段设为空或默认值
                '船舶空载开始日期': '',
                '船舶装货等待开始日期': '',
                '船舶装货开始日期': '',
                '船舶重载开始日期': '',
                '船舶卸货等待开始日期': '',
                '船舶卸货开始日期': '',
                '任务完成日期': '',
                '任务持续天数': '',
                '空载航行(小时)': '',
                '装货时长(小时)': '',
                '重载航行(小时)': '',
                '卸货时长(小时)': '',
                '装货港等开放(小时)': '',
                '装货港排队(小时)': '',
                '装货港总等待(小时)': '',
                '装货港离港等待(小时)': '',
                '卸货港等开放(小时)': '',
                '卸货港排队(小时)': '',
                '卸货港总等待(小时)': '',
                '卸货港离港等待(小时)': '',
                '加温时长(小时)': '',
                '总等待时长(小时)': '',
                '载重利用率': '',
                '空载燃油成本': '',
                '重载燃油成本': '',
                '装货燃油成本': '',
                '卸货燃油成本': '',
                '装货港等待成本': '',
                '装货港离港等待成本': '',
                '卸货港等待成本': '',
                '卸货港离港等待成本': '',
                '总燃油成本': '',
                '港使费': '',
                '加温成本': '',
                '可变费用合计': '',
                '本任务日固定成本': '',
                '任务收入': f"{getattr(task, 'freight_rate', 0) * task.volume:.0f}" if hasattr(task,
                                                                                               'freight_rate') else '',
                '装货燃油消耗(吨)': '',
                '卸货燃油消耗(吨)': '',
                '装货港等待消耗(吨)': '',
                '装货港离港等待消耗(吨)': '',
                '卸货港等待消耗(吨)': '',
                '卸货港离港等待消耗(吨)': '',
                '加温油耗(吨)': '',
                '总燃油消耗(吨)': '',
                '起始位置': '',
                '结束位置': ''
            }
            
            # 如果启用了航速优化，为未完成订单添加航速优化相关字段（设为空）
            if speed_optimization_enabled:
                unscheduled_row.update({
                    '是否航速优化': '',
                    '原始空载航速(节)': '',
                    '优化后空载航速(节)': '',
                    '空载航速变化(节)': '',
                    '空载优化策略': '',
                    '原始重载航速(节)': '',
                    '优化后重载航速(节)': '',
                    '重载航速变化(节)': '',
                    '重载优化策略': '',
                    '船舶最小航速(节)': '',
                    '船舶最大航速(节)': ''
                })
            
            export_data.append(unscheduled_row)

    # 创建DataFrame并导出
    if export_data:
        df = pd.DataFrame(export_data)

        # 排序：已调度任务在前，未调度任务在后
        df['排序权重'] = df['船舶代码'].apply(lambda x: 0 if x != '未分配' else 1)
        df = df.sort_values(['排序权重', '船舶代码', '船舶空载开始日期'])
        df = df.drop('排序权重', axis=1)  # 删除临时排序列

        df = df.sort_values(['船舶代码', '船舶空载开始日期'])

        # 添加船队TCE列
        df['船队TCE'] = f"{fleet_tce:.1f}"

        try:
            with pd.ExcelWriter(filename, engine='openpyxl') as writer:
                df.to_excel(writer, index=False, sheet_name='调度结果')
                _write_split_report_sheet(writer, split_report)
                result_sheet = writer.sheets['调度结果']
                header_map = {
                    result_sheet.cell(row=1, column=col_idx).value: col_idx
                    for col_idx in range(1, result_sheet.max_column + 1)
                }
                region_flag_col = header_map.get('区域适配标识')
                region_bonus_col = header_map.get('区域适配加分')
                if region_flag_col:
                    highlight_fill = PatternFill(fill_type='solid', fgColor='C6EFCE')
                    highlight_font = Font(color='006100', bold=True)
                    for row_idx in range(2, result_sheet.max_row + 1):
                        flag_cell = result_sheet.cell(row=row_idx, column=region_flag_col)
                        if str(flag_cell.value or '').strip():
                            flag_cell.fill = highlight_fill
                            flag_cell.font = highlight_font
                            if region_bonus_col:
                                bonus_cell = result_sheet.cell(row=row_idx, column=region_bonus_col)
                                bonus_cell.fill = highlight_fill

                if isinstance(subproblem_kpis, dict) and subproblem_kpis:
                    summary_rows = []
                    problem_name_map = {
                        'crude': '原油子问题',
                        'product_oil': '成品油子问题',
                    }
                    for problem_key in ('crude', 'product_oil'):
                        problem_kpi = subproblem_kpis.get(problem_key)
                        if not isinstance(problem_kpi, dict):
                            continue
                        summary_rows.append({
                            '核算体系': problem_name_map.get(problem_key, problem_key),
                            '总成本(元)': round(problem_kpi.get('total_cost', 0), 2),
                            '总收益(元)': round(problem_kpi.get('total_revenue', 0), 2),
                            '净利润(元)': round(problem_kpi.get('net_profit', 0), 2),
                            '已安排任务数': problem_kpi.get('scheduled_tasks_count', 0),
                            '未安排任务数': problem_kpi.get('unscheduled_tasks_count', 0),
                            '使用船舶数': problem_kpi.get('used_vessels', 0),
                            '船舶总数': problem_kpi.get('total_vessels', 0),
                            '海洋油完成率': round(problem_kpi.get('marine_completion_rate', 0) * 100, 2),
                            '大客户完成率': round(problem_kpi.get('client_completion_rate', 0) * 100, 2),
                            '远海景城完成率': round(problem_kpi.get('yuanhaijingcheng_completion_rate', 0) * 100, 2),
                            '成品油完成率': round(problem_kpi.get('product_oil_completion_rate', 0) * 100, 2),
                        })

                    if summary_rows:
                        df_subproblem_summary = pd.DataFrame(summary_rows)
                        df_subproblem_summary.to_excel(writer, index=False, sheet_name='独立核算汇总')

                # 新增：每艘船详细成本构成sheet（按 A1-A5、A1.1-A1.10 展示）
                vessel_cost_data = []
                order_completion_data = []
                SCHEDULING_PERIOD_HOURS = calculate_actual_scheduling_period_hours(schedule, vessels)
                actual_period_days = SCHEDULING_PERIOD_HOURS / 24
                vessel_codes = [v.code for v in vessels]

                task_type_name_map = {
                    'marine': '海洋油',
                    'client': '大客户',
                    'yuanhaijingcheng': '远海景城',
                    'product_oil': '成品油',
                }

                def is_participating_task(assigned_vessel):
                    if assigned_vessel is None:
                        return True
                    return str(assigned_vessel).strip() == ''

                participating_total = {'marine': 0, 'client': 0, 'yuanhaijingcheng': 0, 'product_oil': 0}
                participating_completed = {'marine': 0, 'client': 0, 'yuanhaijingcheng': 0, 'product_oil': 0}
                total_orders_count = 0
                total_completed_count = 0
                completed_task_ids = set()

                for vessel in vessels:
                    plans = schedule.get(vessel.code, [])
                    fuel_price = _resolve_fuel_price(vessel)

                    # A2: 全船队固定成本（按实际调度周期，按船输出）
                    a2_fixed_cost = vessel.daily_fixed_cost * actual_period_days

                    # A3/A4/A5
                    a3_pre_idle_cost = 0
                    a4_post_idle_cost = 0
                    a5_unused_idle_cost = 0

                    # A1.1-A1.10
                    a11_ballast_sailing_cost = 0
                    a12_laden_sailing_cost = 0
                    a13_loading_operation_cost = 0
                    a14_unloading_operation_cost = 0
                    a15_ballast_waiting_cost = 0
                    a16_laden_waiting_cost = 0
                    a17_load_departure_waiting_cost = 0
                    a18_completion_waiting_cost = 0
                    a19_heating_fuel_cost = 0
                    a110_inter_voyage_waiting_cost = 0
                    task_port_cost = 0

                    if not plans:
                        # 空船：A5 空船空闲成本
                        period_start = max(0, vessel.eta if vessel.eta else 0)
                        idle_hours = SCHEDULING_PERIOD_HOURS - period_start
                        if idle_hours > 0:
                            idle_days = idle_hours / 24
                            idle_consumption = vessel.ballast_idle_cons * idle_days
                            a5_unused_idle_cost = idle_consumption * fuel_price
                    else:
                        # A3 前置等待成本
                        first_task_departure = plans[0]['departure_time']
                        period_start = max(0, vessel.eta if vessel.eta else 0)
                        if first_task_departure > period_start:
                            pre_idle_hours = first_task_departure - period_start
                            pre_idle_days = pre_idle_hours / 24
                            pre_idle_consumption = vessel.ballast_idle_cons * pre_idle_days
                            a3_pre_idle_cost = pre_idle_consumption * fuel_price

                        # A4 月末闲置等待成本
                        last_task_end = plans[-1]['completion_time']
                        if last_task_end < SCHEDULING_PERIOD_HOURS:
                            post_idle_hours = SCHEDULING_PERIOD_HOURS - last_task_end
                            post_idle_days = post_idle_hours / 24
                            post_idle_consumption = vessel.ballast_idle_cons * post_idle_days
                            a4_post_idle_cost = post_idle_consumption * fuel_price

                        for i, plan in enumerate(plans):
                            cost_result = calculate_task_cost(plan, ports, vessel_codes)
                            fuel_breakdown = cost_result['fuel_cost_breakdown']
                            task_port_cost += cost_result['port_cost']

                            a11_ballast_sailing_cost += fuel_breakdown.get('ballast_sailing_cost', 0)
                            a12_laden_sailing_cost += fuel_breakdown.get('laden_sailing_cost', 0)
                            a13_loading_operation_cost += fuel_breakdown.get('loading_operation_cost', 0)
                            a14_unloading_operation_cost += fuel_breakdown.get('unloading_operation_cost', 0)
                            a15_ballast_waiting_cost += fuel_breakdown.get('ballast_waiting_cost', 0)
                            a16_laden_waiting_cost += fuel_breakdown.get('laden_waiting_cost', 0)
                            a17_load_departure_waiting_cost += fuel_breakdown.get('load_departure_waiting_cost', 0)
                            a18_completion_waiting_cost += fuel_breakdown.get('completion_waiting_cost', 0)
                            a19_heating_fuel_cost += fuel_breakdown.get('heating_fuel_cost', 0)
                            a110_inter_voyage_waiting_cost += fuel_breakdown.get('inter_voyage_waiting_cost', 0)

                            # 与原口径保持一致：第一个任务的航次间等待成本由 A3 前置等待成本替代
                            if i == 0:
                                first_task_inter_voyage_cost = plan.get('inter_voyage_waiting_cost', 0)
                                if first_task_inter_voyage_cost > 0:
                                    a110_inter_voyage_waiting_cost -= first_task_inter_voyage_cost

                            # 订单完成情况（仅统计未指定船舶订单，即参与调度订单）
                            if is_participating_task(plan.get('assigned_vessel', None)):
                                task_id = plan.get('task_id')
                                if task_id not in completed_task_ids:
                                    completed_task_ids.add(task_id)
                                    task_type = plan.get('task_type', '')
                                    if task_type in participating_total:
                                        participating_total[task_type] += 1
                                        participating_completed[task_type] += 1
                                    total_orders_count += 1
                                    total_completed_count += 1
                                    order_completion_data.append({
                                        '任务ID': task_id,
                                        '任务类型': task_type_name_map.get(task_type, task_type),
                                        '装船港': plan.get('load_port', ''),
                                        '卸船港': plan.get('unload_port', ''),
                                        '货盘优先级': '' if plan.get('cargo_priority') is None else plan.get('cargo_priority'),
                                        '是否完成': '是',
                                        '船舶ID': vessel.id,
                                        '船舶名称': vessel.name,
                                        '未完成原因': ''
                                    })

                    # A1: 任务成本 = fuel_cost(10项) + port_cost
                    a1_task_cost = (
                        a11_ballast_sailing_cost + a12_laden_sailing_cost +
                        a13_loading_operation_cost + a14_unloading_operation_cost +
                        a15_ballast_waiting_cost + a16_laden_waiting_cost +
                        a17_load_departure_waiting_cost + a18_completion_waiting_cost +
                        a19_heating_fuel_cost + a110_inter_voyage_waiting_cost +
                        task_port_cost
                    )

                    total_cost = a1_task_cost + a2_fixed_cost + a3_pre_idle_cost + a4_post_idle_cost + a5_unused_idle_cost

                    vessel_cost_data.append({
                    '船舶代码': _get_vessel_report_code(vessel),
                        'A1 任务成本': a1_task_cost,
                        'A2 全船队30天固定成本': a2_fixed_cost,
                        'A3 前置等待成本': a3_pre_idle_cost,
                        'A4 月末闲置等待成本': a4_post_idle_cost,
                        'A5 空船空闲成本': a5_unused_idle_cost,
                        'A1.1 空载航行成本': a11_ballast_sailing_cost,
                        'A1.2 重载航行成本': a12_laden_sailing_cost,
                        'A1.3 装货作业成本': a13_loading_operation_cost,
                        'A1.4 卸货作业成本': a14_unloading_operation_cost,
                        'A1.5 装货港等待成本(空载)': a15_ballast_waiting_cost,
                        'A1.6 卸货港等待成本(重载)': a16_laden_waiting_cost,
                        'A1.7 装货港离港等待成本(重载)': a17_load_departure_waiting_cost,
                        'A1.8 卸货港离港等待成本(空载)': a18_completion_waiting_cost,
                        'A1.9 加温成本': a19_heating_fuel_cost,
                        'A1.10 航次间等待成本': a110_inter_voyage_waiting_cost,
                        '总成本': total_cost,
                        '海洋油订单数': '',
                        '大客户订单数': '',
                        '远海景城订单数': '',
                        '成品油订单数': '',
                        '总订单数': ''
                    })

                # 补充未完成订单（仅参与调度订单）
                for task in (unscheduled_tasks or []):
                    if not is_participating_task(getattr(task, 'assigned_vessel', None)):
                        continue

                    task_type = task.task_type
                    if task_type in participating_total:
                        participating_total[task_type] += 1
                    total_orders_count += 1

                    order_completion_data.append({
                        '任务ID': task.id,
                        '任务类型': task_type_name_map.get(task_type, task_type),
                        '装船港': task.load_port,
                        '卸船港': task.unload_port,
                        '货盘优先级': '' if getattr(task, 'cargo_priority', None) is None else getattr(task, 'cargo_priority', None),
                        '是否完成': '否',
                        '船舶ID': '',
                        '船舶名称': '',
                        '未完成原因': unassigned_reason_map.get(str(task.id), {}).get(
                            'summary_text',
                            _get_task_failure_summary(task)
                        )
                    })

                # 添加汇总行
                total_row = {
                    '船舶代码': '合计',
                    'A1 任务成本': sum(row['A1 任务成本'] for row in vessel_cost_data),
                    'A2 全船队30天固定成本': sum(row['A2 全船队30天固定成本'] for row in vessel_cost_data),
                    'A3 前置等待成本': sum(row['A3 前置等待成本'] for row in vessel_cost_data),
                    'A4 月末闲置等待成本': sum(row['A4 月末闲置等待成本'] for row in vessel_cost_data),
                    'A5 空船空闲成本': sum(row['A5 空船空闲成本'] for row in vessel_cost_data),
                    'A1.1 空载航行成本': sum(row['A1.1 空载航行成本'] for row in vessel_cost_data),
                    'A1.2 重载航行成本': sum(row['A1.2 重载航行成本'] for row in vessel_cost_data),
                    'A1.3 装货作业成本': sum(row['A1.3 装货作业成本'] for row in vessel_cost_data),
                    'A1.4 卸货作业成本': sum(row['A1.4 卸货作业成本'] for row in vessel_cost_data),
                    'A1.5 装货港等待成本(空载)': sum(row['A1.5 装货港等待成本(空载)'] for row in vessel_cost_data),
                    'A1.6 卸货港等待成本(重载)': sum(row['A1.6 卸货港等待成本(重载)'] for row in vessel_cost_data),
                    'A1.7 装货港离港等待成本(重载)': sum(row['A1.7 装货港离港等待成本(重载)'] for row in vessel_cost_data),
                    'A1.8 卸货港离港等待成本(空载)': sum(row['A1.8 卸货港离港等待成本(空载)'] for row in vessel_cost_data),
                    'A1.9 加温成本': sum(row['A1.9 加温成本'] for row in vessel_cost_data),
                    'A1.10 航次间等待成本': sum(row['A1.10 航次间等待成本'] for row in vessel_cost_data),
                    '总成本': sum(row['总成本'] for row in vessel_cost_data),
                    '海洋油订单数': '',
                    '大客户订单数': '',
                    '远海景城订单数': '',
                    '成品油订单数': '',
                    '总订单数': ''
                }
                vessel_cost_data.append(total_row)

                vessel_cost_columns = [
                    '船舶代码',
                    'A1 任务成本', 'A2 全船队30天固定成本', 'A3 前置等待成本', 'A4 月末闲置等待成本', 'A5 空船空闲成本',
                    'A1.1 空载航行成本', 'A1.2 重载航行成本', 'A1.3 装货作业成本', 'A1.4 卸货作业成本',
                    'A1.5 装货港等待成本(空载)', 'A1.6 卸货港等待成本(重载)',
                    'A1.7 装货港离港等待成本(重载)', 'A1.8 卸货港离港等待成本(空载)',
                    'A1.9 加温成本', 'A1.10 航次间等待成本',
                    '总成本',
                    '海洋油订单数', '大客户订单数', '远海景城订单数', '成品油订单数', '总订单数'
                ]
                df_vessel_cost = pd.DataFrame(vessel_cost_data)[vessel_cost_columns]
                # 订单完成统计按要求放在第二行（即首条数据行），不放在最后汇总行
                if not df_vessel_cost.empty:
                    first_idx = df_vessel_cost.index[0]
                    df_vessel_cost.loc[first_idx, '海洋油订单数'] = f"{participating_completed['marine']}/{participating_total['marine']}"
                    df_vessel_cost.loc[first_idx, '大客户订单数'] = f"{participating_completed['client']}/{participating_total['client']}"
                    df_vessel_cost.loc[first_idx, '远海景城订单数'] = (
                        f"{participating_completed['yuanhaijingcheng']}/{participating_total['yuanhaijingcheng']}"
                    )
                    df_vessel_cost.loc[first_idx, '成品油订单数'] = (
                        f"{participating_completed['product_oil']}/{participating_total['product_oil']}"
                    )
                    df_vessel_cost.loc[first_idx, '总订单数'] = f"{total_completed_count}/{total_orders_count}"
                df_vessel_cost.to_excel(writer, index=False, sheet_name='船舶成本构成')
                
                # 新增：空载航行大于500、1000的订单与船组合sheet
                if distances:
                    from utils import get_navigation_mark_name
                    from evaluator import get_distance_between_ports
                    
                    port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports) if ports else None
                    empty_sailing_data = []
                    
                    for vessel_code, plans in schedule.items():
                        vessel = next(v for v in vessels if v.code == vessel_code)
                        for plan in plans:
                            start_location = plan.get('start_location', '')
                            load_port = plan.get('load_port', '')
                            
                            # 计算空载航行距离
                            empty_distance = get_distance_between_ports(
                                start_location, load_port, distances, port_to_mark_mapping
                            )

                            if empty_distance is None:
                                empty_distance = 0
                                record_default_value_usage(
                                    '距离', f"{start_location}->{load_port}",
                                    '空载航行距离(海里)', 0,
                                )
                            
                            # 筛选大于500或1000的
                            if empty_distance > 500:
                                empty_sailing_data.append({
                                    '船舶代码': _get_vessel_report_code(vessel),
                                    '船舶名称': vessel.name,
                                    '任务ID': plan.get('task_id', ''),
                                    '起始位置': start_location,
                                    '装货港': load_port,
                                    '空载航行距离(海里)': empty_distance,
                                    '是否大于1000海里': '是' if empty_distance > 1000 else '否'
                                })
                    
                    # 无论是否有数据，都创建sheet
                    if empty_sailing_data:
                        df_empty_sailing = pd.DataFrame(empty_sailing_data)
                        # 按距离降序排序
                        df_empty_sailing = df_empty_sailing.sort_values('空载航行距离(海里)', ascending=False)
                        df_empty_sailing.to_excel(writer, index=False, sheet_name='空载航行分析')
                    else:
                        # 没有超过500海里的订单，创建空sheet并添加说明
                        df_empty_sailing = pd.DataFrame([{
                            '船舶代码': '说明',
                            '船舶名称': '所有已调度订单的空载航行距离均小于等于500海里',
                            '任务ID': '',
                            '起始位置': '',
                            '装货港': '',
                            '空载航行距离(海里)': '',
                            '是否大于1000海里': ''
                        }])
                        df_empty_sailing.to_excel(writer, index=False, sheet_name='空载航行分析')
                else:
                    # 如果没有距离数据，也创建sheet并添加说明
                    df_empty_sailing = pd.DataFrame([{
                        '船舶代码': '说明',
                        '船舶名称': '未提供距离数据，无法进行空载航行分析',
                        '任务ID': '',
                        '起始位置': '',
                        '装货港': '',
                        '空载航行距离(海里)': '',
                        '是否大于1000海里': ''
                    }])
                    df_empty_sailing.to_excel(writer, index=False, sheet_name='空载航行分析')

                # 新增第四个sheet：订单完成情况（仅未指定船舶订单，即参与调度订单）
                order_completion_columns = [
                    '任务ID', '任务类型', '装船港', '卸船港', '货盘优先级', '是否完成', '船舶ID', '船舶名称', '未完成原因'
                ]
                if order_completion_data:
                    df_order_completion = pd.DataFrame(order_completion_data)[order_completion_columns]
                    df_order_completion.to_excel(writer, index=False, sheet_name='订单完成情况')
                else:
                    df_order_completion = pd.DataFrame([{
                        '任务ID': '',
                        '任务类型': '',
                        '装船港': '',
                        '卸船港': '',
                        '货盘优先级': '',
                        '是否完成': '',
                        '船舶ID': '',
                        '船舶名称': '',
                        '未完成原因': '无未指定船舶订单（参与调度订单）'
                    }])[order_completion_columns]
                    df_order_completion.to_excel(writer, index=False, sheet_name='订单完成情况')

                # ========== TCE分析-单船 ==========
                vessel_tce_data = []
                # 构建vessel查找字典
                vessel_map = {v.code: v for v in vessels}

                for vessel in vessels:
                    plans = schedule.get(vessel.code, [])
                    if not plans:
                        continue

                    v_revenue_sum = 0
                    v_var_cost_sum = 0
                    v_voyage_days_sum = 0

                    for i, plan in enumerate(plans):
                        plan_revenue = plan.get('task_revenue', 0)
                        plan_var_cost = plan.get('variable_cost', 0)

                        # 上一航次结束时间
                        if i == 0:
                            prev_end = max(0, vessel.eta if vessel.eta else 0)
                        else:
                            prev_end = plans[i - 1]['completion_time']
                        cur_end = plan['completion_time']

                        # 有效航次天数 = 本航次结束 - 上一航次结束
                        effective_voyage_days = (cur_end - prev_end) / 24

                        v_revenue_sum += plan_revenue
                        v_var_cost_sum += plan_var_cost
                        v_voyage_days_sum += effective_voyage_days

                    # 单船汇总行
                    v_net = v_revenue_sum - v_var_cost_sum
                    v_tce = v_net / v_voyage_days_sum if v_voyage_days_sum > 0 else 0
                    vessel_tce_data.append({
                        '船舶代码': _get_vessel_report_code(vessel),
                        '船舶名称': vessel.name,
                        '船型': vessel.type,
                        '任务数量': len(plans),
                        '累计收入(元)': round(v_revenue_sum, 2),
                        '累计变动成本(元)': round(v_var_cost_sum, 2),
                        '累计净收益(元)': round(v_net, 2),
                        '累计航次天数': round(v_voyage_days_sum, 2),
                        'TCE(元/天)': round(v_tce, 2),
                    })

                # 写入 TCE分析-单船
                vessel_tce_columns = [
                    '船舶代码', '船舶名称', '船型', '任务数量',
                    '累计收入(元)', '累计变动成本(元)', '累计净收益(元)',
                    '累计航次天数', 'TCE(元/天)'
                ]
                if vessel_tce_data:
                    df_vessel_tce = pd.DataFrame(vessel_tce_data)[vessel_tce_columns]
                else:
                    df_vessel_tce = pd.DataFrame(columns=vessel_tce_columns)
                df_vessel_tce.to_excel(writer, index=False, sheet_name='TCE分析-单船')

                # 写入 TCE分析-船队整体指标
                fleet_total_revenue = sum(d['累计收入(元)'] for d in vessel_tce_data)
                fleet_total_var_cost = sum(d['累计变动成本(元)'] for d in vessel_tce_data)
                fleet_total_net = fleet_total_revenue - fleet_total_var_cost
                fleet_total_voyage_days = sum(d['累计航次天数'] for d in vessel_tce_data)
                fleet_tce = fleet_total_net / fleet_total_voyage_days if fleet_total_voyage_days > 0 else 0

                fleet_summary_data = [{
                    '指标': '总收入(元)',
                    '数值': round(fleet_total_revenue, 2),
                }, {
                    '指标': '总成本(元)',
                    '数值': round(fleet_total_var_cost, 2),
                }, {
                    '指标': '总净收益(元)',
                    '数值': round(fleet_total_net, 2),
                }, {
                    '指标': '总执行天数',
                    '数值': round(fleet_total_voyage_days, 2),
                }, {
                    '指标': '船队TCE(元/天)',
                    '数值': round(fleet_tce, 2),
                }]
                df_fleet_tce = pd.DataFrame(fleet_summary_data)
                df_fleet_tce.to_excel(writer, index=False, sheet_name='TCE分析-船队整体指标')

                # 写入 TCE分析-按船型
                type_tce_map = {}
                for d in vessel_tce_data:
                    vt = d['船型']
                    if vt not in type_tce_map:
                        type_tce_map[vt] = {'revenue': 0, 'var_cost': 0, 'voyage_days': 0, 'vessel_count': 0, 'task_count': 0}
                    type_tce_map[vt]['revenue'] += d['累计收入(元)']
                    type_tce_map[vt]['var_cost'] += d['累计变动成本(元)']
                    type_tce_map[vt]['voyage_days'] += d['累计航次天数']
                    type_tce_map[vt]['vessel_count'] += 1
                    type_tce_map[vt]['task_count'] += d['任务数量']

                type_tce_data = []
                for vt, s in type_tce_map.items():
                    net = s['revenue'] - s['var_cost']
                    tce = net / s['voyage_days'] if s['voyage_days'] > 0 else 0
                    type_tce_data.append({
                        '船型': vt,
                        '船舶数量': s['vessel_count'],
                        '任务数量': s['task_count'],
                        '累计收入(元)': round(s['revenue'], 2),
                        '累计变动成本(元)': round(s['var_cost'], 2),
                        '累计净收益(元)': round(net, 2),
                        '累计航次天数': round(s['voyage_days'], 2),
                        'TCE(元/天)': round(tce, 2),
                    })

                type_tce_columns = ['船型', '船舶数量', '任务数量', '累计收入(元)', '累计变动成本(元)', '累计净收益(元)', '累计航次天数', 'TCE(元/天)']
                if type_tce_data:
                    df_type_tce = pd.DataFrame(type_tce_data)[type_tce_columns]
                else:
                    df_type_tce = pd.DataFrame(columns=type_tce_columns)
                df_type_tce.to_excel(writer, index=False, sheet_name='TCE分析-按船型')

                # 写入 港口松弛分析 / 事件记录表
                port_relax_summary_columns = [
                    '港口名称', '基准影响订单数', '基准影响船舶数',
                    '基准泊等待总时长(小时)', '基准离泊等待总时长(小时)',
                    '取消后总成本(元)', '总成本变化(元)',
                    '取消后船队TCE(元/天)', '船队TCE变化(元/天)'
                ]
                port_relax_detail_columns = [
                    '船舶编码', '船型', '所属松弛港口',
                    '取消后单船成本(元)', '取消后单船成本变化(元)',
                    '取消后单船TCE(元/天)', '单船TCE变化(元/天)',
                    '时间表记录索引'
                ]
                port_relax_event_columns = [
                    '所属松弛港口', '船舶编码', '船型', '事件记录索引',
                    '航次序号', '订单ID', '当前任务类型', '起始位置',
                    '装货港', '卸货港', '事件类型', '基准时刻',
                    '松弛后时刻', '时间变化(小时)', '港口允许开始时间',
                    '港口允许结束时间', '是否受港口靠离泊窗约束影响',
                    '与时间窗最近边界差值(小时)', '差值方向（窗内/早到/晚到）',
                    '与港口协商文本'
                ]

                if port_relax_summary_rows:
                    df_port_relax_summary = pd.DataFrame(port_relax_summary_rows)[port_relax_summary_columns]
                else:
                    df_port_relax_summary = pd.DataFrame(columns=port_relax_summary_columns)

                if port_relax_detail_rows:
                    df_port_relax_detail = pd.DataFrame(port_relax_detail_rows)[port_relax_detail_columns]
                else:
                    df_port_relax_detail = pd.DataFrame(columns=port_relax_detail_columns)

                formatted_event_rows = []
                for row in port_relax_event_rows:
                    export_row = dict(row)
                    export_row['基准时刻'] = _format_schedule_time(export_row.get('基准时刻'), reference_date)
                    export_row['松弛后时刻'] = _format_schedule_time(export_row.get('松弛后时刻'), reference_date)
                    formatted_event_rows.append(export_row)

                if formatted_event_rows:
                    df_port_relax_events = pd.DataFrame(formatted_event_rows)[port_relax_event_columns]
                else:
                    df_port_relax_events = pd.DataFrame(columns=port_relax_event_columns)

                df_port_relax_summary.to_excel(
                    writer, index=False, sheet_name='港口松弛分析', startrow=0, startcol=0
                )
                df_port_relax_detail.to_excel(
                    writer, index=False, sheet_name='港口松弛分析', startrow=0, startcol=10
                )
                df_port_relax_events.to_excel(writer, index=False, sheet_name='事件记录表')

                # 新增：船舶不可用时段明细（含与当前排程冲突标记）
                unavail_rows = []
                for v in vessels:
                    periods = getattr(v, 'unavailable_periods', None) or []
                    for p in periods:
                        p_start = p.get('start')
                        p_end = p.get('end')  # None 表示开区间
                        # 将相对小时换算回日期字符串展示
                        def _hr_to_str(hr):
                            if hr is None:
                                return '无期限'
                            if base_date is None:
                                return f"{hr:.1f}h"
                            try:
                                return (base_date + pd.Timedelta(hours=hr)).strftime('%Y-%m-%d %H:%M')
                            except Exception:
                                return f"{hr:.1f}h"

                        # 冲突检测：遍历该船当前排程
                        conflict_task_ids = []
                        for task in getattr(v, 'schedule', []) or []:
                            dep = task.get('departure_time')
                            fin = task.get('completion_time')
                            if dep is None or fin is None:
                                continue
                            p_end_eff = float('inf') if p_end is None else p_end
                            if dep < p_end_eff and fin > p_start:
                                conflict_task_ids.append(str(task.get('task_id', '?')))

                        unavail_rows.append({
                            '船舶代码': v.code,
                            '船名': v.name,
                            '开始时间': _hr_to_str(p_start),
                            '结束时间': _hr_to_str(p_end),
                            '原因': p.get('reason', '') or '',
                            '原始文本': p.get('raw', '') or '',
                            '是否与当前排程冲突': '是' if conflict_task_ids else '否',
                            '冲突任务ID': ','.join(conflict_task_ids),
                        })

                if unavail_rows:
                    unavail_columns = ['船舶代码', '船名', '开始时间', '结束时间',
                                       '原因', '原始文本', '是否与当前排程冲突', '冲突任务ID']
                    df_unavail = pd.DataFrame(unavail_rows)[unavail_columns]
                    df_unavail.to_excel(writer, index=False, sheet_name='船舶不可用时段')

                # 写入 默认值使用记录
                if default_value_records:
                    default_columns = ['来源类型', '名称/ID', '字段名', '使用的默认值']
                    df_defaults = pd.DataFrame(default_value_records)[default_columns]
                    df_defaults.to_excel(writer, index=False, sheet_name='默认值使用记录')

                # 新增sheet：未完成订单原因（机器化字段）
                # 暂时停用该sheet输出，如需恢复可取消以下代码注释。
                # reason_columns = ['order_id', 'status', 'reason_code', 'summary', 'evidence', 'other_checks', 'example_vessel']
                # reason_rows = []
                # for rec in unassigned_reason_records:
                #     reason_rows.append({
                #         'order_id': rec.get('order_id'),
                #         'status': rec.get('status', 'unassigned'),
                #         'reason_code': rec.get('reason_code'),
                #         'summary': rec.get('summary'),
                #         'evidence': json.dumps(rec.get('evidence', {}), ensure_ascii=False),
                #         'other_checks': json.dumps(rec.get('other_checks', []), ensure_ascii=False),
                #         'example_vessel': rec.get('example_vessel')
                #     })
                # if reason_rows:
                #     df_reason = pd.DataFrame(reason_rows)[reason_columns]
                # else:
                #     df_reason = pd.DataFrame([{
                #         'order_id': '',
                #         'status': '',
                #         'reason_code': '',
                #         'summary': '无未完成订单',
                #         'evidence': '{}',
                #         'other_checks': '[]',
                #         'example_vessel': ''
                #     }])[reason_columns]
                # df_reason.to_excel(writer, index=False, sheet_name='未完成订单原因')

                # 同步写出 JSONL：一行一个对象，便于机器过滤统计
                reason_jsonl_path = os.path.splitext(filename)[0] + "_unassigned_reasons.jsonl"
                with open(reason_jsonl_path, 'w', encoding='utf-8') as fp:
                    for rec in unassigned_reason_records:
                        fp.write(json.dumps(rec, ensure_ascii=False) + '\n')


        except Exception as e:
            print(f"导出Excel时出错: {str(e)}")
            # 降级到简单的to_excel方法
            df.to_excel(filename, index=False)
            print(f"使用备用方法导出到: {filename}")
    else:
        print(f"\n没有调度数据可导出")

    return filename, fleet_tce



def create_route_map(schedule, vessels, ports, save_path=None, reference_date=None):
    """生成交互式船舶调度路径地图，支持按订单筛选显示"""
    try:
        import folium
        from folium import plugins
        from branca.element import Element, Template, MacroElement
    except ImportError:
        print("错误: 需要安装folium库才能生成交互式地图")
        print("请运行: pip install folium")
        return None
    
    if not ports:
        print("警告: ports字典为空，无法生成地图")
        return None
    
    # 辅助函数：从ports字典中查找港口（支持模糊匹配）
    def find_port(port_name):
        if not port_name:
            return None
        if port_name in ports:
            return ports[port_name]
        for key in ports.keys():
            if port_name in key or key in port_name:
                return ports[key]
        return None
    
    # 辅助函数：解析坐标
    def parse_coord(coord_str):
        if not coord_str:
            return None
        try:
            coord_str = str(coord_str).strip().upper()
            if coord_str == '' or coord_str == 'NAN':
                return None
            
            if len(coord_str) >= 5 and coord_str[-1] in ['E', 'W', 'N', 'S']:
                direction = coord_str[-1]
                num_str = coord_str[:-1]
                
                if len(num_str) == 5:
                    degrees = int(num_str[:3])
                    minutes = int(num_str[3:])
                    decimal_degrees = degrees + minutes / 60.0
                elif len(num_str) == 4:
                    degrees = int(num_str[:2])
                    minutes = int(num_str[2:])
                    decimal_degrees = degrees + minutes / 60.0
                else:
                    decimal_degrees = float(num_str)
                
                if direction in ['W', 'S']:
                    decimal_degrees = -decimal_degrees
                
                return decimal_degrees
            else:
                coord = float(coord_str)
                return coord
        except (ValueError, TypeError):
            return None
    
    # 获取所有涉及港口的坐标
    port_coords = {}
    for vessel_code, plans in schedule.items():
        for plan in plans:
            load_port = plan['load_port']
            unload_port = plan['unload_port']
            start_loc = plan.get('start_location', load_port)
            
            for port_name in [start_loc, load_port, unload_port]:
                if port_name not in port_coords:
                    port_obj = find_port(port_name)
                    if port_obj:
                        lon = parse_coord(port_obj.longitude)
                        lat = parse_coord(port_obj.latitude)
                        if lon is not None and lat is not None and -180 <= lon <= 180 and -90 <= lat <= 90:
                            port_coords[port_name] = (lat, lon)
    
    if not port_coords:
        print("警告: 没有找到有效的港口坐标信息")
        return None
    
    # 任务类型颜色映射
    task_type_colors = {
        'marine': '#2E8B57',
        'client': '#4169E1',
        'yuanhaijingcheng': '#FF6347',
        'product_oil': '#20B2AA',
        'sporadic': '#FFD700'
    }
    
    # 计算地图中心
    all_lats = [coord[0] for coord in port_coords.values()]
    all_lons = [coord[1] for coord in port_coords.values()]
    center_lat = sum(all_lats) / len(all_lats)
    center_lon = sum(all_lons) / len(all_lons)
    
    # 创建地图
    m = folium.Map(
        location=[center_lat, center_lon],
        zoom_start=5,
        tiles='OpenStreetMap'
    )
    
    # 准备所有订单数据
    all_orders = []
    
    for vessel_code, plans in schedule.items():
        if not plans:
            continue
        vessel = next(v for v in vessels if v.code == vessel_code)
        
        for plan in plans:
            task_id = plan['task_id']
            task_type = plan.get('task_type', 'marine')
            color = task_type_colors.get(task_type, task_type_colors['marine'])
            
            start_loc = plan.get('start_location', plan['load_port'])
            load_port = plan['load_port']
            unload_port = plan['unload_port']
            
            # 时间信息
            ballast_start_time = plan.get('ballast_start_time', 0)
            load_arrival_time = plan.get('load_arrival_time', 0)
            load_start_time = plan.get('load_start_time', 0)
            load_completion_time = plan.get('load_completion_time', 0)
            laden_start_time = plan.get('laden_start_time', 0)
            unload_arrival_time = plan.get('unload_arrival_time', 0)
            unload_start_time = plan.get('unload_start_time', 0)
            completion_time = plan.get('completion_time', 0)
            
            # 获取坐标
            start_coord = port_coords.get(start_loc)
            load_coord = port_coords.get(load_port)
            unload_coord = port_coords.get(unload_port)
            
            if start_coord and load_coord and unload_coord:
                all_orders.append({
                    'task_id': task_id,
                    'vessel_code': vessel_code,
                    'vessel_name': vessel.name,
                    'task_type': task_type,
                    'color': color,
                    'start_loc': start_loc,
                    'load_port': load_port,
                    'unload_port': unload_port,
                    'start_coord': start_coord,
                    'load_coord': load_coord,
                    'unload_coord': unload_coord,
                    'ballast_start_time': ballast_start_time,
                    'load_arrival_time': load_arrival_time,
                    'load_start_time': load_start_time,
                    'load_completion_time': load_completion_time,
                    'laden_start_time': laden_start_time,
                    'unload_arrival_time': unload_arrival_time,
                    'unload_start_time': unload_start_time,
                    'completion_time': completion_time,
                })
    
    # 将所有订单添加到地图（默认隐藏）
    for order in all_orders:
        order_group = folium.FeatureGroup(name=f"{order['task_id']}", show=False)
        
        # 空载段（虚线）
        if order['start_coord'] != order['load_coord']:
            folium.PolyLine(
                locations=[order['start_coord'], order['load_coord']],
                color=order['color'],
                weight=3,
                opacity=0.7,
                dash_array='10, 5',
                popup=f"空载段 - {order['vessel_name']}"
            ).add_to(order_group)
        
        # 重载段（实线）
        folium.PolyLine(
            locations=[order['load_coord'], order['unload_coord']],
            color=order['color'],
            weight=3,
            opacity=0.9,
            popup=f"重载段 - {order['vessel_name']}"
        ).add_to(order_group)
        
        # 起始点
        folium.CircleMarker(
            location=order['start_coord'],
            radius=8,
            popup=folium.Popup(f"""
                <b>起始点</b><br>
                订单: {order['task_id']}<br>
                船舶: {order['vessel_name']}<br>
                位置: {order['start_loc']}<br>
                开始时间: {order['ballast_start_time']:.1f}小时
            """, max_width=300),
            color='green',
            fill=True,
            fillColor='green',
            fillOpacity=0.8
        ).add_to(order_group)
        
        # 装货港
        folium.CircleMarker(
            location=order['load_coord'],
            radius=10,
            popup=folium.Popup(f"""
                <b>装货港</b><br>
                订单: {order['task_id']}<br>
                船舶: {order['vessel_name']}<br>
                港口: {order['load_port']}<br>
                到达时间: {order['load_arrival_time']:.1f}小时<br>
                装货开始: {order['load_start_time']:.1f}小时<br>
                装货完成: {order['load_completion_time']:.1f}小时
            """, max_width=300),
            color='blue',
            fill=True,
            fillColor='blue',
            fillOpacity=0.8
        ).add_to(order_group)
        
        # 卸货港
        folium.CircleMarker(
            location=order['unload_coord'],
            radius=10,
            popup=folium.Popup(f"""
                <b>卸货港</b><br>
                订单: {order['task_id']}<br>
                船舶: {order['vessel_name']}<br>
                港口: {order['unload_port']}<br>
                到达时间: {order['unload_arrival_time']:.1f}小时<br>
                卸货开始: {order['unload_start_time']:.1f}小时<br>
                完成时间: {order['completion_time']:.1f}小时
            """, max_width=300),
            color='red',
            fill=True,
            fillColor='red',
            fillOpacity=0.8
        ).add_to(order_group)
        
        order_group.add_to(m)
    
    # 添加所有港口标记（始终显示）
    ports_group = folium.FeatureGroup(name="所有港口", show=True)
    for port_name, (lat, lon) in port_coords.items():
        port = find_port(port_name)
        port_label = port_name
        if port:
            if hasattr(port, 'port_name') and port.port_name:
                port_label = f"{port.port_name}"
            if hasattr(port, 'terminal_name') and port.terminal_name and port.terminal_name != port.port_name:
                port_label += f"-{port.terminal_name}"
        
        folium.Marker(
            location=[lat, lon],
            popup=port_label,
            icon=folium.Icon(color='darkblue', icon='anchor', prefix='fa')
        ).add_to(ports_group)
    ports_group.add_to(m)
    
    # 添加图层控制
    folium.LayerControl(collapsed=False).add_to(m)
    
    # 添加图例
    legend_html = '''
    <div style="position: fixed; 
                bottom: 50px; right: 150px; width: 250px; height: auto; 
                background-color: white; z-index:9999; font-size:14px;
                border:2px solid grey; border-radius: 5px; padding: 15px;
                box-shadow: 2px 2px 6px rgba(0,0,0,0.3);">
    <h4 style="margin-top:0;">图例</h4>
    <p style="margin:5px 0;"><span style="color:#2E8B57">━━━</span> 海洋油任务 (M)</p>
    <p style="margin:5px 0;"><span style="color:#4169E1">━━━</span> 大客户任务 (C)</p>
    <p style="margin:5px 0;"><span style="color:#FF6347">━━━</span> 远海景城任务 (Y)</p>
    <hr style="margin:10px 0;">
    <p style="margin:5px 0;"><span style="border:2px dashed #666; padding:0 10px;">━━</span> 空载段</p>
    <p style="margin:5px 0;"><span style="border:2px solid #666; padding:0 10px;">━━</span> 重载段</p>
    <hr style="margin:10px 0;">
    <p style="margin:5px 0;"><span style="color:green">●</span> 起始点</p>
    <p style="margin:5px 0;"><span style="color:blue">●</span> 装货港</p>
    <p style="margin:5px 0;"><span style="color:red">●</span> 卸货港</p>
    <p style="margin:5px 0;"><span style="color:darkblue">⚓</span> 港口</p>
    </div>
    '''
    m.get_root().html.add_child(Element(legend_html))
    
    # 保存地图
    if save_path:
        import os
        parent_dir = os.path.dirname(os.path.abspath(save_path))
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        
        html_path = save_path.replace('.png', '.html')
        m.save(html_path)
        print(f"  交互式地图已保存: {html_path}")
        print(f"  提示: 使用浏览器打开HTML文件，在左侧图层控制中选择订单查看详情")
    
    return m

def print_unscheduled_orders_by_type(unscheduled_tasks):
    """按任务类型输出未完成订单详情"""
    if not unscheduled_tasks:
        print("\n=== 未完成订单统计 ===")
        print("所有订单均已完成安排")
        return

    # 按任务类型分组
    marine_tasks = [t for t in unscheduled_tasks if t.task_type == "marine"]
    client_tasks = [t for t in unscheduled_tasks if t.task_type == "client"]
    yuanhaijingcheng_tasks = [t for t in unscheduled_tasks if t.task_type == "yuanhaijingcheng"]
    product_oil_tasks = [t for t in unscheduled_tasks if t.task_type == "product_oil"]
    sporadic_tasks = [t for t in unscheduled_tasks if t.task_type == "sporadic"]

    print("\n=== 未完成订单统计 ===")
    print(f"总计未完成订单: {len(unscheduled_tasks)}个")

    # 海洋油订单
    if marine_tasks:
        print(f"\n【海洋油订单】未完成 {len(marine_tasks)}个:")
        for task in marine_tasks:
            print(f"  {task.id}: {task.load_port}→{task.unload_port}, "
                  f"{task.volume/10000:.2f}万吨, "
                  f"时间窗口: {task.earliest_load_time:.0f}h-{task.latest_load_time:.0f}h")
    else:
        print(f"\n【海洋油订单】全部完成")

    # 大客户订单
    if client_tasks:
        print(f"\n【大客户订单】未完成 {len(client_tasks)}个:")
        for task in client_tasks:
            print(f"  {task.id}: {task.load_port}→{task.unload_port}, "
                  f"{task.volume/10000:.2f}万吨, "
                  f"时间窗口: {task.earliest_load_time:.0f}h-{task.latest_load_time:.0f}h")
    else:
        print(f"\n【大客户订单】全部完成")

    # 远海景城订单
    if yuanhaijingcheng_tasks:
        print(f"\n【远海景城订单】未完成 {len(yuanhaijingcheng_tasks)}个:")
        for task in yuanhaijingcheng_tasks:
            print(f"  {task.id}: {task.load_port}→{task.unload_port}, "
                  f"{task.volume/10000:.2f}万吨, "
                  f"时间窗口: {task.earliest_load_time:.0f}h-{task.latest_load_time:.0f}h")
    else:
        print(f"\n【远海景城订单】全部完成")

    # 成品油订单
    if product_oil_tasks:
        print(f"\n【成品油订单】未完成 {len(product_oil_tasks)}个:")
        for task in product_oil_tasks:
            print(f"  {task.id}: {task.load_port}→{task.unload_port}, "
                  f"{task.volume/10000:.2f}万吨, "
                  f"时间窗口: {task.earliest_load_time:.0f}h-{task.latest_load_time:.0f}h")
    else:
        print(f"\n【成品油订单】全部完成")

    # 完成率统计
    total_tasks = len(marine_tasks) + len(client_tasks) + len(yuanhaijingcheng_tasks) + len(product_oil_tasks) + len(sporadic_tasks)
    if total_tasks > 0:
        print(f"\n未完成率统计:")
        if marine_tasks:
            print(f"  海洋油任务未完成率: {len(marine_tasks)}/{total_tasks} = {len(marine_tasks)/total_tasks*100:.1f}%")
        if client_tasks:
            print(f"  大客户任务未完成率: {len(client_tasks)}/{total_tasks} = {len(client_tasks)/total_tasks*100:.1f}%")
        if yuanhaijingcheng_tasks:
            print(f"  远海景城任务未完成率: {len(yuanhaijingcheng_tasks)}/{total_tasks} = {len(yuanhaijingcheng_tasks)/total_tasks*100:.1f}%")
        if product_oil_tasks:
            print(f"  成品油任务未完成率: {len(product_oil_tasks)}/{total_tasks} = {len(product_oil_tasks)/total_tasks*100:.1f}%")
