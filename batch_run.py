# -*- coding: utf-8 -*-

"""
批量运行脚本
对指定文件夹下的所有算例文件进行批量测试
"""

import sys
import os
import random
from datetime import datetime
import pandas as pd
from pathlib import Path
import traceback

# 设置代码目录
CODE_DIR = os.path.dirname(os.path.abspath(__file__))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

from config import SchedulingMode
import matplotlib.pyplot as plt

# 导入main.py中的函数
from main import (
    main_improved_smart_scheduling,
    run_alns_optimization,
    run_joint_speed_optimization,
    _get_timestamped_output_dir
)


def get_excel_files(folder_path):
    """获取文件夹下所有Excel文件"""
    folder = Path(folder_path)
    excel_files = list(folder.glob("*.xlsx")) + list(folder.glob("*.xls"))
    # 过滤掉临时文件和隐藏文件
    excel_files = [f for f in excel_files if not f.name.startswith('~') and not f.name.startswith('.')]
    return sorted(excel_files)


def run_single_test(excel_file_path, run_number, output_base_dir):
    """运行单次测试，包含所有4种模式
    
    Returns:
        dict: 包含所有模式结果的字典
    """
    print(f"\n{'='*80}")
    print(f"开始第 {run_number} 次运行: {os.path.basename(excel_file_path)}")
    print(f"{'='*80}")
    
    # 为本次运行创建独立的输出目录
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_output_dir = os.path.join(output_base_dir, f"run_{run_number}_{timestamp}")
    os.makedirs(run_output_dir, exist_ok=True)
    
    results = {
        'file_name': os.path.basename(excel_file_path),
        'run_number': run_number,
        'timestamp': timestamp
    }
    
    try:
        # 1. 生成初始解
        print(f"\n--- 生成初始解 ---")
        schedule, kpis, vessels, scheduled_tasks, unscheduled_tasks, reference_date, historical_tce_data = \
            main_improved_smart_scheduling(
                excel_file_path,
                scheduling_mode=SchedulingMode.MIN_COST,
                visualize=False,
                export_excel=False,
                output_dir=run_output_dir,
            )
        
        if schedule is None:
            print(f"  ✗ 初始解生成失败")
            results['status'] = 'failed'
            results['error'] = '初始解生成失败'
            return results
        
        print(f"  ✓ 初始解生成成功")
        results['initial_cost'] = kpis.get('total_cost', 0)
        results['initial_vessels'] = kpis.get('used_vessels', 0)
        
        # 复用初始解
        initial_result = (schedule, kpis, vessels, scheduled_tasks, 
                         unscheduled_tasks, reference_date, historical_tce_data)
        
        # 2. 运行三种ALNS模式
        mode_names = {
            SchedulingMode.MIN_COST: "最小成本",
            SchedulingMode.MIN_VESSELS: "最少船舶",
            SchedulingMode.MAX_UTILIZATION: "最大利用率"
        }
        
        for mode in [SchedulingMode.MIN_COST, SchedulingMode.MIN_VESSELS, SchedulingMode.MAX_UTILIZATION]:
            mode_name = mode_names[mode]
            print(f"\n--- 运行 ALNS 模式: {mode_name} ---")
            
            try:
                result = run_alns_optimization(
                    excel_file_path=excel_file_path,
                    scheduling_mode=mode,
                    max_iterations=10000,
                    time_limit=1800,
                    enable_speed_optimization=True,
                    protection_threshold=3,
                    output_dir=run_output_dir,
                    initial_result=initial_result,
                )
                
                if result:
                    prefix = mode.value
                    results[f'{prefix}_alns_cost'] = result['alns_kpis'].get('total_cost', 0)
                    results[f'{prefix}_final_cost'] = result['final_kpis'].get('total_cost', 0)
                    results[f'{prefix}_used_vessels'] = result['final_kpis'].get('used_vessels', 0)
                    results[f'{prefix}_speed_savings'] = (
                        result['alns_kpis'].get('total_cost', 0) - 
                        result['final_kpis'].get('total_cost', 0)
                    )
                    results[f'{prefix}_fleet_tce'] = result.get('fleet_tce', 0)
                    print(f"  ✓ {mode_name} 完成 - 最终成本: {results[f'{prefix}_final_cost']:,.0f}")
                else:
                    print(f"  ✗ {mode_name} 失败")
                    results[f'{prefix}_status'] = 'failed'
                    
            except Exception as e:
                print(f"  ✗ {mode_name} 出错: {str(e)}")
                results[f'{prefix}_status'] = 'error'
                results[f'{prefix}_error'] = str(e)
        
        # 3. 运行联合优化模式
        print(f"\n--- 运行联合优化模式 ---")
        try:
            joint_result = run_joint_speed_optimization(
                excel_file_path=excel_file_path,
                max_iterations=10000,
                time_limit=3600,
                protection_threshold=3,
                output_dir=run_output_dir,
                initial_result=initial_result,
            )
            
            if joint_result:
                results['joint_final_cost'] = joint_result['final_kpis'].get('total_cost', 0)
                results['joint_used_vessels'] = joint_result['final_kpis'].get('used_vessels', 0)
                results['joint_fleet_tce'] = joint_result.get('fleet_tce', 0)
                results['joint_improvement'] = (
                    joint_result['initial_kpis'].get('total_cost', 0) - 
                    joint_result['final_kpis'].get('total_cost', 0)
                )
                print(f"  ✓ 联合优化完成 - 最终成本: {results['joint_final_cost']:,.0f}")
            else:
                print(f"  ✗ 联合优化失败")
                results['joint_status'] = 'failed'
                
        except Exception as e:
            print(f"  ✗ 联合优化出错: {str(e)}")
            results['joint_status'] = 'error'
            results['joint_error'] = str(e)
        
        results['status'] = 'success'
        print(f"\n✓ 第 {run_number} 次运行完成")
        
    except Exception as e:
        print(f"\n✗ 第 {run_number} 次运行出错: {str(e)}")
        traceback.print_exc()
        results['status'] = 'error'
        results['error'] = str(e)
    
    return results


def batch_run_tests(folder_path, num_runs=10):
    """批量运行测试
    
    Args:
        folder_path: 包含Excel算例文件的文件夹路径
        num_runs: 每个算例运行次数，默认10次
    """
    print(f"\n{'='*80}")
    print(f"批量测试开始")
    print(f"文件夹: {folder_path}")
    print(f"每个算例运行次数: {num_runs}")
    print(f"{'='*80}")
    
    # 获取所有Excel文件
    excel_files = get_excel_files(folder_path)
    if not excel_files:
        print(f"\n✗ 错误: 在 {folder_path} 中未找到Excel文件")
        return
    
    print(f"\n找到 {len(excel_files)} 个算例文件:")
    for i, file in enumerate(excel_files, 1):
        print(f"  {i}. {file.name}")
    
    # 创建输出目录
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    batch_output_dir = os.path.join(os.path.dirname(CODE_DIR), "batch_output", timestamp)
    os.makedirs(batch_output_dir, exist_ok=True)
    print(f"\n批量测试输出目录: {batch_output_dir}")
    
    # 存储所有结果
    all_results = []
    
    # 遍历每个文件
    for file_idx, excel_file in enumerate(excel_files, 1):
        print(f"\n{'#'*80}")
        print(f"处理算例文件 [{file_idx}/{len(excel_files)}]: {excel_file.name}")
        print(f"{'#'*80}")
        
        # 为每个文件创建独立的输出目录
        file_output_dir = os.path.join(batch_output_dir, f"case_{file_idx}_{excel_file.stem}")
        os.makedirs(file_output_dir, exist_ok=True)
        
        # 运行指定次数
        for run_num in range(1, num_runs + 1):
            # 设置不同的随机种子，确保每次运行有差异
            random_seed = 42 + (file_idx - 1) * num_runs + (run_num - 1)
            random.seed(random_seed)
            try:
                import numpy as np
                np.random.seed(random_seed)
            except ImportError:
                pass
            
            # 运行单次测试
            result = run_single_test(str(excel_file), run_num, file_output_dir)
            result['random_seed'] = random_seed
            all_results.append(result)
            
            # 实时保存结果（防止程序中断丢失数据）
            temp_df = pd.DataFrame(all_results)
            temp_file = os.path.join(batch_output_dir, f"temp_results.xlsx")
            temp_df.to_excel(temp_file, index=False)
            
            print(f"\n进度: 文件 {file_idx}/{len(excel_files)}, 运行 {run_num}/{num_runs}")
    
    # 生成最终汇总报告
    print(f"\n{'='*80}")
    print(f"批量测试完成！正在生成汇总报告...")
    print(f"{'='*80}")
    
    df = pd.DataFrame(all_results)
    
    # 1. 保存完整结果
    complete_file = os.path.join(batch_output_dir, "complete_results.xlsx")
    df.to_excel(complete_file, index=False)
    print(f"\n✓ 完整结果已保存: {complete_file}")
    
    # 2. 生成统计摘要
    summary_results = []
    
    for file_name in df['file_name'].unique():
        file_data = df[df['file_name'] == file_name]
        
        summary = {
            '算例文件': file_name,
            '运行次数': len(file_data),
            '成功次数': len(file_data[file_data['status'] == 'success'])
        }
        
        # 统计各模式的平均值和标准差
        modes = [
            ('初始解', 'initial_cost'),
            ('最小成本', 'min_cost_final_cost'),
            ('最少船舶', 'min_vessels_final_cost'),
            ('最大利用率', 'max_utilization_final_cost'),
            ('联合优化', 'joint_final_cost')
        ]
        
        for mode_name, col_name in modes:
            if col_name in file_data.columns:
                valid_data = file_data[file_data[col_name].notna()][col_name]
                if len(valid_data) > 0:
                    summary[f'{mode_name}_平均成本'] = valid_data.mean()
                    summary[f'{mode_name}_标准差'] = valid_data.std()
                    summary[f'{mode_name}_最小值'] = valid_data.min()
                    summary[f'{mode_name}_最大值'] = valid_data.max()
        
        summary_results.append(summary)
    
    summary_df = pd.DataFrame(summary_results)
    summary_file = os.path.join(batch_output_dir, "summary_statistics.xlsx")
    summary_df.to_excel(summary_file, index=False)
    print(f"✓ 统计摘要已保存: {summary_file}")
    
    # 3. 生成对比报告
    comparison_data = []
    
    for file_name in df['file_name'].unique():
        file_data = df[df['file_name'] == file_name]
        successful_runs = file_data[file_data['status'] == 'success']
        
        if len(successful_runs) > 0:
            for _, row in successful_runs.iterrows():
                comp_row = {
                    '算例文件': file_name,
                    '运行次数': row['run_number'],
                    '随机种子': row.get('random_seed', ''),
                }
                
                # 添加各模式成本
                if 'initial_cost' in row:
                    comp_row['初始解成本'] = row['initial_cost']
                if 'min_cost_final_cost' in row:
                    comp_row['最小成本模式'] = row['min_cost_final_cost']
                if 'min_vessels_final_cost' in row:
                    comp_row['最少船舶模式'] = row['min_vessels_final_cost']
                if 'max_utilization_final_cost' in row:
                    comp_row['最大利用率模式'] = row['max_utilization_final_cost']
                if 'joint_final_cost' in row:
                    comp_row['联合优化模式'] = row['joint_final_cost']
                
                # 计算最优模式
                costs = []
                if 'min_cost_final_cost' in row and pd.notna(row['min_cost_final_cost']):
                    costs.append(('最小成本', row['min_cost_final_cost']))
                if 'min_vessels_final_cost' in row and pd.notna(row['min_vessels_final_cost']):
                    costs.append(('最少船舶', row['min_vessels_final_cost']))
                if 'max_utilization_final_cost' in row and pd.notna(row['max_utilization_final_cost']):
                    costs.append(('最大利用率', row['max_utilization_final_cost']))
                if 'joint_final_cost' in row and pd.notna(row['joint_final_cost']):
                    costs.append(('联合优化', row['joint_final_cost']))
                
                if costs:
                    best_mode, best_cost = min(costs, key=lambda x: x[1])
                    comp_row['最优模式'] = best_mode
                    comp_row['最优成本'] = best_cost
                    
                    if 'initial_cost' in row and pd.notna(row['initial_cost']):
                        comp_row['相比初始解节省'] = row['initial_cost'] - best_cost
                        comp_row['节省比例(%)'] = (row['initial_cost'] - best_cost) / row['initial_cost'] * 100
                
                comparison_data.append(comp_row)
    
    comparison_df = pd.DataFrame(comparison_data)
    comparison_file = os.path.join(batch_output_dir, "mode_comparison.xlsx")
    comparison_df.to_excel(comparison_file, index=False)
    print(f"✓ 模式对比报告已保存: {comparison_file}")
    
    # 打印总体统计
    print(f"\n{'='*80}")
    print(f"批量测试总体统计:")
    print(f"{'='*80}")
    print(f"总算例数: {len(excel_files)}")
    print(f"每个算例运行次数: {num_runs}")
    print(f"总运行次数: {len(all_results)}")
    print(f"成功次数: {len(df[df['status'] == 'success'])}")
    print(f"失败次数: {len(df[df['status'] != 'success'])}")
    
    if len(comparison_df) > 0 and '最优模式' in comparison_df.columns:
        print(f"\n各模式最优次数统计:")
        mode_counts = comparison_df['最优模式'].value_counts()
        for mode, count in mode_counts.items():
            print(f"  {mode}: {count} 次 ({count/len(comparison_df)*100:.1f}%)")
    
    print(f"\n所有结果已保存至: {batch_output_dir}")
    print(f"{'='*80}")
    
    return batch_output_dir


if __name__ == "__main__":
    # 设置matplotlib字体
    plt.rcParams['font.sans-serif'] = ['Heiti TC']
    
    # 配置参数
    FOLDER_PATH = "/Users/puyali/Desktop/1"  # 算例文件夹路径
    NUM_RUNS = 5  # 每个算例运行次数
    
    # 检查文件夹是否存在
    if not os.path.exists(FOLDER_PATH):
        print(f"错误: 文件夹不存在: {FOLDER_PATH}")
        sys.exit(1)
    
    # 运行批量测试
    try:
        output_dir = batch_run_tests(FOLDER_PATH, NUM_RUNS)
        print(f"\n✓ 批量测试全部完成！")
    except Exception as e:
        print(f"\n✗ 批量测试出错: {str(e)}")
        traceback.print_exc()
        sys.exit(1)
