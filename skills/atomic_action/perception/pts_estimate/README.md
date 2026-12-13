# 点云抓取与放置位姿估计模块

`pts_estimate` 为机械臂抓取和放置任务提供目标位姿。它接收相机观测、机械臂状态和任务目标，返回一组候选位姿，供控制端选择并规划运动。以“把苹果放到托盘上”为例，模块分别估计夹爪在苹果处闭合、在托盘上方松开时的工具中心点（TCP）位姿。

## 1. 模块接口与待实现功能

协作者需要提供一个同时支持抓取和放置的可调用对象。每次调用接收一个 `PoseRequest`，返回零个或多个 `PoseCandidate`。

```python
def predict(request: PoseRequest) -> Sequence[PoseCandidate]: ...
```

控制端提供原始 RGB-D 观测，不提供掩码、点云或仿真物体标签。目标分割、点云生成和位姿估计由协作者负责，接口不限定算法或内部点云格式。

如需新增原子动作，请在 [`skills/atomic_action/`](../../) 下按功能分类添加。例如，图像分割、点云生成等感知类原子动作应放在 [`skills/atomic_action/perception/`](../) 下，供本模块和其他技能复用。

### 1.1 输入 `PoseRequest`

| 字段 | 类型 | 内容 |
| --- | --- | --- |
| `point_type` | `"grasp"` 或 `"place"` | 抓取时目标是待抓物，放置时目标是目的地 |
| `target` | 正整数或非空字符串 | 场景对象 ID 或目标描述。任务文件执行时传入场景 ID |
| `instruction` | 字符串或 `None` | 补充目标名称、待放物体或相对位置等信息 |
| `frame` | [CameraFrame](../../../../sensors/camera/frame.py) | 同步的彩色图、深度图、内参、相机世界位姿、相机名、时间戳和帧号 |
| `state` | [ArmState](../observation.py) | 同一仿真时刻的臂名、关节状态、基座位姿、TCP 位姿和夹爪状态 |

**图像与标定**　`frame.rgb` 是 H×W×3 的 uint8 图像，通道顺序为 RGB。`frame.depth` 是与彩色图对齐的 H×W 浮点光轴深度图，单位为米，可能包含无效值。`frame.intrinsics` 中的 `fx, fy, cx, cy` 以像素为单位。`frame.camera_pose` 给出相机在世界系中的位置与旋转。

**机械臂状态**　`state.joint_names` 与 `state.joint_positions_rad` 一一对应，关节角用弧度。`state.world_from_base` 和 `state.world_from_tcp` 为 4×4 齐次矩阵。夹爪初始化后可读 `gripper_width_m` 和 `gripper` 中的 `holding`、`object_id`，未初始化时为 `None`。

以 [commands.005](../../../../requests/commands.005/commands.005.json) 的第一条任务为例，预测器会依次收到以下两次请求。

| `point_type` | `target` | `instruction` | 需要估计的位姿 |
| --- | --- | --- | --- |
| `grasp` | `7` | `Apple` | 夹爪即将闭合抓住苹果时的 TCP 位姿 |
| `place` | `13` | `Tray, source=Apple` | 夹爪即将松开苹果时的 TCP 位姿 |

### 1.2 输出 `Sequence[PoseCandidate]`

每个候选表示**世界坐标系下的目标 TCP 位姿**。若模型输出夹持中心位姿，需先按第 2.2 节换算到 TCP。

| 字段 | 必填 | 格式与单位 |
| --- | --- | --- |
| `position_m` | 是 | 世界系位置 `(x, y, z)`，米 |
| `quaternion_xyzw` | 是 | TCP 相对世界系的单位四元数 `(x, y, z, w)`，实部在后 |
| `confidence` | 是 | 置信度，范围为 0 到 1 |
| `gripper_width_m` | 否 | 建议开度，非负数，米。默认 `None`，实际开合由任务执行器控制 |

所有数值必须有限。注意相机输入使用 `quaternion_wxyz`，候选输出使用 `quaternion_xyzw`。以下数值仅演示返回格式。

```python
from skills.atomic_action.perception.pts_estimate import PoseCandidate

candidates = [
    PoseCandidate(
        position_m=(0.20, -0.15, 0.85),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        confidence=0.92,
        gripper_width_m=0.075,
    )
]
```

未找到合适位姿时返回 `[]`。控制端将有效候选按置信度降序放入 `PoseEstimate.candidates`，同分保留原顺序。规划器再根据可达性、碰撞和路径选择候选。空候选、格式错误或预测器异常会导致当前操作失败，点云测试分支不会回退到 VLM。

## 2. 可用的控制端基元

预测器可直接读取传入的 `request.frame` 和 `request.state`。以下基元可用于独立采集、坐标换算和排查候选不可达的原因。

| 基元 | 用途 | 返回 |
| --- | --- | --- |
| [get_frame](../observation.py) | 读取指定相机的当前 RGB-D 帧 | `CameraFrame` |
| [get_state](../observation.py) | 读取指定机械臂的当前状态 | `ArmState` |
| [transform_pose](../pose.py) | 在世界、基座、相机、TCP 坐标系之间转换位姿 | 4×4 齐次矩阵 |
| [validate_pose](../pose.py) | 检查 TCP 目标的逆运动学解和终点碰撞 | `PoseValidation` |

### 2.1 获取相机帧和机械臂状态

在已加载场景和相机的 MuJoCo 后端中调用。两次读取之间不要推进仿真或修改场景。

```python
from skills.atomic_action.perception import get_frame, get_state

frame = get_frame(backend, "global")
state = get_state(backend, "arm1")
```

相机可选 `global`、`wrist` 或注册名。单臂后端使用 `arm1`。若已持有多个独立后端，可按场景绑定传入 `get_state({"arm1": backend1, "arm2": backend2}, "arm2")`。

### 2.2 转换坐标系与夹持中心位姿

`transform_pose` 支持 `world`、`base`、`tcp` 和 `camera`。涉及相机时传 `frame`，涉及基座或当前 TCP 时传 `state`。`A_from_B` 表示从 B 系到 A 系的变换，平移量用米。

下例在控制端使用相机系下的夹持中心位姿 `camera_from_grasp` 和当前场景资源 `resources`，计算世界系下的 TCP 位姿。

```python
import numpy as np
from demo.interaction.object_library import control_from_grasp_frame
from skills.atomic_action.perception import transform_pose

world_from_grasp = transform_pose(
    camera_from_grasp, source_frame="camera", target_frame="world", frame=frame,
)
tcp_from_grasp = control_from_grasp_frame(resources)
world_from_tcp = world_from_grasp @ np.linalg.inv(tcp_from_grasp)
```

MuJoCo 相机的 +X 向右、+Y 向上、视线沿 −Z。若输入采用 +Y 向下、+Z 向前的光学坐标系，先将位姿矩阵左乘 `np.diag([1, -1, -1, 1])`。若输入已是 TCP 位姿，跳过夹持中心偏移换算。

### 2.3 检查候选位姿

使用控制端当前臂的场景同步器 `sync`、运动学服务 `kin` 和碰撞检查器 `checker`。下面检查一个候选的终点。

```python
from skills.atomic_action.perception import validate_pose

sync.sync(backend, kin, checker)
result = validate_pose(
    candidate.world_from_tcp, state=state, kinematics=kin, checker=checker,
    safety_distance_m=resources.scene["move_defaults"]["constraints"]["safety_distance"],
)
print(result.status, result.message)
```

`valid` 表示至少一个逆解通过关节限位、正运动学误差和终点碰撞检查。`ik_failed` 表示未求得可用逆解，`goal_collision` 表示所有返回的逆解都未通过终点碰撞检查。完整路径和实际抓放效果由任务执行验证。

## 3. 用 request 任务文件验收

验收示例使用 [commands.005.json](../../../../requests/commands.005/commands.005.json)。机械臂要先把苹果放到托盘上，再把香蕉放到同一托盘上，最后回到 home。

### 第一步　接入预测器

在 [predictor.py](predictor.py) 中，让 `create_predictor()` 返回第 1 节约定的可调用对象。如果预测器是函数 `predict`，就返回 `predict`。如果是类 `MyPredictor`，就返回实例 `MyPredictor()`。每个需要估计位姿的仿真工作进程初始化一次。接入后无需修改任务文件。

### 第二步　运行任务

在仓库根目录打开 PowerShell，确认已安装[项目依赖](../../../../README.md)、[本地对象库](../../../../services/README.md) 和 SimPlatform/FCL。复制下面的整条命令即可执行示例任务。

```powershell
.\.venv\Scripts\python.exe -m demo.run_demo --commands requests/commands.005/commands.005.json --pts-estimate --cpu --start-object-library --output .cache/pts_estimate/commands.005
```

**关键参数是 `--pts-estimate`。** 加上它，[任务执行器](../../../../demo/run_demo.py) 会使用协作者的预测器估计抓取和放置位姿，继续沿用原有的运动规划、碰撞检查、夹爪控制和结果导出。省略它会走原有感知流程，无法验收点云模块。

| 参数 | 本次测试中的作用 |
| --- | --- |
| `--commands` | 指定任务 JSON。执行器根据里面的 `scene_file` 加载对应场景 |
| `--cpu` | 使用 CPU 进行运动规划 |
| `--start-object-library` | 为本次测试启动本地对象库，任务结束后关闭 |
| `--output` | 指定结果目录。每次运行会清空该目录，示例使用单独的目录保留原任务结果 |
| `--viewer`（可选） | 加在命令末尾可观察机械臂抓放过程。任务结束后关闭仿真窗口退出 |

换任务时，修改 `--commands` 后的文件路径，同时把 `--output` 换成新的测试目录，便于比较不同任务的结果。

### 第三步　核对结果

先打开 `.cache/pts_estimate/commands.005/summary.json` 核对前两项，再查看仿真结果。

1. **是否调用了点云模块？** `pose_estimator` 应为 `pts_estimate`。本例没有重试时，`pts_estimates` 中应有四条记录，依次为苹果抓取、苹果放置、香蕉抓取、香蕉放置。
2. **任务是否执行完成？** `success` 应为 `true`。本例的两次抓放各展开为 6 步，加上回到 home，`successful_command_count` 应为 13。
3. **物体是否放对了位置？** 在仿真窗口中确认苹果和香蕉最终都在托盘上，机械臂已回到 home。也可以查看同一目录下的 `snapshots/final_scene.json` 或回放 `trajectories/execution.traj`。任务成功标志只反映命令执行情况。

### 测试失败时先查哪里

| 看到的现象 | 排查位置 |
| --- | --- |
| `failure.failed_stage` 为 `pts_estimate_initialization` | 检查 `create_predictor()` 是否已替换占位实现、模型能否加载，以及返回值是否可调用 |
| `failure.error_code` 为 `PTS_ESTIMATE_FAILED` | 查看 `pts_estimates` 对应记录的 `operation_id`、`error` 和 `candidate_count`。例如 `1.approach` 失败时，可能是提前请求的 `1.pick` 没有返回候选 |
| 有候选但规划或抓放失败 | 在 `commands/results.jsonl` 中按命令 ID 查找 `target_resolution` 和 `error`，核对选中的 TCP 位姿、坐标系及碰撞信息 |

双臂任务的分臂报告位于各自的 `runtime/arm1/output/` 和 `runtime/arm2/output/`。
