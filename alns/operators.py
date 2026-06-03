# -*- coding: utf-8 -*-

"""
破坏与修复算子集合
ALNS算法中的destroy和repair操作符

说明：当前 `ALNSOptimizer` 的算子实现保留为类内方法（为保证与原始算法逻辑/参数 100% 等价）。
本模块提供一层“可选的包装”，便于外部以函数方式组织/调用算子，但不会改变任何算法逻辑。
"""

import copy
import random
from collections import defaultdict
from config import SchedulingMode
from evaluator import (
    calculate_task_cost, calculate_optimal_departure_time_from_location,
    calculate_vessel_costable_hours,
    is_vessel_suitable, validate_schedule_consistency, compute_global_infeasibility
)
from priority_utils import (
    has_cargo_priority_feature,
    build_active_priority_groups,
    get_priority_eligible_items,
    get_priority_dispatch_rank,
)
from utils import create_port_to_navigation_mark_mapping, get_port_with_default

# 注意：以下算子实现从 `ALNSOptimizer` 中迁移而来；函数体与原实现保持一致（仅把 self 显式作为 optimizer 参数传入）。

def _set_task_failure(task, failure_info):
    """统一写入 failure_info；不再使用 failure_reason。"""
    task.failure_info = failure_info
    task.failure_reason = None


def _build_candidate_validation_check(msg, vessel_id, insert_position):
    return {
        'reason_code': 'validation_failed',
        'tag': 'candidate_validation_failed',
        'candidate_vessel_id': vessel_id,
        'candidate_insert_position': insert_position,
        'evidence': {
            'validation_msg': msg,
            'candidate_vessel_id': vessel_id,
            'candidate_insert_position': insert_position
        }
    }


def _set_task_global_failure(task, optimizer, candidate_check=None):
    checks = [candidate_check] if candidate_check else None
    info = compute_global_infeasibility(
        task, optimizer.vessels, optimizer.ports, optimizer.vessel_codes,
        optimizer.distances, optimizer.draft_data, optimizer.port_to_mark_mapping,
        candidate_checks=checks
    )
    _set_task_failure(task, info)


# =================== 保护任务（辅助） ===================

def is_task_protected(optimizer, task_id, protection_threshold=3):
    """判断任务是否需要保护（可用船舶数量少于阈值）"""
    task = optimizer.all_tasks.get(task_id)
    if task is None:
        return True
    # 货源拆分锁定的子任务不允许被 destroy 算子破坏
    if getattr(task, 'is_prelocked', False):
        return True
    suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
    return len(suitable_vessels) <= protection_threshold


def filter_protected_tasks(optimizer, task_list, protection_threshold=3):
    """从任务列表中过滤掉受保护的任务"""
    unprotected_tasks = []
    protected_count = 0

    for item in task_list:
        # 提取task_id
        if isinstance(item, tuple):
            task_id = item[-1]['task_id']
        elif isinstance(item, dict):
            task_id = item['task_id']
        else:
            continue

        if not is_task_protected(optimizer, task_id, protection_threshold):
            unprotected_tasks.append(item)
        else:
            protected_count += 1


    return unprotected_tasks

# =================== DESTROY 操作符 ===================

def destroy_random(solution, destroy_size, protection_threshold=3, vessels=None, 
                   tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                   optimizer=None, **kwargs):
    """随机移除任务"""
    if optimizer is None:
        raise ValueError("destroy_random 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)
    removed_tasks = []

    # 收集所有已调度的任务
    all_scheduled = []
    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled':
            continue
        for i, plan in enumerate(plans):
            all_scheduled.append((vessel_code, i, plan))

    # 过滤掉受保护的任务
    unprotected_tasks = filter_protected_tasks_fn(optimizer, all_scheduled, protection_threshold)

    # 随机选择要移除的任务
    remove_count = min(destroy_size, len(unprotected_tasks))
    if remove_count == 0:
        return new_solution, removed_tasks

    to_remove = random.sample(unprotected_tasks, remove_count)

    # 按vessel_code分组，从后往前删除（避免索引问题）
    removals_by_vessel = defaultdict(list)
    for vessel_code, idx, plan in to_remove:
        removals_by_vessel[vessel_code].append((idx, plan))

    for vessel_code, removals in removals_by_vessel.items():
        removals.sort(reverse=True)  # 从后往前删除
        for idx, plan in removals:
            removed_task = new_solution[vessel_code].pop(idx)
            removed_tasks.append(removed_task['task_id'])

    # 将移除的任务添加到未分配列表
    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)

    return new_solution, removed_tasks

def destroy_worst_cost(solution, destroy_size, protection_threshold=3, vessels=None, 
                      tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                      optimizer=None, **kwargs):
    """移除成本最高的任务"""
    if optimizer is None:
        raise ValueError("destroy_worst_cost 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    from evaluator import calculate_task_cost
    new_solution = copy.deepcopy(solution)

    # 计算每个任务的成本
    task_costs = []
    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled':
            continue
        vessel = next(v for v in optimizer.vessels if v.code == vessel_code)

        for i, plan in enumerate(plans):
            # 计算成本
            cost_result = calculate_task_cost(plan, optimizer.ports, optimizer.vessel_codes)
            cost = cost_result['task_cost']
            task_costs.append((cost, vessel_code, i, plan))

    if not task_costs:
        return new_solution, []

    # 过滤掉受保护的任务
    unprotected_costs = filter_protected_tasks_fn(optimizer, task_costs, protection_threshold)

    if not unprotected_costs:
        return new_solution, []

    # 按成本降序排列，选择最差的
    unprotected_costs.sort(reverse=True)
    remove_count = min(destroy_size, len(unprotected_costs))

    removed_tasks = []
    removals_by_vessel = defaultdict(list)

    for i in range(remove_count):
        _, vessel_code, idx, plan = unprotected_costs[i]
        removals_by_vessel[vessel_code].append((idx, plan))

    # 从后往前删除
    for vessel_code, removals in removals_by_vessel.items():
        removals.sort(reverse=True)
        for idx, plan in removals:
            removed_task = new_solution[vessel_code].pop(idx)
            removed_tasks.append(removed_task['task_id'])

    # 将移除的任务添加到未分配列表
    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)

    return new_solution, removed_tasks

def destroy_related_routes(solution, destroy_size, protection_threshold=3, vessels=None, 
                          tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                          optimizer=None, **kwargs):
    """移除相关路线的任务"""
    if optimizer is None:
        raise ValueError("destroy_related_routes 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    # 随机选择一个已调度的任务作为种子
    all_scheduled = []
    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled':
            continue
        for i, plan in enumerate(plans):
            all_scheduled.append((vessel_code, i, plan))

    # 过滤掉受保护的任务
    unprotected_tasks = filter_protected_tasks_fn(optimizer, all_scheduled, protection_threshold)

    if not unprotected_tasks:
        return new_solution, []

    seed_vessel, seed_idx, seed_plan = random.choice(unprotected_tasks)
    seed_route = (seed_plan['load_port'], seed_plan['unload_port'])

    # 在未受保护的任务中找到相关的任务（相同装港或卸港）
    related_tasks = []
    for vessel_code, idx, plan in unprotected_tasks:
        route = (plan['load_port'], plan['unload_port'])
        if (route[0] == seed_route[0] or route[1] == seed_route[1] or
                route == seed_route):
            related_tasks.append((vessel_code, idx, plan))

    # 选择要移除的任务
    remove_count = min(destroy_size, len(related_tasks))
    if remove_count == 0:
        return new_solution, []

    to_remove = random.sample(related_tasks, remove_count)

    removed_tasks = []
    removals_by_vessel = defaultdict(list)

    for vessel_code, idx, plan in to_remove:
        removals_by_vessel[vessel_code].append((idx, plan))

    for vessel_code, removals in removals_by_vessel.items():
        removals.sort(reverse=True)
        for idx, plan in removals:
            removed_task = new_solution[vessel_code].pop(idx)
            removed_tasks.append(removed_task['task_id'])

    # 将移除的任务添加到未分配列表
    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)

    return new_solution, removed_tasks

def destroy_time_window(solution, destroy_size, protection_threshold=3, vessels=None, 
                        tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                        optimizer=None, **kwargs):
    """移除特定时间窗口的任务"""
    if optimizer is None:
        raise ValueError("destroy_time_window 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    # 随机选择一个时间窗口
    all_times = []
    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled':
            continue
        for plan in plans:
            all_times.append(plan['departure_time'])

    if not all_times:
        return new_solution, []

    center_time = random.choice(all_times)
    time_window = 72  # 3天窗口

    # 找到在时间窗口内的任务
    tasks_in_window = []
    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled':
            continue
        for i, plan in enumerate(plans):
            if abs(plan['departure_time'] - center_time) <= time_window:
                tasks_in_window.append((vessel_code, i, plan))

    # 过滤掉受保护的任务
    unprotected_tasks = filter_protected_tasks_fn(optimizer, tasks_in_window, protection_threshold)

    remove_count = min(destroy_size, len(unprotected_tasks))
    if remove_count == 0:
        return new_solution, []

    to_remove = random.sample(unprotected_tasks, remove_count)

    removed_tasks = []
    removals_by_vessel = defaultdict(list)

    for vessel_code, idx, plan in to_remove:
        removals_by_vessel[vessel_code].append((idx, plan))

    for vessel_code, removals in removals_by_vessel.items():
        removals.sort(reverse=True)
        for idx, plan in removals:
            removed_task = new_solution[vessel_code].pop(idx)
            removed_tasks.append(removed_task['task_id'])

    # 将移除的任务添加到未分配列表
    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)

    return new_solution, removed_tasks

def destroy_by_vessel(solution, destroy_size, protection_threshold=3, vessels=None, 
                     tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                     optimizer=None, **kwargs):
    """移除特定船舶的所有任务"""
    if optimizer is None:
        raise ValueError("destroy_by_vessel 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    # 选择有任务的船舶，但要排除那些所有任务都受保护的船舶
    vessels_with_tasks = []
    for vessel_code, plans in new_solution.items():
        if vessel_code != 'unscheduled' and plans:
            # 检查该船舶是否有不受保护的任务
            unprotected_count = 0
            for plan in plans:
                if not is_task_protected_fn(optimizer, plan['task_id'], protection_threshold):
                    unprotected_count += 1

            if unprotected_count > 0:
                vessels_with_tasks.append((vessel_code, unprotected_count))

    if not vessels_with_tasks:
        return new_solution, []

    # 随机选择一艘船（优先选择不受保护任务较多的船舶）
    selected_vessel, _ = random.choice(vessels_with_tasks)
    removed_tasks = []

    # 只移除不受保护的任务
    plans_to_keep = []
    for plan in new_solution[selected_vessel]:
        if is_task_protected_fn(optimizer, plan['task_id'], protection_threshold):
            plans_to_keep.append(plan)
        else:
            removed_tasks.append(plan['task_id'])

    # 将移除的任务添加到未分配列表
    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)
    new_solution[selected_vessel] = plans_to_keep

    return new_solution, removed_tasks

def destroy_worst_tce_vessel(solution, destroy_size, protection_threshold=3, vessels=None,
                             tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                             optimizer=None, **kwargs):
    """移除单船TCE最低的船舶的所有任务（MAX_TCE专用破坏算子）

    计算每艘船的 TCE = (累计收入 - 累计变动成本) / 累计航次天数，
    选择TCE最低的那艘船，把其非保护任务全部拆下来。
    """
    if optimizer is None:
        raise ValueError("destroy_worst_tce_vessel 需要传入 optimizer=ALNSOptimizer(...)")

    new_solution = copy.deepcopy(solution)

    # 计算每艘有任务船舶的TCE
    vessel_tce_list = []
    vessel_map = {v.code: v for v in optimizer.vessels}

    for vessel_code, plans in new_solution.items():
        if vessel_code == 'unscheduled' or not plans:
            continue

        # 检查是否有可移除的（非保护）任务
        unprotected_count = sum(
            1 for p in plans
            if not is_task_protected_fn(optimizer, p['task_id'], protection_threshold)
        )
        if unprotected_count == 0:
            continue

        vessel = vessel_map.get(vessel_code)
        if not vessel:
            continue

        v_revenue = 0
        v_var_cost = 0
        v_voyage_days = 0

        for i, plan in enumerate(plans):
            v_revenue += plan.get('task_revenue', 0)
            v_var_cost += plan.get('variable_cost', 0)
            # 航次天数：当前航次结束 - 上一航次结束
            if i == 0:
                prev_end = max(0, vessel.eta if vessel.eta else 0)
            else:
                prev_end = plans[i - 1]['completion_time']
            v_voyage_days += calculate_vessel_costable_hours(
                vessel, prev_end, plan['completion_time']
            ) / 24

        v_tce = (v_revenue - v_var_cost) / v_voyage_days if v_voyage_days > 0 else 0
        vessel_tce_list.append((vessel_code, v_tce, unprotected_count))

    if not vessel_tce_list:
        return new_solution, []

    # 选择TCE最低的船舶
    vessel_tce_list.sort(key=lambda x: x[1])
    selected_vessel = vessel_tce_list[0][0]

    # 移除该船舶的非保护任务
    removed_tasks = []
    plans_to_keep = []
    for plan in new_solution[selected_vessel]:
        if is_task_protected_fn(optimizer, plan['task_id'], protection_threshold):
            plans_to_keep.append(plan)
        else:
            removed_tasks.append(plan['task_id'])

    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []
    new_solution['unscheduled'].extend(removed_tasks)
    new_solution[selected_vessel] = plans_to_keep

    return new_solution, removed_tasks


def destroy_unscheduled_only(solution, destroy_size, protection_threshold=3, vessels=None,
                            tasks=None, all_tasks=None, is_task_protected=None, filter_protected_tasks=None,
                            optimizer=None, **kwargs):
    """专门处理未分配任务的操作符，不移除已分配任务"""
    if optimizer is None:
        raise ValueError("destroy_unscheduled_only 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    # 不移除任何已分配任务，只是给repair一个机会重新处理未分配任务
    return new_solution, []

# =================== REPAIR 操作符 ===================

def repair_best_position(solution, tasks_to_repair, vessels=None, tasks=None, all_tasks=None,
                         ports=None, distances=None, scheduling_mode=None, draft_data=None,
                         vessel_codes=None, port_to_mark_mapping=None,
                         optimizer=None, **kwargs):
    """最佳位置修复：优先处理指定船舶任务，然后处理非指定船舶任务"""
    if optimizer is None:
        raise ValueError("repair_best_position 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []

    remaining_tasks = new_solution['unscheduled'].copy()
    original_unscheduled_count = len(remaining_tasks)
    successfully_inserted = 0
    failed_insertions = 0

    # 分离指定船舶和非指定船舶的任务
    assigned_tasks = []
    unassigned_tasks = []

    for task_id in remaining_tasks:
        task = optimizer.all_tasks[task_id]
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            assigned_tasks.append(task_id)
        else:
            unassigned_tasks.append(task_id)

    # 第一阶段：先处理指定船舶任务（强制分配）

    for task_id in assigned_tasks:
        task = optimizer.all_tasks[task_id]

        # 解析多个指定船舶
        assigned_vessel_names = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；',
                                                                                                      ',').replace(
            ';', ',').split(',')
        assigned_vessel_names = [name.strip() for name in assigned_vessel_names if name.strip()]

        # 找到任意一个指定的船舶
        assigned_vessel = None
        for vessel in optimizer.vessels:
            for assigned_name in assigned_vessel_names:
                if vessel.name == assigned_name or vessel.code == assigned_name:
                    assigned_vessel = vessel
                    break
            if assigned_vessel:
                break

        if assigned_vessel and optimizer._is_vessel_suitable(assigned_vessel, task):
            vessel_plans = new_solution.get(assigned_vessel.code, [])
            insertion_options = optimizer._find_insertion_options(assigned_vessel, task, vessel_plans)

            if insertion_options:
                # 选择最佳插入位置（成本最低）
                best_option = min(insertion_options, key=lambda x: x['cost'])

                # 验证插入
                test_solution = copy.deepcopy(new_solution)
                optimizer._insert_task_in_solution(test_solution, assigned_vessel.code, task, best_option)
                test_solution['unscheduled'].remove(task_id)

                is_valid, msg = optimizer._validate_complete_solution(test_solution)
                if is_valid:
                    new_solution = test_solution
                    successfully_inserted += 1
                    continue
                else:
                    # 验证失败
                    _set_task_global_failure(
                        task, optimizer,
                        _build_candidate_validation_check(msg, assigned_vessel.code, best_option.get('position'))
                    )
            else:
                # 无可行方案：统一主因判定
                _set_task_global_failure(task, optimizer)
        else:
            _set_task_failure(task, {
                'reason_code': 'other',
                'summary': '无法分配：指定船舶未找到；请检查指定船舶名称/编码是否存在于船舶清单',
                'evidence': {'detail': 'assigned_vessel_not_found'},
                'other_checks': [],
                'example_vessel': None
            })

        # 指定船舶分配失败
        failed_insertions += 1
        #new_solution['unscheduled'].remove(task_id)  # 从未分配列表移除，标记为失败

    # 第二阶段：处理非指定船舶任务（原有的全局最优逻辑）
    # 按任务类型优先级排序：marine > client > sporadic
    def task_priority(task_id):
        task = optimizer.all_tasks[task_id]
        base_priority = 0

        # 基础任务类型优先级
        if task.task_type == "marine":
            base_priority = 3
        elif task.task_type == "client":
            base_priority = 2
        elif task.task_type == "yuanhaijingcheng":
            base_priority = 2
        elif task.task_type == "product_oil":
            base_priority = 2
        elif task.task_type == "sporadic":
            base_priority = 1

        # 根据调度模式调整优先级
        if optimizer.scheduling_mode == SchedulingMode.MIN_VESSELS:
            # 优先分配给已使用的船舶，避免启动新船舶
            suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
            used_vessels = [v for v in suitable_vessels if v.code in new_solution and new_solution[v.code]]
            if used_vessels:
                base_priority += 1.0  # 提高已使用船舶的优先级

            # 优先分配给低优先级船舶（让高优先级船舶保持空闲）
            low_priority_vessels = [v for v in suitable_vessels if getattr(v, 'priority', 2) == 2]
            if low_priority_vessels:
                base_priority += 1.0

        elif optimizer.scheduling_mode == SchedulingMode.MAX_UTILIZATION:
            # 优先分配给未使用的船舶，鼓励使用更多船舶
            suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
            unused_vessels = [v for v in suitable_vessels if v.code not in new_solution or not new_solution[v.code]]
            if unused_vessels:
                base_priority += 1.0  # 提高未使用船舶的优先级

        elif optimizer.scheduling_mode == SchedulingMode.MAX_TCE:
            # MAX_TCE：优先处理高收入密度的任务（收入/预计航行时间）
            if hasattr(task, 'freight_rate') and task.freight_rate and task.volume:
                revenue = task.freight_rate * task.volume
                # 估算航次天数（使用距离和平均航速粗略估算）
                est_days = getattr(task, 'estimated_duration_days', 0)
                if est_days and est_days > 0:
                    base_priority += revenue / est_days / 100000
                else:
                    base_priority += revenue / 100000

        return base_priority

    unassigned_tasks.sort(key=task_priority, reverse=True)
    priority_feature_enabled = has_cargo_priority_feature(unassigned_tasks, optimizer.all_tasks)

    # MAX_TCE模式：用TCE贡献评价插入，而非最低成本
    use_tce_eval = (optimizer.scheduling_mode == SchedulingMode.MAX_TCE)

    def _evaluate_insertion_tce(vessel, option, vessel_plans, new_sol):
        """评估将任务插入后对该船TCE的贡献。返回负的TCE贡献（越小越好，与min框架一致）"""
        plan_data = option.get('plan_data', {})
        plan_revenue = plan_data.get('task_revenue', 0)
        plan_var_cost = plan_data.get('variable_cost', option.get('cost', 0))

        # 计算插入后该船的总航次天数增量
        # 插入到已有任务的船上：航次天数增量较小；插入到空船上：需要从ETA开始算
        completion_time = plan_data.get('completion_time', 0)
        if vessel_plans:
            # 插入后航次天数增量 ≈ 新任务完成时间与其前一个任务完成时间之差
            last_end = vessel_plans[-1]['completion_time']
            voyage_days_added = calculate_vessel_costable_hours(
                vessel, last_end, completion_time
            ) / 24
        else:
            # 空船：从ETA到任务完成的全部时间
            vessel_eta = max(0, vessel.eta if vessel.eta else 0)
            voyage_days_added = calculate_vessel_costable_hours(
                vessel, vessel_eta, completion_time
            ) / 24

        net_contribution = plan_revenue - plan_var_cost
        if voyage_days_added > 0:
            tce_contribution = net_contribution / voyage_days_added
        else:
            tce_contribution = net_contribution * 1000  # 无额外天数消耗，极好

        return -tce_contribution  # 取负值，因为后续用min选择

    # 处理非指定船舶任务（全局最优选择）
    while unassigned_tasks:
        if priority_feature_enabled:
            active_priority_groups = build_active_priority_groups(unassigned_tasks, optimizer.all_tasks)
            eligible_task_ids = get_priority_eligible_items(
                unassigned_tasks,
                task_lookup=optimizer.all_tasks,
                active_groups=active_priority_groups,
            )
            next_task_id = max(
                eligible_task_ids,
                key=lambda task_id: (
                    get_priority_dispatch_rank(optimizer.all_tasks[task_id], active_priority_groups),
                    task_priority(task_id),
                    str(task_id),
                )
            )
            task = optimizer.all_tasks[next_task_id]
            suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
            suitable_vessels = sort_vessels_by_mode(optimizer, suitable_vessels, new_solution)

            best_insertion = None
            best_score = float('inf')

            for vessel in suitable_vessels:
                vessel_plans = new_solution.get(vessel.code, [])
                insertion_options = optimizer._find_insertion_options(vessel, task, vessel_plans)

                for option in insertion_options:
                    if use_tce_eval:
                        score = _evaluate_insertion_tce(vessel, option, vessel_plans, new_solution)
                    else:
                        score = option['cost']
                    if score < best_score:
                        best_score = score
                        best_insertion = (vessel.code, option)

            if best_insertion:
                vessel_code, option = best_insertion

                test_solution = copy.deepcopy(new_solution)
                optimizer._insert_task_in_solution(test_solution, vessel_code, task, option)
                test_solution['unscheduled'].remove(next_task_id)

                is_valid, msg = optimizer._validate_complete_solution(test_solution)
                if is_valid:
                    new_solution = test_solution
                    unassigned_tasks.remove(next_task_id)
                    successfully_inserted += 1
                else:
                    _set_task_global_failure(
                        task, optimizer,
                        _build_candidate_validation_check(msg, vessel_code, option.get('position'))
                    )
                    unassigned_tasks.remove(next_task_id)
                    failed_insertions += 1
            else:
                if not getattr(task, 'failure_info', None):
                    _set_task_global_failure(task, optimizer)
                unassigned_tasks.remove(next_task_id)
                failed_insertions += 1
            continue

        best_insertion = None
        best_score = float('inf')
        best_task = None

        # 对所有未调度任务，找全局最佳插入
        for task_id in unassigned_tasks:
            task = optimizer.all_tasks[task_id]
            suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]

            # 使用修改后的船舶排序逻辑
            suitable_vessels = sort_vessels_by_mode(optimizer, suitable_vessels, new_solution)

            for vessel in suitable_vessels:
                vessel_plans = new_solution.get(vessel.code, [])
                insertion_options = optimizer._find_insertion_options(vessel, task, vessel_plans)

                for option in insertion_options:
                    if use_tce_eval:
                        score = _evaluate_insertion_tce(vessel, option, vessel_plans, new_solution)
                    else:
                        score = option['cost']
                    if score < best_score:
                        best_score = score
                        best_insertion = (vessel.code, option)
                        best_task = task_id

        # 执行最佳插入并验证
        if best_insertion and best_task:
            vessel_code, option = best_insertion
            task = optimizer.all_tasks[best_task]

            test_solution = copy.deepcopy(new_solution)
            optimizer._insert_task_in_solution(test_solution, vessel_code, task, option)
            test_solution['unscheduled'].remove(best_task)

            is_valid, msg = optimizer._validate_complete_solution(test_solution)
            if is_valid:
                new_solution = test_solution
                unassigned_tasks.remove(best_task)
                successfully_inserted += 1
            else:
                # 验证失败
                _set_task_global_failure(
                    task, optimizer,
                    _build_candidate_validation_check(msg, vessel_code, option.get('position'))
                )
                unassigned_tasks.remove(best_task)
                failed_insertions += 1
        else:
            # 找不到可行方案，为剩余任务设置失败原因
            for task_id in unassigned_tasks:
                task = optimizer.all_tasks[task_id]
                if not getattr(task, 'failure_info', None):
                    # 检查是否有合适船舶
                    suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
                    if not suitable_vessels:
                        _set_task_global_failure(task, optimizer)
                    else:
                        _set_task_global_failure(task, optimizer)
            break  # 无法插入剩余任务

    final_unscheduled_count = len(new_solution.get('unscheduled', []))


    return new_solution

def repair_regret(solution, tasks_to_repair, vessels=None, tasks=None, all_tasks=None,
                 ports=None, distances=None, scheduling_mode=None, draft_data=None,
                 vessel_codes=None, port_to_mark_mapping=None,
                 optimizer=None, **kwargs):
    """遗憾修复：优先处理指定船舶任务，然后用遗憾算法处理非指定船舶任务"""
    if optimizer is None:
        raise ValueError("repair_regret 需要传入 optimizer=ALNSOptimizer(...) 以保证与原算法完全一致")

    new_solution = copy.deepcopy(solution)

    if 'unscheduled' not in new_solution:
        new_solution['unscheduled'] = []

    remaining_tasks = new_solution['unscheduled'].copy()
    original_unscheduled_count = len(remaining_tasks)
    successfully_inserted = 0
    failed_insertions = 0

    # 分离指定船舶和非指定船舶的任务
    assigned_tasks = []
    unassigned_tasks = []

    for task_id in remaining_tasks:
        task = optimizer.all_tasks[task_id]
        if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
            assigned_tasks.append(task_id)
        else:
            unassigned_tasks.append(task_id)

    # 第一阶段：先强制处理指定船舶任务
    for task_id in assigned_tasks:
        task = optimizer.all_tasks[task_id]

        # 解析多个指定船舶
        assigned_vessel_names = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；',
                                                                                                      ',').replace(
            ';', ',').split(',')
        assigned_vessel_names = [name.strip() for name in assigned_vessel_names if name.strip()]

        # 找到任意一个指定的船舶
        assigned_vessel = None
        for vessel in optimizer.vessels:
            for assigned_name in assigned_vessel_names:
                if vessel.name == assigned_name or vessel.code == assigned_name:
                    assigned_vessel = vessel
                    break
            if assigned_vessel:
                break

        if assigned_vessel and optimizer._is_vessel_suitable(assigned_vessel, task):
            vessel_plans = new_solution.get(assigned_vessel.code, [])
            insertion_options = optimizer._find_insertion_options(assigned_vessel, task, vessel_plans)

            if insertion_options:
                best_option = min(insertion_options, key=lambda x: x['cost'])

                test_solution = copy.deepcopy(new_solution)
                optimizer._insert_task_in_solution(test_solution, assigned_vessel.code, task, best_option)
                test_solution['unscheduled'].remove(task_id)

                is_valid, msg = optimizer._validate_complete_solution(test_solution)
                if is_valid:
                    new_solution = test_solution
                    successfully_inserted += 1
                    continue
                else:
                    # 验证失败
                    _set_task_global_failure(
                        task, optimizer,
                        _build_candidate_validation_check(msg, assigned_vessel.code, best_option.get('position'))
                    )
            else:
                _set_task_global_failure(task, optimizer)
        else:
            _set_task_failure(task, {
                'reason_code': 'other',
                'summary': '无法分配：指定船舶未找到；请检查指定船舶名称/编码是否存在于船舶清单',
                'evidence': {'detail': 'assigned_vessel_not_found'},
                'other_checks': [],
                'example_vessel': None
            })

        failed_insertions += 1
        #new_solution['unscheduled'].remove(task_id)

    # MAX_TCE模式：用TCE贡献评价插入
    use_tce_eval_regret = (optimizer.scheduling_mode == SchedulingMode.MAX_TCE)
    priority_feature_enabled = has_cargo_priority_feature(unassigned_tasks, optimizer.all_tasks)

    def _eval_tce_for_regret(vessel, option, vessel_plans):
        """评估插入后的TCE贡献分数（越小越好）"""
        plan_data = option.get('plan_data', {})
        plan_revenue = plan_data.get('task_revenue', 0)
        plan_var_cost = plan_data.get('variable_cost', option.get('cost', 0))
        completion_time = plan_data.get('completion_time', 0)
        if vessel_plans:
            last_end = vessel_plans[-1]['completion_time']
            voyage_days_added = calculate_vessel_costable_hours(
                vessel, last_end, completion_time
            ) / 24
        else:
            vessel_eta = max(0, vessel.eta if vessel.eta else 0)
            voyage_days_added = calculate_vessel_costable_hours(
                vessel, vessel_eta, completion_time
            ) / 24
        net_contribution = plan_revenue - plan_var_cost
        if voyage_days_added > 0:
            return -(net_contribution / voyage_days_added)
        else:
            return -(net_contribution * 1000)

    # 第二阶段：处理非指定船舶任务（原有遗憾逻辑）
    while unassigned_tasks:
        best_task = None
        best_insertion = None
        highest_regret = -1
        active_priority_groups = None
        priority_bucket = unassigned_tasks

        if priority_feature_enabled:
            active_priority_groups = build_active_priority_groups(unassigned_tasks, optimizer.all_tasks)
            eligible_task_ids = get_priority_eligible_items(
                unassigned_tasks,
                task_lookup=optimizer.all_tasks,
                active_groups=active_priority_groups,
            )
            best_dispatch_rank = max(
                get_priority_dispatch_rank(optimizer.all_tasks[task_id], active_priority_groups)
                for task_id in eligible_task_ids
            )
            priority_bucket = [
                task_id
                for task_id in eligible_task_ids
                if get_priority_dispatch_rank(optimizer.all_tasks[task_id], active_priority_groups) == best_dispatch_rank
            ]

        # 计算每个任务的遗憾值
        for task_id in priority_bucket:
            task = optimizer.all_tasks[task_id]
            suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]

            # 根据调度模式排序船舶
            suitable_vessels = sort_vessels_by_mode(optimizer, suitable_vessels, new_solution)

            insertion_scores = []
            vessel_options = []

            for vessel in suitable_vessels:
                vessel_plans = new_solution.get(vessel.code, [])
                options = optimizer._find_insertion_options(vessel, task, vessel_plans)

                for option in options:
                    if use_tce_eval_regret:
                        score = _eval_tce_for_regret(vessel, option, vessel_plans)
                    else:
                        score = option['cost']
                    insertion_scores.append(score)
                    vessel_options.append((vessel.code, option))

            if len(insertion_scores) >= 2:
                # 遗憾值 = 第二好 - 最好
                sorted_scores = sorted(insertion_scores)
                regret = sorted_scores[1] - sorted_scores[0]

                # 任务类型加权：marine > client > sporadic
                task_weight = 1.0
                if task.task_type == "marine":
                    task_weight = 3.0  # 提高海洋油任务的遗憾权重
                elif task.task_type == "client":
                    task_weight = 2.0  # 提高大客户任务的遗憾权重
                elif task.task_type == "yuanhaijingcheng":
                    task_weight = 2.0
                elif task.task_type == "product_oil":
                    task_weight = 2.0
                # sporadic任务保持原始遗憾值（较低优先级）

                # 如果有低优先级船舶可用，进一步提高任务的遗憾权重
                if optimizer.scheduling_mode == SchedulingMode.MIN_VESSELS:
                    low_priority_vessels = [v for v in suitable_vessels if getattr(v, 'priority', 2) == 2]
                    if low_priority_vessels:
                        task_weight *= 1.5

                weighted_regret = regret * task_weight

                if weighted_regret > highest_regret:
                    highest_regret = weighted_regret
                    best_task = task_id
                    # 找到最优的插入选项
                    min_score = sorted_scores[0]
                    for idx, (vessel_code, option) in enumerate(vessel_options):
                        if insertion_scores[idx] == min_score:
                            best_insertion = (vessel_code, option)
                            break

            elif len(insertion_scores) == 1:
                # 只有一个选择，遗憾值很高
                base_regret = 1000
                # 任务类型加权
                task_weight = 1.0
                if task.task_type == "marine":
                    task_weight = 3.0
                elif task.task_type == "client":
                    task_weight = 2.0
                elif task.task_type == "yuanhaijingcheng":
                    task_weight = 2.0
                elif task.task_type == "product_oil":
                    task_weight = 2.0

                if optimizer.scheduling_mode == SchedulingMode.MIN_VESSELS:
                    low_priority_vessels = [v for v in suitable_vessels if getattr(v, 'priority', 2) == 2]
                    if low_priority_vessels:
                        task_weight *= 1.5

                weighted_regret = base_regret * task_weight

                if weighted_regret > highest_regret:
                    highest_regret = weighted_regret
                    best_task = task_id
                    best_insertion = vessel_options[0]

        # 执行最佳插入并验证
        if best_insertion and best_task:
            vessel_code, option = best_insertion
            task = optimizer.all_tasks[best_task]

            test_solution = copy.deepcopy(new_solution)
            optimizer._insert_task_in_solution(test_solution, vessel_code, task, option)
            test_solution['unscheduled'].remove(best_task)

            is_valid, msg = optimizer._validate_complete_solution(test_solution)
            if is_valid:
                new_solution = test_solution
                unassigned_tasks.remove(best_task)
                successfully_inserted += 1
            else:
                # 验证失败
                _set_task_global_failure(
                    task, optimizer,
                    _build_candidate_validation_check(msg, vessel_code, option.get('position'))
                )
                unassigned_tasks.remove(best_task)
                failed_insertions += 1
        else:
            # 找不到可行方案，为剩余任务设置失败原因
            for task_id in priority_bucket:
                task = optimizer.all_tasks[task_id]
                if not getattr(task, 'failure_info', None):
                    # 检查是否有合适船舶
                    suitable_vessels = [v for v in optimizer.vessels if optimizer._is_vessel_suitable(v, task)]
                    if not suitable_vessels:
                        _set_task_global_failure(task, optimizer)
                    else:
                        _set_task_global_failure(task, optimizer)
                # 必须出队，否则当任务已带 failure_info 时会在下一轮无限重复
                if task_id in unassigned_tasks:
                    unassigned_tasks.remove(task_id)
                    failed_insertions += 1
            if not priority_feature_enabled:
                break

    final_unscheduled_count = len(new_solution.get('unscheduled', []))


    return new_solution


# =================== EJECTION CHAIN 修复算子 ===================

def _try_ejection_chain(optimizer, solution, target_task, max_depth,
                        current_depth=0, visited_task_ids=None):
    """为 target_task 在 solution 中寻找可行插入位置，必要时驱逐非 marine 任务腾出空间。

    算法（递归）：
      1. 对每条适合的船舶，先尝试直接插入（无需驱逐）。
      2. 若直接插入失败且未达到链深度上限，遍历该船上的每个非 marine 任务 A：
         a. 临时移除 A，若此时 target_task 可以插入：
            - 插入 target_task
            - 递归尝试为 A 找新位置（深度 +1）
            - 若 A 能找到位置：返回完整可行解
            - 若 A 找不到位置（留在漏排）：仍然返回该解（marine 优先级高于非 marine）
      3. 若所有方案均失败，返回 None。

    参数：
        optimizer        : ALNSOptimizer 实例
        solution         : 当前解（dict）
        target_task      : 需要被插入的任务对象
        max_depth        : 驱逐链最大深度（建议 2~3）
        current_depth    : 当前递归深度（外部调用时保持默认 0）
        visited_task_ids : 已在当前链中的任务 ID 集合（防止循环驱逐）

    返回：修改后的 solution（target_task 已排入），或 None（本次失败）。
    """
    if visited_task_ids is None:
        visited_task_ids = set()
    visited_task_ids = visited_task_ids | {target_task.id}  # 不可变复制，防止递归污染

    suitable_vessels = [v for v in optimizer.vessels
                        if optimizer._is_vessel_suitable(v, target_task)]

    for vessel in suitable_vessels:
        vessel_plans = solution.get(vessel.code, [])

        # ── 阶段 A：直接插入（无需驱逐）──
        options = optimizer._find_insertion_options(vessel, target_task, vessel_plans)
        if options:
            best = min(options, key=lambda x: x['cost'])
            new_sol = copy.deepcopy(solution)
            optimizer._insert_task_in_solution(new_sol, vessel.code, target_task, best)
            if target_task.id in new_sol['unscheduled']:
                new_sol['unscheduled'].remove(target_task.id)
            is_valid, _ = optimizer._validate_complete_solution(new_sol)
            if is_valid:
                return new_sol

        # ── 阶段 B：尝试驱逐非 marine 任务腾出空间 ──
        if current_depth >= max_depth:
            continue

        for plan in vessel_plans:
            candidate_id = plan['task_id']

            # 跳过：已在驱逐链中（防循环）、marine 任务、预锁定航次
            if candidate_id in visited_task_ids:
                continue
            candidate_task = optimizer.all_tasks.get(candidate_id)
            if candidate_task is None:
                continue
            if candidate_task.task_type == 'marine':
                continue  # 不驱逐 marine
            if getattr(candidate_task, 'is_prelocked', False):
                continue  # 不驱逐货源拆分锁定的航次

            # 临时移除 candidate，看 target_task 能否插入
            temp_sol = copy.deepcopy(solution)
            temp_sol[vessel.code] = [
                p for p in temp_sol[vessel.code] if p['task_id'] != candidate_id
            ]
            if candidate_id not in temp_sol['unscheduled']:
                temp_sol['unscheduled'].append(candidate_id)

            temp_options = optimizer._find_insertion_options(
                vessel, target_task, temp_sol[vessel.code]
            )
            if not temp_options:
                continue  # 即使移走 candidate，target_task 仍然排不进去

            # 插入 target_task
            best = min(temp_options, key=lambda x: x['cost'])
            optimizer._insert_task_in_solution(temp_sol, vessel.code, target_task, best)
            if target_task.id in temp_sol['unscheduled']:
                temp_sol['unscheduled'].remove(target_task.id)

            # 递归为被驱逐的 candidate 寻找新位置
            new_visited = visited_task_ids | {candidate_id}
            result = _try_ejection_chain(
                optimizer, temp_sol, candidate_task,
                max_depth, current_depth + 1, new_visited
            )

            if result is not None:
                # candidate 找到了新位置，整条链完整
                is_valid, _ = optimizer._validate_complete_solution(result)
                if is_valid:
                    return result

            # candidate 找不到新位置，让它留在漏排列表也可以接受：
            # marine（target_task）优先级高于非 marine（candidate），
            # 用字典序目标衡量 (marine_unsched-1, other_unsched+1, cost) 仍然更优。
            is_valid, _ = optimizer._validate_complete_solution(temp_sol)
            if is_valid:
                return temp_sol

    return None  # 所有路径均失败


def repair_with_ejection_chain(solution, tasks_to_repair, optimizer=None,
                               max_chain_depth=2, **kwargs):
    """Ejection chain 修复算子。

    工作流程：
      Phase 1 — 调用标准贪心修复（repair_best_position）处理所有待排任务；
      Phase 2 — 对 Phase 1 后仍漏排的 marine 任务，逐一执行 ejection chain，
                允许驱逐非 marine 任务为 marine 腾出位置。

    参数：
        solution        : 破坏后的解
        tasks_to_repair : 待修复的任务 ID 列表（当前未使用，以 unscheduled key 为准）
        optimizer       : ALNSOptimizer 实例（必须传入）
        max_chain_depth : ejection chain 最大递归深度（默认 2，建议不超过 3）
    """
    if optimizer is None:
        raise ValueError("repair_with_ejection_chain 需要传入 optimizer=ALNSOptimizer(...)")

    # Phase 1：复用现有贪心修复，尽量先排上所有任务
    new_solution = repair_best_position(solution, tasks_to_repair, optimizer=optimizer)

    # Phase 2：对仍漏排的 marine 任务执行 ejection chain
    marine_unscheduled = [
        tid for tid in new_solution.get('unscheduled', [])
        if (optimizer.all_tasks.get(tid) is not None
            and optimizer.all_tasks[tid].task_type == 'marine')
    ]

    if not marine_unscheduled:
        return new_solution  # 没有 marine 漏排，直接返回

    ejected_count = 0
    for marine_id in marine_unscheduled:
        marine_task = optimizer.all_tasks[marine_id]
        result = _try_ejection_chain(
            optimizer, new_solution, marine_task, max_chain_depth
        )
        if result is not None:
            new_solution = result
            ejected_count += 1

    if ejected_count > 0:
        remaining_marine = [
            tid for tid in new_solution.get('unscheduled', [])
            if (optimizer.all_tasks.get(tid) is not None
                and optimizer.all_tasks[tid].task_type == 'marine')
        ]
        print(f"  [ejection chain] 成功为 {ejected_count}/{len(marine_unscheduled)} 个 marine 任务找到位置"
              f"（仍漏排 {len(remaining_marine)} 个）")

    return new_solution


def sort_vessels_by_mode(optimizer, vessels, current_solution):
    # 根据调度模式对船舶进行排序
    if optimizer.scheduling_mode == SchedulingMode.MIN_VESSELS:
        # 优先考虑已有任务的船舶，然后考虑优先级高的船舶
        def sort_key(v):
            has_tasks = 1 if current_solution.get(v.code) else 0
            task_count = len(current_solution.get(v.code, []))
            priority_bonus = (3 - getattr(v, 'priority', 2))  # 优先级1得2分，优先级2得1分
            return (has_tasks, -task_count, -priority_bonus, v.code)

        return sorted(vessels, key=sort_key, reverse=True)

    elif optimizer.scheduling_mode == SchedulingMode.MAX_UTILIZATION:
        # 优先考虑空闲的船舶
        return sorted(
            vessels,
            key=lambda v: (
                1 if current_solution.get(v.code) else 0,
                len(current_solution.get(v.code, [])),
                v.code
            )
        )

    elif optimizer.scheduling_mode == SchedulingMode.MAX_TCE:
        # MAX_TCE：优先往已有任务的船上插入，减少使用船舶数以降低总航次天数分母
        def sort_key(v):
            has_tasks = 1 if current_solution.get(v.code) else 0
            task_count = len(current_solution.get(v.code, []))
            return (has_tasks, task_count)

        return sorted(vessels, key=sort_key, reverse=True)

    else:
        return vessels


# 内部别名：允许 destroy/repair 在不改动算法代码的情况下复用”同名”语义
is_task_protected_fn = is_task_protected
filter_protected_tasks_fn = filter_protected_tasks


def get_destroy_operators(optimizer):
    """返回与 `ALNSOptimizer` 完全一致的 destroy 算子列表（方法引用）"""
    return [
        optimizer._destroy_random,
        optimizer._destroy_worst_cost,
        optimizer._destroy_related_routes,
        optimizer._destroy_time_window,
        optimizer._destroy_by_vessel,
        optimizer._destroy_unscheduled_only,
    ]


def get_repair_operators(optimizer):
    """返回与 `ALNSOptimizer` 完全一致的 repair 算子列表（方法引用）"""
    return [
        optimizer._repair_best_position,
        optimizer._repair_regret,
    ]

