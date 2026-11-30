# Auto Robot Demo

本项目用于机器人原子技能的开发、组合、规划、仿真执行和结果验证。当前统一演示入口是 `demo.run_demo`，主要运行在 MuJoCo 仿真环境中，并可通过对象库服务获取场景对象和交互位姿。

全局速度比例、加速度比例、轨迹采样帧率、碰撞采样分辨率和夹爪开合速度在 `config/global.json` 中配置。
显式设置优先，否则使用全局默认值；配置格式和覆盖方式见 [全局配置说明](docs/global_config.md)。

## 依赖安装

从仓库根目录执行安装命令。基础环境支持 Python 3.10–3.12；首次安装建议使用独立虚拟环境。固定版本记录了核心依赖，不是完整依赖锁文件。

| 安装入口 | 用途 |
| --- | --- |
| `requirements.txt` | 仿真、CPU 碰撞、视觉适配器和 SSIK 基础运行依赖 |
| `requirements-dev.txt` | 基础依赖与 pytest 测试工具 |
| `requirements-ik-eaik.txt` | 可选 EAIK 1.2.2 解析 IK；平台可能需要 C++ 源码构建 |
| `requirements-gpu-cu126.txt` | 可选 CUDA 12.6 / cuRobo 依赖 |
| `requirements-gpu-cu128.txt` | 可选 CUDA 12.8 / cuRobo 依赖，支持 Blackwell |
| `requirements-collision-cuacd.txt` | 可选 CuACD PyPI 版，用于 GPU 生成碰撞资产 |
| `requirements-collision-cuacd-source.txt` | CuACD 的固定源码版本，替代 PyPI 版；本机 RTX 5060 Ti 使用此版本 |

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# 使用 EAIK 时额外安装；源码构建步骤见 libraries/eaik/README.md
.\.venv\Scripts\python.exe -m pip install -r requirements-ik-eaik.txt
.\.venv\Scripts\python.exe -m pip check
```

仅运行时将 `requirements-dev.txt` 换成 `requirements.txt`。Linux 使用 `.venv/bin/python`。SSIK 的本地源码通过 editable 安装；编译工具链和原生库不是 pip 依赖，SimPlatform/FCL 按 `libraries/simplatform/` 的说明准备。

CUDA 12.6 与 12.8 两个入口只能选一个，不要合并安装。CUDA 12.6 组合已有 Linux / Python 3.12 测试记录；不同显卡、驱动和系统仍需验证。Windows 常驻 cuRobo 使用独立 worker 环境，保留 `libraries/curobo/config/requirements-windows-cu12.txt` 及 `setup_runtime.py`，不要用它覆盖主 `.venv`；详见 `libraries/curobo/README.md`。`requirements-gpu-common.txt` 由 CUDA 入口引用，无需单独安装。

前端与 OLS 为本地第三方服务，基础 requirements 不依赖这两个目录。它们的安装与离线补丁见 [services/README.md](services/README.md)。网关测试使用 Python 3.11 及以上；前端构建依赖 Node.js/pnpm，不能通过 pip 安装。

## 根目录模块职责

| 目录 | 职责 |
| --- | --- |
| `collision/` | 碰撞模型预处理、碰撞场景管理和碰撞查询，支持独立网格的凸分解以及 FCL/SimPlatform 后端。 |
| `execution/backends/mujoco/` | MuJoCo 执行后端与夹爪执行适配器。 |
| `demo/` | 任务级入口和编排层，负责命令解析、对象查询、交互位姿换算、任务阶段组织、运行报告和诊断工具。 |
| `execution/` | 执行运行时，负责机器人资源装配、MuJoCo 后端、夹爪模型、运动限制和执行状态管理。 |
| `hardware/` | 真实机器人、传感器和其他硬件适配接口的预留目录。 |
| `kinematics/` | 统一运动学接口、机器人模型适配、IK 插件注册、正逆运动学计算和解验证。具体算法库位于 `libraries/`。 |
| `libraries/` | 第三方或本地算法库，包括 IK、运动学链、Ruckig、SimPlatform 原生库和相关构建依赖。 |
| `planning/` | 运动规划模块，负责 Direct、RRT-Connect 避障、交互接近/撤退候选、接触路径检查和时间参数化；cuRobo 可显式选择。 |
| `sensors/` | 与具体后端无关的传感器接口和数据结构，例如统一的 RGB-D 相机帧。 |
| `services/` | 独立服务模块，目前主要包含对象库服务、场景索引和服务启动入口。 |
| `atomic_action/` | 原子技能实现，包括运动、抓取、释放、推拉、按压、定位和搜索等技能的接口、配置、校验和策略。 |
| `tools/` | 独立验证、诊断、基准和 CuRobo 测试工具。 |
| `utils/` | 跨模块复用的通用工具，目前主要提供仿真运行时辅助功能。 |
| `libraries/simplatform/` | SimPlatform 统一组件目录，包含源码、Python SDK、原生 DLL 和运行时依赖。 |

### 开发环境和工程元数据

| 目录 | 职责 |
| --- | --- |
| `.venv/` | Python 虚拟环境和项目依赖。 |
| `.idea/` | JetBrains 系列 IDE 的项目配置。 |
| `.git/` | Git 版本控制数据。 |
| `.cache/` | 运行时缓存。碰撞网格和 CuRobo 运行时缓存位于此目录，可在缓存失效时重新生成。 |

## 从场景文件和任务到执行结果的 Pipeline

### 1. 接收输入

项目接收两类主要输入。

- 每个请求目录位于 `requests/<request>/`，包含一个任务文件、一个场景文件和 `output/` 输出目录。
- 任务命令文件描述 `move`、`pick`、`put`、`push`、`pull`、`pour`、`grasp` 和 `release` 等任务；场景文件提供本次运行的机器人和物体状态。

默认会加载 `libraries/simplatform/bin/sim_platform_c.dll`，通常不需要传 `--library`。只有使用其他构建时才需要显式指定 DLL。

统一入口示例：

```powershell
.\.venv\Scripts\python.exe -B -m demo.run_demo `
  --commands requests\commands.001\commands.001.json `
  --viewer
```

### 2. 加载场景和资源

`demo.run_demo` 只读场景配置和命令文件。`demo.scene.assembler.SceneAssembler` 在内存中复制场景，按场景中的 `MetadataRef` 向 OLS 查询机器人、夹爪和物体元数据，再从场景文件和 OLS 资源定位对应 URDF/网格，生成本次运行专用的运行时场景。原始场景 JSON 和任务 JSON 不会被修改。

没有显式传入 `--object-library-url` 时，入口会自动启动项目内的 OLS；因此新场景只要使用有效的 OLS `MetadataRef`，就可以直接进入同一条 pipeline。`--start-object-library` 仍然兼容旧命令，但不再是必需参数。

需要对象查询时，`services/` 中的对象库服务读取场景对象、类别、链接和交互元数据。`demo/` 将服务返回的对象标识转换为当前运行时中的 MuJoCo body、几何体和对象状态。

### 3. 初始化碰撞模型

`collision/` 为场景中的碰撞几何建立查询场景。

- 已有的基础碰撞体和 URDF 碰撞定义直接使用。
- 独立 OBJ/STL 网格通过 `collision/assets/` 内的资产处理组件预处理。
- 非凸网格由 CoACD 分解为多个凸块。
- 预处理结果写入 `.cache/collision/`，后续运行在缓存有效时直接复用。

初始化完成后，FCL/SimPlatform 和 MuJoCo 使用对应的碰撞表示完成规划阶段的目标状态、路径采样和轨迹复核。

### 4. 解析任务并组织阶段

`requests/` 中的命令由 `demo/` 解析，`atomic_skill/runner.py` 按任务类型组织执行阶段。

典型阶段包括：

- 目标解析和交互位姿查询
- 接近或预接触
- 抓取、建立接触或保持夹爪状态
- 主操作，例如移动、推、拉、倾倒或放置
- 抬升、撤退和释放
- 结果验证与报告记录

`atomic_skill/` 负责任务语义和阶段编排，生成标准化的技能请求，不直接承担通用规划器的执行职责。

### 5. 运动学求解和路径规划

任务请求进入技能和规划链路后，通常经过以下模块：

1. `atomic_action/` 校验请求、选择技能策略并生成执行所需的标准请求。
2. `kinematics/` 根据目标位姿或关节目标求解 IK，并验证解的连续性、关节限制和目标可达性。
3. `planning/` 生成直接路径或避碰路径，执行接近、接触、撤退等候选路径检查，并进行轨迹平滑和时间参数化。
4. `collision/` 检查目标状态、路径采样点和轨迹段是否碰撞。
5. 规划器返回关节路点、轨迹元数据、碰撞检查结果和失败诊断。

交互任务会根据任务特点生成多个阶段请求。比如 `pick` 通常包含接近、接触、抬升和撤退，`put` 通常包含接近、接触、释放和撤退。

### 6. 执行轨迹

`execution/` 接收已准备好的轨迹并驱动 MuJoCo 运行时，具体后端负责轨迹执行和夹爪适配。执行期间会同步机器人、物体、夹爪和碰撞场景状态；执行阶段不重新进行路径规划。

执行阶段只按已规划轨迹推进仿真并记录运行状态，不重新规划或执行碰撞搜索。

### 7. 执行后验证和输出

执行结束后，系统会记录并验证：

- 实际关节和末端位姿
- 规划阶段生成的碰撞检查结果
- 目标是否到达
- 抓取、接触、释放和保持状态
- 规划缓存与碰撞查询缓存的命中情况

统一演示会生成任务结果、阶段状态、轨迹统计、碰撞缓存统计和错误诊断。默认运行输出目录为对应请求目录下的 `output/`，例如 `requests/commands.001/output/`。

### WebEditor 集成输出（2026-11-19）

- 请求输入保留在独立请求目录，桥接层不得复用请求 ID 清空历史。
- `demo/output_layout.py` 负责摘要和逐命令结果；消费方读取
  `output/summary.json`、`output/commands/results.jsonl` 和 `output/snapshots/state.json`。
- `execution/output/trajectory_export.py` 负责导出 `output/trajectories/execution.traj`；
  历史 `execution/trajectory_export.py` 只保留兼容导入。
- `demo/final_scene.py` 将实测状态写入 `output/snapshots/final_scene.json`，只更新
  `RobotDriver.now_joint_positions_rad`，不覆盖部署 `initial_joint_positions_rad`。
- 最终 Scene 和轨迹供 Brain 经同一任务的 Gateway 事务与回放接口发送；失败也可保存
  可信实际状态，但不能据此将任务标记成功。最终状态采集失败时不导出旧快照冒充当前状态。
- 本地夹爪网格必须匹配 `collision/proxies/robotiq_2f85.json` 的已验证模板；
  `No validated gripper proxy template` 需要核对网格/模板来源，不能关闭碰撞检查兜底。
- 挂载夹爪与机械臂共用视觉几何凸分解入口，运行时使用派生 URDF，源资产不改写。
  Robotiq 指垫与硅胶垫的派生碰撞 mesh 保持有效，视觉 mesh 不参与接触；
  开口宽度由两侧碰撞几何的相向表面计算，不依赖旧版指垫盒或凸块数量。
  任一侧缺失有效接触几何时，初始化直接报告缺失侧，禁止返回 NaN 宽度。
  Robotiq 两侧 spring_link 默认使用 32 个凸块上限、0.01 分解阈值，保留抓取空间内的
  凹槽；其余连杆沿用通用参数。显式 link_overrides 可覆盖这些默认值。
- 机械臂自碰撞统一豁免 URDF 运动链上相距不超过两个关节的连杆对，FCL 规划端与
  MuJoCo 执行端共用规则。固定关节和活动关节均计为一条边，共同父连杆下的兄弟
  连杆也计为两关节距离；距离更远的连杆继续检查。环境碰撞规则不受此项影响。
- 连续任务通过 `runtime_context.execution_checkpoint` 恢复物理抓持。成功执行的
  `snapshots/state.json` 包含以对象 ID 标识的抓持快照：资产指纹、完整关节位置/速度、
  被持物速度、相对位姿、夹爪控制目标与保持力。Brain 将其与已提交场景一起持久化，
  Link 原样传递；失败并丢弃的任务不更新快照。修改场景或资产后拒绝旧快照。
  Control 在初始化碰撞检查前恢复并验证双侧接触，保留物理接触，不创建焊接约束。
  释放后快照清空。旧版仅保存 holding_object 的会话需要恢复场景并重新抓取，
  不能凭物体靠近夹爪推断持有关系。
