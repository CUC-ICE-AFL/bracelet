# 多手环情绪监测系统

基于 PyQt5 的 Windows 桌面程序，通过串口同时接收多个皮肤电手环的数据，实时展示生理信号、进行启发式情绪状态分析，并支持 CSV 记录与原速回放。

> 本项目用于实验、教学和信号可视化，不是医疗设备。情绪分析结果来自经验阈值，不应用于诊断、治疗或高风险决策。

## 功能

- 同时连接多个串口手环，每个设备使用独立标签页
- 解析 19 字节数据帧并验证校验和
- 实时展示 GSR、心率和血氧曲线
- 解析三轴加速度和三轴陀螺仪数据
- 根据 GSR、心率和血氧给出启发式情绪状态
- 将每个手环的数据独立记录为 UTF-8 CSV
- 选择一个或多个 CSV，按照原始采样间隔回放
- Windows 串口设备热插拔检测

## 目录结构

```text
.
├── main.py                 # 主程序、协议解析、记录与回放
├── xintong.ico             # 应用图标
├── bracelet-monitor.spec   # PyInstaller 配置
├── build.ps1               # Windows 一键测试与打包
├── requirements.txt        # 运行依赖
├── requirements-dev.txt    # 测试和打包依赖
├── docs/
│   └── protocol.md         # 手环数据协议说明
└── tests/
    └── test_core.py        # 解析、记录与回放测试
```

`build/`、`dist/`、虚拟环境和采集到的 CSV 已通过 `.gitignore` 排除，不应提交到仓库。

## 环境要求

- Windows 10/11
- Python 3.10 或更高版本
- 手环蓝牙串口适配器及对应驱动
- 默认串口波特率：115200

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

## 使用方法

### 连接手环

1. 打开手环并插入蓝牙串口适配器。
2. 在程序顶部选择串口和 `115200` 波特率。
3. 点击“添加手环”。
4. 在对应标签页查看实时数据。

### 记录数据

1. 点击“开始记录”。
2. 选择保存位置。
3. 程序创建 `bracelet_record_日期_时间` 会话目录，每个手环对应一个 CSV。
4. 点击“停止记录”完成落盘。退出程序或移除设备时也会安全关闭文件。

CSV 包含设备信息、毫秒时间戳、GSR、心率、血氧、加速度、陀螺仪和原始数据包。

### 回放记录

1. 点击“回放记录”。
2. 选择一个或多个由本程序生成的 CSV。
3. 每个文件会创建一个虚拟手环标签页，并按照原始采样时间间隔重演曲线和情绪状态。
4. 关闭标签页即可停止该回放。

## 测试

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

测试覆盖官方示例数据帧、校验和、CSV 记录和 CSV 回放。

## 打包 EXE

在 PowerShell 中运行：

```powershell
.\build.ps1
```

生成文件位于：

```text
dist\CUC_AFL实验室-多手环情绪监测系统.exe
```

## 数据协议

手环每秒发送约 50 个数据包。帧头为 `0xFA`，帧尾为 `0xAF`，每帧共 19 字节。详细字段、量程和换算公式见 [docs/protocol.md](docs/protocol.md)。

## 隐私

程序不主动上传数据。记录文件保存在用户选择的本地目录中。将项目或问题报告上传到公开平台前，请检查并移除真实受试者数据和个人信息。

## 许可证

当前版本尚未指定开源许可证。仓库所有者应在公开发布前根据实际需求添加合适的 `LICENSE` 文件。


