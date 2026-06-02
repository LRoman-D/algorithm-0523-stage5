# -*- coding: utf-8 -*-

"""
远海锦城货盘港区专用规则
===========================

业务背景：锦城石化在4个港区有专门的靠泊规则，仅对远海锦城货盘（Sheet3，
task_type == "yuanhaijingcheng"）生效，不影响海洋油/大客户/成品油订单。

规则范围：
    - 港区船型准入（哪些船型可以在该港靠泊）
    - 港区有效吃水（含锦城规则覆盖值）
    - 巴拿马系列在锦城港区的最低起装量（6万吨）
    - 优先组合：按船型家族给定该港的偏好集合（软偏好，体现在 MILP 固定成本折扣）
    - 夜航限制：禁止进出港/移泊的时间窗，已靠泊装卸不受限。仅约束船在动的事件。
"""

# 船型家族前缀 → 归一化家族名
_FAMILY_PREFIXES = (
    ('阿芙拉', '阿芙拉'),
    ('巴拿马', '巴拿马'),
    ('mr',     'mr'),
    ('MR',     'mr'),
)


# 远海锦城货盘的 task_type 标志（与 data_loader 中一致）
JINCHENG_TASK_TYPE = 'yuanhaijingcheng'

# 锦城巴拿马系列单船最低起装量（吨），对所有港口生效
PANAMAX_MIN_CARGO = 60000


# 港区规则表：key 为 Sheet6 里的 wharf_name（即 Sheet3 装港列的写法）
#
# preferred_families: 在该港靠泊享受固定成本软折扣的船型家族集合
#   - 大连鲇1 偏好大船（阿芙拉/巴拿马）
#   - 大连鲇2 偏好小船（MR）
#   - 营口顺岸（仙人岛顺岸码头）/ 盘锦海航 暂不区分偏好
#
# night_restriction: 夜航禁靠时间窗，禁止进出港和移泊；船在码头不动的状态不受限。
#   - window: (start_hour, end_hour)，跨子夜则 start > end
#   - applies_to: '__ALL__' 或 list of {family, min_dwt_strict}
#       min_dwt_strict 用严格大于判定（dwt > 阈值才命中）
JINCHENG_PORT_RULES = {
    '大连鲇1': {
        'allowed_families': ('阿芙拉', '巴拿马', 'mr'),
        'mr_max_dwt': None,
        'effective_max_draft': 14.4,
        'preferred_families': ('阿芙拉', '巴拿马'),
        'night_restriction': None,
    },
    '大连鲇2': {
        'allowed_families': ('巴拿马', 'mr'),
        'mr_max_dwt': None,
        'effective_max_draft': 12.8,
        'preferred_families': ('mr',),
        'night_restriction': {
            'window': (18.0, 5.0),
            'applies_to': [{'family': '巴拿马', 'min_dwt_strict': 65000}],
        },
    },
    '仙人岛顺岸码头': {
        'allowed_families': ('mr',),
        'mr_max_dwt': 52000,
        'effective_max_draft': 12.8,
        'preferred_families': (),
        'night_restriction': {
            'window': (17.0, 6.0),
            'applies_to': '__ALL__',
        },
    },
    '盘锦海航码头': {
        'allowed_families': ('阿芙拉', '巴拿马', 'mr'),
        'mr_max_dwt': None,
        'effective_max_draft': 13.5,
        'preferred_families': (),
        'night_restriction': {
            'window': (18.0, 6.0),
            'applies_to': [{'family': '阿芙拉'}],
        },
    },
}

# 优先组合在 MILP 固定成本上的家族级折扣（5%）
PREFERRED_COMBO_COST_DISCOUNT = 0.05

# 同家族内 DWT 大小区分的二次折扣（追加 2pp，最终系数约 0.93）
# 用于消歧"巴拿马大 vs 巴拿马小"、"MR 大 vs MR 小"应分别去鲇1/鲇2 的偏好
PREFERRED_COMBO_DWT_TIEBREAK_DISCOUNT = 0.02


def is_jincheng_task(task):
    """是否为远海锦城任务（Sheet3）"""
    return getattr(task, 'task_type', None) == JINCHENG_TASK_TYPE


def _get_vessel_family(vessel_type):
    """返回船型家族前缀。未识别时返回 None。"""
    if not vessel_type:
        return None
    for prefix, family in _FAMILY_PREFIXES:
        if vessel_type.startswith(prefix):
            return family
    return None


def get_vessel_family(vessel_type):
    """公开版船型家族识别（'阿芙拉' / '巴拿马' / 'mr' / None）。"""
    return _get_vessel_family(vessel_type)


def get_port_rule(port_name):
    """按 wharf 名查规则表。返回 None 表示该港不在锦城规则管辖内。"""
    if not port_name:
        return None
    return JINCHENG_PORT_RULES.get(port_name)


def is_vessel_allowed_at_port(task, vessel, port_name):
    """
    锦城任务下，判断船舶是否可在该港靠泊。
    非锦城任务一律返回 True（走原有 Sheet6 逻辑）。
    未在规则表中的港口返回 True。
    """
    if not is_jincheng_task(task):
        return True
    rule = get_port_rule(port_name)
    if rule is None:
        return True

    family = _get_vessel_family(getattr(vessel, 'type', None))
    if family is None:
        return False
    if family not in rule['allowed_families']:
        return False

    if family == 'mr' and rule.get('mr_max_dwt'):
        dwt = getattr(vessel, 'dwt', None)
        if dwt is not None and float(dwt) > rule['mr_max_dwt']:
            return False

    return True


def get_effective_max_draft(task, port_name, default_max_draft):
    """
    返回锦城规则下该港的有效吃水。
    非锦城任务或未登记港口：透传 default_max_draft（通常是 Sheet6 值）。
    有覆盖值时取 min(Sheet6, override)。
    """
    if not is_jincheng_task(task):
        return default_max_draft
    rule = get_port_rule(port_name)
    if rule is None:
        return default_max_draft

    override = rule.get('effective_max_draft')
    if override is None:
        return default_max_draft

    if default_max_draft is None:
        return override
    try:
        return min(float(default_max_draft), float(override))
    except (TypeError, ValueError):
        return override


def get_min_cargo_at_port(task, vessel, port_name):
    """
    返回锦城规则下该 (船, 港) 的最低起装量（吨）。无约束返回 0。
    当前规则：巴拿马系列在任一锦城管辖港 ≥ PANAMAX_MIN_CARGO (6万吨)。
    """
    if not is_jincheng_task(task):
        return 0
    rule = get_port_rule(port_name)
    if rule is None:
        return 0
    family = _get_vessel_family(getattr(vessel, 'type', None))
    if family == '巴拿马':
        return PANAMAX_MIN_CARGO
    return 0


def is_preferred_combo(task, vessel, port_name):
    """
    返回 (船, 港) 是否为锦城家族级优先组合。
    规则：船型家族落在该港的 preferred_families 集合内。
    """
    if not is_jincheng_task(task):
        return False
    rule = get_port_rule(port_name)
    if rule is None:
        return False
    family = _get_vessel_family(getattr(vessel, 'type', None))
    if family is None:
        return False
    return family in rule.get('preferred_families', ())


def _vessel_matches_night_restriction(vessel, applies_to):
    """夜航 applies_to 匹配判定。"""
    if applies_to == '__ALL__':
        return True
    if not applies_to:
        return False
    family = _get_vessel_family(getattr(vessel, 'type', None))
    dwt = getattr(vessel, 'dwt', None)
    for entry in applies_to:
        target_family = entry.get('family')
        if target_family and target_family != family:
            continue
        min_dwt_strict = entry.get('min_dwt_strict')
        if min_dwt_strict is not None:
            if dwt is None or float(dwt) <= float(min_dwt_strict):
                continue
        return True
    return False


def get_night_restriction_window(task, vessel, port_name):
    """
    返回该 (船, 港) 在锦城规则下的夜航禁靠时间窗 (start_hour, end_hour)。
    无禁靠或非锦城任务返回 None。

    语义：在该时间窗内禁止进港/出港/移泊（船在动的事件），已靠泊不动则不受限。
    跨子夜情形 start_hour > end_hour，复用 utils.normalize_port_operation_window。
    """
    if not is_jincheng_task(task):
        return None
    rule = get_port_rule(port_name)
    if rule is None:
        return None
    nr = rule.get('night_restriction')
    if not nr:
        return None
    if not _vessel_matches_night_restriction(vessel, nr.get('applies_to')):
        return None
    return tuple(nr['window'])
