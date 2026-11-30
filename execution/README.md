# Execution 模块

## 1. 职责与边界

运行时执行代码按职责划分如下：

## 2. 目录结构与职责

```text
execution/
├── api/                         # 后端协议与注册表
├── resources/                   # 场景、URDF、Mesh 和装配资源
├── runtime/                     # 执行状态、同步、到位/超时和轨迹入口
├── backends/mujoco/             # 唯一的 MuJoCo 后端及场景编译器
│   ├── gripper.py               # 夹爪模型生成
│   ├── gripper_controller.py    # 物理夹爪适配器
│   └── actuator_gripper.py      # 普通开合夹爪适配器
├── output/                      # 轨迹与执行结果序列化
├── tools/                       # catalog 等离线迁移工具
├── config.py                    # 全局执行参数
└── motion_limits.py             # URDF 运动限制读取
```

`execution.backends.mujoco.backend.MuJoCoExecutionBackend` 是 MuJoCo 的唯一实现入口。场景编译、资源解析、运行时状态和输出序列化分别位于对应子目录，旧的根目录实现已删除。

执行模块接收已经完成规划和碰撞验证的时间参数化轨迹，负责加载后端、推进物理仿真、读取实际状态、
处理查看器和写出执行结果。碰撞规划、逆解搜索、安全距离和路径生成属于 `planning` / `collision`，
不在执行器中重新规划。`convergence` 只保留轨迹到位与超时的运行时判断；接触策略不属于默认执行流程。

夹爪控制器属于具体仿真后端，不再单独设置 `control/` 模块。绑定型和普通开合型夹爪适配器都通过 MuJoCo 后端提供。

夹爪原子动作的默认张开和闭合速度、抓取力、保持力和最大允许力位于根目录
`config/global.json` 的 `gripper` 段。`GraspAction` 和 `ReleaseAction` 会读取这些默认值；
请求中的同名 `strategy_params` 或 `constraints.maximum_force` 参数优先级更高。

本目录将轨迹执行和物理仿真封装为插件。FK / Jacobian、Kinematics、SimPlatform FCL 和 Planning 继续使用现有实现；`_MoveExecutor` 通过注入接口调用它们。

## 3. 数据流

```text
commands.json：scene_id + scene_version + robot
    ↓ SceneResourceCoordinator.resolve()
requests/<request>/commands.<id>.json → 场景 JSON + URDF + Mesh
    ├→ URDF Kinematics → _MoveExecutor / 现有 Planning → SimPlatform FCL → q(t)
    └→ backend_resources["mujoco"] → MuJoCoExecutionBackend.load()
                                      ↓ 从同一 JSON / URDF 生成 MJCF
                                execute_trajectory(q(t))
                                      ↓ 实际关节与物体状态
                           SceneStateSynchronizer → Kinematics / FCL
```

- `SceneResourceCoordinator` 校验任务、目录和场景的 ID / 版本，解析同一资产根目录，核对机器人 URDF、关节顺序、初始状态、基座、TCP 和环境物体位姿。
- `backend_resources` 保存后端专属配置。MuJoCo 使用 `format="generate_from_scene"`，插件每次从源场景生成 MJCF，无需手工维护第二份场景 XML。`options.viewer` 可设置 `lookat`、`distance`、`azimuth`、`elevation`；物理参数当前在插件中固定。
- `SceneStateSynchronizer` 在步骤开始、步骤结束和执行采样帧处，将实际关节状态更新到 Kinematics、物体世界位姿更新到 FCL。执行后的仿真状态是权威状态。
- 场景版本由资源维护者显式更新。报告中的指纹覆盖场景、机器人 URDF、直接引用的环境资产和后端配置；尚未递归覆盖 URDF 的所有 Mesh 依赖，不能作为完整资产缓存键。当前每次重新生成执行场景。

## 4. 对外接口

| 接口 | 输入 / 输出及用途 |
| --- | --- |
| `SceneResourceCoordinator(catalog).resolve(task, backend="mujoco")` | 返回 `ResolvedResources`，包含规范场景、URDF、资产根目录、初始关节和选定后端配置 |
| `validate_consistency(resources, kin, checker, backend)` | 校验初始化后两侧资源、位姿和 FK / TCP 的一致性，返回误差报告 |
| `ExecutionBackendRegistry.register(name, factory)` | 注册执行后端工厂；创建 `mujoco` 时才导入 MuJoCo 插件 |
| `ExecutionBackendRegistry.create(name)` | 返回执行后端；未知名称报错 |
| `backend.load(resources, output_dir)` | 加载机器人、场景和初始状态，生成后端所需文件 |
| `backend.get_state()` | 返回 `joint_names`、`joints`、`base_transform`、`simulation_time`、`objects` |
| `backend.joint_limits` | 与 `joint_names` 同序的 `(DOF, 2)` 关节上下限，单位 rad |
| `backend.get_joint_positions()` | 返回实际关节向量 |
| `backend.get_end_effector_pose()` | 返回世界系 TCP 的 `position`、`rotation_matrix`、`quaternion_wxyz` |
| `backend.get_context(request=None)` | 给现有 _MoveExecutor 提供当前关节、末端位姿和控制器状态 |
| `backend.execute_trajectory(trajectory, timeout=30.0)` | 执行时间参数化关节轨迹，返回实际终态、误差、物理步数和采样帧 |
| `backend.set_frame_callback(callback)` | 注册 `callback(state)`；每个约 60 Hz 的仿真采样帧调用，`None` 取消 |
| `backend.open_viewer()` / `close()` | 打开可选查看器 / 释放后端资源 |
| `backend.set_status(status)` | 更新查看器左上角状态文字，无窗口时只保存状态 |
| `SceneStateSynchronizer().sync(backend, kin, checker)` | 将实际状态同步到规划侧，并返回该状态 |

`ExecutionBackend` 协议定义在 `registry.py`。其他插件实现同一接口，并在目录里增加相应 `backend_resources`，即可复用资源解析和技能调用。当前只实现了 MuJoCo 后端，尚未验证第二种仿真器。

执行输入中的 `time_parameterized_waypoints` 为 `N × DOF` 关节角数组，`timestamps` 为从 0 开始的秒数数组；两者逐行对应。重复时间戳只有在对应位置一致时才会合并。执行前检查维数、有限值、时间顺序、关节限位及起点是否匹配当前状态。

当前 demo 统一使用 `planning.trajectory.time_parameterization.prepare_continuous_trajectory()`：平滑关节路径后为整段运动分配连续时间表，只在阶段起止处停稳。每关节速度基准由 URDF limit.velocity 读取，加速度优先读取 limit.acceleration；缺失时按约定采用速度上限数值作为加速度基准，并在报告中标记回退来源。两者分别乘 `velocity_scale` 和 `acceleration_scale`；速度还可以通过 `planning.trajectory.time_parameterization.joint_velocity_multipliers` 按关节调整，最终限值为 `min(URDF 上限, URDF 上限 × velocity_scale × 关节倍率)`。例如 `[1,1,1,2,2,2]` 会让 J4–J6 在全局比例不变时加速到两倍，超出 URDF 上限则截断。生成的平滑路径在执行前重新校验碰撞。推拉共用同一连续轨迹实现和全局限值；夹爪开合独立控制。当前不约束 jerk，Ruckig 接口仍保留但不在 demo 执行链中使用。

MuJoCo 使用位置执行器、偏置力补偿和 `mj_step`，步长 0.002 s。仅初始化时设置关节位置，运行中通过执行器跟踪轨迹。回调时间是仿真时间，计算耗时可能导致实际运行速度低于实时。

完整路径精确缓存默认关闭，避免零命中时的场景签名开销。规划最终复核和平滑轨迹验证仍分别执行，默认碰撞采样步长为 0.02 rad；平滑轨迹按局部变化量采样。终点与安全间距不变，直线/圆弧几何检查保持原精度。更稀的离散采样可能漏过采样点间碰撞，配置及细采样对照方法见 [碰撞说明](../collision/README.md)。

## 5. 配置、输入与输出

新增 ObjectLibraryServer 交互定位示例：`demo/skill_command/ols_grasp.commands.json` 配合 `--start-object-library`。命令为 `move 101 → move home`；demo 通过场景实例 ID 查询模型的 `grasp_properties` 交互位姿，换算夹持中心与控制 TCP，并尝试生成“到接近点 → 保持姿态直线到目标”两段请求，再通过原有 _MoveExecutor 接口执行。详细配置见 [服务接入说明](../services/README.md)。底层技能不查询服务，夹爪仍固定张开。

项目里技能清单实际文件名为 `demo/SKILLS.md`。本次测试按其 `locate` / `move` 命令结构编写：

- 场景：`requests/<request>/unified_arm_test.json`。
- 基础布局回归任务：`tests/fixtures/unified_arm.commands.json`。
- 资源目录：`requests/<request>/commands.<id>.json`。
- 入口：`demo/run_demo.py`，使用新场景，不使用旧的 `config_002.commands.json`。

历史场景版本 4 曾参考 `world_model/robotsim/scene_000.xml`，该旧场景已移除：机器人基座位于 `[0, 0, 0.5]`，桌子 URDF 原点位于 `[0.525, 0, 0]`，机械臂安装在独立圆柱底座上。底座半径 0.14 m，顶部比原 XML 低 2 mm，以满足碰撞裕量。机械臂携带固定张开的 Robotiq 2F85；不含相机附件、苹果或测试盒。

机械臂与夹爪信息来自初始化时的最终场景：基础场景先应用 `demo/config/*.runtime.json`，再从唯一 `RobotModelRef` 和 `RobotAttachment` / `GripperModel` 读取 URDF 与安装关系。`execution/resources/assembly.py` 在内存中拼接模型树，不生成组合 URDF；旧组合 URDF 和生成脚本已删除。catalog 只负责场景、runtime 配置和后端资源，不再选择机器人型号。

运动学和 FCL 使用原始六轴机械臂模型；MuJoCo 通过内存模型和夹爪适配器恢复活动关节，负责活动夹爪及被抓物体几何的补充碰撞检查。控制 TCP 仍为 `attachment_site`，抓取中心由安装关系和 `grasp_frame` 换算。物理模式支持真实开合与接触携物，绑定模式支持闭合确认后启用 weld。后端仍可输出 MJCF 缓存。

基础布局回归任务仅两步：IK 求解并移动到 `test_move`（世界位置约 `[0.314, 0.278, 1.118]` m）→ 返回 `home`。初始状态及 home 均取原 XML 前六个关节值 `[0, -2.094395, 1.570796, -1.5707963, -1.5707963, 0]`。当前 `demo/skill_command/unified_scene.commands.json` 已切换为苹果场景的 `move 101 → move home`，与 `ols_grasp.commands.json` 一样需要服务，运行时可加 `--start-object-library`。

此前包含定位、直线上抬、碰撞探针和动态方块的五步场景保留在 `tests/fixtures/unified_scene_v2/`，用于更广的回归测试。

在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -B -m demo.run_demo `
  --commands tests\fixtures\unified_arm.commands.json `
  --library "libraries\simplatform\bin\sim_platform_c.dll"
```

加 `--viewer` 可打开 MuJoCo 窗口。`--collision-probe` 仅适用于包含 `probe_block` 的旧五步测试数据；使用时还需指定 `--catalog tests/fixtures/unified_scene_v2/catalog.json --commands tests/fixtures/unified_scene_v2/commands.json`。当前两步场景不使用该参数。

查看器默认对准桌面机器人、隐藏两侧菜单并显示当前步骤和仿真时间。规划期间姿态保持不动是正常的；状态会显示 `Planning` 或 `Executing`。URDF 的简化碰撞几何分配到默认隐藏的第 3 组，避免覆盖可视 Mesh，物理碰撞仍然生效。回到 home 后姿态与初始时相同。`success` 表示执行完成，报告另记录 `viewer_sync_count`；自动测试还比较实际执行采样的渲染图像，防止只验证数值。

SimPlatform 基本体的尺寸编码在原生 `Transform.scale` 中。FCL 适配器在加载及更新位姿时保留这部分尺度，资源协调器额外核对盒体尺寸。物体状态同步忽略小于约 0.1 微米的平移抖动，以避免静止物体触发昂贵的重复更新；累计变化仍相对上次已发送位姿判断。

其他参数：`--catalog`、`--backend`、`--output`。也可通过 `SIM_PLATFORM_LIBRARY` 指定 DLL。DLL 的依赖文件应保留在其原目录；SDK 来自此前提供的 SimPlatform 压缩包，默认位于 `libraries/simplatform/source/SimPlatform-main/python`，也可用 `SIMPLATFORM_PYTHON_ROOT` 指定。这里没有使用 `python-fcl`。

Windows 下这份 SimPlatform 发布包也包含 `mujoco.dll`。入口先加载所选 MuJoCo 插件，再初始化 SimPlatform 的 `physics="none", collision="fcl"`，避免同名 DLL 的加载顺序冲突。

默认输出在 `tests/output/unified_scene/`：

| 文件 | 内容 |
| --- | --- |
| `report.json` | 整体结果、当前步骤、错误阶段、各步规划轨迹与执行指标、一致性报告 |
| `commands/<序号>_<command_id>/planning_timing.json` | 单条 command 各运动阶段用时及规划器诊断；不含机械臂执行耗时 |
| `frames.jsonl` | 每行一个实际执行采样帧：帧号、command_id、仿真时间、关节及物体位姿 |
| `mujoco/scene.mjcf.xml` | 从本次规范场景和资产生成的 MuJoCo 场景 |

失败时停止后续步骤，保存报告，并以非零退出码结束。文件用于本地验证；尚未连接大脑 / 前端网络接口，也未转换为既有播放器的 `.traj` 格式。

## 6. 验证与限制

自动测试命令：

```powershell
$env:SIM_PLATFORM_LIBRARY = "libraries\simplatform\bin\sim_platform_c.dll"
.\.venv\Scripts\python.exe -B -m unittest tests.test_unified_execution tests.test_eaik_urdf tests.test_eaik_backend tests.test_kinematics_plugins
```

测试覆盖任务与资源匹配、禁止 MuJoCo 导入时加载独立运动学和 _MoveExecutor、插件注册、真实 FCL 碰撞反例、初始环境碰撞拒绝、五步任务执行、实际采样轨迹检查、关节和 TCP 到达误差，以及动态方块落地。FCL 仅忽略 URDF 同一连杆及相邻连杆之间的结构接触，不把初始化时的环境碰撞加入允许名单。

本轮场景使用六轴 UR5e 固定基座机械臂和固定张开的夹爪。支持世界坐标下的单位缩放物体、箱体、圆柱及静态 URDF / OBJ / STL 环境资产。箱体 `size` 为完整三维尺寸，圆柱 `size` 为 `[半径, 半径, 完整高度]`。有铰链的环境 URDF、移动基座、可驱动夹爪和抓取附着关系需要后续适配。尚未实现暂停、恢复、取消和完整 TaskOrchestrator。

运动测试走现有直接规划分支，未覆盖 RRT 绕障成功场景。执行期间按约 60 Hz 对实际关节及当前物体位姿做 FCL 检查，额外检查实际采样关节路径；这不是连续碰撞检测，也不预测运动障碍物。MuJoCo 与 FCL 读取相同几何源，但各自的 Mesh 接触算法可能不同（如 MuJoCo 的凸包处理），本测试不声称任意 Mesh 接触结果完全一致。











## TRAJ v3 轨迹导出

`execution/output/trajectory_export.py` 的 `write_traj` / `write_traj_from_jsonl` 默认生成 TRAJ v3，调用参数与输出路径不变。后续执行生成的 `trajectories/execution.traj` 自动使用新版格式；已有 v2 文件不会自动重写。

每个对象按 `RobotDriver.joint_sequence` 写入独立关节轨道（type 0），机械臂与夹爪分别使用各自的对象 ID，不再追加夹爪通道或填充到 7 维。普通物体及机器人整体位姿使用独立的 7 维轨道（type 1，位置与 xyzw 四元数），实测世界位姿转换到其声明的父级局部坐标。固定安装工具保留场景挂载关系，仅写入关节轨道；不根据抓取状态推测 Attach 事件。静止轨道可以省略，主机械臂关节轨道始终保留。

关节采样优先读取 `scene_driver_joints`，其次按 `joint_names` 匹配主机械臂数据；多关节工具需要完整实测关节数据。缺帧保持上一值，显式零值正常写入。保留原有命令分段、帧率与首帧停顿设置。

`validate_traj` 同时支持 v2 和 v3；v3 校验轨道顺序、数据长度、分段范围、有限数值及有效四元数。可使用项目 Python 环境运行：

```powershell
.\.venv\Scripts\python.exe -m execution.output.trajectory_export path\to\execution.traj
```

## 直线规划采样密度

`config/global.json` 的 `planning.linear_sampling` 控制直线规划密度：

- `cartesian_step_m: 0.03`：笛卡尔 IK 路点最大间隔 3 cm（原 2 cm）。CPU 与 cuRobo 直线目标均使用此默认值；请求中的 `strategy_params.cartesian_step` 优先。
- `joint_step_rad: 0.06`：CPU DirectPlanner 的关节加密最大间隔 0.06 rad（原 0.04 rad）。请求或场景的 `planning.linear_sampling` 可覆盖全局设置。

减少路点可以减少逐点 IK 和样条节点，但可能降低直线近似质量或使困难路径规划失败。碰撞采样分辨率、5 mm 直线偏差检查、2 ms 物理执行周期和 60 fps 记录频率不受该设置影响。需要恢复原密度时使用 0.02 m / 0.04 rad。配置在下一次规划时读取，不需要重建前端。
