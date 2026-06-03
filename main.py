# -*- coding: utf-8 -*-

"""
程序入口
整合初始解生成和ALNS优化，提供完整的调度优化流程
"""

import sys
import os
import copy
import re
import random
from datetime import datetime
from config import PLOT_CONFIG, SchedulingMode

# 固定随机种子，保证每次运行迭代的结果一致
RANDOM_SEED = 42
random.seed(RANDOM_SEED)

# 如果使用了numpy，也需要设置numpy的随机种子
try:
    import numpy as np
    np.random.seed(RANDOM_SEED)
except ImportError:
    pass

# 兼容"从任意工作目录启动"的场景：确保 `code/` 自身在 sys.path 中
_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
if _CODE_DIR not in sys.path:
    sys.path.insert(0, _CODE_DIR)

from config import SchedulingMode
from data_loader import (
    get_available_vessel_codes, load_vessels_from_excel,
    load_marine_orders_from_excel, load_client_orders_from_excel,
    load_yuanhaijingcheng_orders_from_excel, load_product_oil_orders_from_excel,
    load_ports_from_excel,
    load_distances_from_excel, load_freight_rates_from_excel,
    load_vessel_draft_table, load_historical_tce_from_excel,
    convert_orders_to_tasks, load_and_set_vessel_dynamic_info,
    set_use_preset_defaults, get_default_value_records
)
from utils import (
    create_port_to_landmark_mapping,
    create_port_to_vessel_tracker_mapping,
    create_port_to_navigation_mark_mapping,
)
from initial_builder import smart_vessel_assignment_improved
from evaluator import validate_schedule_consistency, calculate_fleet_tce
from output_manager import (
    calculate_kpis, print_schedule_summary, create_gantt_chart,
    export_schedule_to_excel, print_unscheduled_orders_by_type,
    create_route_map
)
from speed_optimizer import SpeedOptimizer
from alns.algorithm import ALNSOptimizer
from alns.algorithm2 import AlgorithmJointSpeed
import matplotlib.pyplot as plt

def _get_timestamped_output_dir(base_dir_name="output", ts=None):
    """在项目根目录下创建 output/<时间戳>/ 目录，并返回其绝对路径"""
    code_dir = os.path.dirname(os.path.abspath(__file__))
    proj_dir = os.path.abspath(os.path.join(code_dir, os.pardir))
    if ts is None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(proj_dir, base_dir_name, ts)
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


PROBLEM_ORDER = ("crude", "product_oil")
PROBLEM_DISPLAY_NAMES = {
    "crude": "原油",
    "product_oil": "成品油",
}
PROBLEM_OUTPUT_DIR_NAMES = {
    "crude": "三种原油",
    "product_oil": "成品油",
}


def _normalize_selected_problem_keys(selected_problem_keys=None):
    """标准化选择的子问题列表，默认返回全部子问题。"""
    if selected_problem_keys is None:
        return list(PROBLEM_ORDER)

    if isinstance(selected_problem_keys, str):
        raw_items = [item.strip() for item in re.split(r'[\s,，/\\]+', selected_problem_keys) if item.strip()]
    else:
        raw_items = [str(item).strip() for item in selected_problem_keys if str(item).strip()]

    normalized = []
    for key in PROBLEM_ORDER:
        if key in raw_items and key not in normalized:
            normalized.append(key)

    if not normalized:
        raise ValueError("至少选择一个匹配类型：'crude' 或 'product_oil'")

    return normalized


def _prompt_problem_switches():
    """终端输入两个0/1开关，控制原油与成品油匹配是否启用。"""
    while True:
        user_input = input(
            "\n请输入两个0/1开关（原油 成品油），例如: 1 0 / 0 1 / 1 1 : "
        ).strip()

        if not user_input:
            print("输入不能为空，请重新输入。")
            continue

        parts = [part for part in re.split(r'[\s,，/\\]+', user_input) if part]
        if len(parts) == 1 and re.fullmatch(r'[01]{2}', parts[0]):
            parts = list(parts[0])

        if len(parts) != 2 or any(part not in ('0', '1') for part in parts):
            print("输入格式错误，请按示例输入，例如: 1 0")
            continue

        crude_flag, product_flag = int(parts[0]), int(parts[1])
        if crude_flag == 0 and product_flag == 0:
            print("至少要启用一种匹配类型，不能同时为0。")
            continue

        selected_problem_keys = []
        if crude_flag == 1:
            selected_problem_keys.append('crude')
        if product_flag == 1:
            selected_problem_keys.append('product_oil')
        return selected_problem_keys


def _prompt_problem_selection():
    """兼容旧调用名。"""
    return _prompt_problem_switches()


def _capture_random_state():
    state = {'python_random': random.getstate()}
    if 'np' in globals():
        state['numpy_random'] = np.random.get_state()
    return state


def _restore_random_state(state):
    if not isinstance(state, dict):
        return
    python_state = state.get('python_random')
    if python_state is not None:
        random.setstate(python_state)
    numpy_state = state.get('numpy_random')
    if numpy_state is not None and 'np' in globals():
        np.random.set_state(numpy_state)


def _sync_vessels_with_schedule(vessels, schedule):
    """将 schedule 同步回 vessel 对象，便于 KPI/导出统一使用。"""
    for vessel in vessels:
        plans = copy.deepcopy(schedule.get(vessel.code, []))
        plans.sort(key=lambda x: (x.get('departure_time', 0), x.get('task_id', '')))
        vessel.schedule = plans
        vessel.is_used = bool(plans)
    return vessels


def _combine_speed_optimization_summaries(problem_summaries):
    valid_summaries = {
        key: summary for key, summary in (problem_summaries or {}).items()
        if isinstance(summary, dict)
    }
    if not valid_summaries:
        return None

    combined = {
        'total_segments': 0,
        'optimized_segments': 0,
        'fuel_cost_savings': 0,
        'total_fuel_savings': 0,
        'speed_up_count': 0,
        'slow_down_count': 0,
        'avg_speed_change': 0,
        'subproblem_summaries': copy.deepcopy(valid_summaries),
    }

    weighted_speed_change = 0.0
    weighted_segment_count = 0
    for summary in valid_summaries.values():
        combined['total_segments'] += summary.get('total_segments', 0)
        combined['optimized_segments'] += summary.get('optimized_segments', 0)
        combined['fuel_cost_savings'] += summary.get('fuel_cost_savings', 0)
        combined['total_fuel_savings'] += summary.get('total_fuel_savings', 0)
        combined['speed_up_count'] += summary.get('speed_up_count', 0)
        combined['slow_down_count'] += summary.get('slow_down_count', 0)

        optimized_segments = summary.get('optimized_segments', 0)
        weighted_speed_change += summary.get('avg_speed_change', 0) * optimized_segments
        weighted_segment_count += optimized_segments

    if weighted_segment_count > 0:
        combined['avg_speed_change'] = weighted_speed_change / weighted_segment_count

    return combined


def _load_problem_context(excel_file_path):
    import pandas as pd

    crude_dynamic_sheet = 'Sheet5 船舶动态信息表'
    product_dynamic_sheet = 'sheet11 成品油船信息'
    product_order_sheet = 'sheet12 成品油订单'
    sheet_names = set(pd.ExcelFile(excel_file_path).sheet_names)

    crude_vessel_codes = get_available_vessel_codes(excel_file_path, sheet_name=crude_dynamic_sheet)
    product_vessel_codes = (
        get_available_vessel_codes(excel_file_path, sheet_name=product_dynamic_sheet)
        if product_dynamic_sheet in sheet_names else []
    )
    available_vessel_codes = sorted(set(crude_vessel_codes) | set(product_vessel_codes))

    vessel_catalog = load_vessels_from_excel(excel_file_path, available_codes=available_vessel_codes)
    loaded_vessel_codes = {v.code for v in vessel_catalog}
    crude_vessel_codes = [code for code in crude_vessel_codes if code in loaded_vessel_codes]
    product_vessel_codes = [code for code in product_vessel_codes if code in loaded_vessel_codes]

    vessel_codes = [vessel.code for vessel in vessel_catalog]
    vessel_info = {
        vessel.code: {
            'dwt': vessel.dwt,
            'max_draft': vessel.max_draft,
            'type': vessel.type,
        }
        for vessel in vessel_catalog
    }

    ports = load_ports_from_excel(excel_file_path, vessel_codes, vessel_info)
    freight_rates = load_freight_rates_from_excel(excel_file_path)
    port_to_landmark = create_port_to_landmark_mapping(ports)

    marine_orders, reference_date = load_marine_orders_from_excel(
        excel_file_path, crude_vessel_codes, vessel_info, ports, freight_rates, port_to_landmark
    )
    client_orders = load_client_orders_from_excel(
        excel_file_path, crude_vessel_codes, vessel_info, ports, freight_rates, port_to_landmark,
        reference_date=reference_date
    )
    yuanhaijingcheng_orders = load_yuanhaijingcheng_orders_from_excel(
        excel_file_path, crude_vessel_codes, vessel_info, ports, freight_rates, port_to_landmark,
        reference_date=reference_date
    )
    if product_order_sheet in sheet_names:
        product_oil_orders = load_product_oil_orders_from_excel(
            excel_file_path, product_vessel_codes, vessel_info, ports, freight_rates, port_to_landmark,
            sheet_name=product_order_sheet, reference_date=reference_date
        )
    else:
        product_oil_orders = []

    distances = load_distances_from_excel(excel_file_path)
    draft_data = load_vessel_draft_table(excel_file_path)
    historical_tce_data = load_historical_tce_from_excel(excel_file_path)

    vessel_lookup = {v.code: v for v in vessel_catalog}

    return {
        'excel_file_path': excel_file_path,
        'reference_date': reference_date,
        'ports': ports,
        'distances': distances,
        'draft_data': draft_data,
        'historical_tce_data': historical_tce_data,
        'vessel_lookup': vessel_lookup,
        'problems': {
            'crude': {
                'display_name': PROBLEM_DISPLAY_NAMES['crude'],
                'vessel_codes': crude_vessel_codes,
                'orders': marine_orders + client_orders + yuanhaijingcheng_orders,
                'dynamic_sheet': crude_dynamic_sheet,
            },
            'product_oil': {
                'display_name': PROBLEM_DISPLAY_NAMES['product_oil'],
                'vessel_codes': product_vessel_codes,
                'orders': product_oil_orders,
                'dynamic_sheet': product_dynamic_sheet,
            },
        }
    }


def _build_problem_runtime(problem_context, problem_key):
    problem = problem_context['problems'][problem_key]
    vessel_lookup = problem_context['vessel_lookup']
    vessels = [
        copy.deepcopy(vessel_lookup[code])
        for code in problem['vessel_codes']
        if code in vessel_lookup
    ]
    load_and_set_vessel_dynamic_info(
        vessels,
        problem_context['excel_file_path'],
        reference_date=problem_context['reference_date'],
        ports=problem_context['ports'],
        sheet_name=problem['dynamic_sheet']
    )
    for vessel in vessels:
        vessel.source_code = getattr(vessel, 'source_code', vessel.code)
        vessel.report_code = getattr(vessel, 'report_code', vessel.code)
        vessel.problem_key = problem_key
    vessels.sort(key=lambda vessel: vessel.code)
    tasks = convert_orders_to_tasks(problem['orders'])
    return vessels, tasks


def _sanitize_voyage_tag(voyage_no):
    if voyage_no is None:
        return ''
    text = str(voyage_no).strip()
    if not text:
        return ''
    return ''.join(ch for ch in text if ch.isalnum())


def _build_unique_internal_vessel_code(problem_key, vessel, seen_vessel_codes):
    base_code = getattr(vessel, 'source_code', vessel.code)
    voyage_tag = _sanitize_voyage_tag(getattr(vessel, 'voyage_no', ''))
    suffix_parts = [problem_key]
    if voyage_tag:
        suffix_parts.append(voyage_tag)
    candidate = f"{base_code}__{'_'.join(suffix_parts)}"
    counter = 2
    while candidate in seen_vessel_codes:
        candidate = f"{base_code}__{'_'.join(suffix_parts)}_{counter}"
        counter += 1
    return candidate


def _solve_initial_problem(problem_context, problem_key, scheduling_mode):
    problem = problem_context['problems'][problem_key]
    vessels, tasks = _build_problem_runtime(problem_context, problem_key)

    print(f"\n=== {problem['display_name']}子问题：初始排程 ===")

    split_report_part = []

    if vessels:
        schedule, scheduled_tasks, unscheduled_tasks = smart_vessel_assignment_improved(
            vessels, tasks, problem_context['ports'], problem_context['distances'],
            scheduling_mode, problem_context['draft_data']
        )
    else:
        schedule = {}
        scheduled_tasks = []
        unscheduled_tasks = tasks

    for vessel in vessels:
        schedule.setdefault(vessel.code, [])
    _sync_vessels_with_schedule(vessels, schedule)

    kpis = calculate_kpis(
        schedule, vessels, scheduled_tasks, unscheduled_tasks,
        problem_context['ports'], problem_context['distances'], scheduling_mode
    )

    return {
        'problem_key': problem_key,
        'display_name': problem['display_name'],
        'schedule': schedule,
        'kpis': kpis,
        'vessels': vessels,
        'scheduled_tasks': scheduled_tasks,
        'unscheduled_tasks': unscheduled_tasks,
        'split_report': split_report_part,
        'random_state': _capture_random_state(),
    }


def _solve_initial_subproblems(problem_context, scheduling_mode, selected_problem_keys=None):
    keys = _normalize_selected_problem_keys(selected_problem_keys)
    return {
        problem_key: _solve_initial_problem(problem_context, problem_key, scheduling_mode)
        for problem_key in keys
    }


def _merge_problem_schedule_results(problem_results, schedule_key, scheduled_key, unscheduled_key,
                                    selected_problem_keys=None):
    merged_schedule = {}
    merged_vessels = []
    merged_scheduled_tasks = []
    merged_unscheduled_tasks = []
    seen_vessel_codes = set()

    keys = _normalize_selected_problem_keys(selected_problem_keys)
    for problem_key in keys:
        result = problem_results.get(problem_key)
        if not result:
            continue

        schedule_part = copy.deepcopy(result.get(schedule_key, {}))
        vessels_part = copy.deepcopy(result.get('vessels', []))

        for vessel in vessels_part:
            original_code = vessel.code
            vessel.source_code = getattr(vessel, 'source_code', original_code)
            vessel.report_code = getattr(vessel, 'report_code', original_code)

            if original_code in seen_vessel_codes:
                unique_code = _build_unique_internal_vessel_code(problem_key, vessel, seen_vessel_codes)
                plans = schedule_part.pop(original_code, [])
                vessel.code = unique_code
                schedule_part[unique_code] = plans

                voyage_tag = _sanitize_voyage_tag(getattr(vessel, 'voyage_no', ''))
                if voyage_tag:
                    vessel.report_code = f"{vessel.source_code}({voyage_tag})"
                else:
                    vessel.report_code = f"{vessel.source_code}({PROBLEM_DISPLAY_NAMES.get(problem_key, problem_key)})"

            seen_vessel_codes.add(vessel.code)
            merged_schedule[vessel.code] = schedule_part.get(vessel.code, [])
            merged_vessels.append(vessel)

        _sync_vessels_with_schedule(vessels_part, schedule_part)
        merged_scheduled_tasks.extend(copy.deepcopy(result.get(scheduled_key, [])))
        merged_unscheduled_tasks.extend(copy.deepcopy(result.get(unscheduled_key, [])))

    merged_vessels.sort(key=lambda vessel: vessel.code)
    for vessel in merged_vessels:
        merged_schedule.setdefault(vessel.code, [])

    return merged_schedule, merged_vessels, merged_scheduled_tasks, merged_unscheduled_tasks


def _build_combined_kpis(problem_context, schedule, vessels, scheduled_tasks, unscheduled_tasks,
                         scheduling_mode, subproblem_kpis, hidden_problem_results=None):
    combined_kpis = calculate_kpis(
        schedule, vessels, scheduled_tasks, unscheduled_tasks,
        problem_context['ports'], problem_context['distances'], scheduling_mode
    )
    combined_kpis['subproblem_kpis'] = copy.deepcopy(subproblem_kpis)
    combined_kpis['accounting_mode'] = 'independent_subproblems'
    if hidden_problem_results is not None:
        combined_kpis['_subproblem_results'] = hidden_problem_results
    return combined_kpis


def _get_problem_output_dir(base_output_dir, problem_key):
    folder_name = PROBLEM_OUTPUT_DIR_NAMES.get(problem_key, problem_key)
    output_path = os.path.join(base_output_dir, folder_name)
    os.makedirs(output_path, exist_ok=True)
    return output_path


def _select_subproblem_kpis_for_export(result, problem_key, schedule_key):
    if schedule_key == 'schedule':
        kpis = result.get('kpis')
    elif schedule_key == 'alns_schedule':
        kpis = result.get('alns_kpis')
    else:
        kpis = result.get('final_kpis') or result.get('kpis')

    return {problem_key: copy.deepcopy(kpis)} if isinstance(kpis, dict) else None


def _export_subproblem_artifacts(problem_context, subproblem_results, output_dir,
                                 schedule_key, unscheduled_key,
                                 excel_filename, gantt_filename, map_filename,
                                 reference_date, historical_tce_data,
                                 speed_optimization_enabled=False,
                                 export_excel=True, export_visuals=True,
                                 selected_problem_keys=None):
    """按子问题分别导出结果文件，避免原油与成品油混合在同一个输出文件中。"""
    active_problem_keys = _normalize_selected_problem_keys(selected_problem_keys)
    for problem_key in active_problem_keys:
        result = subproblem_results.get(problem_key)
        if not isinstance(result, dict):
            continue

        schedule = copy.deepcopy(result.get(schedule_key, {}))
        vessels = copy.deepcopy(result.get('vessels', []))
        unscheduled_tasks = copy.deepcopy(result.get(unscheduled_key, []))

        for vessel in vessels:
            schedule.setdefault(vessel.code, [])
        _sync_vessels_with_schedule(vessels, schedule)

        problem_output_dir = _get_problem_output_dir(output_dir, problem_key)

        if export_excel:
            excel_path = os.path.join(problem_output_dir, excel_filename)
            export_schedule_to_excel(
                schedule, vessels, excel_path, reference_date,
                speed_optimization_enabled=speed_optimization_enabled,
                ports=problem_context['ports'], unscheduled_tasks=unscheduled_tasks,
                historical_tce_data=historical_tce_data, distances=problem_context['distances'],
                default_value_records=get_default_value_records(),
                subproblem_kpis=_select_subproblem_kpis_for_export(result, problem_key, schedule_key),
                split_report=copy.deepcopy(result.get('split_report', [])),
                draft_data=problem_context['draft_data'],
            )

        if export_visuals:
            try:
                gantt_path = os.path.join(problem_output_dir, gantt_filename)
                fig = create_gantt_chart(
                    schedule, vessels, problem_context['distances'],
                    reference_date=reference_date, save_path=gantt_path
                )
                plt.close(fig) if fig else None
            except Exception:
                pass

            try:
                map_path = os.path.join(problem_output_dir, map_filename)
                create_route_map(schedule, vessels, problem_context['ports'], save_path=map_path)
            except Exception:
                pass


def _extract_initial_subproblem_results(initial_result, problem_context, scheduling_mode,
                                        selected_problem_keys=None):
    active_problem_keys = _normalize_selected_problem_keys(selected_problem_keys)

    if initial_result and len(initial_result) > 1 and isinstance(initial_result[1], dict):
        hidden_results = initial_result[1].get('_subproblem_results')
        if isinstance(hidden_results, dict):
            selected_hidden_results = {
                key: copy.deepcopy(hidden_results[key])
                for key in active_problem_keys
                if key in hidden_results
            }
            if len(selected_hidden_results) == len(active_problem_keys):
                return selected_hidden_results

    initial_mode = scheduling_mode
    if initial_result and len(initial_result) > 1 and isinstance(initial_result[1], dict):
        initial_mode = initial_result[1].get('scheduling_mode', scheduling_mode)

    return _solve_initial_subproblems(problem_context, initial_mode, active_problem_keys)


def _run_alns_for_problem(problem_context, problem_key, scheduling_mode,
                          max_iterations, time_limit, enable_speed_optimization,
                          protection_threshold, initial_problem_result):
    problem = problem_context['problems'][problem_key]
    print(f"\n=== {problem['display_name']}子问题：ALNS优化 ===")

    _restore_random_state(initial_problem_result.get('random_state'))

    initial_schedule = copy.deepcopy(initial_problem_result.get('schedule', {}))
    initial_kpis = copy.deepcopy(initial_problem_result.get('kpis', {}))
    vessels = copy.deepcopy(initial_problem_result.get('vessels', []))
    scheduled_tasks = copy.deepcopy(initial_problem_result.get('scheduled_tasks', []))
    unscheduled_tasks = copy.deepcopy(initial_problem_result.get('unscheduled_tasks', []))
    split_report_part = copy.deepcopy(initial_problem_result.get('split_report', []))

    # 预锁定航次（拆分子任务）和指定船舶订单都不参与 ALNS 重分配
    fixed_vessel_tasks = [
        task for task in scheduled_tasks + unscheduled_tasks
        if (hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None)
        or getattr(task, 'is_prelocked', False)
    ]
    assignable_tasks = [
        task for task in scheduled_tasks + unscheduled_tasks
        if not ((hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None)
                or getattr(task, 'is_prelocked', False))
    ]
    # 送进 ALNS 的 unscheduled 也不应包含预锁定任务（它们已成功锁进 schedule）
    unscheduled_tasks = [t for t in unscheduled_tasks if not getattr(t, 'is_prelocked', False)]

    if assignable_tasks and vessels:
        optimizer = ALNSOptimizer(
            vessels, assignable_tasks, problem_context['ports'], problem_context['distances'],
            initial_schedule, scheduling_mode, problem_context['draft_data']
        )
        alns_optimized_schedule, optimization_history = optimizer.optimize(
            max_iterations=max_iterations,
            time_limit=time_limit,
            unscheduled_tasks=unscheduled_tasks,
            protection_threshold=protection_threshold
        )
    else:
        alns_optimized_schedule = copy.deepcopy(initial_schedule)
        optimization_history = []

    scheduled_task_ids = {
        plan['task_id']
        for plans in alns_optimized_schedule.values()
        for plan in plans
    }
    alns_scheduled = []
    alns_unscheduled = []
    for task in assignable_tasks:
        if task.id in scheduled_task_ids:
            task.is_scheduled = True
            alns_scheduled.append(task)
        else:
            task.is_scheduled = False
            alns_unscheduled.append(task)
    alns_scheduled.extend(fixed_vessel_tasks)

    final_schedule = copy.deepcopy(alns_optimized_schedule)
    speed_optimization_summary = None
    if enable_speed_optimization and vessels:
        try:
            speed_optimizer = SpeedOptimizer(
                vessels,
                problem_context['ports'],
                problem_context['distances'],
                port_to_mark_mapping=create_port_to_navigation_mark_mapping(problem_context['ports']),
            )
            final_schedule, speed_optimization_summary = speed_optimizer.optimize_schedule_speeds(final_schedule)
        except Exception:
            final_schedule = copy.deepcopy(alns_optimized_schedule)

    for vessel in vessels:
        final_schedule.setdefault(vessel.code, [])
    _sync_vessels_with_schedule(vessels, final_schedule)

    alns_kpis = calculate_kpis(
        alns_optimized_schedule, vessels, alns_scheduled, alns_unscheduled,
        problem_context['ports'], problem_context['distances'], scheduling_mode
    )
    final_kpis = calculate_kpis(
        final_schedule, vessels, alns_scheduled, alns_unscheduled,
        problem_context['ports'], problem_context['distances'], scheduling_mode
    )
    if speed_optimization_summary:
        final_kpis['speed_optimization'] = speed_optimization_summary

    return {
        'problem_key': problem_key,
        'display_name': problem['display_name'],
        'initial_schedule': initial_schedule,
        'initial_kpis': initial_kpis,
        'vessels': vessels,
        'alns_schedule': alns_optimized_schedule,
        'final_schedule': final_schedule,
        'alns_scheduled': alns_scheduled,
        'alns_unscheduled': alns_unscheduled,
        'final_scheduled': alns_scheduled,
        'final_unscheduled': alns_unscheduled,
        'alns_kpis': alns_kpis,
        'final_kpis': final_kpis,
        'optimization_history': optimization_history,
        'speed_optimization_summary': speed_optimization_summary,
        'split_report': split_report_part,
    }


def _run_joint_speed_for_problem(problem_context, problem_key, max_iterations,
                                 time_limit, protection_threshold, initial_problem_result):
    problem = problem_context['problems'][problem_key]
    print(f"\n=== {problem['display_name']}子问题：联合优化 ===")

    _restore_random_state(initial_problem_result.get('random_state'))

    initial_schedule = copy.deepcopy(initial_problem_result.get('schedule', {}))
    initial_kpis = copy.deepcopy(initial_problem_result.get('kpis', {}))
    vessels = copy.deepcopy(initial_problem_result.get('vessels', []))
    scheduled_tasks = copy.deepcopy(initial_problem_result.get('scheduled_tasks', []))
    unscheduled_tasks = copy.deepcopy(initial_problem_result.get('unscheduled_tasks', []))
    split_report_part = copy.deepcopy(initial_problem_result.get('split_report', []))

    # 预锁定航次（拆分子任务）和指定船舶订单都不参与联合优化重分配
    fixed_vessel_tasks = [
        task for task in scheduled_tasks + unscheduled_tasks
        if (hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None)
        or getattr(task, 'is_prelocked', False)
    ]
    assignable_tasks = [
        task for task in scheduled_tasks + unscheduled_tasks
        if not ((hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None)
                or getattr(task, 'is_prelocked', False))
    ]
    unscheduled_tasks = [t for t in unscheduled_tasks if not getattr(t, 'is_prelocked', False)]

    if assignable_tasks and vessels:
        joint_optimizer = AlgorithmJointSpeed(
            vessels, assignable_tasks, problem_context['ports'],
            problem_context['distances'], initial_schedule, problem_context['draft_data']
        )
        optimized_schedule, optimization_history = joint_optimizer.optimize(
            max_iterations=max_iterations,
            time_limit=time_limit,
            unscheduled_tasks=unscheduled_tasks,
            protection_threshold=protection_threshold
        )
    else:
        optimized_schedule = copy.deepcopy(initial_schedule)
        optimization_history = []

    scheduled_task_ids = {
        plan['task_id']
        for plans in optimized_schedule.values()
        for plan in plans
    }
    optimized_scheduled = []
    optimized_unscheduled = []
    for task in assignable_tasks:
        if task.id in scheduled_task_ids:
            task.is_scheduled = True
            optimized_scheduled.append(task)
        else:
            task.is_scheduled = False
            optimized_unscheduled.append(task)
    optimized_scheduled.extend(fixed_vessel_tasks)

    for vessel in vessels:
        optimized_schedule.setdefault(vessel.code, [])
    _sync_vessels_with_schedule(vessels, optimized_schedule)

    final_kpis = calculate_kpis(
        optimized_schedule, vessels, optimized_scheduled, optimized_unscheduled,
        problem_context['ports'], problem_context['distances'], SchedulingMode.MIN_COST
    )

    return {
        'problem_key': problem_key,
        'display_name': problem['display_name'],
        'initial_schedule': initial_schedule,
        'initial_kpis': initial_kpis,
        'vessels': vessels,
        'final_schedule': optimized_schedule,
        'final_scheduled': optimized_scheduled,
        'final_unscheduled': optimized_unscheduled,
        'final_kpis': final_kpis,
        'optimization_history': optimization_history,
        'split_report': split_report_part,
    }

def main_improved_smart_scheduling(excel_file_path, scheduling_mode,
                                   visualize, export_excel, output_dir=None,
                                   selected_problem_keys=None):
    """智能时间排程主函数
    """
    try:
        problem_context = _load_problem_context(excel_file_path)
        active_problem_keys = _normalize_selected_problem_keys(selected_problem_keys)
        subproblem_results = _solve_initial_subproblems(
            problem_context, scheduling_mode, selected_problem_keys=active_problem_keys
        )

        schedule, vessels, scheduled_tasks, unscheduled_tasks = _merge_problem_schedule_results(
            subproblem_results, 'schedule', 'scheduled_tasks', 'unscheduled_tasks',
            selected_problem_keys=active_problem_keys
        )
        subproblem_kpis = {
            problem_key: copy.deepcopy(result['kpis'])
            for problem_key, result in subproblem_results.items()
        }
        kpis = _build_combined_kpis(
            problem_context, schedule, vessels, scheduled_tasks, unscheduled_tasks,
            scheduling_mode, subproblem_kpis,
            hidden_problem_results=copy.deepcopy(subproblem_results)
        )

        print_schedule_summary(schedule, scheduled_tasks, unscheduled_tasks, kpis)

        reference_date = problem_context['reference_date']
        historical_tce_data = problem_context['historical_tce_data']

        if visualize or export_excel:
            if output_dir is None:
                output_dir = _get_timestamped_output_dir("output")

            _export_subproblem_artifacts(
                problem_context=problem_context,
                subproblem_results=subproblem_results,
                output_dir=output_dir,
                schedule_key='schedule',
                unscheduled_key='unscheduled_tasks',
                excel_filename=f"improved_smart_schedule_{scheduling_mode.value}.xlsx",
                gantt_filename=f"improved_smart_gantt_{scheduling_mode.value}.png",
                map_filename=f"improved_smart_route_map_{scheduling_mode.value}.png",
                reference_date=reference_date,
                historical_tce_data=historical_tce_data,
                speed_optimization_enabled=False,
                export_excel=export_excel,
                export_visuals=visualize,
                selected_problem_keys=active_problem_keys,
            )

        return schedule, kpis, vessels, scheduled_tasks, unscheduled_tasks, reference_date, historical_tce_data

    except Exception as e:
        print(f"\n 错误: {str(e)}")
        import traceback
        traceback.print_exc()
        return None, None, None, None, None, None, None


def run_alns_optimization(excel_file_path, scheduling_mode=SchedulingMode.MIN_COST,
                          max_iterations=1000, time_limit=300, enable_speed_optimization=True,
                          protection_threshold=3, output_dir=None, initial_result=None,
                          selected_problem_keys=None):
    """ALNS优化主函数

    Args:
        initial_result: 可选的初始解结果，如果提供则不再重复计算
    """
    try:
        active_problem_keys = _normalize_selected_problem_keys(selected_problem_keys)

        if output_dir is None:
            output_dir = _get_timestamped_output_dir("output")

        if initial_result is None:
            initial_result = main_improved_smart_scheduling(
                excel_file_path, scheduling_mode=scheduling_mode,
                visualize=False, export_excel=False,
                output_dir=output_dir,
                selected_problem_keys=active_problem_keys,
            )

        if initial_result[0] is None:
            print(" 初始解生成失败!")
            return None

        initial_schedule, initial_kpis, _, _, _, reference_date, historical_tce_data = initial_result
        problem_context = _load_problem_context(excel_file_path)
        subproblem_initial_results = _extract_initial_subproblem_results(
            initial_result, problem_context, scheduling_mode,
            selected_problem_keys=active_problem_keys
        )

        subproblem_results = {}
        for problem_key in active_problem_keys:
            subproblem_results[problem_key] = _run_alns_for_problem(
                problem_context, problem_key, scheduling_mode,
                max_iterations, time_limit, enable_speed_optimization,
                protection_threshold, subproblem_initial_results[problem_key]
            )

        alns_schedule, _, alns_scheduled, alns_unscheduled = _merge_problem_schedule_results(
            subproblem_results, 'alns_schedule', 'alns_scheduled', 'alns_unscheduled',
            selected_problem_keys=active_problem_keys
        )
        final_schedule, vessels, final_scheduled, final_unscheduled = _merge_problem_schedule_results(
            subproblem_results, 'final_schedule', 'final_scheduled', 'final_unscheduled',
            selected_problem_keys=active_problem_keys
        )

        alns_subproblem_kpis = {
            problem_key: copy.deepcopy(result['alns_kpis'])
            for problem_key, result in subproblem_results.items()
        }
        final_subproblem_kpis = {
            problem_key: copy.deepcopy(result['final_kpis'])
            for problem_key, result in subproblem_results.items()
        }

        alns_kpis = _build_combined_kpis(
            problem_context, alns_schedule, vessels, alns_scheduled, alns_unscheduled,
            scheduling_mode, alns_subproblem_kpis
        )
        final_kpis = _build_combined_kpis(
            problem_context, final_schedule, vessels, final_scheduled, final_unscheduled,
            scheduling_mode, final_subproblem_kpis
        )

        speed_optimization_summary = _combine_speed_optimization_summaries({
            problem_key: result.get('speed_optimization_summary')
            for problem_key, result in subproblem_results.items()
        })
        if speed_optimization_summary:
            final_kpis['speed_optimization'] = speed_optimization_summary

        if enable_speed_optimization:
            print(f"\n  航速优化后总成本: {final_kpis['total_cost']:,.0f}元")

        mode_prefix = {
            SchedulingMode.MIN_COST: "min_cost",
            SchedulingMode.MIN_VESSELS: "min_vessels",
            SchedulingMode.MAX_UTILIZATION: "max_utilization",
            SchedulingMode.MAX_TCE: "max_tce",
        }.get(scheduling_mode)
        speed_suffix = "_speed" if enable_speed_optimization else ""

        _export_subproblem_artifacts(
            problem_context=problem_context,
            subproblem_results=subproblem_results,
            output_dir=output_dir,
            schedule_key='final_schedule',
            unscheduled_key='final_unscheduled',
            excel_filename=f"alns_{mode_prefix}{speed_suffix}_optimized_schedule.xlsx",
            gantt_filename=f"alns_{mode_prefix}{speed_suffix}_optimized_gantt.png",
            map_filename=f"alns_{mode_prefix}{speed_suffix}_optimized_route_map.png",
            reference_date=reference_date,
            historical_tce_data=historical_tce_data,
            speed_optimization_enabled=enable_speed_optimization,
            export_excel=True,
            export_visuals=True,
            selected_problem_keys=active_problem_keys,
        )

        fleet_tce = 0
        try:
            fleet_tce, _ = calculate_fleet_tce(
                final_schedule, vessels, reference_date, historical_tce_data
            )
        except Exception:
            fleet_tce = 0

        print_unscheduled_orders_by_type(final_unscheduled)

        return {
            'reference_date': reference_date,
            'vessels': vessels,
            'initial_schedule': initial_schedule,
            'alns_schedule': alns_schedule,
            'final_schedule': final_schedule,
            'initial_kpis': initial_kpis,
            'alns_kpis': alns_kpis,
            'final_kpis': final_kpis,
            'optimization_history': {
                problem_key: copy.deepcopy(result['optimization_history'])
                for problem_key, result in subproblem_results.items()
            },
            'speed_optimization_summary': speed_optimization_summary,
            'unscheduled_orders': final_unscheduled,
            'fleet_tce': fleet_tce,
            'historical_tce_data': historical_tce_data,
            'output_dir': output_dir,
            'subproblem_results': subproblem_results,
        }

    except Exception as e:
        print(f"\n ALNS+航速优化过程中出现错误: {str(e)}")
        import traceback
        traceback.print_exc()
        return None


def run_joint_speed_optimization(excel_file_path, max_iterations=1000, time_limit=300,
                                 protection_threshold=3, output_dir=None, initial_result=None,
                                 selected_problem_keys=None):
    """联合优化主函数（耦合调度 + 航速联合优化）
    使用AlgorithmJointSpeed，在每次解评估时嵌入航速优化

    Args:
        initial_result: 可选的初始解结果，如果提供则不再重复计算
    """
    try:
        active_problem_keys = _normalize_selected_problem_keys(selected_problem_keys)

        if output_dir is None:
            output_dir = _get_timestamped_output_dir("output")

        if initial_result is None:
            initial_result = main_improved_smart_scheduling(
                excel_file_path, scheduling_mode=SchedulingMode.MIN_COST,
                visualize=False, export_excel=False,
                output_dir=output_dir,
                selected_problem_keys=active_problem_keys,
            )

        if initial_result[0] is None:
            print("  初始解生成失败!")
            return None

        initial_schedule, initial_kpis, _, _, _, reference_date, historical_tce_data = initial_result
        problem_context = _load_problem_context(excel_file_path)
        subproblem_initial_results = _extract_initial_subproblem_results(
            initial_result, problem_context, SchedulingMode.MIN_COST,
            selected_problem_keys=active_problem_keys
        )

        subproblem_results = {}
        for problem_key in active_problem_keys:
            subproblem_results[problem_key] = _run_joint_speed_for_problem(
                problem_context, problem_key, max_iterations, time_limit,
                protection_threshold, subproblem_initial_results[problem_key]
            )

        optimized_schedule, vessels, optimized_scheduled, optimized_unscheduled = _merge_problem_schedule_results(
            subproblem_results, 'final_schedule', 'final_scheduled', 'final_unscheduled',
            selected_problem_keys=active_problem_keys
        )
        final_subproblem_kpis = {
            problem_key: copy.deepcopy(result['final_kpis'])
            for problem_key, result in subproblem_results.items()
        }
        final_kpis = _build_combined_kpis(
            problem_context, optimized_schedule, vessels, optimized_scheduled, optimized_unscheduled,
            SchedulingMode.MIN_COST, final_subproblem_kpis
        )

        total_improvement = final_kpis['total_cost'] - initial_kpis['total_cost']
        print(f"\n  联合优化完成，总成本: {final_kpis['total_cost']:,.0f}元")
        print(f"  相比初始解改进: {total_improvement:,.0f}元")

        _export_subproblem_artifacts(
            problem_context=problem_context,
            subproblem_results=subproblem_results,
            output_dir=output_dir,
            schedule_key='final_schedule',
            unscheduled_key='final_unscheduled',
            excel_filename="alns_joint_speed_optimized_schedule.xlsx",
            gantt_filename="alns_joint_speed_optimized_gantt.png",
            map_filename="alns_joint_speed_optimized_route_map.png",
            reference_date=reference_date,
            historical_tce_data=historical_tce_data,
            speed_optimization_enabled=True,
            export_excel=True,
            export_visuals=True,
            selected_problem_keys=active_problem_keys,
        )

        fleet_tce = 0
        try:
            fleet_tce, _ = calculate_fleet_tce(
                optimized_schedule, vessels, reference_date, historical_tce_data
            )
        except Exception:
            fleet_tce = 0

        print_unscheduled_orders_by_type(optimized_unscheduled)

        return {
            'reference_date': reference_date,
            'vessels': vessels,
            'initial_schedule': initial_schedule,
            'final_schedule': optimized_schedule,
            'initial_kpis': initial_kpis,
            'final_kpis': final_kpis,
            'optimization_history': {
                problem_key: copy.deepcopy(result['optimization_history'])
                for problem_key, result in subproblem_results.items()
            },
            'unscheduled_orders': optimized_unscheduled,
            'fleet_tce': fleet_tce,
            'historical_tce_data': historical_tce_data,
            'output_dir': output_dir,
            'subproblem_results': subproblem_results,
        }

    except Exception as e:
        print(f"\n  联合优化过程中出现错误: {str(e)}")
        import traceback
        traceback.print_exc()
        return None


if __name__ == "__main__":
    plt.rcParams['font.sans-serif'] = PLOT_CONFIG['font_sans_serif']
    plt.rcParams['axes.unicode_minus'] = PLOT_CONFIG['axes_unicode_minus']
    code_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.abspath(os.path.join(code_dir, os.pardir))
    candidate_paths = [
        os.path.join(code_dir, "11111111111111算法输入数据.xlsx"),
        os.path.join(code_dir, "副本数据示例0407.xlsx"),
        os.path.join(code_dir, "数据示例0407.xlsm"),
        os.path.join(parent_dir, "数据示例0414-货源拆分.xlsx"),
        os.path.join(parent_dir, "副本数据示例0407.xlsx"),
        os.path.join(parent_dir, "副本202602121326算法输入数据.xlsx"),
    ]
    excel_file_path = next((path for path in candidate_paths if os.path.exists(path)), None)
    if excel_file_path is None:
        excel_candidates = []
        for search_dir in (code_dir, parent_dir):
            if not os.path.isdir(search_dir):
                continue
            for file_name in os.listdir(search_dir):
                lower_name = file_name.lower()
                if file_name.startswith('~$'):
                    continue
                if lower_name.endswith(('.xlsx', '.xlsm')):
                    excel_candidates.append(os.path.join(search_dir, file_name))

        excel_candidates.sort(
            key=lambda path: (
                0 if '0414' in os.path.basename(path) else 1,
                0 if path.lower().endswith('.xlsx') else 1,
                os.path.basename(path),
            )
        )
        excel_file_path = excel_candidates[0] if excel_candidates else None

    if excel_file_path is None:
        raise FileNotFoundError(
            f"未找到输入文件。已检查: {candidate_paths}"
        )

    # 统一输出目录：一次运行生成一个时间戳文件夹
    _run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_dir = _get_timestamped_output_dir("output", ts=_run_ts)

    # 终端输入两个0/1开关，控制匹配范围
    selected_problem_keys = _prompt_problem_switches()
    selected_problem_labels = [PROBLEM_DISPLAY_NAMES.get(key, key) for key in selected_problem_keys]
    print(
        f"\n本次匹配范围: {', '.join(selected_problem_labels)} "
        f"({', '.join(selected_problem_keys)})"
    )

    # 先生成一份"智能排程"结果（与原 main.py 行为一致）
    schedule, kpis, vessels, scheduled_tasks, unscheduled_tasks, reference_date, historical_tce_data = main_improved_smart_scheduling(
        excel_file_path,
        scheduling_mode=SchedulingMode.MIN_COST,
        visualize=True,
        export_excel=True,
        output_dir=output_dir,
        selected_problem_keys=selected_problem_keys,
    )

    # 再按以往逻辑：运行 ALNS 生成三种目标下的结果（共用同一个 output/<时间戳>/）
    # 复用已计算的初始解，避免重复计算
    initial_result_for_alns = (schedule, kpis, vessels, scheduled_tasks, unscheduled_tasks, reference_date, historical_tce_data)

    optimization_results = {}  # 存储所有目标的结果

    for mode in (SchedulingMode.MIN_COST, SchedulingMode.MIN_VESSELS, SchedulingMode.MAX_UTILIZATION, SchedulingMode.MAX_TCE):
        print(f"\n=== 运行 ALNS 模式: {mode.value} ===")
        result = run_alns_optimization(
            excel_file_path=excel_file_path,
            scheduling_mode=mode,
            max_iterations=3000,
            time_limit=180,
            enable_speed_optimization=True,
            protection_threshold=3,
            output_dir=output_dir,
            initial_result=initial_result_for_alns,
            selected_problem_keys=selected_problem_keys,
        )

        if result:
            optimization_results[mode] = result

    # 运行第四种模式：联合优化（耦合调度 + 航速联合优化）
    # 注意：联合优化单次迭代更慢，使用更长的time_limit以保证搜索深度
    print(f"\n=== 运行联合优化模式: joint_speed ===")
    joint_result = run_joint_speed_optimization(
        excel_file_path=excel_file_path,
        max_iterations=3000,
        time_limit=360,
        protection_threshold=3,
        output_dir=output_dir,
        initial_result=initial_result_for_alns,
        selected_problem_keys=selected_problem_keys,
    )
    
    if joint_result:
        optimization_results['joint_speed'] = joint_result

    # 输出所有目标的优化结果汇总
    if optimization_results:
        print(f"\n{'='*60}")
        print(f"所有目标优化结果汇总:")
        print(f"{'='*60}")
        
        mode_names = {
            SchedulingMode.MIN_COST: "最小成本",
            SchedulingMode.MIN_VESSELS: "最少船舶",
            SchedulingMode.MAX_UTILIZATION: "最大利用率",
            SchedulingMode.MAX_TCE: "最大化TCE",
            'joint_speed': "联合优化"
        }
        
        results_summary = []
        for mode, result in optimization_results.items():
            if mode == 'joint_speed':
                # 联合优化模式
                final_cost = result['final_kpis']['total_cost']
                used_vessels = result['final_kpis']['used_vessels']
                total_vessels = result['final_kpis']['total_vessels']
                mode_name = mode_names.get(mode, '联合优化')
                
                results_summary.append({
                    'mode': mode,
                    'mode_name': mode_name,
                    'final_cost': final_cost,
                    'used_vessels': used_vessels
                })
                
                print(f"\n{mode_name} (joint_speed):")
                print(f"  联合优化后总成本: {final_cost:,.0f}元")
                print(f"  使用船舶数量: {used_vessels}/{total_vessels}艘")
            else:
                # 传统ALNS模式
                alns_cost = result['alns_kpis']['total_cost']
                final_cost = result['final_kpis']['total_cost']
                used_vessels = result['final_kpis']['used_vessels']
                total_vessels = result['final_kpis']['total_vessels']
                mode_name = mode_names.get(mode, mode.value)
                
                results_summary.append({
                    'mode': mode,
                    'mode_name': mode_name,
                    'alns_cost': alns_cost,
                    'final_cost': final_cost,
                    'used_vessels': used_vessels
                })
                
                print(f"\n{mode_name} ({mode.value}):")
                print(f"  ALNS优化后总成本: {alns_cost:,.0f}元")
                print(f"  航速优化后总成本: {final_cost:,.0f}元")
                print(f"  航速优化节省成本: {alns_cost - final_cost:,.0f}元")
                print(f"  使用船舶数量: {used_vessels}/{total_vessels}艘")
        
        # 找出总成本最低的方案
        best_result = min(results_summary, key=lambda x: x['final_cost'])
        best_mode = best_result['mode']
        best_result_full = optimization_results[best_mode]
        best_total_vessels = best_result_full['final_kpis']['total_vessels']
        
        print(f"\n{'='*60}")
        print(f"最终总成本最低方案: {best_result['mode_name']} ({best_result['mode']})")
        print(f"  总成本: {best_result['final_cost']:,.0f}元")
        print(f"  使用船舶数量: {best_result['used_vessels']}/{best_total_vessels}艘")
        print(f"{'='*60}")

    if schedule is not None:

        # 验证调度质量（静默验证，不输出）
        validation_result = validate_schedule_consistency(vessels, schedule)

    else:
        pass
