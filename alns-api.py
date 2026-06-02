import os
from flask import Flask, jsonify, Response, request  # 新增request导入
import json
import random
from datetime import datetime, timedelta
import sys

# 兼容"从任意工作目录启动"的场景：确保 `code/` 自身在 sys.path 中
_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
if _CODE_DIR not in sys.path:
    sys.path.insert(0, _CODE_DIR)

# 固定随机种子，保证每次运行迭代的结果一致
RANDOM_SEED = 42
random.seed(RANDOM_SEED)

# 如果使用了numpy，也需要设置numpy的随机种子
try:
    import numpy as np
    np.random.seed(RANDOM_SEED)
except ImportError:
    pass

from main import run_alns_optimization, _get_timestamped_output_dir
from config import SchedulingMode
from collections import OrderedDict
import base64  # 新增base64模块
import time

app = Flask(__name__)

# 配置本地Excel文件路径
excel_file_path = "route_export.xlsx"

def save_base64_excel(base64_data):
    """将base64编码的Excel数据保存到本地文件"""
    try:
        print("正在保存Base64 Excel文件...")
        # 解码base64数据
        excel_data = base64.b64decode(base64_data)
        with open(excel_file_path, 'wb') as f:
            f.write(excel_data)
        print(f"Excel文件已成功保存为 {excel_file_path}")
        return True
    except Exception as e:
        print(f"保存Base64 Excel文件出错：{e}")
        return False


def cleanup_excel_file():
    """删除Excel文件"""
    try:
        if os.path.exists(excel_file_path):
            os.remove(excel_file_path)
            print(f"已删除临时Excel文件: {excel_file_path}")
    except Exception as e:
        print(f"删除Excel文件时出错: {e}")


def format_float(value):
    """格式化浮点数为小数点后一位"""
    return round(float(value), 1)


def process_schedule(schedule, reference_date, vessels):
    """处理优化结果，生成可序列化的计划数据"""
    results_list = []

    # 创建船舶ID到船舶对象的映射
    vessel_map = {vessel.code: vessel for vessel in vessels}

    for vessel_code, plans in schedule.items():
        vessel = vessel_map.get(vessel_code)
        if not vessel:
            continue

        for plan in plans:
            departure_time = reference_date + timedelta(hours=plan["departure_time"])
            arrival_at_load = reference_date + timedelta(hours=plan["arrival_at_load"])
            load_start_time = reference_date + timedelta(hours=plan["load_start_time"])
            loading_end_time = reference_date + timedelta(hours=plan["loading_end_time"])
            arrival_at_unload = reference_date + timedelta(hours=plan["arrival_at_unload"])
            unload_start_time = reference_date + timedelta(hours=plan["unload_start_time"])
            completion_time = reference_date + timedelta(hours=plan["completion_time"])

            row = OrderedDict([
                ("VesselID", vessel.id),
                ("VesselName", vessel.name),
                ("VesselCode", vessel.code),
                ("VesselTypeID", vessel.type),
                ("TaskID", plan["task_id"]),
                ("TaskType", plan["task_type"]),
                # -------新增字段-------
                # ("cargoAmount", plan["volume"]),
                ("cargoAmount", float(plan["volume"]) / 10000),
                ("loadPort", plan["load_port"]),
                ("unloadPort", plan["unload_port"]),
                ("startingPosition", plan["start_location"]),
                # ----------------------
                ("DepartureTime", departure_time.strftime("%Y-%m-%d %H:%M")),
                ("EmptyTravelTime", format_float(plan["empty_travel_time"])),
                ("ArrivalAtLoad", arrival_at_load.strftime("%Y-%m-%d %H:%M")),
                ("LoadWaitingTime", format_float(plan["load_waiting_time"])),
                ("LoadStartTime", load_start_time.strftime("%Y-%m-%d %H:%M")),
                ("LoadingTime", format_float(plan["loading_time"])),
                ("LoadingEndTime", loading_end_time.strftime("%Y-%m-%d %H:%M")),
                ("LoadedTravelTime", format_float(plan["loaded_travel_time"])),
                ("ArrivalAtUnload", arrival_at_unload.strftime("%Y-%m-%d %H:%M")),
                ("UnloadWaitingTime", format_float(plan["unload_waiting_time"])),
                ("UnloadStartTime", unload_start_time.strftime("%Y-%m-%d %H:%M")),
                ("UnloadingTime", format_float(plan["unloading_time"])),
                ("CompletionTime", completion_time.strftime("%Y-%m-%d %H:%M"))
            ])
            results_list.append(row)

    return results_list


def clear_everything():
    """彻底清空所有变量和内存"""
    import gc
    import sys

    # 1. 清空所有用户变量
    protected = {'__name__', '__doc__', '__package__', '__file__', '__builtins__',
                 '__annotations__', 'clear_everything', 'gc',
                 'sys','Flask', 'jsonify', 'Response', 'request', 'app',
                 'save_base64_excel','format_float','process_schedule','base64','excel_file_path'}

    all_vars = list(globals().keys())
    for var in all_vars:
        if var not in protected:
            try:
                del globals()[var]
            except:
                pass

    # 2. 关闭所有图形
    try:
        import matplotlib.pyplot as plt
        plt.close('all')
    except:
        pass

    # 3. 强力垃圾回收
    for _ in range(3):
        gc.collect()


@app.route('/alns_results', methods=['POST'])  # 改为POST方法
def get_alns_results():
    # # 检查请求内容类型
    # if not request.is_json:
    #     return jsonify({"error": "请求必须为JSON格式，Content-Type应为application/json"}), 415
    #
    # try:
    #     data = request.get_json()
    # except Exception as e:
    #     return jsonify({"error": "无效的JSON数据", "details": str(e)}), 400
    #
    # if not data or 'excel_data' not in data:
    #     return jsonify({"error": "请求中缺少base64编码的Excel数据"}), 400
    #
    # # 从请求中获取base64编码的Excel数据
    # data = request.get_json()
    # if not data or 'excel_data' not in data:
    #     return jsonify({"error": "请求中缺少base64编码的Excel数据"}), 400
    #
    # # 保存Base64 Excel文件
    # if not save_base64_excel(data['excel_data']):
    #     return jsonify({"error": "无法保存Excel文件"}), 500
    # 设置数据文件路径（优先使用本项目自带示例文件，避免机器路径不一致导致找不到文件）
    import os
    _code_dir = os.path.dirname(os.path.abspath(__file__))
    _proj_dir = os.path.abspath(os.path.join(_code_dir, os.pardir))
    _candidates = [
        os.path.join(_proj_dir, "test.xlsx"),
        os.path.join(_proj_dir, "testTemplate.xlsx"),
    ]
    excel_file_path = next((p for p in _candidates if os.path.exists(p)), None)
    if not excel_file_path:
        return jsonify({"error": f"未找到输入Excel文件。请将 Excel 放到方案V17 - 测试版目录下并命名为 testTemplate.xlsx / test.xlsx。已尝试路径: {_candidates}"}), 400
    try:
        # 单次请求共用一个 output/<时间戳>/ 目录，便于归档
        output_dir = _get_timestamped_output_dir("output")

        # 运行三种优化方案（保持不变）
        # 方案1：净利润最高
        profit_results = run_alns_optimization(
            excel_file_path=excel_file_path,
            scheduling_mode=SchedulingMode.MIN_COST,
            max_iterations=1000,
            time_limit=180,
            enable_speed_optimization=True,
            output_dir=output_dir,
        )

        # 方案2：使用船舶最少
        print("=== 生成使用船舶最少方案 ===")
        min_vessel_results = run_alns_optimization(
            excel_file_path=excel_file_path,
            scheduling_mode=SchedulingMode.MIN_VESSELS,
            max_iterations=1000,
            time_limit=180,
            enable_speed_optimization=True,
            output_dir=output_dir,
        )

        # 方案3：船舶利用率最高
        utilization_results = run_alns_optimization(
            excel_file_path=excel_file_path,
            scheduling_mode=SchedulingMode.MAX_UTILIZATION,
            max_iterations=1000,
            time_limit=180,
            enable_speed_optimization=True,
            output_dir=output_dir,
        )

        # 方案4：船队TCE最高
        print("=== 生成船队TCE最高方案 ===")
        tce_results = run_alns_optimization(
            excel_file_path=excel_file_path,
            scheduling_mode=SchedulingMode.MAX_TCE,
            max_iterations=1000,
            time_limit=180,
            enable_speed_optimization=True,
            output_dir=output_dir,
        )

        # 处理每种方案的结果（保持不变）
        profit_schedule = process_schedule(
            profit_results['final_schedule'],
            profit_results['reference_date'],
            profit_results['vessels']
        )

        min_vessel_schedule = process_schedule(
            min_vessel_results['final_schedule'],
            min_vessel_results['reference_date'],
            min_vessel_results['vessels']
        )

        utilization_schedule = process_schedule(
            utilization_results['final_schedule'],
            utilization_results['reference_date'],
            utilization_results['vessels']
        )

        tce_schedule = process_schedule(
            tce_results['final_schedule'],
            tce_results['reference_date'],
            tce_results['vessels']
        )

        # 构建最终结果
        final_result = {
            "costMin": {
                "tce": f"{profit_results.get('fleet_tce', 0):.1f}",
                # "tce": "",
                "taskDuration": round(profit_results['final_kpis']['total_task_days'], 2),
                "totalCost": round(profit_results['final_kpis']['total_cost'], 2),
                "used_vessels": round(profit_results['final_kpis']['used_vessels'], 2),
                "utilization": f"{int(round(profit_results['final_kpis']['avg_load_utilization'] * 100))}%",
                "schedules": profit_schedule
            },
            "utilizationMax": {
                "tce": f"{utilization_results.get('fleet_tce', 0):.1f}",
                # "tce": "",
                "taskDuration": round(utilization_results['final_kpis']['total_task_days'], 2),
                "totalCost": round(utilization_results['final_kpis']['total_cost'], 2),
                "used_vessels": round(utilization_results['final_kpis']['used_vessels'], 2),
                "utilization": f"{int(round(utilization_results['final_kpis']['avg_load_utilization'] * 100))}%",
                "schedules": utilization_schedule
            },
            "shipMin": {
                "tce": f"{min_vessel_results.get('fleet_tce', 0):.1f}",
                # "tce": "",
                "taskDuration": round(min_vessel_results['final_kpis']['total_task_days'], 2),
                "totalCost": round(min_vessel_results['final_kpis']['total_cost'], 2),
                "used_vessels": round(min_vessel_results['final_kpis']['used_vessels'], 2),
                "utilization": f"{int(round(min_vessel_results['final_kpis']['avg_load_utilization'] * 100))}%",
                "schedules": min_vessel_schedule
            },
            "tceMax": {
                "tce": f"{tce_results.get('fleet_tce', 0):.1f}",
                "taskDuration": round(tce_results['final_kpis']['total_task_days'], 2),
                "totalCost": round(tce_results['final_kpis']['total_cost'], 2),
                "totalRevenue": round(tce_results['final_kpis']['total_revenue'], 2),
                "netProfit": round(tce_results['final_kpis']['net_profit'], 2),
                "used_vessels": round(tce_results['final_kpis']['used_vessels'], 2),
                "utilization": f"{int(round(tce_results['final_kpis']['avg_load_utilization'] * 100))}%",
                "schedules": tce_schedule,
                "tceAnalysis": tce_results['final_kpis'].get('tce_analysis', {}),
            }
        }

        return Response(
            response=json.dumps(final_result, ensure_ascii=False, indent=2),
            mimetype='application/json'
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        pass
        # 无论成功与否，最后都删除Excel文件
        # cleanup_excel_file()
        # # 清理内存
        # clear_everything()




if __name__ == '__main__':
    app.run(host='0.0.0.0', port=6000, debug=False)