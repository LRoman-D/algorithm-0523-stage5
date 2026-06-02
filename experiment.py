# -*- coding: utf-8 -*-

"""
批量实验脚本
运行所有Excel文件的优化，记录结果并保存到Excel
"""

import sys
import os
import time
import glob
import random
from datetime import datetime
import pandas as pd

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
from main import (
    run_alns_optimization, run_joint_speed_optimization, _get_timestamped_output_dir,
    main_improved_smart_scheduling
)

def find_excel_files(project_dir):
    """查找项目目录下所有的Excel文件"""
    excel_files = []
    # 查找所有.xlsx和.xls文件，排除output和code目录
    patterns = [
        os.path.join(project_dir, "*.xlsx"),
        os.path.join(project_dir, "*.xls")
    ]
    
    for pattern in patterns:
        for file_path in glob.glob(pattern):
            # 排除output和code目录中的文件
            if "output" not in file_path and "code" not in file_path:
                excel_files.append(file_path)
    
    return sorted(excel_files)

def run_experiment_for_file(excel_file_path, max_iterations=5000, time_limit=600, output_dir=None):
    """对单个Excel文件运行所有目标的优化（包括联合优化）"""
    print(f"\n{'='*80}")
    print(f"处理文件: {os.path.basename(excel_file_path)}")
    print(f"{'='*80}")
    
    # 先计算一次初始解，后续所有优化模式复用，避免重复计算
    print("\n--- 生成初始解 ---")
    initial_result = main_improved_smart_scheduling(
        excel_file_path, scheduling_mode=SchedulingMode.MIN_COST,
        visualize=False, export_excel=False,
        output_dir=output_dir,
    )
    
    if initial_result[0] is None:
        print("  初始解生成失败，跳过该文件")
        return {}
    
    results = {}
    mode_names = {
        SchedulingMode.MIN_COST: "最小成本",
        SchedulingMode.MIN_VESSELS: "最少船舶",
        SchedulingMode.MAX_UTILIZATION: "最大利用率",
        'joint_speed': "联合优化"
    }
    
    # 运行三种传统ALNS模式
    for mode in (SchedulingMode.MIN_COST, SchedulingMode.MIN_VESSELS, SchedulingMode.MAX_UTILIZATION):
        mode_name = mode_names[mode]
        print(f"\n--- 开始优化: {mode_name} ({mode.value}) ---")
        
        start_time = time.time()
        
        try:
            # 运行优化（使用统一的输出目录，复用初始解）
            result = run_alns_optimization(
                excel_file_path=excel_file_path,
                scheduling_mode=mode,
                max_iterations=max_iterations,
                time_limit=time_limit,
                enable_speed_optimization=True,
                protection_threshold=3,
                output_dir=output_dir,  # 使用统一的输出目录
                initial_result=initial_result  # 复用初始解，避免重复计算
            )
            
            elapsed_time = time.time() - start_time
            
            if result:
                # 从优化历史中获取最优解的迭代次数
                optimization_history = result.get('optimization_history', {})
                best_iteration = optimization_history.get('best_iteration', 0)
                
                alns_cost = result['alns_kpis']['total_cost']
                final_cost = result['final_kpis']['total_cost']
                
                results[mode] = {
                    'mode_name': mode_name,
                    'best_iteration': best_iteration,
                    'alns_cost': alns_cost,
                    'final_cost': final_cost,
                    'elapsed_time': elapsed_time,
                    'success': True
                }
                
                print(f"✓ {mode_name} 优化完成: 耗时 {elapsed_time:.1f}秒, 最优解在第{best_iteration}轮, 最终成本 {final_cost:,.0f}元")
            else:
                results[mode] = {
                    'mode_name': mode_name,
                    'best_iteration': None,
                    'alns_cost': None,
                    'final_cost': None,
                    'elapsed_time': elapsed_time,
                    'success': False
                }
                print(f"✗ {mode_name} 优化失败")
                
        except Exception as e:
            elapsed_time = time.time() - start_time
            results[mode] = {
                'mode_name': mode_name,
                'best_iteration': None,
                'alns_cost': None,
                'final_cost': None,
                'elapsed_time': elapsed_time,
                'success': False,
                'error': str(e)
            }
            print(f"✗ {mode_name} 优化出错: {str(e)}")
    
    # 运行联合优化模式
    mode = 'joint_speed'
    mode_name = mode_names[mode]
    print(f"\n--- 开始优化: {mode_name} (joint_speed) ---")
    
    start_time = time.time()
    
    try:
        # 运行联合优化（使用统一的输出目录，复用初始解）
        # 注意：联合优化单次迭代更慢，使用2倍时间限制以保证搜索深度
        result = run_joint_speed_optimization(
            excel_file_path=excel_file_path,
            max_iterations=max_iterations,
            time_limit=time_limit * 2,  # 联合优化使用2倍时间限制
            protection_threshold=3,
            output_dir=output_dir,  # 使用统一的输出目录
            initial_result=initial_result  # 复用初始解，避免重复计算
        )
        
        elapsed_time = time.time() - start_time
        
        if result:
            # 从优化历史中获取最优解的迭代次数
            optimization_history = result.get('optimization_history', {})
            best_iteration = optimization_history.get('best_iteration', 0)
            
            # 联合优化模式：航速优化已内嵌在ALNS中，所以alns_cost等于final_cost
            final_cost = result['final_kpis']['total_cost']
            
            results[mode] = {
                'mode_name': mode_name,
                'best_iteration': best_iteration,
                'alns_cost': final_cost,  # 联合优化模式中，ALNS和航速优化耦合，alns_cost等于final_cost
                'final_cost': final_cost,
                'elapsed_time': elapsed_time,
                'success': True
            }
            
            print(f"✓ {mode_name} 优化完成: 耗时 {elapsed_time:.1f}秒, 最优解在第{best_iteration}轮, 最终成本 {final_cost:,.0f}元")
        else:
            results[mode] = {
                'mode_name': mode_name,
                'best_iteration': None,
                'alns_cost': None,
                'final_cost': None,
                'elapsed_time': elapsed_time,
                'success': False
            }
            print(f"✗ {mode_name} 优化失败")
            
    except Exception as e:
        elapsed_time = time.time() - start_time
        results[mode] = {
            'mode_name': mode_name,
            'best_iteration': None,
            'alns_cost': None,
            'final_cost': None,
            'elapsed_time': elapsed_time,
            'success': False,
            'error': str(e)
        }
        print(f"✗ {mode_name} 优化出错: {str(e)}")
    
    return results

def run_all_experiments(project_dir, max_iterations=5000, time_limit=600):
    """运行所有Excel文件的优化实验"""
    excel_files = find_excel_files(project_dir)
    
    if not excel_files:
        print("未找到任何Excel文件！")
        return None
    
    print(f"\n找到 {len(excel_files)} 个Excel文件:")
    for f in excel_files:
        print(f"  - {os.path.basename(f)}")
    
    # 创建实验输出目录
    experiment_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    experiment_output_dir = _get_timestamped_output_dir("output", ts=experiment_ts)
    
    all_results = []
    
    for excel_file_path in excel_files:
        file_name = os.path.basename(excel_file_path)
        
        # 运行实验（使用统一的输出目录）
        file_results = run_experiment_for_file(excel_file_path, max_iterations, time_limit, experiment_output_dir)
        
        # 找出该文件的最优目标（航速优化后成本最低）
        best_mode = None
        best_final_cost = float('inf')
        
        for mode, result in file_results.items():
            if result['success'] and result['final_cost'] is not None:
                if result['final_cost'] < best_final_cost:
                    best_final_cost = result['final_cost']
                    best_mode = mode
        
        # 整理结果
        for mode, result in file_results.items():
            # 处理目标代码：联合优化模式使用字符串，其他使用枚举值
            mode_code = mode.value if hasattr(mode, 'value') else mode
            
            all_results.append({
                '文件名': file_name,
                '目标模式': result['mode_name'],
                '目标代码': mode_code,
                '是否成功': '是' if result['success'] else '否',
                '最优解迭代轮次': result['best_iteration'] if result['best_iteration'] is not None else 'N/A',
                'ALNS优化后成本': result['alns_cost'] if result['alns_cost'] is not None else 'N/A',
                '航速优化后成本': result['final_cost'] if result['final_cost'] is not None else 'N/A',
                '运行时间(秒)': round(result['elapsed_time'], 2),
                '是否为最优方案': '是' if (mode == best_mode and result['success']) else '否',
                '错误信息': result.get('error', '')
            })
    
    # 保存结果到Excel
    df_results = pd.DataFrame(all_results)
    excel_output_path = os.path.join(experiment_output_dir, f"experiment_results_{experiment_ts}.xlsx")
    
    with pd.ExcelWriter(excel_output_path, engine='openpyxl') as writer:
        # 主结果表
        df_results.to_excel(writer, sheet_name='实验结果', index=False)
        
        # 汇总表：每个文件的最优方案
        summary_data = []
        for file_name in df_results['文件名'].unique():
            file_data = df_results[df_results['文件名'] == file_name]
            best_row = file_data[file_data['是否为最优方案'] == '是']
            
            if not best_row.empty:
                best_row = best_row.iloc[0]
                summary_data.append({
                    '文件名': file_name,
                    '最优目标模式': best_row['目标模式'],
                    '最优目标代码': best_row['目标代码'],
                    '最优解迭代轮次': best_row['最优解迭代轮次'],
                    '最终最优成本': best_row['航速优化后成本'],
                    '总运行时间(秒)': round(file_data['运行时间(秒)'].sum(), 2)
                })
            else:
                summary_data.append({
                    '文件名': file_name,
                    '最优目标模式': '无',
                    '最优目标代码': 'N/A',
                    '最优解迭代轮次': 'N/A',
                    '最终最优成本': 'N/A',
                    '总运行时间(秒)': round(file_data['运行时间(秒)'].sum(), 2)
                })
        
        df_summary = pd.DataFrame(summary_data)
        df_summary.to_excel(writer, sheet_name='汇总', index=False)
    
    print(f"\n{'='*80}")
    print(f"实验完成！结果已保存到: {excel_output_path}")
    print(f"{'='*80}")
    
    # 打印汇总信息
    print(f"\n实验汇总:")
    print(f"  处理文件数: {len(excel_files)}")
    print(f"  总实验次数: {len(all_results)}")
    print(f"  成功次数: {sum(1 for r in all_results if r['是否成功'] == '是')}")
    print(f"  失败次数: {sum(1 for r in all_results if r['是否成功'] == '否')}")
    
    return excel_output_path

if __name__ == "__main__":
    # 获取项目根目录
    code_dir = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(os.path.join(code_dir, os.pardir))
    
    # 运行所有实验
    # max_iterations=5000, time_limit=600秒（10分钟）
    run_all_experiments(project_dir, max_iterations=5000, time_limit=600)

