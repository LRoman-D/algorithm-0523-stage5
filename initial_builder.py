# -*- coding: utf-8 -*-

"""
初始解生成
智能船舶分配算法，生成初始调度方案
固定种子版本 - 确保每次生成的初始解都相同
"""

import random

from models import Vessel, Task
from config import SchedulingMode, SCHEDULING_CONFIG
from evaluator import (
    is_vessel_suitable, find_all_vessel_options_for_task,
    evaluate_vessel_option_with_cost_filter, validate_schedule_consistency,
    compute_global_infeasibility
)
from priority_utils import (
    has_cargo_priority_feature,
    build_active_priority_groups,
    get_priority_eligible_items,
    get_priority_dispatch_rank,
)
from utils import create_port_to_navigation_mark_mapping

def _set_task_failure(task, failure_info):
    """统一写入 failure_info；不再使用 failure_reason。"""
    task.failure_info = failure_info
    task.failure_reason = None


def _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping):
    info = compute_global_infeasibility(
        task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping
    )
    _set_task_failure(task, info)


def smart_vessel_assignment_improved(vessels, tasks, ports, distances, scheduling_mode, draft_data=None, seed=42):
    """智能船舶分配算法 - 先验证后插入逻辑，支持指定船舶强制绑定
    
    Args:
        vessels: 船舶列表
        tasks: 任务列表
        ports: 港口信息
        distances: 距离矩阵
        scheduling_mode: 调度模式
        draft_data: 吃水数据
        seed: 随机种子，设置后每次生成的初始解都相同，默认为42
    """
    # 设置随机种子确保结果可复现
    random.seed(seed)
    
    port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    # 对输入数据进行排序，确保遍历顺序固定
    vessels = sorted(vessels, key=lambda v: v.code)
    tasks = sorted(tasks, key=lambda t: getattr(t, 'order_code', '') or str(getattr(t, 'id', '')))

    # 在函数开始时获取vessel_codes
    vessel_codes = [v.code for v in vessels]
    scheduled_tasks = []
    unscheduled_tasks = []

    print(f"\n=== 智能多任务时间排程算法 ===")
    print(f"船舶数量: {len(vessels)}")
    print(f"任务数量: {len(tasks)}")

    # 分离任务类型
    marine_tasks = [t for t in tasks if t.task_type == "marine"]
    client_tasks = [t for t in tasks if t.task_type == "client"]
    yuanhaijingcheng_tasks = [t for t in tasks if t.task_type == "yuanhaijingcheng"]
    product_oil_tasks = [t for t in tasks if t.task_type == "product_oil"]
    #sporadic_tasks = [t for t in tasks if t.task_type == "sporadic"]

    # 分离固定船舶订单（assigned_vessel不为空）、预锁定航次（拆分结果）和待分配订单
    fixed_vessel_tasks = []
    prelocked_tasks = []
    assignable_tasks = []

    for task in marine_tasks + client_tasks + yuanhaijingcheng_tasks + product_oil_tasks:
        if getattr(task, 'is_prelocked', False):
            # 货源拆分产生的子任务已锁进 vessel.schedule，不再参与分配
            prelocked_tasks.append(task)
            task.is_scheduled = True
        elif hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            fixed_vessel_tasks.append(task)
            # 固定船舶订单标记为已调度，不参与优化
            task.is_scheduled = True
        else:
            assignable_tasks.append(task)
    

    # 合并所有任务，按优先级和时间紧迫性排序（只对待分配任务排序）
    all_tasks = assignable_tasks

    def get_task_unique_key(task):
        """获取任务的唯一标识，用于排序时的tie-breaker"""
        return getattr(task, 'order_code', '') or str(getattr(task, 'id', ''))

    def task_priority(task):
        priority = 0

        # 指定船舶订单最高优先级
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            priority += 1000000  # 指定船舶订单最先排班

        # 任务类型优先级
        if task.task_type == "marine":
            priority += 1000000  # 最高优先级
        elif task.task_type == "client":
            priority += 800000  # 中等优先级
        elif task.task_type == "yuanhaijingcheng":
            priority += 800000  # 与大客户订单相同的优先级
        elif task.task_type == "product_oil":
            priority += 800000  # 与大客户订单相同的优先级
        # elif task.task_type == "sporadic":
        #     priority += 1000  # 较低优先级

        # 根据调度模式调整优先级
        if scheduling_mode == SchedulingMode.MIN_VESSELS:
            # 优先考虑可以合并到现有船舶的任务
            available_vessels = [v for v in vessels if is_vessel_suitable(
                v, task, ports, vessel_codes, draft_data, distances, port_to_mark_mapping)]
            busy_vessels = [v for v in available_vessels if v.is_used]
            if busy_vessels:
                priority += 1000  # 优先分配给已使用的船舶

            # 优先分配给低优先级船舶，让高优先级船舶空闲
            low_priority_vessels = [v for v in available_vessels if getattr(v, 'priority', 2) == 2]
            if low_priority_vessels:
                priority += 1000  # 优先分配给低优先级船舶

        elif scheduling_mode == SchedulingMode.MAX_UTILIZATION:
            # 优先使用更多不同的船舶，分散任务
            available_vessels = [v for v in vessels if is_vessel_suitable(
                v, task, ports, vessel_codes, draft_data, distances, port_to_mark_mapping)]
            priority += 2000 - len([v for v in available_vessels if v.is_used]) * 100

        elif scheduling_mode == SchedulingMode.MAX_TCE:
            # 最大化TCE：优先处理高收入密度的任务（收入/货量比高的任务）
            if hasattr(task, 'freight_rate') and task.freight_rate and task.volume:
                revenue_density = task.freight_rate * task.volume
                priority += int(revenue_density / 1000)  # 高收入任务优先

        time_window = task.latest_load_time - task.earliest_load_time
        available_vessels = [v for v in vessels if is_vessel_suitable(
            v, task, ports, vessel_codes, draft_data, distances, port_to_mark_mapping)]

        priority += max(0, 1000 - time_window)  # 时间窗越短优先级越高
        priority += max(0, 5000 - task.earliest_load_time)  # 任务时间窗开放时间越早优先级越高
        priority += max(0, 100 - len(available_vessels)) * 50000  # 任务可用船舶越少优先级越高

        return priority

    print(f"\n--- 开始智能任务分配 ---")
    priority_feature_enabled = has_cargo_priority_feature(all_tasks)

    def process_task(task):

        # 检查是否指定了船舶
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            # 解析多个指定船舶
            assigned_vessel_names = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；',
                                                                                                          ',').replace(
                ';', ',').split(',')
            assigned_vessel_names = [name.strip() for name in assigned_vessel_names if name.strip()]

            # 找到任意一个指定的船舶（按固定顺序遍历）
            assigned_vessel = None
            for vessel in vessels:  # vessels已在函数开始时排序
                for assigned_name in assigned_vessel_names:
                    if vessel.name == assigned_name or vessel.code == assigned_name:
                        assigned_vessel = vessel
                        break
                if assigned_vessel:
                    break

            if assigned_vessel is None:
                _set_task_failure(task, {
                    'reason_code': 'other',
                    'summary': '无法分配：指定船舶未找到；请检查指定船舶名称/编码是否存在于船舶清单',
                    'evidence': {'detail': 'assigned_vessel_not_found'},
                    'other_checks': [],
                    'example_vessel': None
                })
                unscheduled_tasks.append(task)
                return

            # 强制分配给指定船舶
            vessel_options = find_all_vessel_options_for_task(
                assigned_vessel, vessels, task, ports, distances, port_to_mark_mapping)

            if not vessel_options:
                _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping)
                unscheduled_tasks.append(task)
                return

            # 选择最佳方案（时间最早或成本最低）- 添加tie-breaker确保稳定性
            best_plan = min(vessel_options, key=lambda x: (x['departure_time'], x.get('load_port', ''), x.get('unload_port', '')))

            # 尝试插入
            success, msg = assigned_vessel.try_insert_task(best_plan, ports, distances,
                                                           vessel_codes, port_to_mark_mapping)

            if success:
                scheduled_tasks.append(task)
                task.is_scheduled = True
                return
            else:
                _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping)
                unscheduled_tasks.append(task)
                return

        # 原有的非指定船舶分配逻辑
        # 收集所有船舶的可行方案
        all_vessel_options = []

        # 尝试所有合适的船舶（按船舶编码排序确保顺序固定）
        suitable_vessels = sorted(
            [v for v in vessels if is_vessel_suitable(
                v, task, ports, vessel_codes, draft_data, distances, port_to_mark_mapping)],
            key=lambda v: v.code
        )

        if not suitable_vessels:
            _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping)
            unscheduled_tasks.append(task)
            return

        for vessel in suitable_vessels:
            # 找到执行该任务的所有可行方案
            vessel_options = find_all_vessel_options_for_task(
                vessel, vessels, task, ports, distances, port_to_mark_mapping)

            for plan in vessel_options:
                option_result, msg = evaluate_vessel_option_with_cost_filter(
                    vessel, task, plan, ports, distances, scheduling_mode, vessels, draft_data  # 添加draft_data
                )

                if option_result is None:
                    continue  # 跳过不符合条件的选项

                all_vessel_options.append(option_result)

        if not all_vessel_options:
            _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping)
            unscheduled_tasks.append(task)
            return

        # 按得分从高到低排序所有方案，添加多个tie-breaker确保稳定排序
        all_vessel_options.sort(
            key=lambda x: (
                x['score'],
                x['vessel'].code,
                x['plan'].get('departure_time', 0),
                x['plan'].get('load_port', ''),
                x['plan'].get('unload_port', '')
            ),
            reverse=True
        )

        # 尝试从最优方案开始插入
        task_assigned = False
        max_wait = 400 if task.task_type == "marine" else 300

        for idx, option in enumerate(all_vessel_options):
            vessel = option['vessel']
            plan = option['plan']
            score = option['score']
            cost = option['cost']

            # 检查等待时间限制
            if plan['total_waiting_time'] > max_wait:
                continue

            # 尝试插入任务
            success, msg = vessel.try_insert_task(plan, ports, distances, vessel_codes, port_to_mark_mapping)

            if success:
                scheduled_tasks.append(task)
                task.is_scheduled = True
                task_assigned = True
                break  # 成功插入，不再尝试其他方案

        if not task_assigned:
            _set_task_global_failure(task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping)
            unscheduled_tasks.append(task)

    if priority_feature_enabled:
        pending_tasks = list(all_tasks)
        while pending_tasks:
            active_priority_groups = build_active_priority_groups(pending_tasks)
            eligible_tasks = get_priority_eligible_items(
                pending_tasks,
                active_groups=active_priority_groups,
            )
            next_task = max(
                eligible_tasks,
                key=lambda t: (
                    get_priority_dispatch_rank(t, active_priority_groups),
                    task_priority(t),
                    get_task_unique_key(t),
                )
            )
            pending_tasks.remove(next_task)
            process_task(next_task)
    else:
        # 使用稳定排序：先按优先级，再按唯一标识作为tie-breaker
        sorted_tasks = sorted(all_tasks, key=lambda t: (task_priority(t), get_task_unique_key(t)), reverse=True)
        for task in sorted_tasks:
            process_task(task)

    # 生成最终的调度结果
    schedule = {}
    for vessel in vessels:
        # 按时间排序确保时间表正确，添加tie-breaker
        vessel.schedule.sort(key=lambda x: (x['departure_time'], x.get('order_code', ''), x.get('load_port', '')))
        schedule[vessel.code] = vessel.schedule

    # 将固定船舶订单加入到已调度任务中
    scheduled_tasks.extend(fixed_vessel_tasks)
    # 将预锁定航次（拆分子任务）也作为已调度任务输出，用于下游可视化/KPI统计
    scheduled_tasks.extend(prelocked_tasks)
    
    # 验证调度方案的一致性
    validation_result = validate_schedule_consistency(vessels, schedule)

    return schedule, scheduled_tasks, unscheduled_tasks
