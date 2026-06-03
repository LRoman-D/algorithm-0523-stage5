# -*- coding: utf-8 -*-

"""
数据读取与预处理
从Excel文件加载船舶、任务、港口、距离等数据
"""

import re
import warnings
import pandas as pd
import random
from datetime import datetime

# 抑制pandas读取Excel时的FutureWarning警告
warnings.filterwarnings('ignore', category=FutureWarning, message='.*Inferring datetime64.*')
from models import Vessel, Task, Port
from priority_utils import extract_cargo_priority

# 全局标志：是否自动使用预设默认值（True=自动使用，False=逐个询问）
_USE_PRESET_DEFAULTS = True

# 默认值使用记录：记录哪些字段使用了默认值
_DEFAULT_VALUE_RECORDS = []
# 去重集合：对同一个 (来源类型, 名称/ID, 字段名) 只记录一次，避免热循环刷爆列表
_DEFAULT_VALUE_SEEN = set()

# 以下字段虽然允许使用默认值，但不写入“默认值使用记录”sheet
# 业务口径：水深限制、装卸效率由港口默认口径给出，不纳入异常跟踪
_DEFAULT_USAGE_EXCLUDED_FIELDS = {
    '港口装货效率（万吨/天）',
    '港口卸货效率（万吨/天）',
    '水深限制(m)',
    '匹配优先级（1-2）',
}

def set_use_preset_defaults(value: bool):
    """设置是否自动使用预设默认值"""
    global _USE_PRESET_DEFAULTS
    _USE_PRESET_DEFAULTS = value

def get_default_value_records():
    """获取默认值使用记录"""
    return _DEFAULT_VALUE_RECORDS

def clear_default_value_records():
    """清空默认值使用记录"""
    global _DEFAULT_VALUE_RECORDS, _DEFAULT_VALUE_SEEN
    _DEFAULT_VALUE_RECORDS = []
    _DEFAULT_VALUE_SEEN = set()

def record_default_value_usage(source_type, name_or_id, param_name, default_value):
    """公开 API：记录一条默认值使用记录（带去重）。

    供项目中所有使用默认值的位置调用（如距离缺失、燃油单价兜底、创建默认港口等）。
    同一个 (source_type, name_or_id, param_name) 只会被记录一次。
    """
    if param_name in _DEFAULT_USAGE_EXCLUDED_FIELDS:
        return

    key = (str(source_type), str(name_or_id), str(param_name))
    if key in _DEFAULT_VALUE_SEEN:
        return
    _DEFAULT_VALUE_SEEN.add(key)

    _DEFAULT_VALUE_RECORDS.append({
        '来源类型': source_type,
        '名称/ID': str(name_or_id),
        '字段名': param_name,
        '使用的默认值': str(default_value),
    })

# 保留内部别名以兼容现有调用点
_record_default_usage = record_default_value_usage

def _record_default_usage_and_return(source_type, name_or_id, param_name, default_value):
    """记录默认值使用并返回默认值（用于内联表达式）"""
    record_default_value_usage(source_type, name_or_id, param_name, default_value)
    return default_value

def ask_default_value(param_name, default_value, context=""):
    """当字段缺失时，根据全局标志决定使用默认值还是询问用户。

    Args:
        param_name: 参数名称（用于提示用户）
        default_value: 预设默认值
        context: 上下文信息（如船舶名称、港口名称等）

    Returns:
        最终使用的值
    """
    # 从 context 解析来源类型和名称（格式如 "船舶: XXX" 或 "港口: XXX"）
    if context and ': ' in context:
        source_type, name_or_id = context.split(': ', 1)
    else:
        source_type, name_or_id = '', context or ''

    if _USE_PRESET_DEFAULTS:
        _record_default_usage(source_type, name_or_id, param_name, default_value)
        return default_value

    context_str = f"（{context}）" if context else ""
    while True:
        user_input = input(
            f"\n⚠️  参数 [{param_name}]{context_str} 缺失或为空，预设默认值为: {default_value}\n"
            f"   是否使用预设默认值？(yes/no): "
        ).strip().lower()
        if user_input in ('yes', 'y'):
            _record_default_usage(source_type, name_or_id, param_name, default_value)
            return default_value
        elif user_input in ('no', 'n'):
            while True:
                manual_input = input(f"   请输入 [{param_name}] 的值: ").strip()
                if manual_input:
                    try:
                        # 尝试转换为与默认值相同的类型
                        if isinstance(default_value, float):
                            return float(manual_input)
                        elif isinstance(default_value, int):
                            return int(manual_input)
                        else:
                            return manual_input
                    except ValueError:
                        print(f"   ❌ 输入值类型不正确，请重新输入（期望类型: {type(default_value).__name__}）")
                else:
                    print("   ❌ 输入不能为空，请重新输入")
        else:
            print("   请输入 yes 或 no")
from utils import (
    extract_earliest_date, parse_time_window_with_dates,
    get_port_with_default, create_port_to_navigation_mark_mapping,
    get_navigation_mark_name, get_freight_rate, parse_vessel_ranges,
    get_allowed_vessels_by_ship_type, create_port_to_landmark_mapping,
    parse_port_operation_window, extract_region_labels
)

def load_vessels_from_excel(file_path, sheet_name='Sheet4 船舶信息表', available_codes=None):
    """加载船舶信息"""
    def get_float_with_default(value, default_value, param_name="", context=""):
        """获取浮点数值，如果为空则使用默认值"""
        if pd.isna(value) or value == '' or value == 0:
            return float(ask_default_value(param_name, default_value, context))
        return float(value)

    vessels = []
    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)

        for _, row in df.iterrows():
            vessel_code = str(row['船舶代码'])
            vessel_name = str(row['船名'])
            vessel_type = str(row['船型'])
            # 如果提供了可用代码列表，进行过滤
            if available_codes is not None:
                if vessel_code not in available_codes and vessel_name not in available_codes:
                    continue  # 跳过不在可用列表中的船舶

            ctx = f"船舶: {vessel_name}"

            # 航速参数 - 处理可能的空值
            min_speed_val = row.get('空载时超低经济航速(节)')
            min_speed = float(min_speed_val) if pd.notna(min_speed_val) and min_speed_val != '' else float(ask_default_value('空载时超低经济航速(节)', 10, ctx))

            max_speed_val = row.get('空载时最高持续航速(节)')
            max_speed = float(max_speed_val) if pd.notna(max_speed_val) and max_speed_val != '' else float(ask_default_value('空载时最高持续航速(节)', 15, ctx))

            ballast_speed_val = row.get('空载时经济航速(nm/h)')
            ballast_speed = float(ballast_speed_val) if pd.notna(ballast_speed_val) and ballast_speed_val != '' else float(ask_default_value('空载时经济航速(nm/h)', 10, ctx))

            laden_speed_val = row.get('重载时经济航速(nm/h)')
            laden_speed = float(laden_speed_val) if pd.notna(laden_speed_val) and laden_speed_val != '' else float(ask_default_value('重载时经济航速(nm/h)', 12.5, ctx))

            # 油耗参数
            loading_cons_val = row.get('装载时单位油耗（吨/万吨）')
            loading_cons = float(loading_cons_val) if pd.notna(loading_cons_val) and loading_cons_val != '' else float(ask_default_value('装载时单位油耗（吨/万吨）', random.uniform(0.5, 2), ctx))

            unloading_cons_val = row.get('卸载时单位油耗（吨/万吨）')
            unloading_cons = float(unloading_cons_val) if pd.notna(unloading_cons_val) and unloading_cons_val != '' else float(ask_default_value('卸载时单位油耗（吨/万吨）', random.uniform(2, 10), ctx))

            ballast_idle_cons_val = row.get('空载等待单位油耗（吨/天）')
            ballast_idle_cons = float(ballast_idle_cons_val) if pd.notna(ballast_idle_cons_val) and ballast_idle_cons_val != '' else float(ask_default_value('空载等待单位油耗（吨/天）', 15, ctx))

            laden_idle_cons_val = row.get('重载等待单位油耗（吨/天）')
            laden_idle_cons = float(laden_idle_cons_val) if pd.notna(laden_idle_cons_val) and laden_idle_cons_val != '' else float(ask_default_value('重载等待单位油耗（吨/天）', 15, ctx))

            region_preferences_raw = row.get('航行区域倾向', '')
            if pd.isna(region_preferences_raw):
                region_preferences_raw = ''
            else:
                region_preferences_raw = str(region_preferences_raw).strip()

            vessel = Vessel(
                id=f"V{int(row['序号'])}",
                name=vessel_name,
                type=vessel_type,
                code=vessel_code,
                imo=str(row['IMO号']),
                dwt=float(row['最大载重（吨）']),
                max_draft=float(row['最大吃水（米）']),
                ballast_disp=get_float_with_default(row.get('空载排水量（吨）'), 15000, '空载排水量（吨）', ctx),

                # 航速参数
                min_speed=min_speed,
                max_speed=max_speed,
                ballast_speed=ballast_speed,
                laden_speed=laden_speed,

                # 油耗参数
                loading_cons=loading_cons,
                unloading_cons=unloading_cons,
                ballast_idle_cons=ballast_idle_cons,
                laden_idle_cons=laden_idle_cons,

                # 燃油系数
                fuel_a=get_float_with_default(row.get('燃油系数A'), 0.0000013683, '燃油系数A', ctx),
                fuel_b=get_float_with_default(row.get('燃油系数B'), 0.30005, '燃油系数B', ctx),
                fuel_c=get_float_with_default(row.get('燃油系数C'), -1.5056, '燃油系数C', ctx),
                fuel_price=get_float_with_default(row.get('燃油单价（元/吨）'), 4500, '燃油单价（元/吨）', ctx),

                # 成本参数
                daily_fixed_cost=get_float_with_default(row.get('日固定成本（元）'), 100000, '日固定成本（元）', ctx),

                # 动态信息（在load_and_set_vessel_dynamic_info中设置）
                eta=None,
                eta_terminal=None,
                current_speed=None,
                vessel_status=None,
                cargo_status=None,
                raw_region_preferences=region_preferences_raw,
                region_preferences=extract_region_labels(region_preferences_raw)

            )
            vessels.append(vessel)

    return vessels

def get_available_vessel_codes(file_path, sheet_name='Sheet5 船舶动态信息表'):
    """获取动态信息表中可用的船舶代码列表。"""
    available_codes = set()

    if isinstance(sheet_name, (list, tuple, set)):
        sheet_names = list(sheet_name)
    else:
        sheet_names = [sheet_name]

    with pd.ExcelFile(file_path) as excel_file:
        for current_sheet_name in sheet_names:
            df = pd.read_excel(excel_file, sheet_name=current_sheet_name)

            for _, row in df.iterrows():
                # 优先使用船舶代码
                if '船舶代码' in df.columns and pd.notna(row.get('船舶代码')):
                    vessel_code = str(row['船舶代码']).strip()
                    if vessel_code:
                        available_codes.add(vessel_code)
                # 如果没有船舶代码，使用船名
                elif '船名' in df.columns and pd.notna(row.get('船名')):
                    vessel_name = str(row['船名']).strip()
                    if vessel_name:
                        available_codes.add(vessel_name)

    return sorted(available_codes)

# ---------------------------------------------------------------------------
# 船舶不可用时段（"可用时段"列）解析
# ---------------------------------------------------------------------------
# 单元格文本格式（业务录入约定）：
#   单段：   2026/5/1~2026/5/15[维保]
#   多段：   2026/5/1~2026/5/15[维保]; 2026/6/1~[报废]
#   开区间： 2026/6/1~[报废]          （结束留空 = 无期限停用）
# 兼容要点：
#   - 段分隔符：; ； 换行
#   - 区间分隔符：~ ～ 至 到
#   - 原因支持 [..] (..) （..）三种括号；也允许裸写在日期后（取首个识别不到为日期的尾串）
#   - 日期复用项目内已有的多格式解析（YYYY/M/D、YYYY-M-D、带时分秒等）

_UNAVAIL_DATE_RE = re.compile(
    r'(\d{4}[/\-年]\s*\d{1,2}[/\-月]\s*\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)'
)
_UNAVAIL_REASON_BRACKET_RE = re.compile(r'[\[\(（【](.+?)[\]\)）】]')
_UNAVAIL_RANGE_MARK_RE = re.compile(r'[~～]|至|到')
_UNAVAIL_SEG_SPLIT_RE = re.compile(r'[;；\n\r]+')


def _normalize_unavailable_datetime_text(value):
    """规范化不可用时段文本，统一全角标点与中式日期/时间写法。"""
    if value is None:
        return ''

    text = str(value).strip()
    if not text:
        return ''

    text = text.replace('：', ':').replace('　', ' ').replace('T', ' ')
    text = re.sub(r'\s*年\s*', '/', text)
    text = re.sub(r'\s*月\s*', '/', text)
    text = re.sub(r'\s*日\s*', ' ', text)
    text = re.sub(
        r'(\d{1,2})\s*时\s*(\d{1,2})\s*分\s*(\d{1,2})\s*秒',
        r'\1:\2:\3',
        text,
    )
    text = re.sub(r'(\d{1,2})\s*时\s*(\d{1,2})\s*分', r'\1:\2', text)
    text = re.sub(r'(\d{1,2})\s*时', r'\1:00', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _parse_date_loose(value):
    """宽松解析日期时间，失败返回 None（不向用户询问默认值）。"""
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, datetime):
        return value
    s = _normalize_unavailable_datetime_text(value)
    if not s:
        return None
    formats = [
        '%Y/%m/%d %H:%M:%S', '%Y-%m-%d %H:%M:%S',
        '%Y/%m/%d %H:%M',    '%Y-%m-%d %H:%M',
        '%Y/%m/%d',          '%Y-%m-%d',
    ]
    for fmt in formats:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return pd.to_datetime(s).to_pydatetime()
    except Exception:
        return None


def _warn_unavailable_period(ctx, text, message):
    """统一输出不可用时段解析告警，避免依赖终端 Unicode 支持。"""
    print(f"警告: {ctx} 不可用时段 '{text}' {message}，已跳过该段")


def _extract_leading_date(text):
    """从字符串开头提取一个日期时间 token，返回 (date_str, remainder) 或 (None, text)。"""
    if not text:
        return None, text
    m = _UNAVAIL_DATE_RE.match(text.strip())
    if not m:
        return None, text
    date_str = m.group(1)
    remainder = text.strip()[m.end():].strip()
    return date_str, remainder


def _parse_one_unavailable_segment(segment_text, reference_date, ctx):
    """解析单段不可用时段文本，返回 dict 或 None。

    策略：先摘原因（括号内），再按区间分隔符 split 出左右两个子串，
    分别解析日期；这样能区分"开区间"和"左/右侧日期非法"两种情况。
    """
    text = str(segment_text).strip()
    if not text:
        return None
    normalized_text = _normalize_unavailable_datetime_text(text)

    # 1) 抽取括号内的原因（如果有）
    reason = ''
    bracket_match = _UNAVAIL_REASON_BRACKET_RE.search(normalized_text)
    if bracket_match:
        reason = bracket_match.group(1).strip()
        text_wo_reason = (
            normalized_text[:bracket_match.start()] + ' ' + normalized_text[bracket_match.end():]
        ).strip()
    else:
        text_wo_reason = normalized_text

    # 2) 按区间分隔符 split（只拆一次，兼容一段内可能出现的多重分隔）
    parts = _UNAVAIL_RANGE_MARK_RE.split(text_wo_reason, maxsplit=1)
    if len(parts) < 2:
        _warn_unavailable_period(ctx, text, "缺少区间分隔符（~/至/到）")
        return None

    left_raw, right_raw = parts[0].strip(), parts[1].strip()

    # 3) 左侧必须是有效开始日期
    left_date_str, left_tail = _extract_leading_date(left_raw)
    if left_date_str is None:
        _warn_unavailable_period(ctx, text, "起始日期非法")
        return None
    start_dt = _parse_date_loose(left_date_str)
    if start_dt is None:
        _warn_unavailable_period(ctx, text, "起始日期解析失败")
        return None

    # 4) 右侧：空 = 开区间；非空则必须是有效结束日期
    end_dt = None
    right_tail = right_raw
    if right_raw:
        right_date_str, right_tail = _extract_leading_date(right_raw)
        if right_date_str is None:
            # 右侧有内容但不是日期 —— 判为原因裸写的情况需要收紧：只有当这段内容里
            # 确实没看到数字时才容忍，否则视为结束日期非法
            if any(ch.isdigit() for ch in right_raw):
                _warn_unavailable_period(ctx, text, "结束日期非法")
                return None
            # 无数字 → 视为开区间 + 尾部原因
            end_dt = None
            right_tail = right_raw
        else:
            end_dt = _parse_date_loose(right_date_str)
            if end_dt is None:
                _warn_unavailable_period(ctx, text, "结束日期解析失败")
                return None

    # 5) 原因兜底：若括号里没抓到，用左右两侧的尾串拼
    if not reason:
        tail = (left_tail + ' ' + right_tail).strip()
        tail = re.sub(r'\s+', ' ', tail).strip(' ,，。.')
        if tail:
            reason = tail

    # 6) 换算成相对小时（保留分钟精度）
    start_hour = (start_dt - reference_date).total_seconds() / 3600
    end_hour = None
    if end_dt is not None:
        end_hour = (end_dt - reference_date).total_seconds() / 3600
        if end_hour <= start_hour:
            _warn_unavailable_period(ctx, text, "结束时间不晚于开始时间")
            return None

    return {
        'start': start_hour,
        'end': end_hour,   # None 表示开区间
        'reason': reason,
        'raw': text,
        'start_dt': start_dt,
        'end_dt': end_dt,
    }


def parse_unavailable_periods(cell_value, reference_date, ctx=""):
    """解析"不可用时段/可用时段"单元格文本，返回 period dict 列表（按起始时间升序）。"""
    if cell_value is None:
        return []
    if isinstance(cell_value, float) and pd.isna(cell_value):
        return []
    s = str(cell_value).strip()
    if not s:
        return []

    periods = []
    for seg in _UNAVAIL_SEG_SPLIT_RE.split(s):
        seg = seg.strip()
        if not seg:
            continue
        parsed = _parse_one_unavailable_segment(seg, reference_date, ctx)
        if parsed is not None:
            periods.append(parsed)

    # 按起始时间排序，便于后续判定和导出
    periods.sort(key=lambda p: p['start'])
    return periods


def _warn_unavailable_vs_schedule_conflicts(vessel):
    """如果船舶已有 schedule，检查新加载的不可用时段是否与其冲突并告警。

    动态加载阶段通常 schedule 为空；此函数主要在"保存编辑"场景或重加载时生效。
    """
    if not getattr(vessel, 'schedule', None) or not vessel.unavailable_periods:
        return
    for task in vessel.schedule:
        dep = task.get('departure_time')
        fin = task.get('completion_time')
        if dep is None or fin is None:
            continue
        conflicts = vessel.conflicting_unavailable_periods(dep, fin)
        if conflicts:
            reasons = '; '.join(
                (p.get('reason') or '未注明原因') + f"[{p.get('raw', '')}]" for p in conflicts
            )
            print(
                f"⚠️  告警: 船舶{vessel.code}({vessel.name}) 已排任务"
                f"{task.get('task_id', '?')} 执行区间"
                f"[{dep:.1f}h, {fin:.1f}h] 与不可用时段冲突: {reasons}"
            )


def load_and_set_vessel_dynamic_info(vessels, file_path, sheet_name='Sheet5 船舶动态信息表',
                                     reference_date=None, ports=None):
    """读取船舶动态信息并设置到船舶对象中"""
    if reference_date is None:
        raise ValueError("请传入参考时间 reference_date")

    def parse_datetime_flexible(time_value, reference_date, context=""):
        """灵活解析各种时间格式"""
        if pd.isna(time_value) or str(time_value).strip() == '':
            result = ask_default_value('预空时间', reference_date, context)
            if isinstance(result, str):
                # 用户手动输入了时间字符串，尝试解析
                try:
                    return datetime.strptime(result, '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    try:
                        return datetime.strptime(result, '%Y/%m/%d %H:%M:%S')
                    except ValueError:
                        print(f"   ❌ 无法解析时间格式，使用参考时间")
                        return reference_date
            return result  # 空值返回参考时间或用户指定值

        try:
            # 如果已经是datetime对象，直接返回
            if isinstance(time_value, datetime):
                return time_value

            # 转换为字符串进行解析
            time_str = str(time_value).strip()

            # 尝试多种时间格式
            time_formats = [
                '%Y/%m/%d %H:%M:%S',  # 2025/7/31 16:00:00
                '%Y-%m-%d %H:%M:%S',  # 2025-07-31 16:00:00
                '%Y/%m/%d %H:%M',  # 2025/7/31 16:00
                '%Y-%m-%d %H:%M',  # 2025-07-31 16:00
                '%Y/%m/%d',  # 2025/7/31
                '%Y-%m-%d',  # 2025-07-31
                '%m/%d/%Y %H:%M:%S',  # 7/31/2025 16:00:00
                '%m-%d-%Y %H:%M:%S',  # 07-31-2025 16:00:00
            ]

            for fmt in time_formats:
                try:
                    return datetime.strptime(time_str, fmt)
                except ValueError:
                    continue

            # 如果所有格式都失败，尝试pandas的自动解析
            try:
                return pd.to_datetime(time_value)
            except:
                print(f"警告: 无法解析时间格式 '{time_value}'，使用参考时间")
                return reference_date

        except Exception as e:
            print(f"警告: 解析时间时出错 '{time_value}': {str(e)}，使用参考时间")
            return reference_date

    # 创建航标名称到航标名称的映射
    port_to_mark_mapping = None
    if ports:
        port_to_mark_mapping = create_port_to_navigation_mark_mapping(ports)

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)

        # 创建船舶代码和船舶名称到船舶对象的映射
        vessel_dict = {vessel.code: vessel for vessel in vessels}
        vessel_name_dict = {vessel.name: vessel for vessel in vessels}

        for _, row in df.iterrows():
            vessel = None

            # 优先使用船舶代码匹配
            if '船舶代码' in df.columns and pd.notna(row.get('船舶代码')):
                vessel_code = str(row['船舶代码']).strip()
                vessel = vessel_dict.get(vessel_code)

            # 如果代码匹配失败，尝试使用船舶名称匹配
            if vessel is None and '船名' in df.columns and pd.notna(row.get('船名')):
                vessel_name = str(row['船名']).strip()
                vessel = vessel_name_dict.get(vessel_name)

            if vessel is None:
                continue

            # 设置预计抵达港区
            original_terminal = str(row['预计抵达港区'])
            if port_to_mark_mapping:
                vessel.eta_terminal = get_navigation_mark_name(original_terminal, port_to_mark_mapping,
                                                               original_terminal)
            else:
                vessel.eta_terminal = original_terminal

            # 处理预计可用时间 - 使用改进的解析函数
            available_time_raw = row['预空时间']
            available_datetime = parse_datetime_flexible(available_time_raw, reference_date, f"船舶: {vessel.name}")

            # 计算相对于参考时间的小时数
            time_delta = (available_datetime - reference_date).total_seconds() / 3600

            # 如果早于参考时间，设为0；否则保持计算结果
            vessel.eta = max(0, time_delta)  # 不能早于当前时间


            # 设置其他动态信息
            ctx = f"船舶: {vessel.name}"

            voyage_no_val = row.get('航次号')
            if pd.isna(voyage_no_val) or voyage_no_val == '':
                vessel.voyage_no = ''
            else:
                vessel.voyage_no = str(voyage_no_val).strip()
            vessel.dynamic_sheet_name = sheet_name

            current_speed_val = row.get('航速')
            if pd.isna(current_speed_val) or current_speed_val == '':
                vessel.current_speed = ask_default_value('航速', vessel.ballast_speed, ctx)
            else:
                vessel.current_speed = current_speed_val

            vessel_status_val = row.get('船舶状态')
            if pd.isna(vessel_status_val) or vessel_status_val == '':
                vessel.vessel_status = ask_default_value('船舶状态', 'available', ctx)
            else:
                vessel.vessel_status = vessel_status_val

            cargo_status_val = row.get('装载状态')
            if pd.isna(cargo_status_val) or cargo_status_val == '':
                vessel.cargo_status = ask_default_value('装载状态', 'ballast', ctx)
            else:
                vessel.cargo_status = cargo_status_val

            # 处理优先级空值
            priority_val = row.get('匹配优先级（1-2）')
            if pd.isna(priority_val) or priority_val == '' or priority_val is None:
                vessel.priority = int(ask_default_value('匹配优先级（1-2）', 2, ctx))
            else:
                vessel.priority = int(priority_val)

            region_preferences_raw = row.get('航行区域倾向', '')
            if pd.isna(region_preferences_raw):
                region_preferences_raw = ''
            else:
                region_preferences_raw = str(region_preferences_raw).strip()
            vessel.raw_region_preferences = region_preferences_raw
            vessel.region_preferences = extract_region_labels(region_preferences_raw)

            # 解析不可用时段列；兼容旧模板中误命名为"可用时段"的列。
            unavailable_raw = row.get('不可用时段', None)
            if (unavailable_raw is None or
                    (isinstance(unavailable_raw, float) and pd.isna(unavailable_raw)) or
                    str(unavailable_raw).strip() == ''):
                unavailable_raw = row.get('可用时段', None)
            vessel.unavailable_periods = parse_unavailable_periods(
                unavailable_raw, reference_date, ctx=f"船舶: {vessel.name}({vessel.code})"
            )
            if vessel.unavailable_periods:
                # 此处 schedule 一般为空，仅在重加载/保存编辑时生效
                _warn_unavailable_vs_schedule_conflicts(vessel)

def load_marine_orders_from_excel(file_path, vessel_codes, vessel_info, ports, freight_rates,
                                  port_to_landmark, sheet_name='Sheet1 海洋油订单'):
    """加载海洋油订单"""
    orders = []

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)

        first_valid_date = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        #first_valid_date = datetime(2026, 4, 20, 0, 0, 0)

        for _, row in df.iterrows():
            earliest_time, latest_time = parse_time_window_with_dates(row['受载期'], first_valid_date)

            assigned_vessel = None
            if '指定船舶' in row and pd.notna(row['指定船舶']) and str(row['指定船舶']).strip() != '':
                assigned_vessel = str(row['指定船舶']).strip()

            # 解析订单允许船舶列表-支持载重范围
            # is_vessel_type_specified 区分"算例真的指定了船型"vs"算例没填默认填全集"
            if '指定船型' in row and pd.notna(row['指定船型']):
                allowed_vessels = parse_vessel_ranges(row['指定船型'], vessel_codes, vessel_info)
                is_vessel_type_specified = True
            else:
                allowed_vessels = vessel_codes.copy()
                is_vessel_type_specified = False

            # 读取加温字段
            heating_required = False
            if '是否加温' in row and pd.notna(row['是否加温']):
                heating_val = str(row['是否加温']).strip().lower()
                heating_required = heating_val in ['是', 'yes', 'true', '1', 'y']

            # 通过运价表查询运价
            load_port = str(row['装港'])
            unload_port = str(row['卸港'])
            order_id = f"M{int(row['序号'])}"
            freight_rate = get_freight_rate(
                load_port, unload_port, port_to_landmark, freight_rates,
                order_id=order_id,
            )

            order = Task(
                id=order_id,
                task_type="marine",
                load_port=str(row['装港']),
                unload_port=str(row['卸港']),
                volume=int(float(row['货量规模/万吨']) * 10000),  # 吨为单位
                earliest_load_time=earliest_time,  # 受载期
                latest_load_time=latest_time,  # 受载期
                allowed_vessels=allowed_vessels,  # 指定船型
                assigned_vessel=assigned_vessel,  #指定船舶
                freight_rate=freight_rate,  # 收入为运价×货量
                heating_required=heating_required,  # 是否加温
                is_vessel_type_specified=is_vessel_type_specified,
            )
            orders.append(order)

    return orders, first_valid_date

def load_client_orders_from_excel(file_path, vessel_codes, vessel_info, ports, freight_rates, 
                                  port_to_landmark, sheet_name='Sheet2 大客户订单', reference_date=None):
    """加载大客户订单"""
    orders = []

    if reference_date is None:
        raise ValueError("请传入参考时间 reference_date")

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)
        for _, row in df.iterrows():
            earliest_time, latest_time = parse_time_window_with_dates(row['受载期'], reference_date)
            cargo_priority = extract_cargo_priority(row)

            assigned_vessel = None
            if '指定船舶' in row and pd.notna(row['指定船舶']) and str(row['指定船舶']).strip() != '':
                assigned_vessel = str(row['指定船舶']).strip()

            # 解析订单允许船舶列表-支持载重范围
            # is_vessel_type_specified 区分"算例真的指定了船型"vs"算例没填默认填全集"
            if '指定船型' in row and pd.notna(row['指定船型']):
                allowed_vessels = parse_vessel_ranges(row['指定船型'], vessel_codes, vessel_info)
                is_vessel_type_specified = True
            else:
                allowed_vessels = vessel_codes.copy()
                is_vessel_type_specified = False

            # 读取加温字段
            heating_required = False
            if '是否加温' in row and pd.notna(row['是否加温']):
                heating_val = str(row['是否加温']).strip().lower()
                heating_required = heating_val in ['是', 'yes', 'true', '1', 'y']

            load_port_raw = str(row['装港'])
            is_splittable = False
            split_ports = []
            split_remarks = None
            display_load_port = load_port_raw

            # 通过运价表查询运价
            unload_port = str(row['卸港'])
            order_id = f"C{int(row['序号'])}"
            freight_rate = get_freight_rate(
                display_load_port, unload_port, port_to_landmark, freight_rates,
                order_id=order_id,
            )

            order = Task(
                id=order_id,
                task_type="client",
                load_port=display_load_port,
                unload_port=unload_port,
                volume=int(float(row['货量规模/万吨']) * 10000),  # 吨为单位
                earliest_load_time=earliest_time,
                latest_load_time=latest_time,
                allowed_vessels=allowed_vessels,
                assigned_vessel=assigned_vessel,
                freight_rate=freight_rate,
                heating_required=heating_required,  # 是否加温
                cargo_priority=cargo_priority,
                is_splittable=is_splittable,
                split_ports=split_ports,
                split_remarks=split_remarks,
                is_vessel_type_specified=is_vessel_type_specified,
            )
            orders.append(order)

    return orders


def _parse_is_splittable(row):
    """解析'是否可拆'字段，返回布尔值"""
    if '是否可拆' not in row or pd.isna(row['是否可拆']):
        return False
    val = str(row['是否可拆']).strip().lower()
    return val in ['1', 'true', '是', 'yes', 'y']


def _parse_split_ports(load_port_str):
    """解析含多个装港的字符串，如 '大连鲇1/大连鲇2' → ['大连鲇1', '大连鲇2']"""
    if not load_port_str or pd.isna(load_port_str):
        return []
    raw = str(load_port_str).strip()
    for sep in ['/', '、', '，', ',', '；', ';']:
        if sep in raw:
            return [p.strip() for p in raw.split(sep) if p.strip()]
    return [raw]


def _parse_split_remarks(row):
    """读取备注字段原文（用于拆分业务规则解析）"""
    if '备注' not in row or pd.isna(row['备注']):
        return None
    val = str(row['备注']).strip()
    return val if val and val.lower() != 'none' else None


def load_yuanhaijingcheng_orders_from_excel(file_path, vessel_codes, vessel_info, ports, freight_rates,
                                            port_to_landmark, sheet_name='Sheet3 远海景城订单', reference_date=None):
    """加载远海景城订单"""
    orders = []

    if reference_date is None:
        raise ValueError("请传入参考时间 reference_date")

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)
        for _, row in df.iterrows():
            earliest_time, latest_time = parse_time_window_with_dates(row['受载期'], reference_date)
            cargo_priority = extract_cargo_priority(row)

            assigned_vessel = None
            if '指定船舶' in row and pd.notna(row['指定船舶']) and str(row['指定船舶']).strip() != '':
                assigned_vessel = str(row['指定船舶']).strip()

            # 解析订单允许船舶列表-支持载重范围
            # is_vessel_type_specified 区分"算例真的指定了船型"vs"算例没填默认填全集"
            if '指定船型' in row and pd.notna(row['指定船型']):
                allowed_vessels = parse_vessel_ranges(row['指定船型'], vessel_codes, vessel_info)
                is_vessel_type_specified = True
            else:
                allowed_vessels = vessel_codes.copy()
                is_vessel_type_specified = False

            # 读取加温字段
            heating_required = False
            if '是否加温' in row and pd.notna(row['是否加温']):
                heating_val = str(row['是否加温']).strip().lower()
                heating_required = heating_val in ['是', 'yes', 'true', '1', 'y']

            load_port_raw = str(row['装港'])
            is_splittable = False
            split_ports = []
            split_remarks = None
            display_load_port = load_port_raw

            # 通过运价表查询运价
            unload_port = str(row['卸港'])
            order_id = f"Y{int(row['序号'])}"
            freight_rate = get_freight_rate(
                display_load_port, unload_port, port_to_landmark, freight_rates,
                order_id=order_id,
            )

            order = Task(
                id=order_id,  # Y表示远海景城订单
                task_type="yuanhaijingcheng",  # 新的任务类型
                load_port=display_load_port,
                unload_port=unload_port,
                volume=int(float(row['货量规模/万吨']) * 10000),  # 吨为单位
                earliest_load_time=earliest_time,
                latest_load_time=latest_time,
                allowed_vessels=allowed_vessels,
                assigned_vessel=assigned_vessel,
                freight_rate=freight_rate,
                heating_required=heating_required,
                cargo_priority=cargo_priority,
                is_splittable=is_splittable,
                split_ports=split_ports,
                split_remarks=split_remarks,
                is_vessel_type_specified=is_vessel_type_specified,
            )
            orders.append(order)

    return orders


def load_product_oil_orders_from_excel(file_path, vessel_codes, vessel_info, ports, freight_rates,
                                       port_to_landmark, sheet_name='sheet12 成品油订单', reference_date=None):
    """加载成品油订单。"""
    orders = []

    if reference_date is None:
        raise ValueError("请传入参考时间 reference_date")

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)
        for _, row in df.iterrows():
            if pd.isna(row.get('序号')):
                continue

            earliest_time, latest_time = parse_time_window_with_dates(row['受载期'], reference_date)
            cargo_priority = extract_cargo_priority(row)

            assigned_vessel = None
            if '指定船舶' in row and pd.notna(row['指定船舶']) and str(row['指定船舶']).strip() != '':
                assigned_vessel = str(row['指定船舶']).strip()

            # is_vessel_type_specified 区分"算例真的指定了船型"vs"算例没填默认填全集"
            if '指定船型' in row and pd.notna(row['指定船型']):
                allowed_vessels = parse_vessel_ranges(row['指定船型'], vessel_codes, vessel_info)
                is_vessel_type_specified = True
            else:
                allowed_vessels = vessel_codes.copy()
                is_vessel_type_specified = False

            heating_required = False
            if '是否加温' in row and pd.notna(row['是否加温']):
                heating_val = str(row['是否加温']).strip().lower()
                heating_required = heating_val in ['是', 'yes', 'true', '1', 'y']

            load_port = str(row['装港'])
            unload_port = str(row['卸港'])
            order_id = f"P{int(row['序号'])}"
            freight_rate = get_freight_rate(
                load_port, unload_port, port_to_landmark, freight_rates,
                order_id=order_id,
            )

            order = Task(
                id=order_id,
                task_type="product_oil",
                load_port=load_port,
                unload_port=unload_port,
                volume=int(float(row['货量规模/万吨']) * 10000),
                earliest_load_time=earliest_time,
                latest_load_time=latest_time,
                allowed_vessels=allowed_vessels,
                assigned_vessel=assigned_vessel,
                freight_rate=freight_rate,
                heating_required=heating_required,
                cargo_priority=cargo_priority,
                is_vessel_type_specified=is_vessel_type_specified,
            )
            orders.append(order)

    return orders

def load_ports_from_excel(file_path, vessel_codes, vessel_info, sheet_name='Sheet6 港口信息表'):
    """加载港区信息"""
    ports = {}

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)
        for _, row in df.iterrows():
            port_name = str(row['一级港口']).strip()
            terminal_name = str(row['二级港区']).strip()
            wharf_name = str(row['码头名称']).strip()
            terminal_id = f"{port_name}-{terminal_name}-{wharf_name}"

            # 计算装卸时间
            ctx = f"港口: {terminal_id}"

            # 处理null、空字符串和0值的情况
            def get_efficiency(val, default, param_name="", ctx=""):
                if pd.isnull(val) or val == '' or val == 0:
                    return float(ask_default_value(param_name, default, ctx))
                return float(val)

            loading_efficiency = get_efficiency(row.get('港口装货效率（万吨/天）'), 4, '港口装货效率（万吨/天）', ctx)
            unloading_efficiency = get_efficiency(row.get('港口卸货效率（万吨/天）'), 5, '港口卸货效率（万吨/天）', ctx)
            loading_time_per_unit = 24 / (loading_efficiency * 10000)  # 小时/吨
            unloading_time_per_unit = 24 / (unloading_efficiency * 10000)  # 小时/吨

            # 其他字段的处理
            def get_float_port(val, default, param_name="", ctx=""):
                if pd.isnull(val) or val == '':
                    return float(ask_default_value(param_name, default, ctx))
                return float(val)

            # 根据可用船型字段筛选允许的船舶
            vessel_types_str = row.get('可用船型', '')
            allowed_vessels = get_allowed_vessels_by_ship_type(vessel_codes, vessel_info, vessel_types_str)

            waiting_time_days = row.get('平均等泊时间（天）')
            if pd.isnull(waiting_time_days) or waiting_time_days == '' or waiting_time_days is None:
                waiting_time_days = ask_default_value('平均等泊时间（天）', 1, ctx)
            average_waiting_time = float(waiting_time_days) * 24

            port_dues = row.get('港使费（元）')
            if pd.isnull(port_dues) or port_dues == '' or port_dues is None:
                port_dues = ask_default_value('港使费（元）', 50000, ctx)

            # 处理经纬度等可能为空的字段
            longitude_val = row.get('经度')
            longitude = str(longitude_val) if pd.notna(longitude_val) and longitude_val != '' else str(ask_default_value('经度', '', ctx))

            latitude_val = row.get('纬度')
            latitude = str(latitude_val) if pd.notna(latitude_val) and latitude_val != '' else str(ask_default_value('纬度', '', ctx))

            vessel_tracker_val = row.get('船视宝名称')
            vessel_tracker_name = str(vessel_tracker_val) if pd.notna(vessel_tracker_val) and vessel_tracker_val != '' else ''

            nav_mark_val = row.get('航标名称')
            navigation_mark_name = str(nav_mark_val) if pd.notna(nav_mark_val) and nav_mark_val != '' else str(ask_default_value('航标名称', '', ctx))

            port_operation_start_hour, port_operation_end_hour = parse_port_operation_window(
                row.get('允许靠离泊开始时间', row.get('港口靠离泊时间窗（开始时间）')),
                row.get('允许靠离泊结束时间', row.get('港口靠离泊时间窗（结束时间）'))
            )

            port_region = row.get('港口区域', '')
            if pd.isna(port_region):
                port_region = ''
            else:
                port_region = str(port_region).strip()

            port = Port(
                id=terminal_id,
                port_name=port_name,  # 一级港口
                terminal_name=terminal_name,  # 二级港区
                wharf_name=wharf_name,  # 三级码头
                longitude=longitude,
                latitude=latitude,
                vessel_tracker_name=vessel_tracker_name,
                navigation_mark_name=navigation_mark_name,
                loading_efficiency=loading_efficiency,
                unloading_efficiency=unloading_efficiency,
                opening_hour=port_operation_start_hour,
                closing_hour=port_operation_end_hour,
                loading_time_per_unit=loading_time_per_unit,
                unloading_time_per_unit=unloading_time_per_unit,
                max_draft=float(row.get('水深限制(m)')) if pd.notna(row.get('水深限制(m)')) and row.get('水深限制(m)') != '' else 20.0,
                average_waiting_time=average_waiting_time,
                port_dues=port_dues,
                allowed_vessels=allowed_vessels,
                port_operation_start_hour=port_operation_start_hour,
                port_operation_end_hour=port_operation_end_hour,
                region=port_region,
                region_labels=extract_region_labels(port_region)
            )
            port_keys = []

            # 1. 完整的组合ID
            port_keys.append(terminal_id)

            # 2. 各级名称（避免空值）
            if wharf_name and wharf_name.strip() and wharf_name.strip() != 'nan':
                port_keys.append(wharf_name.strip())

            if terminal_name and terminal_name.strip() and terminal_name.strip() != 'nan':
                port_keys.append(terminal_name.strip())

            if port_name and port_name.strip() and port_name.strip() != 'nan':
                port_keys.append(port_name.strip())

            # 3. 组合名称（港口-港区，港区-码头等）
            if port_name and terminal_name:
                port_keys.append(f"{port_name}-{terminal_name}")
            if terminal_name and wharf_name:
                port_keys.append(f"{terminal_name}-{wharf_name}")

            # 将港口信息存储到多个key下
            for key in port_keys:
                if key and key.strip():  # 确保key不为空
                    ports[key.strip()] = port


    return ports

def load_distances_from_excel(file_path, sheet_name='Sheet7 航线信息表'):
    """加载距离信息"""
    # 先读取原始数据，第一行作为列标题
    distances = {}

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name, header=0)

        # 处理第一列名称（可能包含特殊字符）
        first_col_name = df.columns[0]

        # 获取目标港口列表（从第二列开始）
        target_ports = df.columns[1:].tolist()

        # 获取起始港口列表（第一列的数据）
        start_ports = df[first_col_name].tolist()

        # 读取距离矩阵
        for i, start_port in enumerate(start_ports):
            start_port_str = str(start_port)

            # 跳过标题行或无效行
            if pd.isna(start_port) or start_port_str.strip() == '':
                continue

            for j, end_port in enumerate(target_ports):
                end_port_str = str(end_port)

                # 获取距离值 (第i行，第j+1列，因为第0列是起始港口)
                try:
                    distance_val = df.iloc[i, j + 1]

                    # 处理可能的空值或非数字值
                    if pd.isna(distance_val) or distance_val == '':
                        # 对于对角线元素（同一港口），距离为0是正常的
                        if start_port_str == end_port_str:
                            distance = 0
                        else:
                            # 对于不同港口，如果没有距离数据，跳过
                            continue
                    else:
                        distance = float(distance_val)

                    # 存储双向距离
                    distances[(start_port_str, end_port_str)] = distance
                    distances[(end_port_str, start_port_str)] = distance

                except (ValueError, IndexError) as e:
                    # 处理无法转换为float或索引错误的情况
                    continue
            pass


    return distances

def load_freight_rates_from_excel(file_path, sheet_name='Sheet8 运价表'):
    """加载运价表数据"""
    freight_rates = {}

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)

        for _, row in df.iterrows():
            load_landmark = str(row['装港']).strip()
            unload_landmark = str(row['卸港']).strip()
            fright_rate = float(row['运价'])

            #使用装卸港组合作为键
            route_key = (load_landmark, unload_landmark)
            freight_rates[route_key] = fright_rate

    return freight_rates

def load_vessel_draft_table(file_path, sheet_name='Sheet9 船型吃水表'):
    """加载船舶吃水表数据"""
    draft_data = {}

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name, header=0)

        #第一列是吃水深度
        draft_column = df.columns[0]
        drafts = df[draft_column].tolist()

        #其他列是各船型的载重
        vessel_types = df.columns[1:].tolist()

        for vessel_type in vessel_types:
            draft_data[vessel_type] = {}
            for i, draft in enumerate(drafts):
                if pd.notna(draft) and pd.notna(df.iloc[i][vessel_type]):
                    draft_data[vessel_type][float(draft)] = float(df.iloc[i][vessel_type])

    return draft_data

def load_historical_tce_from_excel(file_path, sheet_name='Sheet10 TCE计算'):
    """加载船舶历史TCE×天数数据"""
    historical_tce = {}

    with pd.ExcelFile(file_path) as excel_file:
        df = pd.read_excel(file_path, sheet_name=sheet_name)

        for _, row in df.iterrows():
            vessel_code = str(row['船舶代码']).strip()
            # 实际TCE列存储的是 TCE×天数 的值
            if pd.notna(row['实际TCE']):
                tce_times_days = float(row['实际TCE'])
            else:
                tce_times_days = float(ask_default_value('实际TCE', 0, f"船舶代码: {vessel_code}"))
            historical_tce[vessel_code] = tce_times_days

    return historical_tce

def convert_orders_to_tasks(orders):
    """直接将订单转换为任务，不进行分批"""
    tasks = []
    for order in orders:
        task = Task(
            id=order.id,
            task_type=order.task_type,
            load_port=order.load_port,
            unload_port=order.unload_port,
            volume=order.volume,
            earliest_load_time=order.earliest_load_time,
            latest_load_time=order.latest_load_time,
            freight_rate=order.freight_rate,
            allowed_vessels=order.allowed_vessels,
            assigned_vessel=order.assigned_vessel,
            heating_required=order.heating_required,
            cargo_priority=getattr(order, 'cargo_priority', None),
            is_vessel_type_specified=getattr(order, 'is_vessel_type_specified', False),
            is_splittable=getattr(order, 'is_splittable', False),
            split_ports=getattr(order, 'split_ports', None),
            split_remarks=getattr(order, 'split_remarks', None),
        )
        task.mother_demand_id = getattr(order, 'mother_demand_id', None)
        task.is_split_child = getattr(order, 'is_split_child', False)
        tasks.append(task)
    return tasks

def filter_valid_orders(orders, reference_time_hours=0):
    """过滤掉最晚受载期早于当前时间的订单"""
    valid_orders = []
    expired_orders = []

    for order in orders:
        if order.latest_load_time >= reference_time_hours:
            valid_orders.append(order)
        else:
            expired_orders.append(order)

    if expired_orders:
        print(f"  过滤掉 {len(expired_orders)} 个过期订单:")
        for order in expired_orders:
            print(f"    - {order.id}: 最晚受载期 {order.latest_load_time:.1f}h < 当前时间")

    return valid_orders
