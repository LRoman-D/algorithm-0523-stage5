# -*- coding: utf-8 -*-

"""
纯数据对象定义
"""

import copy


class Vessel:
    """船舶数据模型"""
    
    def __init__(
            self,
            id,                  # 序号
            name,                # 船名
            type,                # 船型
            code,                # 船舶代码
            imo,                 # IMO号
            min_speed,           # 最低航速（nm/h）
            max_speed,           # 最高航速（nm/h）
            ballast_speed,       # 空载时平均航速（nm/h）
            laden_speed,         # 重载时平均航速（nm/h）
            loading_cons,        # 装载时单位油耗（吨/万吨）
            unloading_cons,      # 卸载时单位油耗（吨/万吨）
            ballast_idle_cons,   # 空载等待单位油耗（吨/天）
            laden_idle_cons,     # 重载等待单位油耗（吨/天）
            dwt,                 # 最大载重（吨）
            max_draft,           # 最大吃水（米）
            daily_fixed_cost,    # 日固定成本（元）
            fuel_a,              # 燃油系数A
            fuel_b,              # 燃油系数B
            fuel_c,              # 燃油系数C
            fuel_price,          # 燃油单价（元/吨）
            ballast_disp,        # 空载排水量（吨）

            # 动态信息
            eta=None,                # 预空时间（小时）
            eta_terminal=None,       # 预计抵达港区
            current_speed=None,      # 当前航速（nm/h）
            vessel_status=None,      # 船舶状态
            cargo_status=None,       # 装载状态
            priority=2,              # 匹配优先级，默认为2
            raw_region_preferences="",  # 原始航行区域倾向文本
            region_preferences=None     # 归一化后的航行区域标签
    ):
        self.id = id
        self.name = name
        self.type = type
        self.code = code
        self.imo = imo
        self.min_speed = min_speed
        self.max_speed = max_speed
        self.ballast_speed = ballast_speed
        self.laden_speed = laden_speed
        self.loading_cons = loading_cons
        self.unloading_cons = unloading_cons
        self.ballast_idle_cons = ballast_idle_cons
        self.laden_idle_cons = laden_idle_cons
        self.dwt = dwt
        self.max_draft = max_draft
        self.daily_fixed_cost = daily_fixed_cost
        self.fuel_a = fuel_a
        self.fuel_b = fuel_b
        self.fuel_c = fuel_c
        self.fuel_price = fuel_price
        self.ballast_disp = ballast_disp

        # 动态信息
        self.eta = eta
        self.eta_terminal = eta_terminal
        self.current_speed = current_speed
        self.vessel_status = vessel_status
        self.cargo_status = cargo_status
        self.priority = priority
        self.raw_region_preferences = raw_region_preferences or ""
        self.region_preferences = list(region_preferences or [])

        # 时间表管理
        self.schedule = []      # 任务时间表
        self.is_used = False    # 是否已被调度

        # 不可用时段（硬约束）：列表，每条为 dict:
        #   {'start': 小时(float, 相对 reference_date),
        #    'end':   小时(float) 或 None 表示开区间(无结束),
        #    'reason': 字符串, 如 '维保' / '报废' / '内贸占用' / '新船磨合' / 自由文本}
        # 语义：任务执行区间 [departure_time, completion_time] 与任一 period 严格重叠则禁用；
        #       端点相等（卡点）不算重叠，允许排程。
        self.unavailable_periods = []

    def is_unavailable_during(self, start_hour, end_hour):
        """判断给定区间 [start_hour, end_hour] 是否与任一不可用时段严格重叠。

        - 端点相等（卡点）不算重叠（允许排程）。
        - 不可用时段的 end 为 None 时按正无穷处理（开区间）。
        - 若 end_hour < start_hour，直接返回 False（无效区间不重叠）。
        """
        if not self.unavailable_periods:
            return False
        if end_hour is None or start_hour is None:
            return False
        if end_hour <= start_hour:
            return False
        for period in self.unavailable_periods:
            p_start = period.get('start')
            p_end = period.get('end')
            if p_start is None:
                continue
            if p_end is None:
                p_end = float('inf')
            # 严格重叠：start_hour < p_end AND end_hour > p_start
            if start_hour < p_end and end_hour > p_start:
                return True
        return False

    def is_window_fully_inside_unavailable(self, start_hour, end_hour):
        """判断 [start_hour, end_hour] 是否完全落在某个不可用段内。

        用于候选过滤阶段的"铁定不可行"剪枝：当装货时间窗整段被包含时，
        任何装货时间点都必然冲突，直接淘汰。
        端点相等（卡点）不算被包含。
        """
        if not self.unavailable_periods:
            return False
        if end_hour is None or start_hour is None:
            return False
        if end_hour < start_hour:
            return False
        for period in self.unavailable_periods:
            p_start = period.get('start')
            p_end = period.get('end')
            if p_start is None:
                continue
            if p_end is None:
                p_end = float('inf')
            # 完全包含：p_start < start_hour 且 end_hour < p_end
            # 等价于装货窗口不触碰时段端点且整段被吞
            if p_start < start_hour and end_hour < p_end:
                return True
        return False

    def conflicting_unavailable_periods(self, start_hour, end_hour):
        """返回所有与 [start_hour, end_hour] 严格重叠的不可用段（用于告警/诊断）。"""
        result = []
        if not self.unavailable_periods or start_hour is None or end_hour is None:
            return result
        if end_hour <= start_hour:
            return result
        for period in self.unavailable_periods:
            p_start = period.get('start')
            p_end = period.get('end')
            if p_start is None:
                continue
            p_end_eff = float('inf') if p_end is None else p_end
            if start_hour < p_end_eff and end_hour > p_start:
                result.append(period)
        return result

    def get_available_time_at(self, target_time):
        """获取船舶在指定时间点的可用性"""
        if not self.schedule:
            return max(self.eta, target_time), self.eta_terminal

        # 查找最接近target_time的空闲时段
        for i, task in enumerate(self.schedule):
            if target_time <= task['departure_time']:
                # 在这个任务之前有空闲时间
                if i == 0:
                    available_time = max(self.eta, target_time)
                    location = self.eta_terminal
                else:
                    available_time = max(self.schedule[i - 1]['completion_time'], target_time)
                    location = self.schedule[i - 1]['final_location']
                return available_time, location

        # 在所有任务之后
        last_task = self.schedule[-1]
        available_time = max(last_task['completion_time'], target_time)
        return available_time, last_task['final_location']

    def get_total_working_days(self):
        """计算船舶总工作天数（每个任务的时间总和）"""
        if not self.schedule:
            return 0
        working_hours = 0
        for i, task in enumerate(self.schedule):
            working_hours += task['completion_time'] - task['departure_time']
        working_days = working_hours / 24
        return working_days

    def can_insert_task_at_position(self, task_plan, insert_position=None, ports=None,
                                    distances=None, vessel_codes=None, port_to_mark_mapping=None):
        """检查是否可以在指定位置插入任务，并返回插入后的完整调度计划"""
        # 创建一个深拷贝的时间表来测试插入
        test_schedule = copy.deepcopy(self.schedule)

        if insert_position is None:
            # 找到合适的插入位置
            insert_position = 0
            for i, existing_task in enumerate(test_schedule):
                if task_plan['departure_time'] < existing_task['departure_time']:
                    insert_position = i
                    break
                insert_position = i + 1

        # 插入新任务到测试调度表
        test_schedule.insert(insert_position, task_plan)

        # 验证时间冲突
        for i in range(len(test_schedule)):
            current_task = test_schedule[i]

            # 检查与前一个任务的冲突
            if i > 0:
                prev_task = test_schedule[i - 1]
                if current_task['departure_time'] < prev_task['completion_time']:
                    return False, None, f"与前一个任务时间冲突"

            # 检查与后一个任务的冲突
            if i < len(test_schedule) - 1:
                next_task = test_schedule[i + 1]
                if current_task['completion_time'] > next_task['departure_time']:
                    return False, None, f"与后一个任务时间冲突"

            # 检查与船舶不可用时段的冲突（严格重叠判定，卡点允许）
            if self.is_unavailable_during(current_task['departure_time'],
                                          current_task['completion_time']):
                return False, None, (
                    f"任务{current_task.get('task_id', '?')}执行区间"
                    f"[{current_task['departure_time']:.1f}h, {current_task['completion_time']:.1f}h]"
                    f"与船舶不可用时段冲突"
                )

        # 验证位置连续性 - 重新计算所有任务以确保位置连续
        updated_schedule = []

        for i, current_task in enumerate(test_schedule):
            # 确定这个任务的预期起始位置和时间
            if i == 0:
                # 第一个任务
                expected_start_location = self.eta_terminal
                earliest_start = self.eta
            else:
                # 后续任务，起始位置是前一个任务的结束位置
                prev_task = updated_schedule[i - 1]
                expected_start_location = prev_task['final_location']
                earliest_start = prev_task['completion_time']

            is_prelocked_task = bool(current_task.get('is_prelocked'))

            # 如果起始位置不匹配，需要重新计算这个任务
            if current_task.get('start_location') != expected_start_location:
                if is_prelocked_task:
                    return False, None, (
                        f"锁定任务{current_task['task_id']}起始位置不连续，"
                        f"无法为插入任务调整其计划"
                    )
                # 需要实际重新计算任务计划（如果有必要的参数）
                if ports is not None and distances is not None:
                    updated_task = self._recalculate_task_completely(
                        current_task, expected_start_location, earliest_start, ports,
                        distances, vessel_codes, port_to_mark_mapping
                    )

                    if updated_task is None:
                        return False, None, f"任务{current_task['task_id']}无法从位置{expected_start_location}重新计算"

                    # 检查重新计算后的时间是否与后续任务冲突
                    if i < len(test_schedule) - 1:
                        next_task = test_schedule[i + 1]
                        if updated_task['completion_time'] > next_task['departure_time']:
                            return False, None, f"重新计算后任务{current_task['task_id']}与后续任务时间冲突"

                    updated_schedule.append(updated_task)
                else:
                    # 没有必要参数，只能标记需要重新计算
                    updated_task = self._recalculate_task_with_new_start(
                        current_task, expected_start_location, earliest_start
                    )

                    if updated_task is None:
                        return False, None, f"任务{current_task['task_id']}无法从位置{expected_start_location}重新计算"

                    updated_schedule.append(updated_task)
            else:
                # 位置匹配，但需要验证时间
                if current_task['departure_time'] < earliest_start:
                    if is_prelocked_task:
                        return False, None, (
                            f"锁定任务{current_task['task_id']}开始时间被前置任务挤占，"
                            f"无法保持锁定航次不变"
                        )
                    return False, None, f"任务{current_task['task_id']}开始时间早于前置任务完成时间"

                updated_schedule.append(current_task)

        return True, updated_schedule, "可以插入"

    def _recalculate_task_completely(self, task_plan, new_start_location,
                                     new_earliest_start, ports, distances,
                                     vessel_codes, port_to_mark_mapping=None):
        """完全重新计算任务计划"""
        try:
            from evaluator import calculate_optimal_departure_time_from_location

            # 创建临时任务对象
            temp_task = type('Task', (), {
                'id': task_plan['task_id'],
                'type': task_plan['task_type'],
                'load_port': task_plan['load_port'],
                'unload_port': task_plan['unload_port'],
                'volume': task_plan['volume'],
                'earliest_load_time': task_plan.get('earliest_load_time', 0),
                'latest_load_time': task_plan.get('latest_load_time', 720),
            })()

            # 重新计算任务计划
            recalculated_plan = calculate_optimal_departure_time_from_location(
                self, vessel_codes, temp_task, ports, distances,
                new_start_location, new_earliest_start,
                None,  # 让函数自动选择最优装货时间
                port_to_mark_mapping
            )

            return recalculated_plan

        except Exception as e:
            return None

    def _recalculate_task_with_new_start(self, task_plan, new_start_location, new_earliest_start):
        """重新计算任务计划，使用新的起始位置和时间"""
        try:
            # 获取任务对象的信息
            task_info = {
                'id': task_plan['task_id'],
                'type': task_plan['task_type'],
                'load_port': task_plan['load_port'],
                'unload_port': task_plan['unload_port'],
                'volume': task_plan['volume'],
                'earliest_load_time': task_plan.get('earliest_load_time', 0),
                'latest_load_time': task_plan.get('latest_load_time', 720),
            }

            # 创建临时任务对象
            temp_task = type('Task', (), task_info)()

            # 使用外部的重新计算函数（需要传入ports和distances）
            # 这里标记需要重新计算，在外部函数中处理
            updated_plan = copy.deepcopy(task_plan)
            updated_plan['needs_recalculation'] = True
            updated_plan['new_start_location'] = new_start_location
            updated_plan['new_earliest_start'] = new_earliest_start

            return updated_plan

        except Exception as e:
            return None

    def try_insert_task(self, task_plan, ports=None, distances=None,
                        vessel_codes=None, port_to_mark_mapping=None):
        """尝试插入任务，如果可行则返回True，否则返回False"""
        from evaluator import calculate_optimal_departure_time_from_location

        # 保存原始调度表
        original_schedule = copy.deepcopy(self.schedule)

        can_insert, updated_schedule, msg = self.can_insert_task_at_position(task_plan, None,
                                                                             ports, distances, vessel_codes,
                                                                             port_to_mark_mapping)

        if can_insert:
            # 处理需要重新计算的任务
            final_schedule = []

            for i, task in enumerate(updated_schedule):
                if task.get('needs_recalculation', False) and ports is not None and distances is not None:
                    # 确定正确的起始位置和时间
                    if i == 0:
                        new_start_location = self.eta_terminal
                        new_earliest_start = self.eta
                    else:
                        prev_task = final_schedule[i - 1]
                        new_start_location = prev_task['final_location']
                        new_earliest_start = prev_task['completion_time']

                    # 创建临时任务对象
                    temp_task = type('Task', (), {
                        'id': task['task_id'],
                        'type': task['task_type'],
                        'load_port': task['load_port'],
                        'unload_port': task['unload_port'],
                        'volume': task['volume'],
                        'earliest_load_time': task.get('earliest_load_time', 0),
                        'latest_load_time': task.get('latest_load_time', 720),
                    })()

                    # 重新计算任务计划
                    recalculated_plan = calculate_optimal_departure_time_from_location(
                        self, vessel_codes, temp_task, ports, distances,
                        new_start_location, new_earliest_start,
                        None,  # 让函数自动选择最优装货时间
                        port_to_mark_mapping  # 添加航标映射参数
                    )

                    if recalculated_plan is None:
                        return False, f"任务{task['task_id']}重新计算失败"

                    # 验证重新计算后的时间是否与后续任务冲突
                    if i < len(updated_schedule) - 1:
                        next_task = updated_schedule[i + 1]
                        # 如果下一个任务也需要重新计算，暂时跳过这个检查
                        if not next_task.get('needs_recalculation', False):
                            if recalculated_plan['completion_time'] > next_task['departure_time']:
                                return False, f"任务{task['task_id']}重新计算后与后续任务时间冲突"

                    # 清除重新计算标记
                    recalculated_plan.pop('needs_recalculation', None)
                    recalculated_plan.pop('new_start_location', None)
                    recalculated_plan.pop('new_earliest_start', None)

                    final_schedule.append(recalculated_plan)
                else:
                    # 清除重新计算标记（如果有）
                    if 'needs_recalculation' in task:
                        task.pop('needs_recalculation', None)
                        task.pop('new_start_location', None)
                        task.pop('new_earliest_start', None)
                    final_schedule.append(task)

            # 最终验证和排序
            # 先按出发时间排序
            final_schedule.sort(key=lambda x: x['departure_time'])

            # 然后验证时间连续性
            for i in range(1, len(final_schedule)):
                prev_task = final_schedule[i - 1]
                curr_task = final_schedule[i]
                if curr_task['departure_time'] < prev_task['completion_time']:
                    return False, f"最终验证失败：任务{prev_task['task_id']}与{curr_task['task_id']}时间冲突 ({prev_task['completion_time']:.1f}h > {curr_task['departure_time']:.1f}h)"

            # 最终验证：所有任务的执行区间都不得与不可用时段重叠
            for task in final_schedule:
                if self.is_unavailable_during(task['departure_time'], task['completion_time']):
                    return False, (
                        f"最终验证失败：任务{task.get('task_id', '?')}"
                        f"执行区间与船舶不可用时段冲突"
                    )

            # 验证位置连续性
            for i in range(len(final_schedule)):
                current_task = final_schedule[i]
                if i == 0:
                    expected_start = self.eta_terminal
                else:
                    expected_start = final_schedule[i - 1]['final_location']

                if current_task.get('start_location') != expected_start:
                    return False, f"最终验证失败：任务{current_task['task_id']}位置不连续"

            # 所有验证通过，确认插入
            self.schedule = final_schedule
            self.is_used = True
            return True, msg
        else:
            return False, msg

    def insert_task(self, task_plan, ports=None, distances=None, vessel_codes=None):
        """将任务插入到船舶的时间表中（保留原有接口）"""
        success, msg = self.try_insert_task(task_plan, ports, distances, vessel_codes)
        if not success:
            print(f"警告: 船舶{self.code}插入任务{task_plan['task_id']}失败: {msg}")
        return success

    def get_current_status(self, current_time):
        """获取船舶在指定时间的状态"""
        if not self.schedule:
            return {
                'status': 'idle',
                'location': self.eta_terminal,
                'available_time': max(self.eta, current_time)
            }

        for task in self.schedule:
            if current_time < task['departure_time']:
                return {
                    'status': 'idle',
                    'location': task['start_location'],
                    'available_time': task['departure_time']
                }
            elif current_time <= task['completion_time']:
                return {
                    'status': 'busy',
                    'current_task': task['task_id'],
                    'location': 'en_route' if current_time < task['load_start_time'] else task['load_port'],
                    'available_time': task['completion_time']
                }

        # 所有任务完成后
        last_task = self.schedule[-1]
        return {
            'status': 'idle',
            'location': last_task['final_location'],
            'available_time': max(last_task['completion_time'], current_time)
        }


class Task:
    """任务数据模型"""
    
    def __init__(
        self,
        id,                        # 任务ID
        task_type,                 # 任务类型
        load_port,                 # 装货港口
        unload_port,               # 卸货港口
        volume,                    # 货物重量,单位为吨
        earliest_load_time,        # 受载期：最早装货时间
        latest_load_time,          # 受载期：最晚装货时间
        freight_rate,              # 运价
        allowed_vessels,           # 允许的船舶列表
        assigned_vessel=None,      # 指定船舶
        heating_required=False,    # 是否加温
        cargo_priority=None,       # 货盘优先级（1-5）
        is_vessel_type_specified=False,  # 算例"指定船型"列是否非空（True 时豁免码头黑名单/载重/吃水/锦城准入）
        # ---- 货源拆分相关字段 ----
        is_splittable=False,       # 是否可拆（母货盘标志）
        split_ports=None,          # 可选装港列表，如 ["大连鲇1", "大连鲇2"]
        split_remarks=None,        # 拆分业务备注原文
    ):
        self.id = id
        self.task_type = task_type
        self.load_port = load_port
        self.unload_port = unload_port
        self.volume = volume
        self.earliest_load_time = earliest_load_time
        self.latest_load_time = latest_load_time
        self.freight_rate = freight_rate
        self.allowed_vessels = allowed_vessels or []
        self.assigned_vessel = assigned_vessel
        self.heating_required = heating_required
        self.cargo_priority = cargo_priority
        self.is_vessel_type_specified = bool(is_vessel_type_specified)
        self.is_scheduled = False  # 是否已排程，默认未排程
        self.failure_reason = None  # 未分配原因：找不到船舶、无可行方案、插入失败、验证失败
        self.failure_info = None  # 结构化失败信息：{reason_code, reason_text, evidence, example_vessel}

        # ---- 货源拆分相关状态 ----
        self.is_splittable = is_splittable          # 是否可拆（母货盘标志）
        self.split_ports = split_ports or []        # 可选装港列表
        self.split_remarks = split_remarks          # 拆分业务备注原文
        self.mother_demand_id = None                # 子任务关联的母货盘ID（拆分后由splitter设置）
        self.is_split_child = False                 # 是否为拆分产生的子任务
        self.is_prelocked = False                   # 是否已作为锁定航次写入船舶schedule
        self.prelocked_vessel_code = None           # 锁定占用的船舶代码


class Port:
    """港口数据模型"""
    
    def __init__(
        self,
        id,                         # 序号
        port_name,                  # 港口名称
        terminal_name,              # 港区名称
        wharf_name,                 # 码头名称
        longitude,                  # 经度
        latitude,                   # 纬度
        vessel_tracker_name,        # 船视宝名称
        navigation_mark_name,       # 航标名称
        loading_efficiency,         # 港口装货效率（万吨/天）
        unloading_efficiency,       # 港口卸货效率（万吨/天）
        loading_time_per_unit,      # 装货时间（小时/吨）
        unloading_time_per_unit,    # 卸货时间（小时/吨）
        opening_hour,               # 开放开始时间
        closing_hour,               # 开放结束时间
        max_draft,                  # 最大吃水限制（m）
        average_waiting_time,       # 平均等泊时间（小时）
        port_dues,                  # 港使费（元）
        allowed_vessels=None,       # 适配船型列表
        port_operation_start_hour=None,  # 允许靠离泊开始时间
        port_operation_end_hour=None,    # 允许靠离泊结束时间
        region="",                       # 港口区域
        region_labels=None               # 归一化后的港口区域标签
    ):
        self.id = id
        self.port_name = port_name
        self.terminal_name = terminal_name
        self.wharf_name = wharf_name
        self.longitude = longitude
        self.latitude = latitude
        self.vessel_tracker_name = vessel_tracker_name
        self.navigation_mark_name = navigation_mark_name
        self.loading_efficiency = loading_efficiency
        self.unloading_efficiency = unloading_efficiency
        self.loading_time_per_unit = loading_time_per_unit
        self.unloading_time_per_unit = unloading_time_per_unit
        self.opening_hour = opening_hour
        self.closing_hour = closing_hour
        if port_operation_start_hour is None:
            port_operation_start_hour = opening_hour
        if port_operation_end_hour is None:
            port_operation_end_hour = closing_hour
        self.port_operation_start_hour = port_operation_start_hour
        self.port_operation_end_hour = port_operation_end_hour
        # 兼容后续导出/分析中更贴近业务口径的字段命名
        self.allowed_berthing_start_time = port_operation_start_hour
        self.allowed_berthing_end_time = port_operation_end_hour
        self.max_draft = max_draft
        self.average_waiting_time = average_waiting_time
        self.port_dues = port_dues
        self.allowed_vessels = allowed_vessels or []
        self.region = region or ""
        self.region_labels = list(region_labels or [])

