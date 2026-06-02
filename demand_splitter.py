# -*- coding: utf-8 -*-

"""
货源拆分引擎
将母货盘（is_splittable=True）拆分为多个子任务，每个子任务分配一条船。

核心流程（对应流程图）：
  1. 读取母需求列表，按货源优先级排序
  2. 对每个母需求：按载期窗口筛选候选船 → 预估单航次成本 → MILP 求解最低成本组合
  3. 生成子任务，挂载至现有调度执行层

设计原则：
  - 子任务的数据结构与普通 Task 完全兼容，可无缝进入现有调度流程
  - 选船目标：总成本最低（空驶燃油 + 重载燃油 + 装卸油耗 + 港使费）
  - 每个子任务的货量不超过该船在该港的吃水限制载量，不低于业务规则下限
  - 求解方式：优先使用 PuLP + Gurobi 求解 MILP，异常时回退 CBC
"""

import copy
from models import Task
from utils import (
    get_max_cargo_by_draft_limit,
    get_port_with_default,
    create_port_to_navigation_mark_mapping,
)
from evaluator import (
    get_distance_between_ports,
    calculate_optimal_departure_time_from_location,
)
from jincheng_rules import (
    is_vessel_allowed_at_port,
    get_effective_max_draft,
    get_min_cargo_at_port,
    is_preferred_combo,
    is_jincheng_task,
    get_vessel_family,
    PREFERRED_COMBO_COST_DISCOUNT,
    PREFERRED_COMBO_DWT_TIEBREAK_DISCOUNT,
)

# 空载距离限制（海里），与 evaluator.py 保持一致
MAX_EMPTY_DISTANCE = 1000


# =============================================================================
# Step 1: 生成候选 (船舶, 装港, 最大装载量, 最小装载量)
# =============================================================================

def generate_candidates(mother_task, vessels, ports, draft_data,
                        distances, port_to_mark_mapping):
    """
    为母货盘生成所有可行的候选项。

    每个候选项 = 一条船在某个装港能执行一次航次的信息：
      - vessel: 船舶对象
      - port: 装港名称
      - max_cargo: 该船在该港的吃水限制最大装载量
      - min_cargo: 业务规则要求的最低装载量
      - est_arrival: 预估到达装港的时间（小时）
      - empty_distance: 空驶距离（海里）
      - port_preference_bonus: 港口偏好加分

    Args:
        mother_task: 母货盘 Task 对象（is_splittable=True）
        vessels: 全部船舶列表
        ports: 港口字典
        draft_data: 吃水表数据
        distances: 距离字典
        port_to_mark_mapping: 港口到航标名映射

    Returns:
        list[dict]: 候选项列表，按最大装载量降序排列
    """
    candidates = []

    # 确定可选装港列表
    split_ports = mother_task.split_ports if mother_task.split_ports else [mother_task.load_port]

    # 获取卸港对象及其吃水限制（所有候选共用）
    unload_port_obj = get_port_with_default(ports, mother_task.unload_port, [v.code for v in vessels])
    unload_sheet6_draft = None
    if unload_port_obj and hasattr(unload_port_obj, 'max_draft') and unload_port_obj.max_draft:
        try:
            unload_sheet6_draft = float(unload_port_obj.max_draft)
        except (ValueError, TypeError):
            pass
    unload_effective_draft = get_effective_max_draft(
        mother_task, mother_task.unload_port, unload_sheet6_draft
    )

    # 指定船型豁免：母订单指定了船型 -> 跳过港口黑名单 / 锦城港区准入 / 吃水限制
    # 时间窗、空载距离仍然校验
    # 关键：用 is_vessel_type_specified 而非 allowed_vessels 是否非空——
    #      未指定时 data_loader 会把 allowed_vessels 默认填成全集
    has_vessel_type_override = bool(getattr(mother_task, 'is_vessel_type_specified', False))

    for vessel in vessels:
        # 过滤：船型须在允许列表中（这是"指定船型必须命中"的规则，永远生效）
        if mother_task.allowed_vessels and vessel.code not in mother_task.allowed_vessels:
            continue

        # 锦城规则：卸港准入
        if not has_vessel_type_override:
            if not is_vessel_allowed_at_port(mother_task, vessel, mother_task.unload_port):
                continue

        # 获取船舶可用时间和位置
        available_time, available_location = vessel.get_available_time_at(
            mother_task.earliest_load_time
        )

        for port_name in split_ports:
            port_obj = get_port_with_default(ports, port_name, [v.code for v in vessels])
            if not port_obj:
                continue

            # 过滤：港口是否接受该船型（非锦城走 Sheet6；锦城走规则表覆盖）
            if not has_vessel_type_override:
                if port_obj.allowed_vessels and vessel.code not in port_obj.allowed_vessels:
                    continue
                if not is_vessel_allowed_at_port(mother_task, vessel, port_name):
                    continue

            # 计算空驶距离和时间
            empty_distance = get_distance_between_ports(
                available_location, port_name, distances, port_to_mark_mapping
            )
            if empty_distance is None:
                continue
            if empty_distance > MAX_EMPTY_DISTANCE:
                continue

            ballast_speed = vessel.ballast_speed or 10.0
            travel_time = empty_distance / ballast_speed
            est_arrival = available_time + travel_time

            # 过滤：能否在载期内到达装港
            if est_arrival > mother_task.latest_load_time:
                continue

            # 装港吃水（Sheet6 + 锦城规则覆盖取更严者）
            load_sheet6_draft = None
            if port_obj.max_draft:
                try:
                    load_sheet6_draft = float(port_obj.max_draft)
                except (ValueError, TypeError):
                    load_sheet6_draft = None
            load_effective_draft = get_effective_max_draft(
                mother_task, port_name, load_sheet6_draft
            )

            # 计算吃水限制下的最大装载量
            # 指定船型豁免：跳过吃水/载重限制，max_cargo 直接放到母订单货量
            # （保证 MILP 拆分时能把整票货压在指定船上）
            if has_vessel_type_override:
                max_cargo = max(float(vessel.dwt), float(mother_task.volume or 0))
            else:
                max_cargo = vessel.dwt
                if load_effective_draft is not None:
                    try:
                        load_max = get_max_cargo_by_draft_limit(
                            vessel.type, float(load_effective_draft), draft_data
                        )
                        max_cargo = min(max_cargo, load_max)
                    except (ValueError, TypeError):
                        pass

                # 卸港吃水限制
                if unload_effective_draft is not None:
                    try:
                        unload_max = get_max_cargo_by_draft_limit(
                            vessel.type, unload_effective_draft, draft_data
                        )
                        max_cargo = min(max_cargo, unload_max)
                    except (ValueError, TypeError):
                        pass

            if max_cargo <= 0:
                continue

            # 确定最低装载量约束（锦城规则）
            min_cargo = get_min_cargo_at_port(mother_task, vessel, port_name)

            # 如果最大容量 < 最低要求，该候选不可行
            if max_cargo < min_cargo:
                continue

            # 优先组合标记（锦城：巴拿马+大连鲇1）
            preferred = is_preferred_combo(mother_task, vessel, port_name)
            pref_bonus = 1 if preferred else 0

            # ---- 单航次成本估算（用于 MILP 目标函数） ----
            # 拆分成本 = 固定部分（选中即支付） + 线性部分（与货量成正比）
            #   固定部分 = 空驶燃油 + 重载燃油(按参考货量) + 港使费
            #   线性部分 = 装卸燃油(按单位货量)

            # 1) 空驶燃油成本（与货量无关）
            safe_ballast_speed = ballast_speed if ballast_speed and ballast_speed > 0 else 10.0
            empty_days = (empty_distance / safe_ballast_speed) / 24.0
            empty_fuel_rate = (
                (vessel.fuel_a or 0) * (vessel.ballast_disp ** (2.0 / 3.0)) * (safe_ballast_speed ** 3)
                + (vessel.fuel_b or 0) * (safe_ballast_speed ** 2)
                + (vessel.fuel_c or 0) * safe_ballast_speed
            )
            empty_fuel_cost = empty_fuel_rate * empty_days * (vessel.fuel_price or 0)

            # 2) 重载燃油成本（线性化：按参考货量固定）
            laden_speed = vessel.laden_speed if vessel.laden_speed and vessel.laden_speed > 0 else 10.0
            loaded_distance = get_distance_between_ports(
                port_name, mother_task.unload_port, distances, port_to_mark_mapping
            )
            if loaded_distance is None:
                loaded_distance = 150  # 与 evaluator.py 兜底值保持一致
            loaded_days = (loaded_distance / laden_speed) / 24.0
            # 参考货量：容量区间中点。若无下限约束，取上限的 70%
            ref_cargo = ((min_cargo + max_cargo) / 2.0) if min_cargo > 0 else (max_cargo * 0.7)
            loaded_fuel_rate = (
                (vessel.fuel_a or 0) * ((vessel.ballast_disp + ref_cargo) ** (2.0 / 3.0)) * (laden_speed ** 3)
                + (vessel.fuel_b or 0) * (laden_speed ** 2)
                + (vessel.fuel_c or 0) * laden_speed
            )
            loaded_fuel_cost = loaded_fuel_rate * loaded_days * (vessel.fuel_price or 0)

            # 3) 港使费（装港 + 卸港）
            load_port_dues = getattr(port_obj, 'port_dues', 0) or 0
            unload_port_dues = (getattr(unload_port_obj, 'port_dues', 0) or 0) if unload_port_obj else 0
            port_dues_cost = load_port_dues + unload_port_dues

            estimated_fixed_cost = empty_fuel_cost + loaded_fuel_cost + port_dues_cost
            # 锦城优先组合（巴拿马+大连鲇1）在 MILP 固定成本上打折，形成软偏置
            if preferred:
                estimated_fixed_cost *= (1.0 - PREFERRED_COMBO_COST_DISCOUNT)

            # 4) 单位货量变动成本（装卸油耗单位：吨/万吨）
            estimated_unit_var_cost = (
                ((vessel.loading_cons or 0) + (vessel.unloading_cons or 0))
                / 10000.0 * (vessel.fuel_price or 0)
            )

            candidates.append({
                'vessel': vessel,
                'vessel_code': vessel.code,
                'vessel_name': vessel.name,
                'vessel_type': vessel.type,
                'port': port_name,
                'max_cargo': max_cargo,
                'min_cargo': min_cargo,
                'available_time': available_time,
                'est_arrival': est_arrival,
                'available_location': available_location,
                'empty_distance': empty_distance,
                'loaded_distance': loaded_distance,
                'port_preference_bonus': pref_bonus,
                'estimated_fixed_cost': estimated_fixed_cost,
                'estimated_unit_var_cost': estimated_unit_var_cost,
            })

    # 锦城方案B：同家族内按 DWT 区分大小，给鲇1的家族最大者 / 鲇2的家族最小者
    # 在原家族折扣基础上再叠 PREFERRED_COMBO_DWT_TIEBREAK_DISCOUNT。
    _apply_jincheng_dwt_tiebreak(candidates, mother_task)

    # 排序：按最大装载量降序（大船优先），同量按偏好加分降序
    candidates.sort(key=lambda c: (-c['max_cargo'], -c['port_preference_bonus']))

    return candidates


def _apply_jincheng_dwt_tiebreak(candidates, mother_task):
    """
    锦城任务下的同家族 DWT 二次区分：
      - 大连鲇1 同家族候选里 DWT 最大者 → 固定成本再叠折扣
      - 大连鲇2 同家族候选里 DWT 最小者 → 固定成本再叠折扣
    仅作用于已经被家族级偏好标记的候选（port_preference_bonus == 1）。
    阿芙拉只能上鲇1，无对偶港，自动跳过（鲇2 没有阿芙拉候选）。
    """
    if not is_jincheng_task(mother_task):
        return

    tiebreak_factor = 1.0 - PREFERRED_COMBO_DWT_TIEBREAK_DISCOUNT

    # 按 (family, port) 分组
    groups = {}
    for cand in candidates:
        if not cand.get('port_preference_bonus'):
            continue
        port = cand.get('port')
        if port not in ('大连鲇1', '大连鲇2'):
            continue
        family = get_vessel_family(cand.get('vessel_type'))
        if family is None:
            continue
        groups.setdefault((family, port), []).append(cand)

    for (family, port), group in groups.items():
        if len(group) < 1:
            continue
        if port == '大连鲇1':
            target = max(group, key=lambda c: float(getattr(c['vessel'], 'dwt', 0) or 0))
        else:  # 大连鲇2
            target = min(group, key=lambda c: float(getattr(c['vessel'], 'dwt', 0) or 0))
        target['estimated_fixed_cost'] *= tiebreak_factor
        target['port_preference_bonus'] = 2  # 标记为强偏好


# =============================================================================
# Step 2: 组合优化 — MILP 求解最低成本拆分方案
# =============================================================================

def _round_to_integer_tons(selected_indices, candidates, continuous_volumes, total_volume):
    """
    将 MILP 求解得到的连续货量四舍五入为整吨，并修正舍入误差。

    修正策略：误差分配给容量余量最大的船（正误差补容量多的，负误差扣已装多的），
    保证结果仍在 [min_cargo, max_cargo] 内且总和等于 total_volume。

    Args:
        selected_indices: MILP 选中的候选索引
        candidates: 全部候选列表
        continuous_volumes: {index: 连续解} — MILP 求得的 v_i
        total_volume: 目标总货量（吨）

    Returns:
        dict {index: int_volume} 或 None（修正失败）
    """
    volumes = {i: int(round(continuous_volumes[i])) for i in selected_indices}
    diff = int(round(total_volume)) - sum(volumes.values())

    if diff != 0:
        if diff > 0:
            sorted_indices = sorted(
                selected_indices,
                key=lambda i: -(candidates[i]['max_cargo'] - volumes[i])
            )
        else:
            sorted_indices = sorted(
                selected_indices,
                key=lambda i: -(volumes[i] - candidates[i]['min_cargo'])
            )
        for i in sorted_indices:
            if diff == 0:
                break
            cand = candidates[i]
            if diff > 0:
                room = cand['max_cargo'] - volumes[i]
                adj = min(diff, room)
            else:
                room = volumes[i] - cand['min_cargo']
                adj = max(diff, -room)
            volumes[i] += adj
            diff -= adj

    if diff != 0:
        return None

    # 最终验证：每条船都在边界内且为正
    for i in selected_indices:
        cand = candidates[i]
        vol = volumes[i]
        if vol <= 0 or vol < cand['min_cargo'] or vol > cand['max_cargo']:
            return None

    return volumes


def find_optimal_split(candidates, total_volume, max_search_voyages=5):
    """
    使用 MILP（混合整数线性规划）求解最低成本的拆分方案。

    建模：
      决策变量：
        x_i ∈ {0,1}         — 候选 i 是否被选中
        v_i ∈ [0, max_i]    — 候选 i 分配的货量
      目标：
        min Σ ( fixed_cost_i × x_i + unit_var_cost_i × v_i )
      约束：
        1) Σ v_i = total_volume                  （货量守恒）
        2) min_i × x_i ≤ v_i ≤ max_i × x_i       （容量联动：未选则 v=0）
        3) Σ(同船) x_i ≤ 1                        （每条船至多一次）
        4) Σ x_i ≤ max_search_voyages            （最大航次上限）

    与旧枚举法相比：
      - 不再按 n_voyages 递增后提前退出，直接求全局最优
      - 主目标从"航次最少"改为"成本最低"
      - 覆盖完整解空间，不受枚举组合数上限截断

    Args:
        candidates: generate_candidates 生成的候选列表（需含成本估算字段）
        total_volume: 母需求总货量（吨）
        max_search_voyages: 最大航次数（MILP 约束上限）

    Returns:
        list[(dict, int)]: 最优方案 [(candidate, volume), ...]，
                           无可行解或求解失败返回 None
    """
    if not candidates:
        return None

    try:
        import pulp
    except ImportError:
        raise RuntimeError(
            "货源拆分 MILP 求解需要 PuLP 库。请运行: pip install pulp"
        )

    n = len(candidates)
    max_n = min(max_search_voyages, n)

    prob = pulp.LpProblem("cargo_split", pulp.LpMinimize)

    # 决策变量
    x = [pulp.LpVariable(f"x_{i}", cat='Binary') for i in range(n)]
    v = [
        pulp.LpVariable(f"v_{i}", lowBound=0, upBound=candidates[i]['max_cargo'],
                        cat='Continuous')
        for i in range(n)
    ]

    # 目标：总成本最低
    prob += pulp.lpSum(
        candidates[i]['estimated_fixed_cost'] * x[i]
        + candidates[i]['estimated_unit_var_cost'] * v[i]
        for i in range(n)
    )

    # 约束 1：货量守恒
    prob += pulp.lpSum(v[i] for i in range(n)) == total_volume

    # 约束 2：容量上下限与选中联动
    for i in range(n):
        prob += v[i] <= candidates[i]['max_cargo'] * x[i]
        if candidates[i]['min_cargo'] > 0:
            prob += v[i] >= candidates[i]['min_cargo'] * x[i]

    # 约束 3：每条船至多选一次（同船在不同港可能有多个候选项）
    vessel_groups = {}
    for i in range(n):
        vessel_groups.setdefault(candidates[i]['vessel_code'], []).append(i)
    for indices in vessel_groups.values():
        if len(indices) > 1:
            prob += pulp.lpSum(x[i] for i in indices) <= 1

    # 约束 4：最大航次数
    prob += pulp.lpSum(x[i] for i in range(n)) <= max_n

    # 求解：优先使用 Gurobi；若当前环境不可用，则回退到 CBC
    try:
        solver = pulp.GUROBI(msg=0, timeLimit=30)
        prob.solve(solver)
    except Exception as gurobi_error:
        print(f"  [MILP] Gurobi 不可用，回退 CBC: {gurobi_error}")
        try:
            solver = pulp.PULP_CBC_CMD(msg=0, timeLimit=30)
            prob.solve(solver)
        except Exception as cbc_error:
            print(f"  [MILP] 求解器异常: {cbc_error}")
            return None

    if prob.status != pulp.constants.LpStatusOptimal:
        return None

    # 提取被选中的候选
    selected_indices = [i for i in range(n) if x[i].varValue and x[i].varValue > 0.5]
    if not selected_indices:
        return None

    continuous_volumes = {i: (v[i].varValue or 0.0) for i in selected_indices}

    # 整吨化
    volumes = _round_to_integer_tons(
        selected_indices, candidates, continuous_volumes, total_volume
    )
    if volumes is None:
        return None

    # 按候选原有顺序返回，便于报告阅读
    selected_indices.sort()
    return [(candidates[i], volumes[i]) for i in selected_indices]


# =============================================================================
# Step 3: 生成子任务
# =============================================================================

def create_child_tasks(assignment, mother_task):
    """
    将拆分方案转化为子任务列表。

    每个子任务与普通 Task 结构完全兼容，可直接进入现有调度流程。
    通过 mother_demand_id 和 is_split_child 标记其拆分身份。

    Args:
        assignment: [(candidate, volume), ...]
        mother_task: 母货盘 Task 对象

    Returns:
        list[Task]: 子任务列表
    """
    child_tasks = []

    for idx, (candidate, volume) in enumerate(assignment, 1):
        child = Task(
            id=f"{mother_task.id}-S{idx}",
            task_type=mother_task.task_type,
            load_port=candidate['port'],          # 具体装港（可能不同子任务在不同港）
            unload_port=mother_task.unload_port,
            volume=int(volume),
            earliest_load_time=mother_task.earliest_load_time,
            latest_load_time=mother_task.latest_load_time,
            freight_rate=mother_task.freight_rate,
            allowed_vessels=[candidate['vessel_code']],   # 锁定为选中的船
            assigned_vessel=candidate['vessel_name'],     # 指定船舶名
            heating_required=mother_task.heating_required,
            cargo_priority=mother_task.cargo_priority,
            # 继承母订单的"指定船型"标志：母订单指定时子订单也算指定，否则不算
            is_vessel_type_specified=getattr(mother_task, 'is_vessel_type_specified', False),
        )
        # 设置拆分关联
        child.mother_demand_id = mother_task.id
        child.is_split_child = True

        child_tasks.append(child)

    return child_tasks


def build_split_export_plan(child_task, candidate, vessels, ports, distances,
                            port_to_mark_mapping):
    """为拆分子任务生成导出用的计划明细，不写回正式排程。"""
    vessel = candidate['vessel']
    vessel_codes = [v.code for v in vessels]

    target_load_time = max(
        child_task.earliest_load_time,
        min(child_task.latest_load_time, candidate.get('est_arrival', child_task.earliest_load_time))
    )

    plan = calculate_optimal_departure_time_from_location(
        vessel=vessel,
        vessel_codes=vessel_codes,
        task=child_task,
        ports=ports,
        distances=distances,
        start_location=candidate.get('available_location'),
        earliest_start=candidate.get('available_time', child_task.earliest_load_time),
        target_load_time=target_load_time,
        port_to_navigation_mark_mapping=port_to_mark_mapping,
    )

    if plan is None:
        return None

    plan = dict(plan)
    plan.pop('task', None)
    plan['assigned_vessel'] = child_task.assigned_vessel
    plan['mother_demand_id'] = child_task.mother_demand_id or ''
    plan['is_split_child'] = True
    plan['record_source'] = '货盘拆分结果'
    return plan


def _build_locked_split_plan(child_task, candidate, vessels, ports, distances,
                             port_to_mark_mapping):
    """为拆分子任务生成正式锁定航次计划。"""
    plan = build_split_export_plan(
        child_task=child_task,
        candidate=candidate,
        vessels=vessels,
        ports=ports,
        distances=distances,
        port_to_mark_mapping=port_to_mark_mapping,
    )
    if plan is None:
        return None

    locked_plan = dict(plan)
    locked_plan['assigned_vessel'] = child_task.assigned_vessel
    locked_plan['mother_demand_id'] = child_task.mother_demand_id or ''
    locked_plan['is_prelocked'] = True
    locked_plan['is_split_child'] = True
    locked_plan['record_source'] = '货盘拆分锁定航次'
    return locked_plan


# =============================================================================
# 主入口：处理所有可拆任务
# =============================================================================

def split_splittable_demands(tasks, vessels, ports, distances, draft_data,
                             port_to_mark_mapping=None):
    """
    货源拆分主入口。

    将任务列表中 is_splittable=True 的母货盘进行拆分，
    用生成的子任务替换母货盘，与普通任务合并返回。

    Args:
        tasks: 任务列表（含可拆和不可拆）
        vessels: 全部船舶列表
        ports: 港口字典
        distances: 距离字典
        draft_data: 吃水表数据
        port_to_mark_mapping: 港口到航标名映射（可选，为空时自动构建）

    Returns:
        (output_tasks, split_report):
          - output_tasks: 拆分后的任务列表（母货盘被替换为子任务）
          - split_report: 拆分报告列表，用于输出展示
    """
    if port_to_mark_mapping is None:
        port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    normal_tasks = []
    splittable_tasks = []

    for task in tasks:
        if getattr(task, 'is_splittable', False):
            splittable_tasks.append(task)
        else:
            normal_tasks.append(task)

    if not splittable_tasks:
        return tasks, []

    # 按货源优先级排序（P1最高 → 数值最小排前面）
    splittable_tasks.sort(key=lambda t: (t.cargo_priority or 999))

    all_child_tasks = []
    split_report = []

    for mother in splittable_tasks:
        print(f"\n{'='*60}")
        print(f"[货源拆分] 处理母货盘 {mother.id}: "
              f"{mother.volume/10000:.1f}万吨, "
              f"装港={mother.load_port}, "
              f"可选装港={mother.split_ports}, "
              f"卸港={mother.unload_port}")
        print(f"  载期: earliest={mother.earliest_load_time:.1f}h, "
              f"latest={mother.latest_load_time:.1f}h")
        print(f"  允许船型: {len(mother.allowed_vessels)}种")
        if mother.split_remarks:
            print(f"  备注: {mother.split_remarks}")

        # Step 1: 生成候选
        candidates = generate_candidates(
            mother, vessels, ports, draft_data, distances, port_to_mark_mapping
        )
        print(f"  生成候选: {len(candidates)}个")

        if not candidates:
            print(f"  ⚠ 无可行候选船! 母货盘 {mother.id} 保留为不可拆任务")
            # 无法拆分时，保留母货盘原样（降级为普通任务）
            mother.is_splittable = False
            normal_tasks.append(mother)
            split_report.append({
                'mother_id': mother.id,
                'status': 'failed',
                'reason': '无可行候选船',
                'total_volume': mother.volume,
                'children': [],
            })
            continue

        # 打印top候选
        for i, c in enumerate(candidates[:8]):
            print(f"    候选{i+1}: {c['vessel_name']}({c['vessel_type']}) @ {c['port']}, "
                  f"最大{c['max_cargo']/10000:.1f}万吨, "
                  f"最低{c['min_cargo']/10000:.1f}万吨, "
                  f"空驶{c['empty_distance']:.0f}nm, "
                  f"偏好+{c['port_preference_bonus']}")

        # Step 2: 组合优化
        assignment = find_optimal_split(candidates, mother.volume)

        if assignment is None:
            print(f"  ⚠ 无法找到可行拆分方案! 母货盘 {mother.id} 保留为不可拆任务")
            mother.is_splittable = False
            normal_tasks.append(mother)
            split_report.append({
                'mother_id': mother.id,
                'status': 'failed',
                'reason': '无可行拆分方案',
                'total_volume': mother.volume,
                'candidates_count': len(candidates),
                'children': [],
            })
            continue

        # Step 3: 生成子任务并立即锁定到对应船舶schedule
        child_tasks = create_child_tasks(assignment, mother)
        vessel_codes = [v.code for v in vessels]
        schedule_snapshots = {}
        locked_children = []
        lock_failure_reason = None

        for cand, child_task in zip((item[0] for item in assignment), child_tasks):
            vessel = cand['vessel']
            if vessel.code not in schedule_snapshots:
                schedule_snapshots[vessel.code] = copy.deepcopy(vessel.schedule)

            locked_plan = _build_locked_split_plan(
                child_task=child_task,
                candidate=cand,
                vessels=vessels,
                ports=ports,
                distances=distances,
                port_to_mark_mapping=port_to_mark_mapping,
            )
            if locked_plan is None:
                lock_failure_reason = f"子任务{child_task.id}正式锁定计划生成失败"
                break

            success, msg = vessel.try_insert_task(
                locked_plan, ports, distances, vessel_codes, port_to_mark_mapping
            )
            if not success:
                lock_failure_reason = f"子任务{child_task.id}无法锁定到船舶{vessel.code}: {msg}"
                break

            child_task.is_prelocked = True
            child_task.is_scheduled = True
            child_task.prelocked_vessel_code = cand['vessel_code']
            actual_plan = next(
                (copy.deepcopy(plan) for plan in vessel.schedule if plan.get('task_id') == child_task.id),
                copy.deepcopy(locked_plan)
            )
            locked_children.append({
                'candidate': cand,
                'child_task': child_task,
                'plan': actual_plan,
            })

        if lock_failure_reason is not None:
            print(f"  ⚠ 拆分方案无法正式锁定! 母货盘 {mother.id} 保留为不可拆任务")
            print(f"    原因: {lock_failure_reason}")
            for vessel_code, snapshot in schedule_snapshots.items():
                vessel = next((v for v in vessels if v.code == vessel_code), None)
                if vessel is None:
                    continue
                vessel.schedule = snapshot
                vessel.is_used = bool(snapshot)
            for child_task in child_tasks:
                child_task.is_prelocked = False
                child_task.is_scheduled = False
                child_task.prelocked_vessel_code = None

            mother.is_splittable = False
            normal_tasks.append(mother)
            split_report.append({
                'mother_id': mother.id,
                'status': 'failed',
                'reason': lock_failure_reason,
                'total_volume': mother.volume,
                'candidates_count': len(candidates),
                'children': [],
            })
            continue

        all_child_tasks.extend(child_tasks)

        print(f"\n  ✓ 拆分成功并锁定! {len(assignment)}个航次:")
        report_children = []
        for i, ((cand, volume), child_task, locked_info) in enumerate(
                zip(assignment, child_tasks, locked_children), 1):
            rate = volume / cand['max_cargo'] * 100 if cand['max_cargo'] > 0 else 0
            export_plan = locked_info['plan']
            print(f"    子任务{i}: {cand['vessel_name']}({cand['vessel_type']}) @ {cand['port']}, "
                  f"装{volume/10000:.2f}万吨 (利用率{rate:.1f}%)")
            report_children.append({
                'child_id': f"{mother.id}-S{i}",
                'task_type': mother.task_type,
                'vessel_name': cand['vessel_name'],
                'vessel_code': cand['vessel_code'],
                'vessel_type': cand['vessel_type'],
                'port': cand['port'],
                'volume': volume,
                'max_cargo': cand['max_cargo'],
                'utilization_rate': rate,
                'empty_distance': cand['empty_distance'],
                'unload_port': mother.unload_port,
                'earliest_load_time': mother.earliest_load_time,
                'latest_load_time': mother.latest_load_time,
                'heating_required': mother.heating_required,
                'cargo_priority': mother.cargo_priority,
                'assigned_vessel': child_task.assigned_vessel,
                'mother_demand_id': mother.id,
                'export_plan': export_plan,
            })

        total_assigned = sum(v for _, v in assignment)
        print(f"    合计: {total_assigned/10000:.2f}万吨 "
              f"(母需求: {mother.volume/10000:.2f}万吨)")

        split_report.append({
            'mother_id': mother.id,
            'status': 'success',
            'total_volume': mother.volume,
            'n_voyages': len(assignment),
            'children': report_children,
        })

    # 合并：普通任务 + 所有子任务
    output_tasks = normal_tasks + all_child_tasks

    # 汇总
    success_count = sum(1 for r in split_report if r['status'] == 'success')
    failed_count = sum(1 for r in split_report if r['status'] == 'failed')
    total_children = sum(len(r['children']) for r in split_report)
    print(f"\n{'='*60}")
    print(f"[货源拆分汇总] 母货盘: {len(splittable_tasks)}个, "
          f"成功: {success_count}个, 失败: {failed_count}个, "
          f"生成子任务: {total_children}个")
    print(f"[货源拆分汇总] 最终任务总数: {len(output_tasks)}个 "
          f"(普通{len(normal_tasks)}个 + 子任务{len(all_child_tasks)}个)")
    print(f"{'='*60}\n")

    return output_tasks, split_report
