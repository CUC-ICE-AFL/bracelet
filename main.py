import sys
import csv
import numpy as np
import time
import serial
import serial.tools.list_ports
from collections import deque
from datetime import datetime
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                           QLabel, QHBoxLayout, QComboBox, QPushButton, QGroupBox,
                           QTextEdit, QSplitter, QFileDialog, QTabWidget, QScrollArea,
                           QListWidget, QListWidgetItem, QAbstractItemView, QFrame,
                           QGridLayout, QSizePolicy, QMessageBox, QInputDialog,
                           QToolTip, QProgressBar)
from PyQt5.QtCore import QTimer, Qt, QThread, pyqtSignal, QSize, QEvent
from PyQt5.QtGui import QColor, QFont, QTextCursor, QIcon, QPalette, QBrush
import pyqtgraph as pg
import platform
import os

# ======================
# 数据记录器 - 每个手环独立保存为CSV
# ======================
class DataRecorder:
    """管理一次多手环记录会话。"""

    FIELDNAMES = [
        'device_id', 'device_name', 'local_time', 'unix_timestamp_ms',
        'gsr', 'heart_rate_bpm', 'spo2_percent', 'spo2_valid',
        'accel_x_g', 'accel_y_g', 'accel_z_g',
        'gyro_x_dps', 'gyro_y_dps', 'gyro_z_dps', 'raw_packet_hex'
    ]

    def __init__(self):
        self.active = False
        self.session_dir = ''
        self.files = {}
        self.writers = {}
        self.row_counts = {}

    @staticmethod
    def _safe_filename(value):
        safe = ''.join(c if c.isalnum() or c in ('-', '_') else '_' for c in value)
        return safe.strip('_') or 'band'

    def start(self, parent_dir):
        if self.active:
            return self.session_dir

        session_name = datetime.now().strftime('bracelet_record_%Y%m%d_%H%M%S_%f')[:-3]
        self.session_dir = os.path.join(parent_dir, session_name)
        os.makedirs(self.session_dir, exist_ok=False)
        self.files.clear()
        self.writers.clear()
        self.row_counts.clear()
        self.active = True
        return self.session_dir

    def _open_device_file(self, device_id, device_name):
        filename = f"{self._safe_filename(device_id)}_{self._safe_filename(device_name)}.csv"
        path = os.path.join(self.session_dir, filename)
        csv_file = open(path, 'w', newline='', encoding='utf-8-sig')
        writer = csv.DictWriter(csv_file, fieldnames=self.FIELDNAMES)
        writer.writeheader()
        csv_file.flush()
        self.files[device_id] = csv_file
        self.writers[device_id] = writer
        self.row_counts[device_id] = 0

    def write(self, device_id, device_name, data):
        if not self.active:
            return
        if device_id not in self.writers:
            self._open_device_file(device_id, device_name)

        timestamp = float(data['timestamp'])
        raw_packet = data.get('raw_packet', b'')
        self.writers[device_id].writerow({
            'device_id': device_id,
            'device_name': device_name,
            'local_time': datetime.fromtimestamp(timestamp).isoformat(timespec='milliseconds'),
            'unix_timestamp_ms': int(round(timestamp * 1000)),
            'gsr': data['gsr'],
            'heart_rate_bpm': data['hr'],
            'spo2_percent': data['spo2'],
            'spo2_valid': int(bool(data['spo2_valid'])),
            'accel_x_g': f"{data['accel_x']:.8f}",
            'accel_y_g': f"{data['accel_y']:.8f}",
            'accel_z_g': f"{data['accel_z']:.8f}",
            'gyro_x_dps': f"{data['gyro_x']:.8f}",
            'gyro_y_dps': f"{data['gyro_y']:.8f}",
            'gyro_z_dps': f"{data['gyro_z']:.8f}",
            'raw_packet_hex': bytes(raw_packet).hex(' ').upper()
        })
        self.row_counts[device_id] += 1

        # 50Hz下每秒刷新一次磁盘，兼顾性能和意外退出时的数据安全。
        if self.row_counts[device_id] % 50 == 0:
            self.files[device_id].flush()

    def close_device(self, device_id):
        csv_file = self.files.pop(device_id, None)
        if csv_file:
            csv_file.flush()
            csv_file.close()
        self.writers.pop(device_id, None)

    def stop(self):
        for device_id in list(self.files):
            self.close_device(device_id)
        self.active = False
        return dict(self.row_counts)

# ======================
# 手环设备类 - 严格按照官方文档实现
# ======================
class BandConfig:
    """严格按照官方文档实现的数据包格式"""
    FRAME_HEADER = 0xFA
    FRAME_TAIL = 0xAF
    PACKET_LENGTH = 19  # 从帧头到帧尾共19字节
    CHECKSUM_INDEX = 17  # 校验和位置（索引17）
    
    # 数据字段位置
    GSR_HIGH = 1
    GSR_LOW = 2
    HR_INDEX = 15
    SPO2_INDEX = 16
    
    @staticmethod
    def verify_checksum(packet):
        """
        严格按照官方文档实现校验和验证
        '校验和是将数据帧除去帧头帧尾的其他数据相加得到的低八位数据'
        """
        # 验证基本条件
        if len(packet) < BandConfig.PACKET_LENGTH:
            return False
        
        if packet[0] != BandConfig.FRAME_HEADER or packet[-1] != BandConfig.FRAME_TAIL:
            return False
        
        # 计算校验和：字节1-16（除去帧头帧尾的16字节）相加
        calculated_checksum = 0
        for i in range(1, 17):  # 从索引1到16（包含）
            calculated_checksum += packet[i]
        
        # 取低8位
        calculated_checksum = calculated_checksum & 0xFF
        
        # 获取接收到的校验和
        received_checksum = packet[BandConfig.CHECKSUM_INDEX]
        
        return calculated_checksum == received_checksum
    
    @staticmethod
    def to_signed_16(high_byte, low_byte):
        """将高低字节转换为有符号16位整数"""
        value = (high_byte << 8) | low_byte
        if value >= 0x8000:  # 负数
            value = value - 0x10000
        return value
    
    @staticmethod
    def parse_packet(packet):
        """完整解析数据包，验证校验和并提取所有数据"""
        if not BandConfig.verify_checksum(packet):
            return None
        
        # 解析GSR
        gsr = (packet[BandConfig.GSR_HIGH] << 8) | packet[BandConfig.GSR_LOW]
        
        # 解析加速度 (有符号16位)
        accel_x = BandConfig.to_signed_16(packet[3], packet[4])
        accel_y = BandConfig.to_signed_16(packet[5], packet[6])
        accel_z = BandConfig.to_signed_16(packet[7], packet[8])
        
        # 解析陀螺仪 (有符号16位)
        gyro_x = BandConfig.to_signed_16(packet[9], packet[10])
        gyro_y = BandConfig.to_signed_16(packet[11], packet[12])
        gyro_z = BandConfig.to_signed_16(packet[13], packet[14])
        
        # 解析心率和血氧
        heart_rate = packet[BandConfig.HR_INDEX]
        spo2 = packet[BandConfig.SPO2_INDEX]
        
        # 转换为物理值
        accel_x_g = (accel_x / 32768.0) * 2.0
        accel_y_g = (accel_y / 32768.0) * 2.0
        accel_z_g = (accel_z / 32768.0) * 2.0
        
        gyro_x_dps = (gyro_x / 32768.0) * 250.0
        gyro_y_dps = (gyro_y / 32768.0) * 250.0
        gyro_z_dps = (gyro_z / 32768.0) * 250.0
        
        return {
            'gsr': gsr,
            'heart_rate': heart_rate,
            'spo2': spo2,
            'acceleration': {
                'x': accel_x_g,
                'y': accel_y_g,
                'z': accel_z_g
            },
            'gyroscope': {
                'x': gyro_x_dps,
                'y': gyro_y_dps,
                'z': gyro_z_dps
            },
            'raw_packet': bytes(packet)
        }

# ======================
# 手环数据处理线程
# ======================
class BandThread(QThread):
    data_ready = pyqtSignal(str, dict)  # (device_id, data_dict)
    status_changed = pyqtSignal(str, bool, str)  # (device_id, connected, message)
    error_occurred = pyqtSignal(str, str)  # (device_id, error_msg)
    raw_data_received = pyqtSignal(str, bytes)  # (device_id, raw_data)
    
    def __init__(self, port_name, device_id):
        super().__init__()
        self.port_name = port_name
        self.device_id = device_id
        self.serial_port = None
        self.running = True
        self.packet_buffer = bytearray()
        self.bytes_received = 0
        self.valid_packets = 0
        self.invalid_packets = 0
        self.last_data_time = time.time()
        self.baud_rate = 115200  # 默认波特率
        self.last_spo2_update = 0
        self.last_valid_spo2 = 98  # 默认值
        
    def set_baud_rate(self, baud_rate):
        """动态设置波特率"""
        self.baud_rate = baud_rate
        if self.serial_port and self.serial_port.is_open:
            self.serial_port.baudrate = baud_rate
    
    def run(self):
        try:
            # 尝试连接串口
            self.serial_port = serial.Serial(
                self.port_name, 
                self.baud_rate, 
                timeout=0.1,
                write_timeout=0.1
            )
            
            self.status_changed.emit(self.device_id, True, f"已连接到 {self.port_name}")
            self.last_data_time = time.time()
            
            while self.running:
                # 检查串口是否仍打开
                if not self.serial_port.is_open:
                    break
                
                # 读取可用数据
                if self.serial_port.in_waiting > 0:
                    try:
                        data = self.serial_port.read(self.serial_port.in_waiting)
                        self.bytes_received += len(data)
                        self.last_data_time = time.time()
                        
                        # 发送原始数据（用于调试）
                        self.raw_data_received.emit(self.device_id, data)
                        
                        # 处理数据
                        self.process_data(data)
                    except serial.SerialException as e:
                        self.error_occurred.emit(self.device_id, f"读取错误: {str(e)}")
                        break
                
                # 检查超时（10秒无数据）
                if time.time() - self.last_data_time > 10.0 and self.bytes_received > 0:
                    self.error_occurred.emit(self.device_id, "10秒无数据，可能连接中断")
                    break
                
                time.sleep(0.005)  # 降低CPU占用
                
        except serial.SerialException as e:
            self.error_occurred.emit(self.device_id, f"串口错误: {str(e)}")
        except Exception as e:
            self.error_occurred.emit(self.device_id, f"未知错误: {str(e)}")
        finally:
            if self.serial_port and self.serial_port.is_open:
                try:
                    self.serial_port.close()
                except:
                    pass
            self.status_changed.emit(self.device_id, False, "已断开连接")
    
    def process_data(self, data):
        """精确按照官方文档处理数据"""
        try:
            self.packet_buffer.extend(data)
            
            # 处理缓冲区中的完整数据包
            while len(self.packet_buffer) >= BandConfig.PACKET_LENGTH:
                # 查找帧头
                header_index = self.packet_buffer.find(bytes([BandConfig.FRAME_HEADER]))
                
                # 没有找到帧头
                if header_index == -1:
                    if len(self.packet_buffer) > BandConfig.PACKET_LENGTH * 2:
                        # 丢弃过多无效数据
                        self.packet_buffer.clear()
                    break
                
                # 检查是否有足够数据
                if header_index + BandConfig.PACKET_LENGTH > len(self.packet_buffer):
                    # 保留剩余数据
                    self.packet_buffer = self.packet_buffer[header_index:]
                    break
                
                # 提取候选数据包
                packet = self.packet_buffer[header_index:header_index + BandConfig.PACKET_LENGTH]
                
                # 验证帧尾
                if packet[-1] != BandConfig.FRAME_TAIL:
                    self.packet_buffer = self.packet_buffer[header_index + 1:]
                    continue
                
                # 解析数据包
                parsed_data = BandConfig.parse_packet(packet)
                
                if parsed_data is None:
                    self.invalid_packets += 1
                    self.packet_buffer = self.packet_buffer[header_index + 1:]
                    continue
                
                # 成功解析数据包
                self.valid_packets += 1
                
                # 处理血氧数据 - 每分钟更新一次
                current_time = time.time()
                spo2 = parsed_data['spo2']
                
                # 验证血氧数据有效性
                if 80 <= spo2 <= 100:
                    # 有效血氧值
                    self.last_valid_spo2 = spo2
                    self.last_spo2_update = current_time
                else:
                    # 无效值，使用最近有效值
                    # 但如果超过2分钟没有有效值，显示未知
                    if current_time - self.last_spo2_update < 120:
                        spo2 = self.last_valid_spo2
                    else:
                        spo2 = 0  # 标记为未知
                
                # 准备数据字典
                data_dict = {
                    'timestamp': current_time,
                    'gsr': parsed_data['gsr'],
                    'hr': parsed_data['heart_rate'],
                    'spo2': spo2,
                    'spo2_valid': 80 <= spo2 <= 100,
                    'spo2_age': current_time - self.last_spo2_update if spo2 > 0 else float('inf'),
                    'accel_x': parsed_data['acceleration']['x'],
                    'accel_y': parsed_data['acceleration']['y'],
                    'accel_z': parsed_data['acceleration']['z'],
                    'gyro_x': parsed_data['gyroscope']['x'],
                    'gyro_y': parsed_data['gyroscope']['y'],
                    'gyro_z': parsed_data['gyroscope']['z'],
                    'raw_packet': parsed_data['raw_packet']
                }
                
                # 发送数据
                self.data_ready.emit(self.device_id, data_dict)
                
                # 移除已处理的数据
                self.packet_buffer = self.packet_buffer[header_index + BandConfig.PACKET_LENGTH:]
        
        except Exception as e:
            self.error_occurred.emit(self.device_id, f"处理错误: {str(e)}")
    
    def get_stats(self):
        """获取统计数据"""
        return {
            'bytes_received': self.bytes_received,
            'valid_packets': self.valid_packets,
            'invalid_packets': self.invalid_packets,
            'buffer_size': len(self.packet_buffer)
        }
    
    def stop(self):
        """安全停止线程"""
        self.running = False
        if self.serial_port and self.serial_port.is_open:
            try:
                self.serial_port.close()
            except:
                pass
        self.wait(2000)  # 等待最多2秒

# ======================
# 记录回放线程 - 按原始采样时间重演CSV数据
# ======================
class ReplayThread(QThread):
    data_ready = pyqtSignal(str, dict)
    status_changed = pyqtSignal(str, bool, str)
    error_occurred = pyqtSignal(str, str)

    REQUIRED_FIELDS = {
        'unix_timestamp_ms', 'gsr', 'heart_rate_bpm', 'spo2_percent',
        'spo2_valid', 'accel_x_g', 'accel_y_g', 'accel_z_g',
        'gyro_x_dps', 'gyro_y_dps', 'gyro_z_dps'
    }

    def __init__(self, csv_path, device_id):
        super().__init__()
        self.csv_path = csv_path
        self.port_name = f"REPLAY:{csv_path}"
        self.device_id = device_id
        self.running = True
        self.rows_played = 0

    @staticmethod
    def _to_bool(value):
        return str(value).strip().lower() in ('1', 'true', 'yes', 'y')

    @staticmethod
    def _raw_packet(value):
        try:
            return bytes.fromhex((value or '').strip())
        except ValueError:
            return b''

    def _wait_until(self, target_time):
        """分段等待，使关闭标签页时可以立即停止回放。"""
        while self.running:
            remaining = target_time - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(remaining, 0.05))
        return False

    def run(self):
        final_message = "回放已停止"
        try:
            with open(self.csv_path, 'r', newline='', encoding='utf-8-sig') as csv_file:
                reader = csv.DictReader(csv_file)
                fields = set(reader.fieldnames or [])
                missing = self.REQUIRED_FIELDS - fields
                if missing:
                    raise ValueError(f"CSV缺少字段: {', '.join(sorted(missing))}")

                self.status_changed.emit(self.device_id, True, "正在按原始速度回放")
                first_record_ms = None
                replay_started = time.monotonic()

                for row in reader:
                    if not self.running:
                        break

                    record_ms = int(float(row['unix_timestamp_ms']))
                    if first_record_ms is None:
                        first_record_ms = record_ms
                    elapsed_seconds = max(0.0, (record_ms - first_record_ms) / 1000.0)
                    if not self._wait_until(replay_started + elapsed_seconds):
                        break

                    data = {
                        # 使用当前回放时间，让实时图表从0秒开始正常滚动。
                        'timestamp': time.time(),
                        'gsr': int(float(row['gsr'])),
                        'hr': int(float(row['heart_rate_bpm'])),
                        'spo2': int(float(row['spo2_percent'])),
                        'spo2_valid': self._to_bool(row['spo2_valid']),
                        'accel_x': float(row['accel_x_g']),
                        'accel_y': float(row['accel_y_g']),
                        'accel_z': float(row['accel_z_g']),
                        'gyro_x': float(row['gyro_x_dps']),
                        'gyro_y': float(row['gyro_y_dps']),
                        'gyro_z': float(row['gyro_z_dps']),
                        'raw_packet': self._raw_packet(row.get('raw_packet_hex', ''))
                    }
                    self.data_ready.emit(self.device_id, data)
                    self.rows_played += 1

                if self.running:
                    final_message = f"回放完成，共 {self.rows_played} 条"
        except Exception as exc:
            final_message = "回放失败"
            self.error_occurred.emit(self.device_id, str(exc))
        finally:
            self.running = False
            self.status_changed.emit(self.device_id, False, final_message)

    def get_stats(self):
        return {
            'bytes_received': 0,
            'valid_packets': self.rows_played,
            'invalid_packets': 0,
            'buffer_size': 0
        }

    def stop(self):
        self.running = False
        self.wait(2000)

# ======================
# 情绪分析引擎 - 专业级
# ======================
class EmotionAnalyzer:
    """专业情绪分析，考虑多参数融合"""
    
    # 情绪阈值 (需要根据实际数据校准)
    GSR_THRESHOLDS = {
        'low': 800,    # 低唤醒度
        'medium': 2000, # 中等唤醒度
        'high': 3200   # 高唤醒度
    }
    
    HR_THRESHOLDS = {
        'low': 60,     # 低心率
        'normal': 85,  # 正常心率
        'high': 100    # 高心率
    }
    
    SPO2_THRESHOLDS = {
        'low': 93,     # 低血氧
        'normal': 96,  # 正常血氧
        'high': 98     # 高血氧
    }
    
    @staticmethod
    def analyze(gsr, hr, spo2, spo2_valid=True, history=None):
        """
        专业情绪分析算法
        :param spo2_valid: 血氧数据是否有效
        """
        # 标准化数据
        gsr_norm = min(1.0, max(0.0, (gsr - 500) / 3500))
        hr_norm = min(1.0, max(0.0, (hr - 50) / 100))
        
        # 血氧数据可能无效，需要特殊处理
        if spo2_valid and 80 <= spo2 <= 100:
            spo2_norm = min(1.0, max(0.0, (spo2 - 90) / 10))
        else:
            # 无效血氧数据，使用默认值
            spo2_norm = 0.8  # 假设正常血氧
        
        # 情绪判断矩阵
        if gsr_norm > 0.7 and hr_norm > 0.6 and spo2_norm > 0.5:
            # 高GSR+高心率+正常血氧 = 积极/兴奋
            emotion = "积极"
            color = "#4CAF50"
            description = "兴奋、愉悦或投入状态"
            confidence = 0.9
        
        elif gsr_norm > 0.7 and hr_norm < 0.4 and spo2_norm < 0.5:
            # 高GSR+低心率+低血氧 = 消极/压力
            emotion = "消极"
            color = "#F44336"
            description = "压力、焦虑或疲劳状态"
            confidence = 0.85
        
        elif gsr_norm < 0.2 and hr_norm < 0.4:
            # 低GSR+低心率 = 放松
            emotion = "放松"
            color = "#2196F3"
            description = "平静、放松状态"
            confidence = 0.95
        
        elif gsr_norm > 0.4 and gsr_norm < 0.7 and hr_norm > 0.3 and hr_norm < 0.7:
            # 中等GSR+中等心率 = 平稳
            emotion = "平稳"
            color = "#9C27B0"
            description = "正常、稳定状态"
            confidence = 0.8
        
        else:
            # 复杂状态，需要更多数据
            if gsr_norm > 0.6 and hr_norm > 0.7:
                emotion = "活跃"
                color = "#FF9800"
                description = "活跃、警觉状态"
                confidence = 0.75
            else:
                emotion = "中性"
                color = "#757575"
                description = "数据不足以确定情绪"
                confidence = 0.6
        
        # 考虑血氧数据有效性
        if not spo2_valid:
            description += " (血氧数据未更新)"
            confidence *= 0.9  # 降低置信度
        
        # 考虑历史趋势（如果有）
        trend_info = ""
        if history and len(history) > 10:
            recent_gsrs = [h['gsr'] for h in history[-10:]]
            gsr_trend = np.diff(recent_gsrs)[-1] if len(recent_gsrs) > 1 else 0
            
            if abs(gsr_trend) > 100:  # 显著变化
                if gsr_trend > 0:
                    trend_info = " (GSR上升中)"
                else:
                    trend_info = " (GSR下降中)"
        
        return {
            'emotion': emotion,
            'color': color,
            'description': description + trend_info,
            'confidence': max(0.3, confidence),  # 最低置信度30%
            'factors': {
                'gsr': gsr,
                'hr': hr,
                'spo2': spo2,
                'gsr_norm': gsr_norm,
                'hr_norm': hr_norm,
                'spo2_norm': spo2_norm,
                'spo2_valid': spo2_valid
            }
        }

# ======================
# USB设备监控器 (Windows)
# ======================
class USBMonitor:
    def __init__(self, callback):
        self.callback = callback
        self.running = False
        self.last_devices = set()
        
    def start(self):
        self.running = True
        self.check_devices()
        
    def stop(self):
        self.running = False
    
    def check_devices(self):
        """检查USB设备变化"""
        if not self.running:
            return
        
        try:
            current_devices = set()
            ports = serial.tools.list_ports.comports()
            
            for port in ports:
                if any(kw in port.description.lower() for kw in ['usb', 'serial', 'uart', 'com', 'ch340', 'cp210', 'ftdi']):
                    current_devices.add(port.device)
            
            # 检查新设备
            new_devices = current_devices - self.last_devices
            if new_devices:
                self.callback(list(new_devices))
            
            self.last_devices = current_devices
            
        except Exception as e:
            print(f"USB监控错误: {e}")
        
        # 2秒后再次检查
        QTimer.singleShot(2000, self.check_devices)

# ======================
# 手环UI组件 - 每个手环一个独立页面
# ======================
class BandUI(QWidget):
    def __init__(self, device_id, device_name):
        super().__init__()
        self.device_id = device_id
        self.device_name = device_name
        self.buffer_size = 500  # 10秒 @ 50Hz
        
        # 数据缓冲区
        self.gsr_data = deque(maxlen=self.buffer_size)
        self.hr_data = deque(maxlen=self.buffer_size)
        self.spo2_data = deque(maxlen=self.buffer_size)
        self.timestamps = deque(maxlen=self.buffer_size)
        self.emotion_history = deque(maxlen=100)
        
        # 血氧数据管理
        self.last_valid_spo2 = 98
        self.last_spo2_update = 0
        
        # 创建UI
        self.init_ui()
        
        # 更新定时器
        self.update_timer = QTimer()
        self.update_timer.timeout.connect(self.refresh_display)
        self.update_timer.start(100)  # 10Hz刷新显示
        
        # 状态变量
        self.connected = False
        self.last_update_time = 0
    
    def init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(15)
        
        # 顶部状态栏
        status_layout = QHBoxLayout()
        
        self.status_label = QLabel("● 未连接")
        self.status_label.setStyleSheet("color: #F44336; font-weight: bold; font-size: 14px;")
        
        self.device_label = QLabel(f"手环: {self.device_name} ({self.device_id})")
        self.device_label.setStyleSheet("font-weight: bold; font-size: 16px;")
        
        self.stats_label = QLabel("接收: 0字节 | 有效包: 0 | 无效包: 0")
        
        status_layout.addWidget(self.status_label)
        status_layout.addWidget(self.device_label)
        status_layout.addStretch()
        status_layout.addWidget(self.stats_label)
        
        main_layout.addLayout(status_layout)
        
        # 主内容区 - 使用网格布局
        content_grid = QGridLayout()
        content_grid.setSpacing(15)
        
        # GSR图表
        gsr_group = QGroupBox("皮肤电反应 (GSR) - 0~4095")
        gsr_layout = QVBoxLayout()
        
        self.gsr_plot = pg.PlotWidget(background='#f8f9fa')
        self.gsr_plot.setYRange(0, 4095)
        self.gsr_plot.showGrid(x=True, y=True, alpha=0.3)
        self.gsr_curve = self.gsr_plot.plot(pen=pg.mkPen('#FF9800', width=2))
        
        gsr_info = QLabel("范围: 0-4095 (0-3.3V) - 反映情绪唤醒度")
        gsr_info.setStyleSheet("color: #666; font-size: 12px;")
        
        gsr_layout.addWidget(self.gsr_plot, 1)
        gsr_layout.addWidget(gsr_info)
        gsr_group.setLayout(gsr_layout)
        content_grid.addWidget(gsr_group, 0, 0, 1, 2)
        
        # 心率图表
        hr_group = QGroupBox("心率 (BPM)")
        hr_layout = QVBoxLayout()
        
        self.hr_plot = pg.PlotWidget(background='#f8f9fa')
        self.hr_plot.setYRange(40, 160)
        self.hr_plot.showGrid(x=True, y=True, alpha=0.3)
        self.hr_curve = self.hr_plot.plot(pen=pg.mkPen('#E91E63', width=2))
        
        hr_info = QLabel("正常范围: 60-100 BPM - 每分钟心跳次数")
        hr_info.setStyleSheet("color: #666; font-size: 12px;")
        
        hr_layout.addWidget(self.hr_plot, 1)
        hr_layout.addWidget(hr_info)
        hr_group.setLayout(hr_layout)
        content_grid.addWidget(hr_group, 1, 0)
        
        # 血氧图表 (增强版)
        spo2_group = QGroupBox("血氧饱和度 (%)")
        spo2_layout = QVBoxLayout()
        
        self.spo2_plot = pg.PlotWidget(background='#f8f9fa')
        self.spo2_plot.setYRange(85, 100)
        self.spo2_plot.showGrid(x=True, y=True, alpha=0.3)
        self.spo2_curve = self.spo2_plot.plot(pen=pg.mkPen('#2196F3', width=2))
        
        # 血氧状态指示器
        self.spo2_status = QLabel("血氧状态: 等待数据")
        self.spo2_status.setStyleSheet("font-weight: bold; color: #666; font-size: 13px;")
        
        spo2_info = QLabel("正常范围: 95-100% - <b>每分钟更新一次</b> (设备特性)")
        spo2_info.setStyleSheet("color: #666; font-size: 12px;")
        
        spo2_layout.addWidget(self.spo2_plot, 1)
        spo2_layout.addWidget(self.spo2_status)
        spo2_layout.addWidget(spo2_info)
        spo2_group.setLayout(spo2_layout)
        content_grid.addWidget(spo2_group, 1, 1)
        
        # 情绪分析面板
        emotion_group = QGroupBox("情绪分析结果")
        emotion_layout = QVBoxLayout()
        emotion_layout.setContentsMargins(15, 15, 15, 15)
        
        self.emotion_label = QLabel("等待数据...")
        self.emotion_label.setAlignment(Qt.AlignCenter)
        self.emotion_label.setStyleSheet("""
            font-size: 32px; 
            font-weight: bold; 
            color: #555;
            background-color: #f0f0f0;
            padding: 25px;
            border-radius: 20px;
            margin: 10px;
        """)
        
        self.emotion_desc = QLabel("")
        self.emotion_desc.setAlignment(Qt.AlignCenter)
        self.emotion_desc.setStyleSheet("font-size: 16px; color: #666; padding: 8px;")
        self.emotion_desc.setWordWrap(True)
        
        self.confidence_label = QLabel("置信度: --%")
        self.confidence_label.setAlignment(Qt.AlignCenter)
        self.confidence_label.setStyleSheet("font-size: 14px; font-weight: bold; color: #2196F3;")
        
        self.raw_data_label = QLabel("原始数据: 无")
        self.raw_data_label.setStyleSheet("font-family: monospace; font-size: 12px; color: #666;")
        self.raw_data_label.setWordWrap(True)
        
        emotion_layout.addWidget(self.emotion_label, 2)
        emotion_layout.addWidget(self.emotion_desc, 1)
        emotion_layout.addWidget(self.confidence_label)
        emotion_layout.addWidget(self.raw_data_label)
        emotion_group.setLayout(emotion_layout)
        content_grid.addWidget(emotion_group, 0, 2, 2, 1)
        
        # 设置网格比例
        content_grid.setColumnStretch(0, 2)
        content_grid.setColumnStretch(1, 2)
        content_grid.setColumnStretch(2, 3)
        content_grid.setRowStretch(0, 3)
        content_grid.setRowStretch(1, 2)
        
        main_layout.addLayout(content_grid, 1)
    
    def update_connection_status(self, connected, message):
        """更新连接状态"""
        self.connected = connected
        if connected:
            self.status_label.setText("● 已连接")
            self.status_label.setStyleSheet("color: #4CAF50; font-weight: bold; font-size: 14px;")
        else:
            self.status_label.setText("● 未连接")
            self.status_label.setStyleSheet("color: #F44336; font-weight: bold; font-size: 14px;")
        
        if message:
            self.stats_label.setText(message)
    
    def update_data(self, data):
        """更新数据和图表"""
        if not self.connected:
            return
        
        # 添加到缓冲区
        self.timestamps.append(data['timestamp'])
        self.gsr_data.append(data['gsr'])
        self.hr_data.append(data['hr'])
        
        # 处理血氧数据
        if data['spo2_valid']:
            self.last_valid_spo2 = data['spo2']
            self.last_spo2_update = data['timestamp']
        
        # 添加血氧数据 (使用最近有效值)
        self.spo2_data.append(self.last_valid_spo2)
        
        # 情绪分析
        emotion_result = EmotionAnalyzer.analyze(
            data['gsr'], 
            data['hr'], 
            self.last_valid_spo2,
            data['spo2_valid'],
            list(self.emotion_history)
        )
        self.emotion_history.append({
            'timestamp': data['timestamp'],
            'gsr': data['gsr'],
            'hr': data['hr'],
            'spo2': self.last_valid_spo2
        })
        
        # 更新图表
        self.update_charts()
        
        # 更新血氧状态
        spo2_age = data['timestamp'] - self.last_spo2_update
        if spo2_age < 60:
            self.spo2_status.setText(f"血氧状态: ✅ 最近更新 ({int(spo2_age)}秒前)")
            self.spo2_status.setStyleSheet("font-weight: bold; color: #4CAF50; font-size: 13px;")
        elif spo2_age < 120:
            self.spo2_status.setText(f"血氧状态: ⚠️ 更新较旧 ({int(spo2_age)}秒前)")
            self.spo2_status.setStyleSheet("font-weight: bold; color: #FF9800; font-size: 13px;")
        else:
            self.spo2_status.setText("血氧状态: ❌ 无近期更新")
            self.spo2_status.setStyleSheet("font-weight: bold; color: #F44336; font-size: 13px;")
        
        # 更新情绪显示
        self.emotion_label.setText(emotion_result['emotion'])
        self.emotion_label.setStyleSheet(f"""
            font-size: 32px; 
            font-weight: bold; 
            color: {emotion_result['color']};
            background-color: {emotion_result['color']}15;
            padding: 25px;
            border-radius: 20px;
            margin: 10px;
            border: 2px solid {emotion_result['color']}40;
        """)
        
        self.emotion_desc.setText(emotion_result['description'])
        self.confidence_label.setText(f"置信度: {emotion_result['confidence']*100:.0f}%")
        
        # 显示原始数据（用于调试）
        raw_str = ' '.join(f"{b:02X}" for b in data['raw_packet'])
        self.raw_data_label.setText(f"数据包: {raw_str}")
        
        self.last_update_time = time.time()
    
    def update_charts(self):
        """更新所有图表"""
        if not self.timestamps:
            return
        
        # 计算相对时间（以最新时间为0）
        current_time = self.timestamps[-1]
        relative_times = np.array([t - current_time for t in self.timestamps])
        
        # 限制显示10秒数据
        mask = relative_times >= -10.0
        if np.any(mask):
            # 更新GSR图表
            self.gsr_curve.setData(relative_times[mask], np.array(self.gsr_data)[mask])
            self.gsr_plot.setXRange(-10, 0)
            
            # 更新心率图表
            self.hr_curve.setData(relative_times[mask], np.array(self.hr_data)[mask])
            self.hr_plot.setXRange(-10, 0)
            
            # 更新血氧图表
            self.spo2_curve.setData(relative_times[mask], np.array(self.spo2_data)[mask])
            self.spo2_plot.setXRange(-10, 0)
    
    def update_stats(self, stats):
        """更新统计信息"""
        stats_text = f"接收: {stats['bytes_received']}字节 | 有效包: {stats['valid_packets']} | 无效包: {stats['invalid_packets']}"
        self.stats_label.setText(stats_text)
    
    def refresh_display(self):
        """定期刷新显示"""
        # 检查是否超时（2秒无更新）
        if self.connected and time.time() - self.last_update_time > 2.0:
            self.emotion_label.setText("⚠️ 数据超时")
            self.emotion_label.setStyleSheet("""
                font-size: 28px; 
                font-weight: bold; 
                color: #FF9800;
                background-color: #FFF8E1;
                padding: 25px;
                border-radius: 20px;
                margin: 10px;
                border: 2px solid #FFD54F;
            """)
            self.emotion_desc.setText("2秒内未收到新数据，请检查连接")

# ======================
# 主应用程序 - 多手环管理
# ======================
class MultiBandApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("CUC_AFL实验室: 多手环情绪监测系统 v5.0")
        self.setGeometry(100, 100, 1400, 900)
        
        if getattr(sys, 'frozen', False):
            # 打包后：图标在临时目录（由--add-data指定）
            base_path = sys._MEIPASS  # PyInstaller 解压后的临时目录
        else:
            # 开发时：图标在当前脚本所在目录
            base_path = os.path.dirname(os.path.abspath(__file__))
        
        icon_path = os.path.join(base_path, "xintong.ico")
        self.setWindowIcon(QIcon(icon_path))  # 设置窗口图标
        # 手环管理
        self.band_devices = {}  # device_id -> BandThread
        self.band_uis = {}      # device_id -> BandUI
        self.device_counter = 1
        self.replay_counter = 1
        self.recorder = DataRecorder()
        
        # USB监控
        self.usb_monitor = None
        self.usb_monitor_timer = QTimer()
        self.usb_monitor_timer.timeout.connect(self.check_usb_devices)
        
        # 创建UI
        self.init_ui()
        
        # 自动扫描串口
        self.scan_serial_ports()
        
        # 启动USB监控 (仅Windows)
        self.start_usb_monitor()
    
    def init_ui(self):
        # 中央部件
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(10)
        
        # 顶部控制面板
        control_panel = QFrame()
        control_panel.setStyleSheet("background-color: #f5f5f5; border-radius: 8px; padding: 10px;")
        control_layout = QHBoxLayout(control_panel)
        
        # 左侧: 串口控制
        port_layout = QHBoxLayout()
        
        port_layout.addWidget(QLabel("添加手环:"))
        
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(250)
        port_layout.addWidget(self.port_combo)
        
        self.baud_combo = QComboBox()
        self.baud_combo.addItems(["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"])
        self.baud_combo.setCurrentText("115200")
        port_layout.addWidget(QLabel("波特率:"))
        port_layout.addWidget(self.baud_combo)
        
        self.add_btn = QPushButton("✚ 添加手环")
        self.add_btn.setStyleSheet("background-color: #4CAF50; color: white; font-weight: bold;")
        self.add_btn.clicked.connect(self.add_band)
        port_layout.addWidget(self.add_btn)
        
        # 中间: 刷新按钮
        refresh_btn = QPushButton("🔄 重新扫描")
        refresh_btn.setStyleSheet("background-color: #2196F3; color: white; font-weight: bold;")
        refresh_btn.clicked.connect(self.scan_serial_ports)
        port_layout.addWidget(refresh_btn)

        # 数据记录控制
        self.record_btn = QPushButton("⏺ 开始记录")
        self.record_btn.setStyleSheet("background-color: #E53935; color: white; font-weight: bold;")
        self.record_btn.clicked.connect(self.toggle_recording)
        port_layout.addWidget(self.record_btn)

        self.record_status = QLabel("未记录")
        self.record_status.setStyleSheet("color: #666; font-weight: bold;")
        port_layout.addWidget(self.record_status)

        self.replay_btn = QPushButton("▶ 回放记录")
        self.replay_btn.setStyleSheet("background-color: #7B1FA2; color: white; font-weight: bold;")
        self.replay_btn.clicked.connect(self.select_replay_files)
        port_layout.addWidget(self.replay_btn)
        
        # 右侧: 系统状态
        status_layout = QHBoxLayout()
        
        self.sys_status = QLabel("系统状态: 就绪")
        self.sys_status.setStyleSheet("font-weight: bold; color: #2196F3;")
        
        self.connected_count = QLabel("已连接: 0/0 个手环")
        
        # USB状态指示
        self.usb_status = QLabel("USB监控: " + ("✅ 活动" if self.is_windows() else "ℹ️ 仅Windows支持"))
        self.usb_status.setStyleSheet("color: " + ("#4CAF50" if self.is_windows() else "#FF9800") + "; font-weight: bold;")
        
        status_layout.addWidget(self.sys_status)
        status_layout.addWidget(self.usb_status)
        status_layout.addStretch()
        status_layout.addWidget(self.connected_count)
        
        control_layout.addLayout(port_layout, 1)
        control_layout.addLayout(status_layout, 1)
        
        main_layout.addWidget(control_panel)
        
        # 标签页容器
        self.tab_widget = QTabWidget()
        self.tab_widget.setTabsClosable(True)
        self.tab_widget.tabCloseRequested.connect(self.remove_band_tab)
        
        # 添加欢迎标签页
        self.add_welcome_tab()
        
        main_layout.addWidget(self.tab_widget, 1)
        
        # 状态栏
        self.status_bar = self.statusBar()
        self.status_bar.showMessage("就绪 - 选择串口并添加手环")
        
        # 设置样式
        self.setStyleSheet("""
            QMainWindow {
                background-color: #f0f0f0;
            }
            QGroupBox {
                font-weight: bold;
                border: 1px solid #ddd;
                border-radius: 5px;
                margin-top: 1ex;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }
            QPushButton {
                padding: 6px 12px;
                border-radius: 4px;
            }
            QPushButton:hover {
                background-color: #e0e0e0;
            }
            QTabWidget::pane {
                border: 1px solid #ddd;
                border-radius: 4px;
                background: white;
            }
            QTabBar::tab {
                padding: 8px 16px;
                margin-right: 2px;
                border-radius: 4px 4px 0 0;
            }
            QTabBar::tab:selected {
                background: #2196F3;
                color: white;
            }
            QTabBar::tab:!selected {
                background: #e0e0e0;
            }
            QLabel {
                font-family: 'Microsoft YaHei UI', 'Segoe UI', Arial, sans-serif;
            }
        """)
    
    def is_windows(self):
        """检查是否为Windows系统"""
        return platform.system() == "Windows"
    
    def start_usb_monitor(self):
        """启动USB设备监控"""
        if self.is_windows():
            self.usb_monitor = USBMonitor(self.on_usb_devices_changed)
            self.usb_monitor.start()
            self.usb_monitor_timer.start(2000)  # 2秒检查一次
    
    def check_usb_devices(self):
        """定期检查USB设备（备用方案）"""
        if not self.usb_monitor or not self.usb_monitor.running:
            self.scan_serial_ports()
    
    def on_usb_devices_changed(self, new_devices):
        """USB设备变化回调"""
        if new_devices:
            self.status_bar.showMessage(f"检测到新USB设备: {', '.join(new_devices)}", 3000)
            self.scan_serial_ports()
    
    def add_welcome_tab(self):
        """添加欢迎标签页"""
        welcome_widget = QWidget()
        layout = QVBoxLayout(welcome_widget)
        layout.setAlignment(Qt.AlignCenter)
        
        title = QLabel("多手环情绪监测系统")
        title.setStyleSheet("font-size: 32px; font-weight: bold; color: #2196F3;")
        layout.addWidget(title)
        
        subtitle = QLabel("支持同时监测多个手环的生理信号和情绪状态")
        subtitle.setStyleSheet("font-size: 18px; color: #666;")
        layout.addWidget(subtitle)
        
        steps = QLabel("""
        <div style="text-align: left; margin: 30px; padding: 20px; background: #f8f9fa; border-radius: 10px;">
            <h3>📊 系统特点:</h3>
            <ul>
                <li><b>多手环支持</b>: 同时连接多个串口手环，每个手环独立标签页</li>
                <li><b>实时监测</b>: 50Hz采样率，实时显示GSR、心率、血氧数据</li>
                <li><b>情绪分析</b>: 基于GSR/心率/血氧三参数融合分析情绪状态</li>
                <li><b>智能血氧处理</b>: 自动处理血氧数据更新频率问题</li>
                <li><b>数据记录</b>: 一键将每个手环的全部解析数据分别保存为CSV文件</li>
                <li><b>记录回放</b>: 选择已保存的CSV，按原始采样时间重演全部曲线和情绪状态</li>
                <li><b>USB热插拔</b>: Windows系统支持USB设备热插拔检测</li>
            </ul>
            
            <h3>🔧 使用步骤:</h3>
            <ol>
                <li>从下拉菜单选择可用的串口设备</li>
                <li>点击"✚ 添加手环"按钮添加手环</li>
                <li>每个手环会在新标签页中显示实时数据</li>
                <li>通过标签页切换查看不同手环的数据</li>
                <li>点击标签页上的关闭按钮移除手环</li>
            </ol>
            
            <h3>💡 数据说明:</h3>
            <ul>
                <li><b>GSR</b>: 皮肤电反应 (0-4095)，反映情绪唤醒度</li>
                <li><b>心率</b>: 每分钟心跳次数 (BPM)</li>
                <li><b>血氧</b>: <span style="color: #FF9800; font-weight: bold;">每分钟更新一次</span> (硬件限制)</li>
                <li><b>情绪判断</b>: 
                    <span style="color: #4CAF50">积极</span> | 
                    <span style="color: #9C27B0">平稳</span> | 
                    <span style="color: #F44336">消极</span> | 
                    <span style="color: #2196F3">放松</span>
                </li>
            </ul>

            
            <div style="background: #e8f5e8; padding: 15px; border-radius: 10px; margin-top: 20px;">
                <h3>🔌 USB热插拔支持</h3>
                <p><b>Windows系统</b>: 支持USB设备热插拔检测，插入新设备自动刷新列表</p>
                <p><b>其他系统</b>: 点击"🔄 重新扫描"按钮手动刷新设备列表</p>
            </div>
        </div>
        """)
        steps.setStyleSheet("font-size: 14px; line-height: 1.5;")
        layout.addWidget(steps)
        
        # 添加测试按钮
        test_btn = QPushButton("🔍 测试校验和算法")
        test_btn.setStyleSheet("background-color: #2196F3; color: white; font-weight: bold; padding: 10px;")
        test_btn.clicked.connect(self.test_checksum)
        layout.addWidget(test_btn)
        
        self.tab_widget.addTab(welcome_widget, "🏠 欢迎")
    
    def test_checksum(self):
        """测试校验和算法"""
        # 使用官方示例数据
        test_packet = bytes([
            0xFA, 0x00, 0x11, 0x00, 0x01, 0x00, 0x02, 0x00, 0x03,
            0x00, 0x04, 0x00, 0x05, 0x00, 0x06, 0x5A, 0x00, 0x80, 0xAF
        ])
        
        result = BandConfig.verify_checksum(test_packet)
        
        msg = QMessageBox()
        msg.setWindowTitle("校验和测试结果")
        if result:
            msg.setText("✅ 校验和验证成功！")
            msg.setInformativeText("官方示例数据包校验和验证通过，系统工作正常。")
            msg.setIcon(QMessageBox.Information)
        else:
            msg.setText("❌ 校验和验证失败！")
            msg.setInformativeText("请检查校验和实现是否正确。")
            msg.setIcon(QMessageBox.Critical)
        
        # 显示原始数据
        msg.setDetailedText(f"测试数据包: {' '.join(f'{b:02X}' for b in test_packet)}\n"
                           f"计算校验和: 0x80\n"
                           f"验证结果: {'通过' if result else '失败'}")
        
        msg.exec_()
    
    def scan_serial_ports(self):
        """扫描可用串口"""
        current_port = self.port_combo.currentData()
        self.port_combo.clear()
        
        ports = serial.tools.list_ports.comports()
        found_ports = []
        
        if ports:
            for port in ports:
                # 筛选可能的串口设备
                desc_lower = port.description.lower()
                if any(kw in desc_lower for kw in ['usb', 'serial', 'uart', 'com', 'ch340', 'cp210', 'ftdi', 'prolific']):
                    self.port_combo.addItem(f"{port.device} - {port.description}", port.device)
                    found_ports.append(port.device)
            
            # 如果没有找到合适的设备，添加所有
            if self.port_combo.count() == 0:
                for port in ports:
                    self.port_combo.addItem(f"{port.device} - {port.description}", port.device)
                    found_ports.append(port.device)
            
            self.status_bar.showMessage(f"发现 {self.port_combo.count()} 个串口设备")
            
            # 恢复之前选择的端口（如果存在）
            if current_port in found_ports:
                for i in range(self.port_combo.count()):
                    if self.port_combo.itemData(i) == current_port:
                        self.port_combo.setCurrentIndex(i)
                        break
        else:
            self.port_combo.addItem("未发现串口设备", "")
            self.status_bar.showMessage("未发现串口设备")
    
    def add_band(self):
        """添加新手环"""
        port = self.port_combo.currentData()
        if not port or port == "":
            QMessageBox.warning(self, "错误", "请选择有效的串口设备")
            return
        
        # 检查是否已添加该端口
        for device_id, band in self.band_devices.items():
            if band.port_name == port:
                QMessageBox.warning(self, "警告", f"串口 {port} 已被使用")
                return
        
        # 创建设备ID
        device_id = f"Band_{self.device_counter}"
        device_name = self.port_combo.currentText().split(" - ")[0]
        
        # 创建并启动手环线程
        band_thread = BandThread(port, device_id)
        band_thread.data_ready.connect(self.on_data_ready)
        band_thread.status_changed.connect(self.on_status_changed)
        band_thread.error_occurred.connect(self.on_error_occurred)
        band_thread.raw_data_received.connect(self.on_raw_data)
        
        baud_rate = int(self.baud_combo.currentText())
        band_thread.set_baud_rate(baud_rate)
        band_thread.start()
        
        # 创建UI
        band_ui = BandUI(device_id, device_name)
        
        # 添加到管理字典
        self.band_devices[device_id] = band_thread
        self.band_uis[device_id] = band_ui
        
        # 添加标签页
        self.tab_widget.addTab(band_ui, f"📱 {device_name}")
        self.tab_widget.setCurrentIndex(self.tab_widget.count() - 1)
        
        # 更新状态
        self.device_counter += 1
        self.update_connected_count()
        
        self.status_bar.showMessage(f"已添加手环: {device_name} @ {baud_rate} bps")

    def toggle_recording(self):
        """开始或停止一次多手环数据记录会话。"""
        if self.recorder.active:
            self.stop_recording(show_message=True)
            return

        default_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'records')
        os.makedirs(default_dir, exist_ok=True)
        parent_dir = QFileDialog.getExistingDirectory(
            self, "选择记录保存目录", default_dir,
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks
        )
        if not parent_dir:
            return

        try:
            session_dir = self.recorder.start(parent_dir)
        except Exception as exc:
            QMessageBox.critical(self, "无法开始记录", f"创建记录目录失败：\n{exc}")
            return

        self.record_btn.setText("⏹ 停止记录")
        self.record_btn.setStyleSheet("background-color: #616161; color: white; font-weight: bold;")
        self.record_status.setText("记录中 · 0 条")
        self.record_status.setStyleSheet("color: #E53935; font-weight: bold;")
        self.status_bar.showMessage(f"开始记录，保存到: {session_dir}")

    def stop_recording(self, show_message=False):
        """停止记录并安全关闭所有CSV文件。"""
        if not self.recorder.active:
            return

        session_dir = self.recorder.session_dir
        row_counts = self.recorder.stop()
        total_rows = sum(row_counts.values())
        self.record_btn.setText("⏺ 开始记录")
        self.record_btn.setStyleSheet("background-color: #E53935; color: white; font-weight: bold;")
        self.record_status.setText(f"已保存 {total_rows} 条")
        self.record_status.setStyleSheet("color: #2E7D32; font-weight: bold;")
        self.status_bar.showMessage(f"记录已保存: {session_dir}", 8000)

        if show_message:
            details = '\n'.join(f"{device_id}: {count} 条" for device_id, count in row_counts.items())
            if not details:
                details = "本次未收到有效数据"
            QMessageBox.information(
                self, "记录完成",
                f"共保存 {total_rows} 条数据。\n\n{details}\n\n目录：\n{session_dir}"
            )

    def select_replay_files(self):
        """选择一个或多个记录文件，并为每个文件创建独立回放标签页。"""
        default_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'records')
        if not os.path.isdir(default_dir):
            default_dir = os.path.dirname(os.path.abspath(__file__))

        csv_paths, _ = QFileDialog.getOpenFileNames(
            self, "选择要回放的手环记录", default_dir, "手环记录 (*.csv);;所有文件 (*.*)"
        )
        if not csv_paths:
            return

        for csv_path in csv_paths:
            self.add_replay(csv_path)

    def add_replay(self, csv_path):
        """创建并启动一个虚拟手环回放。"""
        device_id = f"Replay_{self.replay_counter}"
        device_name = os.path.splitext(os.path.basename(csv_path))[0]
        replay_thread = ReplayThread(csv_path, device_id)
        replay_ui = BandUI(device_id, f"回放: {device_name}")

        replay_thread.data_ready.connect(self.on_data_ready)
        replay_thread.status_changed.connect(self.on_status_changed)
        replay_thread.error_occurred.connect(self.on_error_occurred)

        self.band_devices[device_id] = replay_thread
        self.band_uis[device_id] = replay_ui
        self.tab_widget.addTab(replay_ui, f"▶ {device_name}")
        self.tab_widget.setCurrentWidget(replay_ui)

        self.replay_counter += 1
        replay_thread.start()
        self.update_connected_count()
        self.status_bar.showMessage(f"开始回放: {csv_path}")
    
    def remove_band_tab(self, index):
        """移除手环标签页"""
        # 跳过欢迎标签页
        if index == 0:
            return
        
        # 获取设备ID
        widget = self.tab_widget.widget(index)
        device_id = None
        for dev_id, band_ui in self.band_uis.items():
            if band_ui == widget:
                device_id = dev_id
                break
        
        if device_id:
            # 先刷新并关闭该手环对应的记录文件
            if self.recorder.active:
                self.recorder.close_device(device_id)

            # 停止线程
            if device_id in self.band_devices:
                self.band_devices[device_id].stop()
                del self.band_devices[device_id]
            
            # 从UI字典移除
            del self.band_uis[device_id]
            
            # 移除标签页
            self.tab_widget.removeTab(index)
            
            # 更新状态
            self.update_connected_count()
            self.status_bar.showMessage(f"已移除手环: {device_id}")
    
    def update_connected_count(self):
        """更新连接计数"""
        connected = sum(1 for band in self.band_devices.values() if band.isRunning())
        total = len(self.band_devices)
        self.connected_count.setText(f"已连接: {connected}/{total} 个手环")
    
    def on_data_ready(self, device_id, data):
        """处理数据准备好事件"""
        if device_id in self.band_uis:
            self.band_uis[device_id].update_data(data)

            if self.recorder.active:
                try:
                    device_name = self.band_uis[device_id].device_name
                    self.recorder.write(device_id, device_name, data)
                    total_rows = sum(self.recorder.row_counts.values())
                    if total_rows == 1 or total_rows % 10 == 0:
                        self.record_status.setText(f"记录中 · {total_rows} 条")
                except Exception as exc:
                    self.stop_recording(show_message=False)
                    QMessageBox.critical(self, "记录错误", f"写入数据失败，记录已停止：\n{exc}")
    
    def on_status_changed(self, device_id, connected, message):
        """处理状态变化事件"""
        if device_id in self.band_uis:
            self.band_uis[device_id].update_connection_status(connected, message)
        
        self.update_connected_count()
        
        if not connected:
            self.status_bar.showMessage(f"手环 {device_id} 断开: {message}")
    
    def on_error_occurred(self, device_id, error_msg):
        """处理错误事件"""
        self.status_bar.showMessage(f"错误 [{device_id}]: {error_msg}")
        
        if device_id in self.band_uis:
            self.band_uis[device_id].update_connection_status(False, f"错误: {error_msg}")
        
        # 自动重试连接 (简单策略)
        if device_id in self.band_devices:
            band = self.band_devices[device_id]
            if band.running and not band.isRunning():
                self.status_bar.showMessage(f"尝试重新连接 {device_id}...")
                band.start()
    
    def on_raw_data(self, device_id, data):
        """处理原始数据 (用于调试)"""
        pass
    
    def closeEvent(self, event):
        """关闭事件处理"""
        # 退出前落盘，避免丢失尚未刷新的记录
        self.stop_recording(show_message=False)

        # 停止USB监控
        if self.usb_monitor:
            self.usb_monitor.stop()
        
        # 停止所有线程
        for band in self.band_devices.values():
            band.stop()
        
        # 等待线程结束
        for band in self.band_devices.values():
            if band.isRunning():
                band.wait(1000)
        
        event.accept()

# ======================
# 主程序入口
# ======================
if __name__ == "__main__":
    # 依赖检查
    try:
        import serial
    except ImportError:
        print("错误: 请安装pyserial库")
        print("运行: pip install pyserial pyqt5 pyqtgraph numpy")
        sys.exit(1)
    
    app = QApplication(sys.argv)
    app.setStyle("Fusion")  # 现代UI风格
    
    # 设置全局字体
    font = QFont("Microsoft YaHei UI", 9) if sys.platform == "win32" else QFont("Arial", 9)
    app.setFont(font)
    
    # 设置PyQtGraph
    pg.setConfigOptions(antialias=True)
    pg.setConfigOption('background', '#f0f0f0')
    pg.setConfigOption('foreground', '#333')
    
    # 启动主应用程序
    window = MultiBandApp()
    window.show()
    
    sys.exit(app.exec_())
