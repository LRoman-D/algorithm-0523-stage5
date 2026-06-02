# -*- coding: utf-8 -*-

"""
通用工具函数
包含港口映射、时间解析、距离计算等工具函数
"""

from datetime import datetime
import re
import pandas as pd
from models import Port
from config import REGIONAL_TAG_ALIASES


_WINDOW_EPSILON = 1e-9


def extract_earliest_date(time_window_val):
    """从单元格中提取最早的日期作为参考时间"""
    if pd.isna(time_window_val):
        return None

    # 如果已经是datetime对象，直接处理
    if isinstance(time_window_val, datetime):
        return time_window_val

    # 否则尝试从字符串中解析
    try:
        parts = str(time_window_val).split('-')
        date_str = parts[0].strip()
        return datetime.strptime(date_str, '%Y/%m/%d')
    except:
        return None


def parse_time_window_with_dates(time_window_val, reference_date):
    """将受载期转为小时时间窗"""
    default_duration = (0, 72)

    if pd.isna(time_window_val) or str(time_window_val).strip() == '':
        return default_duration

    # 直接处理datetime对象
    if isinstance(time_window_val, datetime):
        delta = (time_window_val - reference_date).total_seconds() / 3600
        return delta, delta + 24

    try:
        parts = str(time_window_val).split('-')
        if len(parts) == 1:
            start_date = datetime.strptime(parts[0].strip(), '%Y/%m/%d')
            delta_start = (start_date - reference_date).total_seconds() / 3600
            return delta_start, delta_start + 24
        elif len(parts) == 2:
            start_date = datetime.strptime(parts[0].strip(), '%Y/%m/%d')
            end_date = datetime.strptime(parts[1].strip(), '%Y/%m/%d')
            delta_start = (start_date - reference_date).total_seconds() / 3600
            delta_end = ((end_date - reference_date).total_seconds() / 3600) + 24
            return delta_start, delta_end
    except:
        return default_duration


def parse_port_time_value(time_value):
    """将Excel中的港口时间值解析为小时数。"""
    if pd.isna(time_value) or time_value is None:
        return None

    if isinstance(time_value, datetime):
        return (
            time_value.hour +
            time_value.minute / 60 +
            time_value.second / 3600
        )

    if hasattr(time_value, 'hour') and hasattr(time_value, 'minute'):
        return (
            float(time_value.hour) +
            float(time_value.minute) / 60 +
            float(getattr(time_value, 'second', 0)) / 3600
        )

    if isinstance(time_value, (int, float)):
        numeric_value = float(time_value)
        if numeric_value < 0:
            return None
        if numeric_value <= 1:
            return numeric_value * 24
        return numeric_value

    text = str(time_value).strip()
    if not text or text.lower() == 'nan':
        return None

    normalized_text = text.replace('：', ':')
    if normalized_text.startswith('24:'):
        return 24.0

    if ':' in normalized_text:
        parts = normalized_text.split(':')
        try:
            hours = float(parts[0])
            minutes = float(parts[1]) if len(parts) >= 2 else 0.0
            seconds = float(parts[2]) if len(parts) >= 3 else 0.0
            return hours + minutes / 60 + seconds / 3600
        except ValueError:
            pass

    parsed_time = pd.to_datetime(normalized_text, errors='coerce')
    if pd.notna(parsed_time):
        return (
            parsed_time.hour +
            parsed_time.minute / 60 +
            parsed_time.second / 3600
        )

    try:
        numeric_value = float(normalized_text)
    except ValueError:
        return None

    if numeric_value <= 1:
        return numeric_value * 24
    return numeric_value


def normalize_port_operation_window(start_hour, end_hour):
    """标准化港口靠离泊时间窗；空值或零长度均视为全天开放。"""
    if start_hour is None or end_hour is None:
        return 0.0, 24.0

    start_hour = float(start_hour)
    end_hour = float(end_hour)

    if abs(start_hour - end_hour) < _WINDOW_EPSILON:
        return 0.0, 24.0

    start_hour = start_hour % 24
    if abs(end_hour - 24.0) < _WINDOW_EPSILON:
        normalized_end = 24.0
    else:
        normalized_end = end_hour % 24

    if abs(start_hour) < _WINDOW_EPSILON:
        start_hour = 0.0
    if abs(normalized_end) < _WINDOW_EPSILON and abs(end_hour - 24.0) < _WINDOW_EPSILON:
        normalized_end = 24.0

    return start_hour, normalized_end


def parse_port_operation_window(start_value, end_value):
    """解析Excel中的港口靠离泊时间窗。"""
    start_hour = parse_port_time_value(start_value)
    end_hour = parse_port_time_value(end_value)
    if start_hour is None or end_hour is None:
        return 0.0, 24.0
    return normalize_port_operation_window(start_hour, end_hour)


def is_full_day_window(start_hour, end_hour):
    """判断时间窗是否等价于全天开放。"""
    normalized_start, normalized_end = normalize_port_operation_window(start_hour, end_hour)
    return normalized_start == 0.0 and normalized_end == 24.0


def get_port_operation_window(port, relaxed_port_names=None):
    """获取港口靠离泊时间窗；若该港被松弛，则返回全天开放。"""
    if port is None:
        return 0.0, 24.0

    relaxed_names = {str(name).strip() for name in (relaxed_port_names or []) if str(name).strip()}
    port_aliases = {
        str(getattr(port, 'id', '')).strip(),
        str(getattr(port, 'port_name', '')).strip(),
        str(getattr(port, 'terminal_name', '')).strip(),
        str(getattr(port, 'wharf_name', '')).strip(),
        "-".join(
            [
                part for part in [
                    str(getattr(port, 'port_name', '')).strip(),
                    str(getattr(port, 'terminal_name', '')).strip(),
                    str(getattr(port, 'wharf_name', '')).strip(),
                ] if part
            ]
        ),
    }
    if relaxed_names and port_aliases.intersection(relaxed_names):
        return 0.0, 24.0

    start_hour = getattr(
        port,
        'port_operation_start_hour',
        getattr(port, 'allowed_berthing_start_time', getattr(port, 'opening_hour', 0.0))
    )
    end_hour = getattr(
        port,
        'port_operation_end_hour',
        getattr(port, 'allowed_berthing_end_time', getattr(port, 'closing_hour', 24.0))
    )
    return normalize_port_operation_window(start_hour, end_hour)


def is_time_in_port_window(absolute_time, start_hour, end_hour):
    """判断绝对时刻是否落在给定的日循环时间窗内。"""
    start_hour, end_hour = normalize_port_operation_window(start_hour, end_hour)
    if is_full_day_window(start_hour, end_hour):
        return True

    hour_of_day = absolute_time % 24
    if start_hour < end_hour:
        return start_hour <= hour_of_day < end_hour
    return hour_of_day >= start_hour or hour_of_day < end_hour


def analyze_port_window_time(absolute_time, start_hour, end_hour):
    """分析时刻相对港口靠离泊时间窗的位置。"""
    start_hour, end_hour = normalize_port_operation_window(start_hour, end_hour)
    if is_full_day_window(start_hour, end_hour):
        return {
            'status': '窗内',
            'nearest_boundary_diff': None,
            'wait_to_next_window': 0.0,
            'adjusted_time': absolute_time,
        }

    hour_of_day = absolute_time % 24
    in_window = is_time_in_port_window(absolute_time, start_hour, end_hour)

    def forward_distance(current_hour, target_hour):
        distance = (target_hour - current_hour) % 24
        if abs(distance - 24) < _WINDOW_EPSILON:
            return 0.0
        return distance

    wait_to_next_window = forward_distance(hour_of_day, start_hour)
    distance_since_previous_end = forward_distance(end_hour, hour_of_day)

    if in_window:
        if start_hour < end_hour:
            nearest_boundary_diff = min(hour_of_day - start_hour, end_hour - hour_of_day)
        elif hour_of_day >= start_hour:
            nearest_boundary_diff = min(hour_of_day - start_hour, 24 - hour_of_day + end_hour)
        else:
            nearest_boundary_diff = min(hour_of_day + 24 - start_hour, end_hour - hour_of_day)
        return {
            'status': '窗内',
            'nearest_boundary_diff': max(0.0, nearest_boundary_diff),
            'wait_to_next_window': 0.0,
            'adjusted_time': absolute_time,
        }

    if wait_to_next_window <= distance_since_previous_end:
        status = '早到'
        nearest_boundary_diff = wait_to_next_window
    else:
        status = '晚到'
        nearest_boundary_diff = distance_since_previous_end

    return {
        'status': status,
        'nearest_boundary_diff': max(0.0, nearest_boundary_diff),
        'wait_to_next_window': wait_to_next_window,
        'adjusted_time': absolute_time + wait_to_next_window,
    }


def adjust_time_to_port_window(absolute_time, start_hour, end_hour):
    """将时刻顺延到下一个满足靠离泊时间窗的时刻。"""
    analysis = analyze_port_window_time(absolute_time, start_hour, end_hour)
    wait_time = max(0.0, analysis['adjusted_time'] - absolute_time)
    return {
        'adjusted_time': analysis['adjusted_time'],
        'wait_time': wait_time,
        'status': analysis['status'],
        'nearest_boundary_diff': analysis['nearest_boundary_diff'],
    }


def normalize_region_token(region_token):
    """将单个区域标签归一化为统一口径。"""
    if pd.isna(region_token) or region_token is None:
        return ''

    token = str(region_token).strip()
    if not token or token.lower() == 'nan':
        return ''

    token = re.sub(r'\s+', '', token.replace('（', '(').replace('）', ')'))
    if token in REGIONAL_TAG_ALIASES:
        return REGIONAL_TAG_ALIASES[token]
    if token.endswith('区域') and token[:-2] in REGIONAL_TAG_ALIASES:
        return REGIONAL_TAG_ALIASES[token[:-2]]
    if f"{token}区域" in REGIONAL_TAG_ALIASES:
        return REGIONAL_TAG_ALIASES[f"{token}区域"]
    return token


def extract_region_labels(region_value):
    """将区域文本拆分并归一化为标签列表。"""
    if pd.isna(region_value) or region_value is None:
        return []

    raw_text = str(region_value).strip()
    if not raw_text or raw_text.lower() == 'nan':
        return []

    labels = []
    primary_parts = re.split(r'[\n,，;；|]+', raw_text)

    for primary_part in primary_parts:
        part = str(primary_part).strip()
        if not part:
            continue

        normalized_part = normalize_region_token(part)
        if normalized_part:
            labels.append(normalized_part)

        if '/' in part:
            for sub_part in part.split('/'):
                normalized_sub_part = normalize_region_token(sub_part)
                if normalized_sub_part:
                    labels.append(normalized_sub_part)

    seen = set()
    normalized_labels = []
    for label in labels:
        if label and label not in seen:
            seen.add(label)
            normalized_labels.append(label)
    return normalized_labels


def build_region_adaptation_metadata(vessel, load_port=None, unload_port=None):
    """构造船舶区域倾向与装卸港区域的匹配元数据。"""
    vessel_preferences = list(getattr(vessel, 'region_preferences', []) or [])
    raw_preferences = str(getattr(vessel, 'raw_region_preferences', '') or '').strip()

    load_region = str(getattr(load_port, 'region', '') or '').strip()
    unload_region = str(getattr(unload_port, 'region', '') or '').strip()
    load_region_labels = list(getattr(load_port, 'region_labels', []) or [])
    unload_region_labels = list(getattr(unload_port, 'region_labels', []) or [])

    vessel_region_set = set(vessel_preferences)
    load_matches = sorted(vessel_region_set.intersection(load_region_labels))
    unload_matches = sorted(vessel_region_set.intersection(unload_region_labels))
    matched_labels = sorted(set(load_matches + unload_matches))
    if len(matched_labels) > 1:
        atomic_labels = [label for label in matched_labels if '/' not in label]
        if atomic_labels:
            matched_labels = atomic_labels

    matched_ports = []
    if load_matches:
        matched_ports.append('装港')
    if unload_matches:
        matched_ports.append('卸港')

    if load_matches and unload_matches:
        match_scope = '装卸港均匹配'
    elif load_matches:
        match_scope = '装港匹配'
    elif unload_matches:
        match_scope = '卸港匹配'
    elif not vessel_preferences:
        match_scope = '未配置航行区域倾向'
    elif not load_region_labels and not unload_region_labels:
        match_scope = '装卸港区域均未配置'
    else:
        match_scope = '未匹配'

    return {
        'vessel_region_preferences_text': raw_preferences or '、'.join(vessel_preferences),
        'vessel_region_preferences': vessel_preferences,
        'load_port_region': load_region,
        'unload_port_region': unload_region,
        'load_port_region_labels': load_region_labels,
        'unload_port_region_labels': unload_region_labels,
        'region_adaptation_match': bool(matched_labels),
        'region_adaptation_scope': match_scope,
        'region_adaptation_matched_labels': matched_labels,
        'region_adaptation_matched_ports': matched_ports,
    }


def create_default_port(port_name, vessel_codes):
    """创建默认港口信息

    当港口字典中找不到某个港口时，使用该函数兜底生成。这里记录每一项业务相关
    的默认值，使审核者能够看到 Excel 中未提供的港口信息。水深限制、装卸效率
    两项按业务口径不写入『默认值使用记录』。
    """
    # 延迟导入避免循环依赖
    from data_loader import record_default_value_usage

    source_type = '港口'
    record_default_value_usage(source_type, port_name, '经度', '0.0')
    record_default_value_usage(source_type, port_name, '纬度', '0.0')
    record_default_value_usage(source_type, port_name, '船视宝名称', f"{port_name}船视宝")
    record_default_value_usage(source_type, port_name, '航标名称', f"{port_name}航标")
    record_default_value_usage(source_type, port_name, '平均等泊时间（天）', 20.0 / 24)
    record_default_value_usage(source_type, port_name, '港使费（元）', 50000.0)
    record_default_value_usage(source_type, port_name, '港口靠离泊时间窗', '0-24（全天）')
    record_default_value_usage(source_type, port_name, '港口区域', '')
    # 以下两类按口径排除：水深限制(m)、港口装/卸货效率

    return Port(
        id=port_name,
        port_name=port_name,
        terminal_name=f"{port_name}港区",
        wharf_name=port_name,
        longitude="0.0",
        latitude="0.0",
        vessel_tracker_name=f"{port_name}船视宝",
        navigation_mark_name=f"{port_name}航标",
        loading_efficiency=4.0,
        unloading_efficiency=5.0,
        loading_time_per_unit=24 / (4.0 * 10000),
        unloading_time_per_unit=24 / (5.0 * 10000),
        opening_hour=0,
        closing_hour=24,
        max_draft=20.0,
        average_waiting_time=20.0,
        port_dues=50000.0,
        allowed_vessels=vessel_codes.copy(),
        port_operation_start_hour=0,
        port_operation_end_hour=24,
        region='',
        region_labels=[]
    )


def get_port_with_default(ports, port_name, vessel_codes):
    """获取港口信息，支持模糊匹配"""
    if port_name in ports:
        return ports[port_name]

    # 尝试模糊匹配
    for stored_key in ports.keys():
        if port_name in stored_key or stored_key in port_name:
            return ports[stored_key]

    # 都匹配不上才创建默认港口
    default_port = create_default_port(port_name, vessel_codes)
    ports[port_name] = default_port
    return default_port


def create_port_to_landmark_mapping(ports):
    """创建码头名称到航标名称的映射"""
    port_to_landmark = {}

    for port_key, port_obj in ports.items():
        wharf_name = port_obj.wharf_name.strip()
        landmark_name = port_obj.navigation_mark_name.strip()

        if wharf_name and landmark_name:
            port_to_landmark[wharf_name] = landmark_name

        # 同时支持港区名称和港口名称的映射
        if port_obj.terminal_name.strip():
            port_to_landmark[port_obj.terminal_name.strip()] = landmark_name
        if port_obj.port_name.strip():
            port_to_landmark[port_obj.port_name.strip()] = landmark_name

    return port_to_landmark


def create_port_to_navigation_mark_mapping(ports):
    """创建各级港口名称到航标名称的映射"""
    port_to_mark = {}

    for port_key, port_obj in ports.items():
        mark_name = port_obj.navigation_mark_name.strip()

        if mark_name:
            # 码头名称映射
            if port_obj.wharf_name.strip():
                port_to_mark[port_obj.wharf_name.strip()] = mark_name

            # 港区名称映射
            if port_obj.terminal_name.strip():
                port_to_mark[port_obj.terminal_name.strip()] = mark_name

            # 港口名称映射
            if port_obj.port_name.strip():
                port_to_mark[port_obj.port_name.strip()] = mark_name

            # 船视宝名称映射（用于兼容）
            if port_obj.vessel_tracker_name.strip():
                port_to_mark[port_obj.vessel_tracker_name.strip()] = mark_name

            # 组合名称映射
            if port_obj.port_name and port_obj.terminal_name:
                port_to_mark[f"{port_obj.port_name}-{port_obj.terminal_name}"] = mark_name
            if port_obj.terminal_name and port_obj.wharf_name:
                port_to_mark[f"{port_obj.terminal_name}-{port_obj.wharf_name}"] = mark_name

    return port_to_mark


def get_navigation_mark_name(port_name, port_to_mark_mapping, default_name=None):
    """获取港口对应的航标名称"""
    if not port_name:
        return default_name or port_name

    # 直接匹配
    if port_name in port_to_mark_mapping:
        return port_to_mark_mapping[port_name]

    # 模糊匹配
    for stored_key, mark_name in port_to_mark_mapping.items():
        if port_name in stored_key or stored_key in port_name:
            return mark_name

    return default_name or port_name


def create_port_to_vessel_tracker_mapping(ports):
    """创建各级港口名称到船视宝名称的映射"""
    port_to_tracker = {}

    for port_key, port_obj in ports.items():
        tracker_name = port_obj.vessel_tracker_name.strip()

        if tracker_name:
            # 码头名称映射
            if port_obj.wharf_name.strip():
                port_to_tracker[port_obj.wharf_name.strip()] = tracker_name

            # 港区名称映射
            if port_obj.terminal_name.strip():
                port_to_tracker[port_obj.terminal_name.strip()] = tracker_name

            # 港口名称映射
            if port_obj.port_name.strip():
                port_to_tracker[port_obj.port_name.strip()] = tracker_name

            # 航标名称映射
            if port_obj.navigation_mark_name.strip():
                port_to_tracker[port_obj.navigation_mark_name.strip()] = tracker_name

            # 组合名称映射
            if port_obj.port_name and port_obj.terminal_name:
                port_to_tracker[f"{port_obj.port_name}-{port_obj.terminal_name}"] = tracker_name
            if port_obj.terminal_name and port_obj.wharf_name:
                port_to_tracker[f"{port_obj.terminal_name}-{port_obj.wharf_name}"] = tracker_name

    return port_to_tracker


def get_vessel_tracker_name(port_name, port_to_tracker_mapping, default_name=None):
    """获取港口对应的船视宝名称"""
    if not port_name:
        return default_name or port_name

    # 直接匹配
    if port_name in port_to_tracker_mapping:
        return port_to_tracker_mapping[port_name]

    # 模糊匹配
    for stored_key, tracker_name in port_to_tracker_mapping.items():
        if port_name in stored_key or stored_key in port_name:
            return tracker_name

    return default_name or port_name


def get_freight_rate(load_port, unload_port, port_to_landmark, freight_rates,
                     default_freight_rate=75, order_id=None, source_type='订单'):
    """根据装卸港码头名称查询运价"""
    # 获取对应的航标名称
    load_landmark = port_to_landmark.get(load_port)
    unload_landmark = port_to_landmark.get(unload_port)

    if not load_landmark or not unload_landmark:
        print(f"警告： 无法找到港口对应的航标名称 {load_port}->{load_landmark}, {unload_port}->{unload_landmark}")
        if order_id is not None:
            from data_loader import record_default_value_usage
            record_default_value_usage(source_type, order_id, '运价', default_freight_rate)
        return default_freight_rate

    # 查询运价
    route_key = (load_landmark, unload_landmark)
    freight_rate = freight_rates.get(route_key)

    if freight_rate is None:
        print(f"警告：未找到航线 {load_landmark}->{unload_landmark} 的运价，使用默认运价 {default_freight_rate}")
        if order_id is not None:
            from data_loader import record_default_value_usage
            record_default_value_usage(source_type, order_id, '运价', default_freight_rate)
        return default_freight_rate

    return freight_rate


def get_allowed_vessels_by_ship_type(vessel_codes, vessel_info, vessel_types_str):
    """根据船型名称筛选允许的船舶"""
    if not vessel_types_str or pd.isna(vessel_types_str) or str(vessel_types_str).strip() == '':
        return vessel_codes.copy()

    allowed_vessels = []
    vessel_types_str = str(vessel_types_str).strip()

    # 处理多种分隔符
    vessel_types = vessel_types_str.replace('、', ',').replace('，', ',').replace('；', ',').replace(';', ',').split(',')

    for vessel_type in vessel_types:
        vessel_type = vessel_type.strip()
        if not vessel_type:
            continue

        # 精确匹配船型名称
        for vessel_code in vessel_codes:
            if vessel_info[vessel_code]['type'] == vessel_type:
                allowed_vessels.append(vessel_code)

    return list(set(allowed_vessels))  # 去重


def parse_vessel_ranges(range_str, vessel_codes, vessel_info):
    """解析船舶范围字符串 - 仅通过船型名称筛选"""
    if not range_str or pd.isna(range_str) or str(range_str).strip() == '':
        return vessel_codes.copy()

    result_vessel_codes = []
    range_str = str(range_str).strip()

    # 处理多种分隔符
    vessel_types = range_str.replace('、', ',').replace('，', ',').replace('；', ',').replace(';', ',').split(',')

    for vessel_type in vessel_types:
        vessel_type = vessel_type.strip()
        if not vessel_type:
            continue

        matched_vessels = []

        # 检查是否包含数字范围（如 "巴拿马6-6.5"）
        if '-' in vessel_type and any(char.isdigit() for char in vessel_type):
            import re
            # 匹配模式：船型名称 + 数字范围
            match = re.match(r'([a-zA-Z\u4e00-\u9fa5]+)(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)', vessel_type)
            if match:
                base_type = match.group(1)
                min_num = float(match.group(2))
                max_num = float(match.group(3))

                # 在船型名称中查找匹配的船舶
                for vessel_code in vessel_codes:
                    vessel_type_name = vessel_info[vessel_code]['type']

                    # 检查是否以基础船型名称开头
                    if vessel_type_name.startswith(base_type):
                        # 提取船型名称中的数字
                        type_numbers = re.findall(r'\d+(?:\.\d+)?', vessel_type_name)
                        for num_str in type_numbers:
                            num = float(num_str)
                            if min_num <= num <= max_num:
                                matched_vessels.append(f"{vessel_code}({vessel_type_name})")
                                result_vessel_codes.append(vessel_code)
                                break
            else:
                print(f"警告: 无法解析船型范围 '{vessel_type}'")
        else:
            # 精确船型名称匹配
            for vessel_code in vessel_codes:
                vessel_type_name = vessel_info[vessel_code]['type']

                # 精确匹配船舶类型
                if vessel_type_name == vessel_type:
                    matched_vessels.append(f"{vessel_code}({vessel_type_name})")
                    result_vessel_codes.append(vessel_code)

    return list(set(result_vessel_codes))


def get_max_cargo_by_draft_limit(vessel_type, max_draft, draft_data):
    """根据水深限制计算船舶最大载重"""
    if vessel_type not in draft_data:
        return float('inf')  # 如果没有吃水数据，不限制载重

    vessel_draft_info = draft_data[vessel_type]
    if not vessel_draft_info:
        return float('inf')

    # 获取该船型的所有吃水深度，按升序排列
    sorted_drafts = sorted(vessel_draft_info.keys())

    # 如果港口限制小于船舶最小吃水，返回0（无法进港）
    if max_draft < sorted_drafts[0]:
        return 0

    # 如果港口限制大于等于船舶最大吃水，返回最大载重
    if max_draft >= sorted_drafts[-1]:
        return vessel_draft_info[sorted_drafts[-1]]

    # 在船舶吃水范围内，找到不超过限制的最大载重
    max_cargo = 0
    for draft in sorted_drafts:
        if draft <= max_draft:
            max_cargo = vessel_draft_info[draft]
        else:
            break

    return max_cargo

