# 真机分支与大脑联调指南

2026-12-13 · 第一版 · 协议基线为 `RobotAgent_Server (1).zip`

当前支持单台六轴 Piper 的**离线规划和本地 HTTP 预览**。服务只接收消息，所有报告均标记 `submitted=false`。不会调用真机 SDK、向平台提交计划或宣布任务完成。平台客户端若在等待计划，会继续等待。建议先在独立测试环境联调。

## 1. 先跑通一条链路

在仓库根目录使用项目 Python 环境。依赖见根目录 `requirements.txt`，本分支不需要启动 OLS、MuJoCo、Web 或厂商 SDK。以下命令直接读取下载的压缩包，不运行其中的程序。

```powershell
$python = ".\.venv\Scripts\python.exe"
$sample = "$HOME\Downloads\RobotAgent_Server (1).zip"
& $python -X utf8 -m services.real_robot preview --input $sample --brain services/real_robot/examples/brain.json
```

[正例](examples/brain.json) 是为检查运动学而手写的上抬 2 cm 和观测指令。它不尝试执行图片中描述的苹果任务。预期退出码 0，状态为 `preview_ready`，两步依次为 `move_linear`、`observe`。

```powershell
& $python -X utf8 -m services.real_robot preview --input $sample --brain services/real_robot/examples/pickup.json
```

[负例](examples/pickup.json) 用顶部图像把手附近的人工框测试定位。预期退出码 1，报告含三维点和 `planning_failed`。该框不是苹果，也不是可用的抓取点。当前配置将法兰当作 TCP，缺少经确认的夹持中心和本地抓取配置，不能据此生成抓取动作。

每次运行在 `.cache/real_robot/previews/<随机编号>/` 新建目录。用 `--output` 可以改父目录。控制台打印本次目录，避免失败时误读上次计划。

| 文件 | 内容 |
|---|---|
| `summary.json` | 输入标识、状态、FK 偏差、关节范围、相机变换、深度统计、定位结果、IK 采样数等。具体字段取决于运行阶段 |
| `output.json` | 有计划或业务失败时生成，包含平台要求的 `event_id`、`task_key` 和 `output_type` |
| `plan.json` | 只在预览成功时生成，严格保留 `message_type/revision/steps`，不混入联调信息 |

`--input` 支持新版服务端 ZIP、单独的 `json.zip`、直接包含设备配置和观测的目录，以及一份完整的 `developer_event` JSON。前三种只读取首轮 `device_config.json`、`observation.json`，从大脑样例取任务标识并合成事件 ID。压缩包里的 `plan.json` 和 `result.json` 仅为格式样例，不作为历史。后续轮次请传完整事件。输入格式校验失败时进程报错退出，不产生新计划。

## 2. 已实现的调用链

```text
平台 POST /events ──┐
                     ├─ SQLite 按任务和观测轮次配对 ─┐
大脑 POST /brain  ──┘                               │
离线 preview ────────────────────────────────────────┤
                                                     ↓
设备与实测关节 → FK 核对 → RGB-D 解码 → 目标定位 → 技能编译与 IK
                                                     ↓
                                   协议校验 → 预览结果 / 失败原因
```

| 组件 | 当前实现 |
|---|---|
| [入口](__main__.py) | CLI 回放和本地 HTTP 服务，仿真继续使用 `demo.run_demo` |
| [平台协议](developer_protocol.py) 与 [设备协议](protocol.py) | 从最新版服务包引入两份校验器，调整包内导入。后续升级时比较上游文件并同步测试 |
| [消息接收](receiver.py) | 按新版 HTTP 契约实现接收，独立 SQLite 保存输入和最新结果，后台线程计算，重启继续处理未完成消息 |
| [设备模型](piper.urdf) | 从仓库本地模型 `robots/8/piper.urdf` 提取关节链，移除网格依赖。名称改为 `piper_real`，避免套用仿真 Piper 的关节范围放宽规则 |
| [感知](perception.py) | 校验 RGB 和对齐深度的格式与尺寸，深度乘 `depth_scale_m`，支持固定相机和腕部相机，按框或掩码反投影到基座坐标系 |
| [规划](planner.py) | 复用 `UrdfRobotModel`、`KinematicsService` 和 Jacobian IK。真机编译器只实现下表中的技能子集，不调用仿真执行器 |

### 可以联调的技能

| 技能 | 参数与限制 | 输出 |
|---|---|---|
| `lift_up`、`put_down`、`shift_down` | `distance` 为正数，默认 0.02 m。后两项只下降，不松爪 | `move_linear` |
| `move_to` | 只接受 `target=end_effector`、`relation=above/below`、正数 `distance_m`，可选 `planning_method=linear` | `move_linear` |
| `observe` | `parameters={}`，只能放在最后 | `observe` |
| `PickUp` | 单独一条命令。参数为 `target`、可选 `distance`（默认 0.05 m）、可选 `grasp_force`（默认 1，范围大于 0 且不超过 3）。要求有效掩码、非单位 TCP 变换和本地配置 | 张开 → 关节到预抓取位 → 直线下降 → 夹持 → 直线上抬 → 观测 |

其他技能、混合抓取序列、仿真专用参数如 `hold_force` 均拒绝。一次计划最多 100 步。任一阶段失败均不导出部分动作。

### 当前规划边界

- 设备顺序为 joint1 到 joint6，模型链为 base_link 到 link6。设备和 URDF 关节范围取交集。样例 J6 设备允许约 ±170°，本地 URDF 约 ±120°，需和控制端确认模型版本。
- 核对 `FK(q) × tcp_to_flange` 和观测 TCP。这里 FK 表示法兰在基座中的变换。首版偏差超过 5 mm 或 0.035 rad 拒绝预览。
- 直线段保持 TCP 朝向，按不超过 5 mm 的间隔采样，连续使用上一点作 IK 种子，限制单次关节变化 0.35 rad。IK 位置、姿态容差分别为 0.5 mm、0.005 rad。关节移动只求终点 IK。输出关节角用弧度，TCP 位姿用米和固定 XYZ 欧拉角度，速度比例暂取 0.03。
- **环境碰撞、自碰撞、速度加速度、控制器真实插补和夹持物理结果均未验证**。报告的 `collision_checked=false` 表示没有碰撞结论。上述阈值是开发初值，需联调确认。不要将预览文件直接作为真机验收结果。

## 3. 与大脑的 HTTP 约定（草案）

新版平台向两个独立服务发通知。大脑只收到首轮文字和图像。原子操作端收到所有设备、观测和结果事件。平台不转发大脑的推理结果，因此本分支新增 `/brain`。两边均使用平台给的同一 `task_key` 和 `observation_revision`。大脑的 `event_id` 与原子操作端不同，不能用它关联双方。

启动前通过环境变量设置两个不同的密钥，每个至少 24 字符。平台侧使用 `developer_interfaces.atomic_action.api_key` 对应的 `ROBOTS_DEVELOPER_KEY`。大脑侧另约定 `ROBOTS_BRAIN_KEY`。以下随机值只适用于本机自测，不会修改平台配置。

```powershell
$env:ROBOTS_DEVELOPER_KEY = [guid]::NewGuid().ToString("N")
$env:ROBOTS_BRAIN_KEY = [guid]::NewGuid().ToString("N")
& .\.venv\Scripts\python.exe -X utf8 -m services.real_robot serve
```

默认监听 `127.0.0.1:8095`，可指定 `--host`、`--port`、`--db`。跨机器部署前需配置实际可达的地址与访问控制。该进程承担 atomic_action 角色，不要与上游同端口模板同时启动。每个 SQLite 文件运行一个进程。默认库 `.cache/real_robot/sessions.sqlite3` 保存完整图片和任务历史，暂无自动清理。

| 方法和路径 | 调用方 | 约定 |
|---|---|---|
| `POST /events` | 平台 | 平台 Bearer 密钥，另带 `X-Robots-Event-ID`，值与正文 `event_id` 一致。正文为完整 `developer_event`，角色为 `atomic_action` |
| `POST /brain` | 大脑 | 大脑 Bearer 密钥。发送下方 JSON，任务与目标一起到达 |
| `GET /preview?task_key=<编码后的任务标识>` | 大脑或联调工具 | 大脑 Bearer 密钥。查询该任务最新状态，不返回原图 |

两个 POST 均使用 `Content-Type: application/json`，上限 32 MiB。202 表示已保存或相同消息已接收，不代表规划成功。401 表示鉴权失败，409 表示版本过期或同版本内容冲突，422 表示输入契约不符。GET 未知任务返回 404。

```json
{
  "task_key": "offline/00000000000000000000000000000002",
  "observation_revision": 1,
  "task": {
    "schema_version": "2.0",
    "request_id": "offline-bbox-diagnostic",
    "commands": [
      {
        "command_id": "1",
        "arm": "arm1",
        "skill_name": "PickUp",
        "parameters": {"target": 7, "distance": 0.05},
        "depends_on": []
      }
    ]
  },
  "targets": [
    {"target_id": 7, "camera_id": 1, "bbox_xyxy": [380, 77, 402, 93]}
  ]
}
```

- 外层四个字段固定。联调时使用平台实际任务标识，格式为账户名、斜线和 32 位小写十六进制串。内层 `task` 沿用现有 commands 格式，省略场景。命令 ID 为唯一字符串，依赖仅指向已列出的命令，按数组顺序执行。
- `parameters.target` 对应 `targets[].target_id`。首版要求同一观测内每个目标只给一个正整数 ID 和一个相机视角，跨帧由大脑保持 ID 稳定。无视觉目标时传空数组。RGB-D 使用平台原图。
- `bbox_xyxy` 是原始 RGB 像素整数，左上包含，右下不包含。模型如有缩放、裁切和补边，由大脑先还原。抓取还需在目标项提供 `mask_png_base64`，使用与 RGB 等大的单通道 PNG，非零为前景，纯 Base64。矩形框单独使用只做定位诊断。
- 只使用框与掩码交集内的非零深度，至少 9 个像素且占选区至少 25%。用相机内参反投影后逐轴取中位数，得到可见表面代表点。腕部变换为 `base_from_tcp × inverse(tcp_to_flange) × camera_to_end_extrinsic_matrix`。固定相机使用新版 `camera_to_robot_base_extrinsic_matrix`。
- 抓取另需本地 `--profile <文件>`。JSON 字段为 `camera_id`、`tcp_quaternion_xyzw`（基座系目标 TCP 朝向）、`surface_to_center_m`（表面沿基座负 Z 到夹持中心距离）、`approach_m`（预抓取上方距离）。仅适用已确认的单类目标和固定方向。非单位矩阵仅是排除当前占位值的条件，不能证明已标定。没有默认真机抓取配置。

### 消息顺序与状态

1. 两边可任意先到。单边到达显示 `waiting_for_event` 或 `waiting_for_brain`。同一任务同一观测只接受一份大脑消息，相同内容可重发。需要改内容时用新的测试任务或新观测轮次。
2. 平台先推送新图但上一计划还在执行时，`can_publish_plan=false` 返回 `waiting_for_result`。反馈到达后以事件中的 `next_plan_revision` 编号。不要拿观测编号作为计划编号。
3. 同一观测已经允许出计划，反馈时仍然没有新图，服务返回 `waiting_for_fresh_observation`，避免重复使用旧目标。该保护依赖接收服务的历史，单份离线事件无法判断此前是否用过该图。
4. 规划中为 `processing`，成功为 `preview_ready`，业务失败为 `failed`，执行失败为 `execution_failed`。预览计算期间版本变化时丢弃旧结果。内部异常为 `internal_error`。每次新观测都需要对应版本的大脑输入，当前尚未实现自动重新分割。
5. 计划成功反馈仅代表步骤接口完成。当前没有发布历史，不能把反馈与本地预览一一核销，也不会自动续发动作。

### 在本机模拟两方发送

启动服务前，在同一 PowerShell 窗口用下面的命令生成首轮事件。另开窗口发送消息时，确保两边的环境变量取值相同。该事件包含实际照片，只用于本机测试。重新合成事件会更换事件 ID，重放同一任务时复用已生成的文件。

```powershell
@'
from pathlib import Path
from services.real_robot.__main__ import read, sample_event
from services.real_robot.receiver import encode
brain = read(Path("services/real_robot/examples/brain.json"))
event = sample_event(Path.home() / "Downloads/RobotAgent_Server (1).zip", brain["task_key"])
path = Path(".cache/real_robot/event.json")
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(encode(event), encoding="utf8")
'@ | .\.venv\Scripts\python.exe -X utf8 -
```

服务启动后，使用如下请求。若查询时仍在计算，稍后重复最后一行。

```powershell
$base = "http://127.0.0.1:8095"
$event = Get-Content .cache/real_robot/event.json -Raw -Encoding utf8 | ConvertFrom-Json
$platform = @{Authorization="Bearer $env:ROBOTS_DEVELOPER_KEY"; "X-Robots-Event-ID"=$event.event_id}
$brain = @{Authorization="Bearer $env:ROBOTS_BRAIN_KEY"}
Invoke-RestMethod "$base/events" -Method Post -Headers $platform -ContentType application/json -InFile .cache/real_robot/event.json
Invoke-RestMethod "$base/brain" -Method Post -Headers $brain -ContentType application/json -InFile services/real_robot/examples/brain.json
$key = [uri]::EscapeDataString($event.task_key)
Invoke-RestMethod "$base/preview?task_key=$key" -Headers $brain
```

## 4. 本次验证与下一轮工作

已用最新版 ZIP 的观测完成离线预览和本机 HTTP 回放。大脑先到、平台后到，两个 POST 返回 202，GET 返回 200 和两步计划。FK 与样例位置相差约 0.090 mm，姿态相差约 0.0011°。顶部、腕部相机的非零深度占比分别约 94.77% 和 44.19%。负例框内有 352 个非零深度像素，定位后按预期拒绝抓取。正向六步抓取仅使用合成输入测试。

```powershell
& .\.venv\Scripts\python.exe -X utf8 -m pytest services/real_robot/tests -q
```

本版 14 项真机分支测试通过。另与双臂调度、失败处理、空闲臂和全局感知测试合跑，共 46 项测试与 20 个子测试通过。

| 顺序 | 负责人 | 待完成与验收条件 |
|---|---|---|
| 1 | 大脑与后端 | 确认 `/brain` 字段、目标 ID 生命周期、掩码编码、重传及更正方式。用一组确有目标的同步 RGB-D 与分割结果检查框、掩码、目标对应关系 |
| 2 | 控制端与后端 | 补充夹持中心 TCP、设备型号与版本、实测关节顺序和限制。用多组姿态核对 FK。此前人工选取同一把手附近点时两相机 Z 差约 10 cm，需用同步帧及已知标定点重新测量 |
| 3 | 后端 | 增加抓取方向、开口和偏移估计，多视角一致性检查，支持更多技能和反馈后的重新规划。确认环境与自碰撞策略、速度和加速度限制、SDK 插补与规划一致性 |
| 4 | 大脑与后端 | 约定后续观测重分割接口，明确由谁发起、如何绑定轮次、如何处理未找到目标及超时。验证旧帧、迟到结果和目标丢失均不会重复执行 |
| 5 | 平台与后端 | 在隔离联调平台接入上游 `OutputClient` 和 `POST /v1/developer/outputs`。加入提交前版本复核、幂等重试、反馈与已提交计划逐步校验、失败停机和任务完成判定。先用纯观测计划验收闭环 |
| 6 | 三方 | 核对硬件标定与现场限制后再开展真机验证。分别记录计划成功、动作反馈和视觉确认抓取结果，补充日志留存与清理策略 |

未连接实际大脑、平台服务或机械臂。测试中的 HTTP 请求仅发往本机临时接收端。
