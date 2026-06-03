# -*- coding: utf-8 -*-

"""
成本计算与约束校验核心
包含任务成本计算、约束验证、船舶适用性检查等功能
"""

from models import Vessel, Task, Port
from utils import (
    get_port_with_default,
    get_navigation_mark_name,
    get_max_cargo_by_draft_limit,
    create_port_to_navigation_mark_mapping,
    get_port_operation_window,
    adjust_time_to_port_window,
    is_time_in_port_window,
    build_region_adaptation_metadata,
)
from config import SCHEDULING_CONFIG, SchedulingMode, REGIONAL_ADAPTATION_CONFIG
from data_loader import record_default_value_usage
from jincheng_rules import (
    is_vessel_allowed_at_port as jincheng_is_vessel_allowed,
    get_effective_max_draft as jincheng_effective_draft,
    get_night_restriction_window as jincheng_night_restriction_window,
)
import copy


def _effective_port_draft(task, port, port_name):
    """统一的吃水取值：先读 Sheet6，再用锦城规则覆盖。"""
    base = None
    if port and hasattr(port, 'max_draft') and port.max_draft:
        try:
            base = float(port.max_draft)
        except (TypeError, ValueError):
            base = None
    return jincheng_effective_draft(task, port_name, base)

# 空载距离限制（海里）
MAX_EMPTY_DISTANCE = 1000

# 距离查表失败时的兜底值（海里）
DEFAULT_TRAVEL_DISTANCE = 150
# 燃油单价兜底值（元/吨）。仅在船舶对象上没有 fuel_price 属性时才触发
DEFAULT_FUEL_PRICE = 4500


def calculate_vessel_costable_hours(vessel, start_hour, end_hour):
    """Return hours in [start_hour, end_hour] that are outside vessel unavailable periods."""
    if start_hour is None or end_hour is None:
        return 0

    try:
        start = float(start_hour)
        end = float(end_hour)
    except (TypeError, ValueError):
        return 0

    if end <= start:
        return 0

    unavailable_segments = []
    for period in getattr(vessel, 'unavailable_periods', []) or []:
        p_start = period.get('start')
        if p_start is None:
            continue
        try:
            p_start = float(p_start)
            p_end_raw = period.get('end')
            p_end = float('inf') if p_end_raw is None else float(p_end_raw)
        except (TypeError, ValueError):
            continue

        overlap_start = max(start, p_start)
        overlap_end = min(end, p_end)
        if overlap_end > overlap_start:
            unavailable_segments.append((overlap_start, overlap_end))

    if not unavailable_segments:
        return end - start

    unavailable_segments.sort()
    merged = []
    for seg_start, seg_end in unavailable_segments:
        if not merged or seg_start > merged[-1][1]:
            merged.append([seg_start, seg_end])
        else:
            merged[-1][1] = max(merged[-1][1], seg_end)

    unavailable_hours = sum(seg_end - seg_start for seg_start, seg_end in merged)
    return max(0, (end - start) - unavailable_hours)


def calculate_vessel_idle_cost(vessel, start_hour, end_hour, idle_cons=None):
    """Calculate idle fuel consumption and cost, excluding unavailable periods."""
    costable_hours = calculate_vessel_costable_hours(vessel, start_hour, end_hour)
    if costable_hours <= 0:
        return {
            'hours': 0,
            'consumption': 0,
            'cost': 0,
        }

    if idle_cons is None:
        idle_cons = getattr(vessel, 'ballast_idle_cons', 0)
    fuel_price = _resolve_fuel_price(vessel)
    consumption = idle_cons * (costable_hours / 24)
    return {
        'hours': costable_hours,
        'consumption': consumption,
        'cost': consumption * fuel_price,
    }


def _build_region_adaptation_status(plan, enabled=None):
    """基于plan中的区域元数据生成人类可读状态。"""
    if enabled is None:
        enabled = bool(REGIONAL_ADAPTATION_CONFIG.get('enabled', True))

    if not enabled:
        return '未启用'
    if not plan.get('vessel_region_preferences'):
        return '未配置航行区域倾向'
    if plan.get('region_adaptation_match'):
        return plan.get('region_adaptation_scope', '区域匹配')

    load_region = str(plan.get('load_port_region', '') or '').strip()
    unload_region = str(plan.get('unload_port_region', '') or '').strip()
    if not load_region and not unload_region:
        return '装卸港区域均未配置'
    if not load_region:
        return '装港区域未配置'
    if not unload_region:
        return '卸港区域未配置'
    return '未匹配'


def refresh_region_adaptation_metrics(plan, score_anchor=None):
    """根据全局配置刷新plan中的区域适配加分字段。"""
    enabled = bool(REGIONAL_ADAPTATION_CONFIG.get('enabled', True))
    weight = float(REGIONAL_ADAPTATION_CONFIG.get('weight', 0) or 0)
    match_flag = str(REGIONAL_ADAPTATION_CONFIG.get('match_flag', '区域匹配') or '区域匹配')

    try:
        anchor = float(score_anchor if score_anchor is not None else plan.get('variable_cost', 0) or 0)
    except (TypeError, ValueError):
        anchor = 0.0

    anchor = max(anchor, 0.0)
    is_match = bool(plan.get('region_adaptation_match'))
    bonus = anchor * weight if enabled and is_match and weight > 0 else 0.0

    plan['region_adaptation_enabled'] = enabled
    plan['region_adaptation_weight'] = weight
    plan['region_adaptation_bonus'] = bonus
    plan['region_adaptation_flag'] = match_flag if enabled and is_match else ''
    plan['region_adaptation_status'] = _build_region_adaptation_status(plan, enabled=enabled)
    plan['region_adaptation_matched_label_text'] = '、'.join(plan.get('region_adaptation_matched_labels', []))
    plan['region_adaptation_matched_port_text'] = '、'.join(plan.get('region_adaptation_matched_ports', []))
    return bonus

def get_distance_between_ports(from_port, to_port, distances, port_to_navigation_mark_mapping=None):
    """获取两个港口之间的距离（海里）
    
    Args:
        from_port: 起始港口
        to_port: 目标港口
        distances: 距离字典
        port_to_navigation_mark_mapping: 港口到航标映射
    
    Returns:
        float: 距离（海里），如果找不到返回None
    """
    if from_port == to_port:
        return 0
    
    # 转换为航标名称进行距离查询
    if port_to_navigation_mark_mapping:
        from_tracker = get_navigation_mark_name(from_port, port_to_navigation_mark_mapping, from_port)
        to_tracker = get_navigation_mark_name(to_port, port_to_navigation_mark_mapping, to_port)
    else:
        from_tracker = from_port
        to_tracker = to_port
    
    distance = distances.get((from_tracker, to_tracker))
    if distance is None:
        distance = distances.get((to_tracker, from_tracker))
    
    return distance

def calculate_travel_time_and_cost(from_port, to_port, vessel, is_loaded,
                                   distances, cargo_weight=0, port_to_navigation_mark_mapping=None, plan=None):
    """计算航行时间和航行燃油成本
    
    Args:
        from_port: 起始港口
        to_port: 目标港口
        vessel: 船舶对象
        is_loaded: 是否重载
        distances: 距离字典
        cargo_weight: 载重（用于重载计算）
        port_to_navigation_mark_mapping: 港口到航标映射
        plan: 计划字典，如果提供且包含优化速度，将优先使用
    
    Returns:
        (travel_time, fuel_consumption, fuel_cost)
    """
    if from_port == to_port:
        return 0, 0, 0

    # 转换为航标名称进行距离查询
    if port_to_navigation_mark_mapping:
        from_tracker = get_navigation_mark_name(from_port, port_to_navigation_mark_mapping, from_port)
        to_tracker = get_navigation_mark_name(to_port, port_to_navigation_mark_mapping, to_port)
    else:
        from_tracker = from_port
        to_tracker = to_port

    distance = distances.get((from_tracker, to_tracker))
    if distance is None:
        distance = distances.get((to_tracker, from_tracker))
    if distance is None:
        distance = DEFAULT_TRAVEL_DISTANCE
        segment = '重载航行距离(海里)' if is_loaded else '空载航行距离(海里)'
        record_default_value_usage(
            '距离', f"{from_port}->{to_port}", segment, DEFAULT_TRAVEL_DISTANCE
        )

    # 优先使用plan中的优化速度
    if is_loaded:
        if plan and 'optimized_loaded_speed' in plan:
            speed = plan['optimized_loaded_speed']
            travel_time = plan.get('loaded_travel_time', distance / speed)
        else:
            speed = vessel.laden_speed
            travel_time = distance / speed

        # 使用重载油耗公式：A*(空载排水量+载重)^(2/3)*V^3+B*V^2+C*V （吨/天）
        # 如果plan中有优化速度，使用实际载重；否则使用最大载重
        actual_cargo = cargo_weight if cargo_weight > 0 else (plan.get('volume', vessel.dwt) if plan else vessel.dwt)
        fuel_consumption_rate = (vessel.fuel_a * ((vessel.ballast_disp + actual_cargo) ** (2 / 3)) * (speed ** 3) +
                                 vessel.fuel_b * (speed ** 2) +
                                 vessel.fuel_c * speed)
    else:
        if plan and 'optimized_empty_speed' in plan:
            speed = plan['optimized_empty_speed']
            travel_time = plan.get('empty_travel_time', distance / speed)
        else:
            speed = vessel.ballast_speed
            travel_time = distance / speed

        # 使用空载油耗公式：A*空载排水量^(2/3)*V^3+B*V^2+C*V （吨/天）
        fuel_consumption_rate = (vessel.fuel_a * (vessel.ballast_disp ** (2 / 3)) * (speed ** 3) +
                                 vessel.fuel_b * (speed ** 2) +
                                 vessel.fuel_c * speed)

    # 如果plan中已有燃油消耗和成本，直接使用（避免重复计算）
    if plan:
        if is_loaded and 'loaded_fuel_consumption' in plan and 'loaded_fuel_cost' in plan:
            return travel_time, plan['loaded_fuel_consumption'], plan['loaded_fuel_cost']
        elif not is_loaded and 'empty_fuel_consumption' in plan and 'empty_fuel_cost' in plan:
            return travel_time, plan['empty_fuel_consumption'], plan['empty_fuel_cost']

    # 计算总油耗：吨/天 × 天 = 吨
    travel_time_days = travel_time / 24
    fuel_consumption = fuel_consumption_rate * travel_time_days
    fuel_cost = fuel_consumption * vessel.fuel_price

    return travel_time, fuel_consumption, fuel_cost

def calculate_loading_unloading_cost(vessel, volume):
    """计算装货和卸货时的燃油成本"""
    # 将货量从吨转换为万吨
    volume_wan_ton = volume / 10000

    # 计算装货油耗（吨）
    loading_fuel_consumption = vessel.loading_cons * volume_wan_ton
    loading_fuel_cost = loading_fuel_consumption * vessel.fuel_price

    # 计算卸货油耗（吨）
    unloading_fuel_consumption = vessel.unloading_cons * volume_wan_ton
    unloading_fuel_cost = unloading_fuel_consumption * vessel.fuel_price

    return loading_fuel_cost, unloading_fuel_cost, loading_fuel_consumption, unloading_fuel_consumption


def _windows_have_overlap(s1, e1, s2, e2):
    """判断两个时间窗（可能跨子夜）是否存在非空交集。"""
    def expand(s, e):
        if s < e:
            return [(s, e)]
        if s > e:
            return [(s, 24.0), (0.0, e)]
        return [(0.0, 24.0)]
    for a_s, a_e in expand(s1, e1):
        for b_s, b_e in expand(s2, e2):
            if a_s < b_e and b_s < a_e:
                return True
    return False


def _apply_night_restriction_to_window(port_start, port_end, night_window):
    """
    在港口靠泊时间窗的基础上，按夜航禁靠时间窗做收缩。
    返回 (新start, 新end)。

    夜航禁靠语义：禁止进出港/移泊；非夜航时段 = 24h 减去禁靠窗。
    实际收缩 = 港口窗 ∩ (24h 减去夜航禁靠窗)。

    实现：
      - 港口窗全天 (0, 24)：直接返回 (night_end, night_start)（夜航的反向窗）。
      - 港口窗与夜航窗无交集：直接返回港口窗（夜航不影响）。
      - 复杂重叠：保守退化为港口窗并发出 warning（实战中锦城 4 港未触发）。
    """
    night_start, night_end = night_window
    if abs(port_start) < 1e-6 and abs(port_end - 24.0) < 1e-6:
        return night_end, night_start
    if not _windows_have_overlap(port_start, port_end, night_start, night_end):
        return port_start, port_end
    import warnings
    warnings.warn(
        "港口靠泊窗 ({:.2f},{:.2f}) 与锦城夜航禁靠窗 ({:.2f},{:.2f}) 复杂重叠，"
        "本次未应用夜航收缩，请核对 Sheet6 港口时间窗与锦城规则配置。".format(
            port_start, port_end, night_start, night_end
        ),
        RuntimeWarning,
    )
    return port_start, port_end


def apply_port_operation_constraint(base_time, port, relaxed_port_names=None,
                                    *, task=None, vessel=None,
                                    apply_night_restriction=False):
    """
    将靠泊/离泊时刻顺延到港口允许时间窗内。

    锦城夜航：仅当 apply_night_restriction=True 且 task/vessel 都提供时，把港口窗
    与该 (船,港) 的夜航禁靠窗收缩后，再做顺延。该参数应只在"进出港/移泊"事件
    （到港靠泊、离港）调用点开启；"装卸开始"等船在码头不动的事件不应开启。
    """
    window_start, window_end = get_port_operation_window(port, relaxed_port_names)

    if apply_night_restriction and task is not None and vessel is not None and port is not None:
        port_name = str(getattr(port, 'wharf_name', '') or '').strip()
        if port_name:
            night_window = jincheng_night_restriction_window(task, vessel, port_name)
            if night_window is not None:
                window_start, window_end = _apply_night_restriction_to_window(
                    window_start, window_end, night_window
                )

    adjustment = adjust_time_to_port_window(base_time, window_start, window_end)
    adjustment['window_start'] = window_start
    adjustment['window_end'] = window_end
    return adjustment

def calculate_optimal_departure_time_from_location(vessel, vessel_codes, task, ports, distances,
                                                   start_location, earliest_start, target_load_time,
                                                   port_to_navigation_mark_mapping=None,
                                                   reference_plan=None, relaxed_port_names=None):
    """从指定位置和时间计算执行任务的最优计划"""
    if port_to_navigation_mark_mapping is None:
        port_to_navigation_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    inter_voyage_waiting_time = 0
    inter_voyage_waiting_cost = 0
    inter_voyage_waiting_consumption = 0

    if target_load_time is None:
        target_load_time = max(task.earliest_load_time, earliest_start)

    # 确保目标时间在允许范围内
    target_load_time = max(task.earliest_load_time,
                           min(target_load_time, task.latest_load_time))

    # 新增：检查空载距离是否超过300海里
    empty_distance = get_distance_between_ports(
        start_location, task.load_port, distances, port_to_navigation_mark_mapping
    )
    if empty_distance is not None and empty_distance > MAX_EMPTY_DISTANCE:
        return None  # 空载距离超过300海里，不可行

    # 计算空载航行时间和成本
    empty_travel_time, empty_fuel_consumption, empty_fuel_cost = calculate_travel_time_and_cost(
        start_location, task.load_port, vessel, is_loaded=False, distances=distances,
        cargo_weight=0, port_to_navigation_mark_mapping=port_to_navigation_mark_mapping,
        plan=reference_plan
    )

    required_departure = target_load_time - empty_travel_time

    actual_departure = max(earliest_start, required_departure)

    # 新增：计算航次间等待时间和油耗（使用 ballast_idle_cons）
    if actual_departure > earliest_start:
        inter_voyage_waiting_time = actual_departure - earliest_start
        inter_voyage_idle = calculate_vessel_idle_cost(
            vessel, earliest_start, actual_departure, vessel.ballast_idle_cons
        )
        inter_voyage_waiting_consumption = inter_voyage_idle['consumption']
        inter_voyage_waiting_cost = inter_voyage_idle['cost']

    actual_arrival = actual_departure + empty_travel_time

    # 检查到达时间是否在时间窗口内
    if actual_arrival > task.latest_load_time:
        return None  # 无法满足时间要求

    load_port = get_port_with_default(ports, task.load_port, vessel_codes)
    unload_port = get_port_with_default(ports, task.unload_port, vessel_codes)

    # === 装货港调度 ===
    arrival_at_load_port = actual_arrival

    load_arrival_constraint = apply_port_operation_constraint(
        arrival_at_load_port, load_port, relaxed_port_names,
        task=task, vessel=vessel, apply_night_restriction=True,
    )
    load_port_open_time = load_arrival_constraint['adjusted_time']
    port_closed_waiting_load = load_port_open_time - arrival_at_load_port

    # 装港端不再注入固定10小时排队等待，避免无数据依据的次日顺延。
    queue_waiting_load = 0
    load_start_candidate_time = load_port_open_time + queue_waiting_load
    load_start_constraint = apply_port_operation_constraint(
        load_start_candidate_time, load_port, relaxed_port_names
    )
    actual_load_start_time = load_start_constraint['adjusted_time']
    load_start_window_wait = actual_load_start_time - load_start_candidate_time
    load_operation_window_wait = port_closed_waiting_load + load_start_window_wait

    loading_time = task.volume * load_port.loading_time_per_unit
    loading_end_time = actual_load_start_time + loading_time

    load_departure_constraint = apply_port_operation_constraint(
        loading_end_time, load_port, relaxed_port_names,
        task=task, vessel=vessel, apply_night_restriction=True,
    )
    load_departure_time = load_departure_constraint['adjusted_time']
    load_departure_window_wait = load_departure_time - loading_end_time

    # === 重载航行 ===
    loaded_travel_time, loaded_fuel_consumption, loaded_fuel_cost = calculate_travel_time_and_cost(
        task.load_port, task.unload_port, vessel, is_loaded=True, distances=distances,
        cargo_weight=task.volume, port_to_navigation_mark_mapping=port_to_navigation_mark_mapping,
        plan=reference_plan
    )
    arrival_at_unload_port = load_departure_time + loaded_travel_time

    # === 卸货港调度 ===
    unload_arrival_constraint = apply_port_operation_constraint(
        arrival_at_unload_port, unload_port, relaxed_port_names,
        task=task, vessel=vessel, apply_night_restriction=True,
    )
    unload_port_open_time = unload_arrival_constraint['adjusted_time']
    port_closed_waiting_unload = unload_port_open_time - arrival_at_unload_port

    queue_waiting_unload = unload_port.average_waiting_time
    unload_start_candidate_time = unload_port_open_time + queue_waiting_unload
    unload_start_constraint = apply_port_operation_constraint(
        unload_start_candidate_time, unload_port, relaxed_port_names
    )
    unload_start_time = unload_start_constraint['adjusted_time']
    unload_start_window_wait = unload_start_time - unload_start_candidate_time
    unload_operation_window_wait = port_closed_waiting_unload + unload_start_window_wait

    unloading_time = task.volume * unload_port.unloading_time_per_unit
    unloading_end_time = unload_start_time + unloading_time

    unload_departure_constraint = apply_port_operation_constraint(
        unloading_end_time, unload_port, relaxed_port_names,
        task=task, vessel=vessel, apply_night_restriction=True,
    )
    completion_time = unload_departure_constraint['adjusted_time']
    unload_departure_window_wait = completion_time - unloading_end_time

    # === 等待时间计算 ===
    load_waiting_time = actual_load_start_time - arrival_at_load_port

    unload_waiting_time = unload_start_time - arrival_at_unload_port

    load_departure_waiting = load_departure_window_wait
    completion_waiting = unload_departure_window_wait

    total_waiting_time = load_waiting_time + unload_waiting_time + load_departure_waiting + completion_waiting

    # === 等待时的油耗计算 ===
    # 1. 装货港等待油耗（空载状态）
    ballast_waiting_days = load_waiting_time / 24
    ballast_waiting_consumption = ballast_waiting_days * vessel.ballast_idle_cons
    ballast_waiting_cost = ballast_waiting_consumption * vessel.fuel_price

    # 2. 装货港离港等待油耗（重载状态）
    load_departure_waiting_days = load_departure_waiting / 24
    load_departure_waiting_consumption = load_departure_waiting_days * vessel.laden_idle_cons
    load_departure_waiting_cost = load_departure_waiting_consumption * vessel.fuel_price

    # 3. 卸货港等待油耗（重载状态）
    laden_waiting_days = unload_waiting_time / 24
    laden_waiting_consumption = laden_waiting_days * vessel.laden_idle_cons
    laden_waiting_cost = laden_waiting_consumption * vessel.fuel_price

    # 4. 卸货港离港等待油耗（空载状态）
    completion_waiting_days = completion_waiting / 24
    completion_waiting_consumption = completion_waiting_days * vessel.ballast_idle_cons
    completion_waiting_cost = completion_waiting_consumption * vessel.fuel_price

    # 计算装货和卸货时的燃油成本
    loading_fuel_cost, unloading_fuel_cost, loading_fuel_consumption, unloading_fuel_consumption = \
        calculate_loading_unloading_cost(vessel, task.volume)

    # 计算港使费
    port_cost = load_port.port_dues + unload_port.port_dues

    #计算加温成本
    heating_fuel_cost, heating_fuel_consumption = calculate_heating_cost(task, {
        'unloading_end_time': unloading_end_time,
        'load_departure_time': load_departure_time
    }, vessel)

    # 计算总燃油成本
    total_fuel_cost = (empty_fuel_cost + loaded_fuel_cost + loading_fuel_cost + unloading_fuel_cost +
                       ballast_waiting_cost + laden_waiting_cost +
                       load_departure_waiting_cost + completion_waiting_cost +
                       heating_fuel_cost + inter_voyage_waiting_cost)

    # 总燃油消耗
    total_fuel_consumption = (empty_fuel_consumption + loaded_fuel_consumption +
                              loading_fuel_consumption + unloading_fuel_consumption +
                              ballast_waiting_consumption + laden_waiting_consumption +
                              load_departure_waiting_consumption + completion_waiting_consumption +
                              heating_fuel_consumption + inter_voyage_waiting_consumption)

    # #计算任务收入
    if reference_plan is not None and reference_plan.get('task_revenue') is not None:
        task_revenue = reference_plan.get('task_revenue', 0)
    else:
        task_revenue = task.freight_rate * task.volume

    variable_cost = total_fuel_cost + port_cost  # 可变费用 = 燃油成本 + 港使费

    # 计算任务持续天数
    task_duration_days = round((completion_time - actual_departure) / 24, 2)

    result = {
        'task': task,
        'vessel_code': vessel.code,
        'task_id': task.id,
        'mother_demand_id': getattr(task, 'mother_demand_id', None) or '',
        'task_type': task.task_type,
        'load_port': task.load_port,
        'unload_port': task.unload_port,
        'volume': task.volume,
        'start_location': start_location,
        'final_location': task.unload_port,
        'oil_type': getattr(task, 'oil_type', ''),
        'heating_required': getattr(task, 'heating_required', ''),
        'cargo_priority': getattr(task, 'cargo_priority', None),

        # 时间窗口信息
        'earliest_load_time': task.earliest_load_time,
        'latest_load_time': task.latest_load_time,

        # 时间信息
        'departure_time': actual_departure,  # 实际出发时间
        'arrival_at_load': arrival_at_load_port,  # 到达装港
        'load_port_open_time': load_port_open_time,  # 港口开放时间
        'load_start_time': actual_load_start_time,  # 实际装载开始时间
        'loading_end_time': loading_end_time,  # 装载结束时间
        'load_departure_time': load_departure_time,  # 离开装货港时间
        'arrival_at_unload': arrival_at_unload_port,  # 到达卸港时间
        'unload_port_open_time': unload_port_open_time,  # 卸货港开放时间
        'unload_start_time': unload_start_time,  # 卸货开始时间
        'unloading_end_time': unloading_end_time,  # 卸货结束时间
        'completion_time': completion_time,  # 任务完成时间

        # 时长信息
        'empty_travel_time': empty_travel_time,  # 空载航行
        'port_closed_waiting_load': port_closed_waiting_load,  # 装货港等开放
        'queue_waiting_load': queue_waiting_load,  # 装货港排队
        'load_start_window_wait': load_start_window_wait,  # 排队后因靠泊窗继续等待
        'load_operation_window_wait': load_operation_window_wait,  # 装港靠泊窗总等待
        'loading_time': loading_time,  # 装载
        'load_departure_waiting': load_departure_waiting,  # 装货港离港等待
        'load_departure_window_wait': load_departure_window_wait,  # 装港离泊窗等待
        'loaded_travel_time': loaded_travel_time,  # 重载航行
        'port_closed_waiting_unload': port_closed_waiting_unload,  # 卸货港等开放
        'queue_waiting_unload': queue_waiting_unload,  # 卸货港排队
        'unload_start_window_wait': unload_start_window_wait,  # 排队后因靠泊窗继续等待
        'unload_operation_window_wait': unload_operation_window_wait,  # 卸港靠泊窗总等待
        'unloading_time': unloading_time,  # 卸载
        'completion_waiting': completion_waiting,  # 卸货港离港等待
        'unload_departure_window_wait': unload_departure_window_wait,  # 卸港离泊窗等待

        'load_waiting_time': load_waiting_time,  # 装货港总等待
        'unload_waiting_time': unload_waiting_time,  # 卸货港总等待
        'total_waiting_time': total_waiting_time,  # 总等待时间
        'task_duration_days': task_duration_days,

        # 港口靠离泊时间窗
        'load_port_window_start': load_arrival_constraint['window_start'],
        'load_port_window_end': load_arrival_constraint['window_end'],
        'unload_port_window_start': unload_arrival_constraint['window_start'],
        'unload_port_window_end': unload_arrival_constraint['window_end'],

        # 新增航次间等待信息
        'inter_voyage_waiting_time': inter_voyage_waiting_time,
        'inter_voyage_waiting_consumption': inter_voyage_waiting_consumption,
        'inter_voyage_waiting_cost': inter_voyage_waiting_cost,

        # 燃油消耗信息
        'empty_fuel_consumption': empty_fuel_consumption,
        'loaded_fuel_consumption': loaded_fuel_consumption,
        'loading_fuel_consumption': loading_fuel_consumption,
        'unloading_fuel_consumption': unloading_fuel_consumption,
        'ballast_waiting_consumption': ballast_waiting_consumption,  # 装货港空载等待
        'laden_waiting_consumption': laden_waiting_consumption,  # 卸货港重载等待
        'load_departure_waiting_consumption': load_departure_waiting_consumption,  # 装货港离港等待
        'completion_waiting_consumption': completion_waiting_consumption,  # 卸货港离港等待
        'heating_fuel_consumption': heating_fuel_consumption,
        'total_fuel_consumption': total_fuel_consumption,

        # 成本信息
        'empty_fuel_cost': empty_fuel_cost,
        'loaded_fuel_cost': loaded_fuel_cost,
        'loading_fuel_cost': loading_fuel_cost,
        'unloading_fuel_cost': unloading_fuel_cost,
        'ballast_waiting_cost': ballast_waiting_cost,  # 空载等待成本
        'laden_waiting_cost': laden_waiting_cost,  # 重载等待成本
        'load_departure_waiting_cost': load_departure_waiting_cost,  # 装货港离港等待成本
        'completion_waiting_cost': completion_waiting_cost,  # 卸货港离港等待成本
        'total_fuel_cost': total_fuel_cost,
        'port_cost': port_cost,
        'heating_fuel_cost': heating_fuel_cost,
        'task_revenue': task_revenue,
        'variable_cost': variable_cost,  # 可变成本

        # 评分相关
        'urgency_score': task.latest_load_time - target_load_time,
        'efficiency_score': 1000 - total_waiting_time * 2,
        'cost_score': -variable_cost  # 可变成本越低分数越高
    }

    if reference_plan:
        for metadata_key in (
            'optimized_empty_speed', 'optimized_loaded_speed', 'assigned_vessel',
            'order_code', 'speed_optimization_summary', 'cargo_priority'
        ):
            if metadata_key in reference_plan:
                result[metadata_key] = copy.deepcopy(reference_plan[metadata_key])

    result.update(build_region_adaptation_metadata(vessel, load_port, unload_port))
    refresh_region_adaptation_metrics(result, score_anchor=variable_cost)

    return result

def compute_global_infeasibility(task, vessels, ports=None, vessel_codes=None, distances=None,
                                 draft_data=None, port_to_mark_mapping=None, candidate_checks=None):
    """统一口径：计算未指派订单的结构化主因 failure_info。"""
    if vessel_codes is None:
        vessel_codes = [v.code for v in vessels]
    if port_to_mark_mapping is None and ports:
        port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    def _mk(code, summary, evidence=None, other_checks=None, example_vessel=None):
        return {
            'reason_code': code,
            'summary': summary,
            'evidence': evidence or {},
            'other_checks': other_checks or [],
            'example_vessel': example_vessel
        }

    normalized_checks = []
    for item in (candidate_checks or []):
        if isinstance(item, dict):
            row = dict(item)
            row.setdefault('scope', 'candidate')
            normalized_checks.append(row)

    if not vessels:
        return _mk(
            'other',
            '无法给出确定性硬约束主因：当前无可用船舶输入（detail=no_vessels）；建议检查船舶数据加载与过滤条件',
            evidence={'detail': 'no_vessels'},
            other_checks=normalized_checks
        )

    required_weight = float(getattr(task, 'volume', 0) or 0)
    latest_load_time = float(getattr(task, 'latest_load_time', 0) or 0)
    load_port_name = getattr(task, 'load_port', '')
    unload_port_name = getattr(task, 'unload_port', '')

    load_port = get_port_with_default(ports, load_port_name, vessel_codes) if ports else None
    unload_port = get_port_with_default(ports, unload_port_name, vessel_codes) if ports else None

    capacity_failed = []
    draft_failed = []
    no_route_failed = []
    distance_limit_failed = []
    speed_failed = []
    earliest_arrivals = []

    for vessel in vessels:
        available_time, vessel_location = vessel.get_available_time_at(getattr(task, 'earliest_load_time', 0) - 150)

        if vessel.dwt < required_weight:
            capacity_failed.append({'vessel': vessel, 'vessel_max_payload': float(vessel.dwt)})

        draft_blocked = False
        if draft_data:
            load_draft = _effective_port_draft(task, load_port, load_port_name)
            if load_draft is not None:
                try:
                    max_cargo_at_load = get_max_cargo_by_draft_limit(vessel.type, float(load_draft), draft_data)
                    if max_cargo_at_load < required_weight:
                        draft_blocked = True
                except (ValueError, TypeError):
                    pass
            unload_draft = _effective_port_draft(task, unload_port, unload_port_name)
            if unload_draft is not None:
                try:
                    max_cargo_at_unload = get_max_cargo_by_draft_limit(vessel.type, float(unload_draft), draft_data)
                    if max_cargo_at_unload < required_weight:
                        draft_blocked = True
                except (ValueError, TypeError):
                    pass
        if draft_blocked:
            draft_failed.append({'vessel': vessel})

        if not distances:
            continue

        distance = get_distance_between_ports(vessel_location, load_port_name, distances, port_to_mark_mapping)
        if distance is None:
            no_route_failed.append({'vessel': vessel, 'vessel_location': vessel_location})
            continue

        if distance > MAX_EMPTY_DISTANCE:
            distance_limit_failed.append({'vessel': vessel, 'distance': float(distance)})

        speed = getattr(vessel, 'ballast_speed', None) or 10.0
        travel_time = float(distance) / float(speed)
        earliest_arrival = float(available_time) + travel_time
        earliest_arrivals.append({
            'vessel': vessel,
            'available_time': float(available_time),
            'travel_time': float(travel_time),
            'distance': float(distance),
            'earliest_arrival': float(earliest_arrival)
        })

        remaining_time = float(latest_load_time) - float(available_time)
        required_speed = float('inf') if remaining_time <= 0 else float(distance) / remaining_time
        max_safe_speed = float(getattr(vessel, 'max_speed', speed) or speed)
        if required_speed > max_safe_speed:
            speed_failed.append({
                'vessel': vessel,
                'required_speed': float(required_speed),
                'max_safe_speed': float(max_safe_speed),
                'distance': float(distance),
                'remaining_time': float(remaining_time)
            })

    total_vessels = len(vessels)

    if len(capacity_failed) == total_vessels:
        sample = max(vessels, key=lambda x: x.dwt)
        return _mk(
            'capacity_issue',
            f"硬约束不可行：需求货量{required_weight:.1f}吨超过全船队最大载重{float(sample.dwt):.1f}吨（全船队口径，示例船 {sample.code}）",
            evidence={
                'required_weight': required_weight,
                'vessel_max_payload': float(sample.dwt),
                'all_vessels_insufficient': True,
                'units': {'weight': 'ton'}
            },
            other_checks=normalized_checks,
            example_vessel=sample.code
        )

    if draft_data and len(draft_failed) == total_vessels:
        return _mk(
            'draft_issue',
            f"硬约束不可行：全船队均受港口吃水限制，无法装载{required_weight:.1f}吨（装港 {load_port_name}，卸港 {unload_port_name}）",
            evidence={'required_weight': required_weight, 'load_port': load_port_name, 'unload_port': unload_port_name},
            other_checks=normalized_checks
        )

    if distances and len(no_route_failed) == total_vessels:
        return _mk(
            'no_route',
            "硬约束不可行：所有船舶到装货港的航路距离均未定义（全船队口径）",
            evidence={'reason_detail': f"route_missing({len(no_route_failed)}/{total_vessels})"},
            other_checks=normalized_checks
        )

    if distances and len(distance_limit_failed) == total_vessels:
        sample = min(distance_limit_failed, key=lambda x: x['distance'])
        return _mk(
            'distance_limit',
            f"硬约束不可行：最短空载距离{sample['distance']:.1f}海里仍超过限制{MAX_EMPTY_DISTANCE:.1f}海里（全船队口径，示例船 {sample['vessel'].code}）",
            evidence={'min_distance': sample['distance'], 'distance_limit': float(MAX_EMPTY_DISTANCE), 'units': {'distance': 'nm'}},
            other_checks=normalized_checks,
            example_vessel=sample['vessel'].code
        )

    if distances and speed_failed and len(speed_failed) == len(earliest_arrivals):
        sample = min(speed_failed, key=lambda x: x['required_speed'] - x['max_safe_speed'])
        return _mk(
            'speed_constraint',
            f"硬约束不可行：满足时间窗需航速{sample['required_speed']:.1f} > 最大安全航速{sample['max_safe_speed']:.1f}（全船队口径，示例船 {sample['vessel'].code}）",
            evidence={
                'required_speed': float(sample['required_speed']),
                'vessel_max_safe_speed': float(sample['max_safe_speed']),
                'distance': float(sample['distance']),
                'remaining_time': float(sample['remaining_time']),
                'units': {'speed': 'nm/h', 'distance': 'nm', 'time': 'h'}
            },
            other_checks=normalized_checks,
            example_vessel=sample['vessel'].code
        )

    if distances and earliest_arrivals:
        best = min(earliest_arrivals, key=lambda x: x['earliest_arrival'])
        if best['earliest_arrival'] > latest_load_time:
            return _mk(
                'time_window_conflict',
                f"硬约束不可行：全船队最早到达{best['earliest_arrival']:.1f}h > 最晚装货{latest_load_time:.1f}h（示例船 {best['vessel'].code}）",
                evidence={
                    'min_earliest_arrival': float(best['earliest_arrival']),
                    'latest_load_time': float(latest_load_time),
                    'example_vessel': best['vessel'].code
                },
                other_checks=normalized_checks,
                example_vessel=best['vessel'].code
            )

    validation_candidates = [c for c in normalized_checks if c.get('reason_code') == 'validation_failed']
    if validation_candidates and normalized_checks and len(validation_candidates) == len(normalized_checks):
        first = validation_candidates[0]
        vessel_id = first.get('candidate_vessel_id')
        insert_pos = first.get('candidate_insert_position')
        return _mk(
            'validation_failed',
            f"一致性校验失败：全候选插入均被拒绝（疑似插入构造/字段更新不一致）；示例：vessel={vessel_id}, pos={insert_pos}, msg={((first.get('evidence') or {}).get('validation_msg', ''))}",
            evidence=first.get('evidence', {}),
            other_checks=normalized_checks,
            example_vessel=vessel_id
        )

    return _mk(
        'other',
        '无法给出确定性硬约束主因：全船队未发现必然冲突（detail=no_deterministic_hard_constraint）；建议查看候选校验失败信息/插入构造一致性',
        evidence={'detail': 'no_deterministic_hard_constraint'},
        other_checks=normalized_checks
    )

def diagnose_vessel_task_infeasibility(vessel, task, ports, vessel_codes, distances=None, 
                                       draft_data=None, port_to_mark_mapping=None):
    """诊断船舶无法执行任务的具体原因"""
    reasons = []
    
    # 1.如果指定了船舶，检查是否为指定船舶
    if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
        assigned_vessels = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；', ',').replace(';', ',').split(',')
        assigned_vessels = [v.strip() for v in assigned_vessels if v.strip()]
        if not any(vessel.name == assigned or vessel.code == assigned for assigned in assigned_vessels):
            reasons.append("不在指定船舶列表中")
            return reasons  # 如果不在指定列表中，直接返回

    # 1b.指定船型豁免：与 is_vessel_suitable 对齐（用 is_vessel_type_specified 而非 allowed_vessels 非空）
    has_vessel_type_override = bool(getattr(task, 'is_vessel_type_specified', False))
    if has_vessel_type_override and vessel.code not in task.allowed_vessels:
        reasons.append("不在指定船型列表中")
        return reasons

    # 2.最大载重检查
    if not has_vessel_type_override and vessel.dwt < task.volume:
        reasons.append(f"载重不足(船舶载重{vessel.dwt}吨 < 任务货量{task.volume}吨)")

    # 4.检查港口是否允许该船舶
    load_port = get_port_with_default(ports, task.load_port, vessel_codes)
    unload_port = get_port_with_default(ports, task.unload_port, vessel_codes)

    if not has_vessel_type_override:
        if load_port and load_port.allowed_vessels:
            if vessel.code not in load_port.allowed_vessels:
                reasons.append(f"装货港{task.load_port}不允许该船舶类型")

        if unload_port and unload_port.allowed_vessels:
            if vessel.code not in unload_port.allowed_vessels:
                reasons.append(f"卸货港{task.unload_port}不允许该船舶类型")

        # 4b.锦城货盘港区准入
        if not jincheng_is_vessel_allowed(task, vessel, task.load_port):
            reasons.append(f"锦城规则：装货港{task.load_port}不接受该船型")
        if not jincheng_is_vessel_allowed(task, vessel, task.unload_port):
            reasons.append(f"锦城规则：卸货港{task.unload_port}不接受该船型")

    # 5.检查港口最大吃水限制（锦城任务走有效吃水覆盖）
    if not has_vessel_type_override and draft_data:
        load_draft = _effective_port_draft(task, load_port, task.load_port)
        if load_draft is not None:
            try:
                max_cargo_at_load = get_max_cargo_by_draft_limit(vessel.type, float(load_draft), draft_data)
                if max_cargo_at_load < task.volume:
                    reasons.append(f"装货港{task.load_port}吃水限制(最大载重{max_cargo_at_load:.0f}吨 < 任务货量{task.volume}吨)")
            except (ValueError, TypeError):
                pass

        unload_draft = _effective_port_draft(task, unload_port, task.unload_port)
        if unload_draft is not None:
            try:
                max_cargo_at_unload = get_max_cargo_by_draft_limit(vessel.type, float(unload_draft), draft_data)
                if max_cargo_at_unload < task.volume:
                    reasons.append(f"卸货港{task.unload_port}吃水限制(最大载重{max_cargo_at_unload:.0f}吨 < 任务货量{task.volume}吨)")
            except (ValueError, TypeError):
                pass

    # 6.检查时间窗口冲突（如果提供了distances）
    # 注意：即使有其他约束不满足，也检查时间窗口，因为时间窗口冲突是导致"无可行方案"的常见原因
    if distances:
        try:
            # 获取船舶当前位置和可用时间
            vessel_available_time, vessel_location = vessel.get_available_time_at(task.earliest_load_time - 150)
            
            # 计算空载航行时间
            if port_to_mark_mapping is None:
                port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)
            
            # 7.新增：检查空载距离是否超过300海里
            empty_distance = get_distance_between_ports(
                vessel_location, task.load_port, distances, port_to_mark_mapping
            )
            if empty_distance is not None and empty_distance > MAX_EMPTY_DISTANCE:
                reasons.append(f"空载距离过远(从{vessel_location}到{task.load_port}距离{empty_distance:.0f}海里 > {MAX_EMPTY_DISTANCE}海里限制)")
            
            empty_travel_time, _, _ = calculate_travel_time_and_cost(
                vessel_location, task.load_port, vessel, is_loaded=False, 
                distances=distances, cargo_weight=0, 
                port_to_navigation_mark_mapping=port_to_mark_mapping
            )
            
            # 计算最早到达时间
            earliest_arrival = vessel_available_time + empty_travel_time
            
            if earliest_arrival > task.latest_load_time:
                reasons.append(f"时间窗口冲突(最早到达{earliest_arrival:.1f}h > 最晚装货{task.latest_load_time:.1f}h)")
        except Exception:
            pass  # 如果计算失败，不添加时间窗口原因
    
    return reasons if reasons else ["未知原因"]

def diagnose_all_vessels_infeasibility(task, vessels, ports, vessel_codes, distances=None, 
                                       draft_data=None, port_to_mark_mapping=None):
    """兼容接口：返回统一主因summary的单元素列表。"""
    failure_info = compute_global_infeasibility(
        task, vessels, ports, vessel_codes, distances, draft_data, port_to_mark_mapping
    )
    return [failure_info.get('summary', 'unassigned')]

def is_vessel_suitable(vessel, task, ports, vessel_codes, draft_data=None, 
                       distances=None, port_to_mark_mapping=None):
    """检查船舶是否适合执行任务
    
    新增参数：
        distances: 距离字典，用于检查空载距离约束
        port_to_mark_mapping: 港口到航标映射
    """
    # 1.如果指定了船舶，跳过所有可行性检查，直接判断是否为指定船舶
    if hasattr(task, 'assigned_vessel') and task.assigned_vessel is not None:
        # 支持多个指定船舶
        assigned_vessels = str(task.assigned_vessel).replace('、', ',').replace('，', ',').replace('；', ',').replace(';',
                                                                                                        ',').split(',')
        assigned_vessels = [v.strip() for v in assigned_vessels if v.strip()]

        # 如果当前船舶在指定船舶列表中，直接返回True,跳过所有其他检查
        for assigned in assigned_vessels:
            if vessel.name == assigned or vessel.code == assigned:
                return True
        return False  # 不在指定船舶列表中

    # 1b.指定船型豁免：命中即跳过码头黑名单 / 载重 / 吃水 / 锦城港区准入
    # 时间窗、不可用段、空载距离仍然校验（在下方第 6/7 步）
    # 关键：用 is_vessel_type_specified 而非 allowed_vessels 是否非空——
    #      算例未指定时 data_loader 会把 allowed_vessels 默认填成全集，不能据此判断是否豁免
    has_vessel_type_override = bool(getattr(task, 'is_vessel_type_specified', False))
    if has_vessel_type_override and vessel.code not in task.allowed_vessels:
        return False

    # 2.最大载重检查
    if not has_vessel_type_override and vessel.dwt < task.volume:
        return False

    # 4.检查港口是否允许该船舶
    load_port = get_port_with_default(ports, task.load_port, vessel_codes)
    unload_port = get_port_with_default(ports, task.unload_port, vessel_codes)

    if not has_vessel_type_override:
        if load_port and load_port.allowed_vessels:
            if vessel.code not in load_port.allowed_vessels:
                return False

        if unload_port and unload_port.allowed_vessels:
            if vessel.code not in unload_port.allowed_vessels:
                return False

        # 4b.锦城货盘专用港区准入（仅 task_type='yuanhaijingcheng' 时生效）
        if not jincheng_is_vessel_allowed(task, vessel, task.load_port):
            return False
        if not jincheng_is_vessel_allowed(task, vessel, task.unload_port):
            return False

    # 5.检查港口最大吃水限制（锦城任务走有效吃水覆盖）
    if not has_vessel_type_override and draft_data:
        load_draft = _effective_port_draft(task, load_port, task.load_port)
        if load_draft is not None:
            try:
                max_cargo_at_load = get_max_cargo_by_draft_limit(vessel.type, float(load_draft), draft_data)
                if max_cargo_at_load < task.volume:
                    return False
            except (ValueError, TypeError):
                pass

        unload_draft = _effective_port_draft(task, unload_port, task.unload_port)
        if unload_draft is not None:
            try:
                max_cargo_at_unload = get_max_cargo_by_draft_limit(vessel.type, float(unload_draft), draft_data)
                if max_cargo_at_unload < task.volume:
                    return False
            except (ValueError, TypeError):
                pass

    # 6.新增：检查空载距离是否超过300海里
    if distances:
        try:
            # 获取船舶当前位置
            vessel_available_time, vessel_location = vessel.get_available_time_at(task.earliest_load_time - 150)
            
            if port_to_mark_mapping is None:
                port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)
            
            empty_distance = get_distance_between_ports(
                vessel_location, task.load_port, distances, port_to_mark_mapping
            )
            if empty_distance is not None and empty_distance > MAX_EMPTY_DISTANCE:
                return False
        except Exception:
            pass  # 如果计算失败，不因此拒绝

    # 7.不可用时段保守剪枝
    # 若装货时间窗 [earliest_load_time, latest_load_time] 完全落在某个不可用段内，
    # 无论选哪个装货时间点都必然冲突，直接淘汰。
    # 其它情况（部分重叠、装货在前但航行跨入时段）由插入阶段的精确判定处理。
    if getattr(vessel, 'unavailable_periods', None):
        if vessel.is_window_fully_inside_unavailable(
            task.earliest_load_time, task.latest_load_time
        ):
            return False

    return True

def find_all_vessel_options_for_task(vessel, vessels, task,
                                     ports, distances, port_to_mark_mapping=None):
    """为船舶找到执行任务的所有可行选项"""
    if port_to_mark_mapping is None:
        port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    # 获取vessel_codes
    vessel_codes = [v.code for v in vessels]

    all_options = []
    # 尝试多个可能的装货时间点
    time_window = task.latest_load_time - task.earliest_load_time
    test_points = []

    if time_window <= 24:
        test_points = [task.earliest_load_time,
                       task.earliest_load_time + time_window / 5,
                       task.earliest_load_time + time_window * 2 / 5,
                       task.earliest_load_time + time_window * 3 / 5,
                       task.earliest_load_time + time_window * 4 / 5,
                       task.latest_load_time]
    else:
        step = min(24, time_window / 10)
        current = task.earliest_load_time
        while current <= task.latest_load_time:
            test_points.append(current)
            current += step
        if test_points[-1] < task.latest_load_time:
            test_points.append(task.latest_load_time)

    for target_load_time in test_points:
        # 获取船舶在这个时间的可用性
        vessel_available_time, vessel_location = vessel.get_available_time_at(target_load_time - 150)

        # 新增：检查空载距离是否超过300海里
        empty_distance = get_distance_between_ports(
            vessel_location, task.load_port, distances, port_to_mark_mapping
        )
        if empty_distance is not None and empty_distance > MAX_EMPTY_DISTANCE:
            continue  # 空载距离超过300海里，跳过该选项

        # 从当前可用位置计算任务执行计划
        plan = calculate_optimal_departure_time_from_location(
            vessel, vessel_codes, task, ports, distances, vessel_location,
            vessel_available_time, target_load_time, port_to_mark_mapping
        )

        if plan is None:
            continue

        # 检查船舶是否可以在这个时间段执行任务（不实际插入）
        can_insert, _, msg = vessel.can_insert_task_at_position(plan, None, ports, distances,
                                                                vessel_codes, port_to_mark_mapping)

        if can_insert:
            all_options.append(plan)

    return all_options

def calculate_task_cost(plan, ports, vessel_codes):
    """计算任务成本"""
    # 1.油耗成本
    fuel_cost_breakdown = calculate_fuel_cost(plan)
    total_fuel_cost = fuel_cost_breakdown['total_fuel_cost']

    # 2.港口成本
    load_port = get_port_with_default(ports, plan['load_port'], vessel_codes)
    unload_port = get_port_with_default(ports, plan['unload_port'], vessel_codes)
    port_cost = load_port.port_dues + unload_port.port_dues

    # 任务总成本 = 油耗成本 + 港口成本
    task_cost = total_fuel_cost + port_cost

    return {
        'task_cost': task_cost,
        'fuel_cost': total_fuel_cost,
        'port_cost': port_cost,
        'fuel_cost_breakdown': fuel_cost_breakdown
    }

def calculate_fuel_cost(plan):
    """计算任务的全面油耗成本（包含10种油耗情况）"""
    # 1-4. 航行和作业油耗
    ballast_sailing_cost = plan.get('empty_fuel_cost', 0)
    laden_sailing_cost = plan.get('loaded_fuel_cost', 0)
    loading_operation_cost = plan.get('loading_fuel_cost', 0)
    unloading_operation_cost = plan.get('unloading_fuel_cost', 0)

    # 5-8. 等待油耗
    ballast_waiting_cost = plan.get('ballast_waiting_cost', 0)  # 装货港空载等待
    laden_waiting_cost = plan.get('laden_waiting_cost', 0)  # 卸货港重载等待
    load_departure_waiting_cost = plan.get('load_departure_waiting_cost', 0)  # 装货港离港等待
    completion_waiting_cost = plan.get('completion_waiting_cost', 0)  # 卸货港离港等待

    # 9. 加温油耗成本
    heating_fuel_cost = plan.get('heating_fuel_cost', 0)

    # 10. 航次间等待油耗成本（新增）
    inter_voyage_waiting_cost = plan.get('inter_voyage_waiting_cost', 0)

    total_fuel_cost = (ballast_sailing_cost + laden_sailing_cost +
                       loading_operation_cost + unloading_operation_cost +
                       ballast_waiting_cost + laden_waiting_cost +
                       load_departure_waiting_cost + completion_waiting_cost +
                       heating_fuel_cost + inter_voyage_waiting_cost)

    return {
        'ballast_sailing_cost': ballast_sailing_cost,
        'laden_sailing_cost': laden_sailing_cost,
        'loading_operation_cost': loading_operation_cost,
        'unloading_operation_cost': unloading_operation_cost,
        'ballast_waiting_cost': ballast_waiting_cost,
        'laden_waiting_cost': laden_waiting_cost,
        'load_departure_waiting_cost': load_departure_waiting_cost,
        'completion_waiting_cost': completion_waiting_cost,
        'heating_fuel_cost': heating_fuel_cost,
        'inter_voyage_waiting_cost': inter_voyage_waiting_cost,  # 新增
        'total_fuel_cost': total_fuel_cost
    }


def validate_plan_port_operation_constraints(plan, ports, vessel_codes):
    """校验计划中的靠泊开始/离泊节点是否落在港口允许时间窗内。"""
    load_port = get_port_with_default(ports, plan['load_port'], vessel_codes)
    unload_port = get_port_with_default(ports, plan['unload_port'], vessel_codes)

    checks = [
        ('装货开始', plan.get('load_start_time', 0), load_port),
        ('装港离泊', plan.get('load_departure_time', 0), load_port),
        ('卸货开始', plan.get('unload_start_time', 0), unload_port),
        ('卸港离泊', plan.get('completion_time', 0), unload_port),
    ]

    for event_name, event_time, port in checks:
        window_start, window_end = get_port_operation_window(port)
        if not is_time_in_port_window(event_time, window_start, window_end):
            port_name = getattr(port, 'port_name', '') or plan.get('load_port', '')
            return False, (
                f"{event_name}不在港口允许时间窗内：港口{port_name}，"
                f"时刻{event_time:.1f}h，不在[{window_start:.1f}, {window_end:.1f})"
            )

    return True, "可行"

def calculate_heating_cost(task, plan, vessel):
    """计算加温油耗成本"""
    if not getattr(task, 'heating_required', False):
        return 0, 0  # 不需要加温，返回0成本和0消耗

    # 加温时间 = 卸货完成时间 - 装货完成离港时间
    heating_time_hours = plan['unloading_end_time'] - plan['load_departure_time']
    heating_time_days = heating_time_hours / 24

    # 加温油耗：10吨/天 * 加温天数
    heating_fuel_consumption = 10.0 * heating_time_days
    heating_fuel_cost = heating_fuel_consumption * vessel.fuel_price

    return heating_fuel_cost, heating_fuel_consumption

def calculate_actual_scheduling_period_hours(solution, vessels):
    """计算实际调度周期（小时）：从调度开始到所有任务中最晚结束时间

    Args:
        solution: 调度方案，格式为 {vessel_code: [plans]} 或 schedule dict
        vessels: 船舶列表

    Returns:
        实际调度周期（小时），如果没有任务则返回默认30*24
    """
    max_completion_time = 0
    has_tasks = False

    for key, plans in solution.items():
        if key == 'unscheduled':
            continue
        if not plans:
            continue
        for plan in plans:
            has_tasks = True
            completion_time = plan.get('completion_time', 0)
            if completion_time > max_completion_time:
                max_completion_time = completion_time

    if not has_tasks:
        return 30 * 24  # 无任务时使用默认30天

    return max_completion_time


def calculate_total_fixed_cost(vessels, actual_period_days=30):
    """计算所有船舶的固定成本（无论是否被使用）

    Args:
        vessels: 船舶列表
        actual_period_days: 实际调度周期天数（默认30天，现改为实际调度周期）
    """
    total_fixed_cost = 0
    actual_period_hours = actual_period_days * 24

    for vessel in vessels:
        costable_days = calculate_vessel_costable_hours(vessel, 0, actual_period_hours) / 24
        vessel_fixed_cost = vessel.daily_fixed_cost * costable_days
        total_fixed_cost += vessel_fixed_cost

    return total_fixed_cost

def calculate_task_revenue(task):
    """收益 = 运价（元/吨） × 货量（吨）"""
    if hasattr(task, 'freight_rate') and task.freight_rate is not None:
        return task.freight_rate * task.volume
    return 0

def validate_single_vessel_consistency(vessel):
    """验证单个船舶调度的一致性"""
    errors = []

    if not vessel.schedule:
        return {'is_valid': True, 'errors': []}

    # 检查时间顺序
    for i in range(len(vessel.schedule)):
        current_task = vessel.schedule[i]

        # 检查任务内部时间逻辑
        if current_task['departure_time'] >= current_task['completion_time']:
            errors.append(f"任务{current_task['task_id']}时间逻辑错误")

        if i == 0:
            # 第一个任务，检查是否从船舶当前位置开始
            if current_task.get('start_location') != vessel.eta_terminal:
                errors.append(f"第一个任务{current_task['task_id']}起始位置错误")

            # 检查是否太早开始
            if current_task['departure_time'] < vessel.eta:
                errors.append(f"任务{current_task['task_id']}开始时间早于船舶可用时间")
        else:
            # 后续任务
            prev_task = vessel.schedule[i - 1]

            # 检查位置连续性
            if current_task.get('start_location') != prev_task.get('final_location'):
                errors.append(f"任务{current_task['task_id']}起始位置与前一任务终点不匹配")

            # 检查时间连续性
            if current_task['departure_time'] < prev_task['completion_time']:
                errors.append(f"任务{current_task['task_id']}开始时间早于前一任务结束")

    return {
        'is_valid': len(errors) == 0,
        'errors': errors
    }

def validate_schedule_consistency(vessels, schedule):
    """验证调度方案的一致性"""
    total_position_errors = 0
    total_time_conflicts = 0
    detailed_errors = []

    # 如果传入了vessels，使用vessels的schedule
    if vessels:
        for vessel in vessels:
            if not vessel.schedule:
                continue

            # 验证位置连续性
            for i in range(len(vessel.schedule)):
                current_task = vessel.schedule[i]

                if i == 0:
                    # 第一个任务，检查是否从船舶当前位置开始
                    expected_start = vessel.eta_terminal
                else:
                    # 后续任务，检查是否从前一个任务的结束位置开始
                    prev_task = vessel.schedule[i - 1]
                    expected_start = prev_task['final_location']

                    # 同时检查时间连续性
                    if current_task['departure_time'] < prev_task['completion_time']:
                        total_time_conflicts += 1
                        detailed_errors.append({
                            'type': 'time_conflict',
                            'vessel': vessel.id,
                            'task1': prev_task['task_id'],
                            'task2': current_task['task_id'],
                            'prev_end': prev_task['completion_time'],
                            'curr_start': current_task['departure_time']
                        })

                actual_start = current_task.get('start_location')
                if actual_start != expected_start:
                    total_position_errors += 1
                    detailed_errors.append({
                        'type': 'position_error',
                        'vessel': vessel.code,
                        'task': current_task['task_id'],
                        'expected': expected_start,
                        'actual': actual_start
                    })
    else:
        # 使用schedule字典
        for vessel_code, plans in schedule.items():
            if not plans:
                continue

            # 验证位置连续性
            for i in range(len(plans)):
                current_task = plans[i]

                if i == 0:
                    # 第一个任务，无法验证初始位置（没有vessel信息）
                    pass
                else:
                    # 后续任务，检查是否从前一个任务的结束位置开始
                    prev_task = plans[i - 1]
                    expected_start = prev_task['final_location']

                    # 同时检查时间连续性
                    if current_task['departure_time'] < prev_task['completion_time']:
                        total_time_conflicts += 1
                        detailed_errors.append({
                            'type': 'time_conflict',
                            'vessel': vessel_code,
                            'task1': prev_task['task_id'],
                            'task2': current_task['task_id'],
                            'prev_end': prev_task['completion_time'],
                            'curr_start': current_task['departure_time']
                        })

                    actual_start = current_task.get('start_location')
                    if actual_start != expected_start:
                        total_position_errors += 1
                        detailed_errors.append({
                            'type': 'position_error',
                            'vessel': vessel_code,
                            'task': current_task['task_id'],
                            'expected': expected_start,
                            'actual': actual_start
                        })

    return {
        'position_errors': total_position_errors,
        'time_conflicts': total_time_conflicts,
        'detailed_errors': detailed_errors,
        'is_valid': total_position_errors == 0 and total_time_conflicts == 0
    }

def validate_all_vessels_consistency(schedule):
    """验证所有船舶的调度一致性"""
    total_position_errors = 0
    total_time_conflicts = 0
    detailed_errors = []

    for vessel_code, plans in schedule.items():
        if not plans:
            continue

        for i, current_task in enumerate(plans):
            if i == 0:
                continue

            prev_task = plans[i - 1]

            # 检查时间连续性
            expected_start = prev_task.get('final_location')

            if current_task['departure_time'] < prev_task['completion_time']:
                total_time_conflicts += 1
                detailed_errors.append({
                    'type': 'time_conflict',
                    'vessel': vessel_code,
                    'task1': prev_task['task_id'],
                    'task2': current_task['task_id'],
                    'prev_end': prev_task['completion_time'],
                    'curr_start': current_task['departure_time']
                })

            actual_start = current_task.get('start_location')
            if actual_start != expected_start:
                total_position_errors += 1
                detailed_errors.append({
                    'type': 'position_error',
                    'vessel': vessel_code,
                    'task': current_task['task_id'],
                    'expected': expected_start,
                    'actual': actual_start
                })

    return {
        'position_errors': total_position_errors,
        'time_conflicts': total_time_conflicts,
        'detailed_errors': detailed_errors,
        'is_valid': total_position_errors == 0 and total_time_conflicts == 0
    }

def evaluate_vessel_option_with_cost_filter(vessel, task, plan, ports, distances,
                                            scheduling_mode, vessels, draft_data=None):
    """评估船舶选项并应用成本过滤"""
    vessel_codes = [v.code for v in vessels]

    cost_result = calculate_task_cost(plan, ports, vessel_codes)
    cost = cost_result['task_cost']
    revenue = calculate_task_revenue(task)
    region_bonus = refresh_region_adaptation_metrics(plan, score_anchor=cost)
    effective_cost = cost - region_bonus

    # 计算港口约束下的实际最大载重
    actual_max_cargo = vessel.dwt

    if draft_data and vessel.type in draft_data:
        load_port = get_port_with_default(ports, task.load_port, vessel_codes)
        unload_port = get_port_with_default(ports, task.unload_port, vessel_codes)

        load_draft = _effective_port_draft(task, load_port, task.load_port)
        if load_draft is not None:
            load_max = get_max_cargo_by_draft_limit(
                vessel.type, load_draft, draft_data)
            actual_max_cargo = min(actual_max_cargo, load_max)

        unload_draft = _effective_port_draft(task, unload_port, task.unload_port)
        if unload_draft is not None:
            unload_max = get_max_cargo_by_draft_limit(
                vessel.type, unload_draft, draft_data)
            actual_max_cargo = min(actual_max_cargo, unload_max)

    # 基于实际最大载重的利用率评分
    utilization_score = 0
    if actual_max_cargo > 0:
        utilization_rate = task.volume / actual_max_cargo

        if utilization_rate < 0.4:
            utilization_score = -1000000
        elif 0.4 <= utilization_rate < 0.5:
            utilization_score = -500000
        elif 0.5 <= utilization_rate < 0.6:
            utilization_score = -300000
        elif 0.6 <= utilization_rate < 0.7:
            utilization_score = 0
        elif 0.7 <= utilization_rate < 0.8:
            utilization_score = 300000
        elif 0.8 <= utilization_rate < 0.9:
            utilization_score = 500000
        else:
            utilization_score = 1000000

    # 根据调度模式计算得分
    if scheduling_mode == SchedulingMode.MIN_COST:
        base_score = -effective_cost + utilization_score  # 软约束通过等效成本折减体现
        score = base_score + plan['efficiency_score'] + plan['urgency_score']

    elif scheduling_mode == SchedulingMode.MIN_VESSELS:
        vessel_usage_bonus = 500000 if vessel.is_used else 0
        current_utilization = len(vessel.schedule) / 5
        utilization_bonus = current_utilization * 500000
        priority_bonus = vessel.priority * 100000

        base_score = -effective_cost + utilization_score
        score = base_score + vessel_usage_bonus + utilization_bonus + priority_bonus

    elif scheduling_mode == SchedulingMode.MAX_UTILIZATION:
        vessel_usage_bonus = -500 if vessel.is_used else 500
        current_load = len(vessel.schedule)
        load_penalty = current_load * 500

        base_score = -effective_cost + utilization_score
        score = base_score + vessel_usage_bonus - load_penalty

    elif scheduling_mode == SchedulingMode.MAX_TCE:
        # 最大化TCE：优先选择收入高、成本低、执行时间短的方案
        task_duration_days = plan.get('task_duration_days', 1)
        if task_duration_days <= 0:
            task_duration_days = 1
        # 单航次TCE = (收入 - 变动成本) / 航次天数
        voyage_tce = (revenue - effective_cost) / task_duration_days
        # 以TCE为主要评分，同时考虑载重利用率
        score = voyage_tce + utilization_score

    return {
        'vessel': vessel,
        'plan': plan,
        'cost': cost,  # 返回原始成本用于显示
        'effective_cost': effective_cost,
        'revenue': revenue,
        'region_adaptation_bonus': region_bonus,
        'score': score
    }, "可行"

def _resolve_fuel_price(vessel):
    """获取船舶燃油单价；若属性缺失则记录默认值使用并回退到全局默认。"""
    fuel_price = getattr(vessel, 'fuel_price', None)
    if fuel_price is None:
        record_default_value_usage(
            '船舶', getattr(vessel, 'code', getattr(vessel, 'name', '未知')),
            '燃油单价（元/吨）', DEFAULT_FUEL_PRICE,
        )
        return DEFAULT_FUEL_PRICE
    return fuel_price


def calculate_fleet_tce(schedule, vessels, reference_date, historical_tce_data):
    """计算船队平均TCE"""
    import calendar

    SCHEDULING_PERIOD_HOURS = calculate_actual_scheduling_period_hours(schedule, vessels)  # 实际调度周期

    # 获取当月信息
    year = reference_date.year
    month = reference_date.month
    days_in_month = calendar.monthrange(year, month)[1]
    current_day = reference_date.day
    remaining_days = days_in_month - current_day + 1

    vessel_tce_dict = {}
    used_vessel_tces = []

    for vessel in vessels:
        plans = schedule.get(vessel.code, [])
        fuel_price = _resolve_fuel_price(vessel)

        # 获取历史TCE×天数
        historical_code = getattr(vessel, 'source_code', vessel.code)
        historical_tce_days = historical_tce_data.get(historical_code, 0)

        if not plans:
            # 空船：计算整个周期的空闲燃油消耗
            # 从周期开始（0）或船舶可用时间（vessel.eta）到周期结束
            period_start = max(0, vessel.eta if vessel.eta else 0)
            idle_cost = calculate_vessel_idle_cost(
                vessel, period_start, SCHEDULING_PERIOD_HOURS, vessel.ballast_idle_cons
            )['cost']

            # 空船没有收入，只有空闲成本
            total_revenue = 0
            total_variable_cost_with_idle = idle_cost
        else:
            # 计算算法部分的TCE
            total_revenue = sum(plan.get('task_revenue', 0) for plan in plans)
            total_variable_cost = sum(plan.get('variable_cost', 0) for plan in plans)

            # 计算第一个任务的前置等待成本（从周期开始或船舶可用时间到第一个任务开始）
            # 注意：inter_voyage_waiting_cost 已经包含在任务成本中，但为了统一口径，
            # 我们重新计算从 period_start 到第一个任务开始的前置等待成本
            # 由于 inter_voyage_waiting_cost 可能不完整（只覆盖了从 earliest_start 到 departure_time），
            # 我们使用完整的前置等待成本来确保统一口径
            first_task_start = plans[0]['departure_time']
            period_start = max(0, vessel.eta if vessel.eta else 0)
            pre_task_idle_cost = 0
            if first_task_start > period_start:
                pre_task_idle_cost = calculate_vessel_idle_cost(
                    vessel, period_start, first_task_start, vessel.ballast_idle_cons
                )['cost']
                # 减去第一个任务中已经包含的 inter_voyage_waiting_cost，避免重复计算
                first_task_inter_voyage_cost = plans[0].get('inter_voyage_waiting_cost', 0)
                if first_task_inter_voyage_cost > 0:
                    # 只减去重叠部分，但为了简化，我们直接减去整个 inter_voyage_waiting_cost
                    # 因为 inter_voyage_waiting_cost 已经包含在 total_variable_cost 中
                    total_variable_cost -= first_task_inter_voyage_cost

            # 计算月末等待成本（使用 ballast_idle_cons）
            last_task_end = plans[-1]['completion_time']
            post_task_idle_cost = 0
            if last_task_end < SCHEDULING_PERIOD_HOURS:
                post_task_idle_cost = calculate_vessel_idle_cost(
                    vessel, last_task_end, SCHEDULING_PERIOD_HOURS, vessel.ballast_idle_cons
                )['cost']

            # 总可变成本包含前置等待成本和月末等待成本
            total_variable_cost_with_idle = total_variable_cost + pre_task_idle_cost + post_task_idle_cost

        algorithm_tce = (total_revenue - total_variable_cost_with_idle) / remaining_days if remaining_days > 0 else 0

        # 算法部分的TCE × 剩余天数
        algorithm_tce_days = algorithm_tce * remaining_days

        # 月度TCE = (历史部分 + 算法部分) / 当月天数
        vessel_monthly_tce = (historical_tce_days + algorithm_tce_days) / days_in_month

        vessel_tce_dict[vessel.code] = vessel_monthly_tce
        used_vessel_tces.append(vessel_monthly_tce)

    # 船队平均TCE
    fleet_tce = sum(used_vessel_tces) / len(used_vessel_tces) if used_vessel_tces else 0

    return fleet_tce, vessel_tce_dict


def detect_vessel_type_overrides(task, vessel, ports, vessel_codes, draft_data=None):
    """事后推断：因订单"指定船型"豁免了哪些原本会拦截的约束。

    返回字符串列表，每条形如：
      "装港PXX原本禁止船型YY"
      "载重超限：船舶DWT 50000 < 货量 60000"
      "装港PXX吃水限制最大载重 45000 < 货量 60000"

    若订单未指定船型、或指定船型但所有原约束本就满足，返回空列表。
    """
    # 用 is_vessel_type_specified 判断"算例真的指定了"——data_loader 在未指定时会把
    # allowed_vessels 默认填成全集，不能凭 allowed_vessels 是否非空来判断
    if not getattr(task, 'is_vessel_type_specified', False):
        return []
    if vessel.code not in (task.allowed_vessels or []):
        return []

    overrides = []

    # 载重
    try:
        if float(vessel.dwt) < float(task.volume):
            overrides.append(f"载重超限：船舶DWT {float(vessel.dwt):.0f} < 货量 {float(task.volume):.0f}")
    except (TypeError, ValueError):
        pass

    load_port = get_port_with_default(ports, task.load_port, vessel_codes)
    unload_port = get_port_with_default(ports, task.unload_port, vessel_codes)

    # 港口船型黑名单
    if load_port and load_port.allowed_vessels and vessel.code not in load_port.allowed_vessels:
        overrides.append(f"装港{task.load_port}原本不接受船型{vessel.code}")
    if unload_port and unload_port.allowed_vessels and vessel.code not in unload_port.allowed_vessels:
        overrides.append(f"卸港{task.unload_port}原本不接受船型{vessel.code}")

    # 锦城港区准入
    if not jincheng_is_vessel_allowed(task, vessel, task.load_port):
        overrides.append(f"锦城规则：装港{task.load_port}原本不接受该船型")
    if not jincheng_is_vessel_allowed(task, vessel, task.unload_port):
        overrides.append(f"锦城规则：卸港{task.unload_port}原本不接受该船型")

    # 吃水
    if draft_data:
        load_draft = _effective_port_draft(task, load_port, task.load_port)
        if load_draft is not None:
            try:
                max_at_load = get_max_cargo_by_draft_limit(vessel.type, float(load_draft), draft_data)
                if max_at_load < float(task.volume):
                    overrides.append(
                        f"装港{task.load_port}吃水限制最大载重 {max_at_load:.0f} < 货量 {float(task.volume):.0f}"
                    )
            except (TypeError, ValueError):
                pass
        unload_draft = _effective_port_draft(task, unload_port, task.unload_port)
        if unload_draft is not None:
            try:
                max_at_unload = get_max_cargo_by_draft_limit(vessel.type, float(unload_draft), draft_data)
                if max_at_unload < float(task.volume):
                    overrides.append(
                        f"卸港{task.unload_port}吃水限制最大载重 {max_at_unload:.0f} < 货量 {float(task.volume):.0f}"
                    )
            except (TypeError, ValueError):
                pass

    return overrides
