# -*- coding: utf-8 -*-

"""
货盘优先级辅助逻辑
"""

PRIORITY_TASK_TYPES = {"client", "yuanhaijingcheng", "product_oil"}
CARGO_PRIORITY_COLUMN_NAMES = ("货盘优先级", "优先级")


def normalize_cargo_priority(value):
    """将输入值规范为 1-5 的整数优先级；无效值返回 None。"""
    if value is None:
        return None

    try:
        if value != value:
            return None
    except Exception:
        pass

    text = str(value).strip()
    if not text:
        return None

    try:
        numeric_value = float(text)
    except (TypeError, ValueError):
        return None

    if not numeric_value.is_integer():
        return None

    priority = int(numeric_value)
    if 1 <= priority <= 5:
        return priority
    return None


def extract_cargo_priority(row):
    """从 Excel 行中提取货盘优先级。"""
    row_index = getattr(row, "index", [])

    for column_name in row_index:
        normalized_name = str(column_name).strip()
        if normalized_name in CARGO_PRIORITY_COLUMN_NAMES:
            return normalize_cargo_priority(row.get(column_name))

    # 兜底兼容：存在自定义列名但包含“优先级”字样时也尝试读取，
    # 同时排除船舶动态表中的“匹配优先级（1-2）”。
    for column_name in row_index:
        normalized_name = str(column_name).strip()
        if "优先级" in normalized_name and "匹配优先级" not in normalized_name:
            return normalize_cargo_priority(row.get(column_name))

    return None


def _resolve_task(item, task_lookup=None):
    if task_lookup is None:
        return item
    return task_lookup[item]


def task_has_cargo_priority(task):
    return (
        getattr(task, "task_type", None) in PRIORITY_TASK_TYPES
        and normalize_cargo_priority(getattr(task, "cargo_priority", None)) is not None
    )


def get_priority_group(task):
    if not task_has_cargo_priority(task):
        return None
    return getattr(task, "task_type", None)


def has_cargo_priority_feature(task_items, task_lookup=None):
    """判断当前任务集合中是否启用了货盘优先级链。"""
    for item in task_items:
        if task_has_cargo_priority(_resolve_task(item, task_lookup)):
            return True
    return False


def build_active_priority_groups(task_items, task_lookup=None):
    """返回每个优先级分组当前激活的最高优先级（数值最小）。"""
    active_groups = {}

    for item in task_items:
        task = _resolve_task(item, task_lookup)
        group = get_priority_group(task)
        if group is None:
            continue

        priority = int(task.cargo_priority)
        current_priority = active_groups.get(group)
        if current_priority is None or priority < current_priority:
            active_groups[group] = priority

    return active_groups


def get_priority_eligible_items(task_items, task_lookup=None, active_groups=None):
    """返回当前可以进入候选队列的任务。"""
    if active_groups is None:
        active_groups = build_active_priority_groups(task_items, task_lookup)

    eligible_items = []
    for item in task_items:
        task = _resolve_task(item, task_lookup)
        group = get_priority_group(task)
        if group is None:
            eligible_items.append(item)
            continue

        if active_groups.get(group) == int(task.cargo_priority):
            eligible_items.append(item)

    return eligible_items


def get_priority_dispatch_rank(task, active_groups=None):
    """
    返回任务的业务优先级层级：
    2: 海洋油大优先
    1: 当前激活的货盘优先级头部任务
    0: 其他任务
    """
    if getattr(task, "task_type", None) == "marine":
        return 2, 0

    group = get_priority_group(task)
    if group and active_groups and active_groups.get(group) == int(task.cargo_priority):
        return 1, 6 - int(task.cargo_priority)

    return 0, 0
