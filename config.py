# -*- coding: utf-8 -*-

"""
全局配置参数
"""

from enum import Enum

# 调度模式枚举
class SchedulingMode(Enum):
    MIN_COST = "min_cost"          # 总成本最低
    MIN_VESSELS = "min_vessels"    # 使用船舶最少
    MAX_UTILIZATION = "max_utilization"  # 船舶利用率最高
    MAX_TCE = "max_tce"            # 船队TCE最高

# ALNS算法参数
ALNS_CONFIG = {
    # 模拟退火参数
    'initial_temperature': 1000,
    'cooling_rate': 0.99,
    'min_temperature': 0.1,
    
    # 权重更新参数
    'weight_decay': 0.8,
    'weight_update_frequency': 50,
    
    # 分数设置
    'score_best': 100,      # 找到新的最优解
    'score_better': 50,     # 找到更好的解
    'score_accepted': 20,   # 解被接受但不是更好的
    'score_rejected': 1,    # 解被拒绝
    
    # 优化参数
    'max_stagnation': 100,  # 最大停滞次数
    'protection_threshold': 3,  # 任务保护阈值
}

# 调度系统参数
SCHEDULING_CONFIG = {
    'scheduling_period_hours': 30 * 24,  # 调度周期30天
    'idle_fuel_rate': 5.0,  # 空闲等待油耗率（吨/天）
    'default_fuel_price': 4500,  # 默认燃油单价（元/吨）
    'heating_fuel_rate': 10.0,  # 加温油耗率（吨/天）
    'max_wait_marine': 400,  # 海洋油任务最大等待时间（小时）
    'max_wait_other': 300,   # 其他任务最大等待时间（小时）
}

# 港口默认参数
PORT_DEFAULT_CONFIG = {
    'default_waiting_time': 10,  # 默认等泊时间（小时）
    'default_distance': 150,     # 默认距离（海里）
}

# 绘图配置
PLOT_CONFIG = {
    'font_sans_serif': ['SimHei'],
    'axes_unicode_minus': False,
    'dpi': 300,
}

# 航行区域适配软约束配置
REGIONAL_ADAPTATION_CONFIG = {
    'enabled': True,   # 是否启用区域适配评分
    'weight': 0.08,    # 建议落在 5%-10% 区间
    'match_flag': '区域匹配',
}

# 航行区域标签归一化配置
# 说明：
# 1. value 为系统内部统一使用的标准标签；
# 2. 业务如需扩展标签口径，可直接在这里补充别名映射；
# 3. 类似“北部湾/华南西部区域”的复合标签会在解析时自动拆分并同时保留原标签。
REGIONAL_TAG_ALIASES = {
    '环渤海': '环渤海区域',
    '环渤海区域': '环渤海区域',
    '渤海湾': '环渤海区域',
    '渤海湾区域': '环渤海区域',
    '长三角': '长三角区域',
    '长三角区域': '长三角区域',
    '珠三角': '珠三角区域',
    '珠三角区域': '珠三角区域',
    '长江': '长江流域',
    '长江流域': '长江流域',
    '南北航线': '南北航线',
    '南海东部': '南海东部',
    '南海西部': '南海西部',
    '北部湾': '北部湾',
    '华南西部': '华南西部',
    '华南西部区域': '华南西部',
    '北部湾/华南西部区域': '北部湾/华南西部区域',
}

