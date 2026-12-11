# 原子技能与任务装配速查

本文面向 `demo.run_demo` 的任务级 command 接口。距离单位为 **m**，力单位为 **N**；场景对象用其场景 ID 指定，`home` 为场景配置中的命名目标。

## 1. Command 格式

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "approach", "parameters": {"target": 7}}
```

| 字段 | 含义 |
| --- | --- |
| `command_id` | 本次任务内唯一的字符串标识 |
| `arm` | 必填。单臂任务填 `single`；双臂任务按执行臂填 `left` 或 `right`。控制端据此选择机械臂 |
| `depends_on` | 必填。列出本命令需要等待的另一只臂的 command_id；无跨臂等待时填 `[]` |
| `skill_name` | 技能名称，如 `move_to`、`pick`、`put`、`approach`、`retreat`、`pull`、`push` |
| `parameters` | 技能参数对象。子任务技能因尚未完全实现而暂未定义参数时，任务分解统一填 `{}`，供任务编排占位 |

## 2. 技能职责与参数

各子任务技能由当前命令的 `arm` 指定的机械臂执行。下方示例中的 `single` 表示单臂配置；双臂任务使用同一技能时，按执行臂填写 `left` 或 `right`。

### move_to：移动到目标

**接口用法**

规划并移动到目标，保持当前夹持状态。对象目标默认使用抓取交互位姿；`home` 使用已配置的回位目标。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "move_to", "parameters": {"target": "home", "planning_method": "joint"}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `target` | 必填 | 场景对象 ID、命名目标（如 `home`），或 `end_effector` |
| `planning_method` | 普通目标 `joint`；`end_effector` 为 `linear` | 常用 `joint`（关节运动）或 `linear`（直线运动） |
| `relation` | 可选 | 相对方向：`above`、`below`、`front`、`behind`、`left`、`right` |
| `distance_m` | 相对偏移时使用，默认 `0` | 沿 `relation` 的偏移距离 |
| `keep_end_effector_orientation` | `false` | 保持执行开始时的末端姿态；需要全程保持时配合 `linear` |

`home` 与 `end_effector` 是两种不同用途的目标：

| 目标 | 作用与使用方式 |
| --- | --- |
| `home` | 预先配置的回位或中转目标，从最终场景的 `named_targets.home` 读取。可配置为固定关节角或末端位姿，执行 `move_to(home)` 即规划到该配置目标；适合空手回位，也可用于夹持物体后的中转。 |
| `end_effector` | 以本条 command 开始时的实际末端位姿为基准，结合 `relation` 和 `distance_m` 生成相对移动目标；适合在当前位置抬高、下降或平移。每次调用都从当时的末端位置重新计算。 |

两者均保持当前夹持状态。上面的 `move_to(home)` 示例用于回到已配置的目标；下面的 `move_to(end_effector)` 示例用于从当前位置沿世界 +Z 移动 5 cm，并保持当前末端朝向：

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "move_to", "parameters": {"target": "end_effector", "relation": "above", "distance_m": 0.05, "planning_method": "linear", "keep_end_effector_orientation": true}}
```

### pick：到达抓取位姿并抓住物体

感知抓取位姿，移动到位并抓住目标

**接口用法**

移动到目标的抓取位姿，闭合夹爪并确认抓持；接触力不足、无法确认抓持时返回错误。通常先执行 `approach`；抬升与撤退由后续的 `lift_up`、`retreat` 完成。

```json
{"command_id": "2", "arm": "single", "depends_on": [], "skill_name": "pick", "parameters": {"target": 7, "hold_force": 15.0}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `target` | 必填 | 要抓取的场景对象 ID |
| `hold_force` | `10.0` | 抓持后的保持力 |

### put：到达放置位姿并释放物体

感知放置位姿，将当前持物移到目的地并释放

**接口用法**

在已夹持物体的前提下，移动到目的地的放置位姿并打开夹爪。释放的是当前夹持物体，`target` 表示放置目的地；后续单独执行 `retreat`。

```json
{"command_id": "7", "arm": "single", "depends_on": [], "skill_name": "put", "parameters": {"target": 12}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `target` | 必填 | 放置目的地的场景对象 ID，例如篮子或托盘 |
| `relation` | `at` | `at` 表示原有内部放置；`front`、`behind`、`left`、`right` 表示放在目标水平外侧；`above`、`below` 表示目标上方或下方的空间释放位置 |
| `distance_m` | `0` | 从目标对应方向的包围盒边界向外偏移的距离，必须为大于或等于 0 的有限数值 |

例如，放到托盘 12 前面 10 cm，只需在 `put` 上设置相对参数；前面的 `approach` 自动继承：

```json
[
  {"command_id": "6", "arm": "single", "depends_on": [], "skill_name": "approach", "parameters": {"target": 12}},
  {"command_id": "7", "arm": "single", "depends_on": [], "skill_name": "put", "parameters": {"target": 12, "relation": "front", "distance_m": 0.1}},
  {"command_id": "8", "arm": "single", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 12}}
]
```

前后左右采用机器人基座方向在桌面平面的投影，与对象相对 `move_to` 的方向约定一致：前为基座 +X、左为基座 +Y，后和右取反向。先将目标自身包围盒变换到世界坐标，求对应方向的边界，再向外偏移指定距离。水平方向由 VLM 在该位置附近半径 2 cm 的区域选择可见支撑表面，深度取自当前 RGB-D，并沿世界 Z 轴搜索 0～8 cm 放置高度（步长 1 cm）；因此最终选点允许在区域内变化。`above`、`below` 沿世界 Z 轴从目标上、下边界偏移指定距离，直接得到空间释放位置，可悬空；不请求 VLM，也不额外搜索放置高度。两种方式都由同轮 approach/put 共用结果，目标位姿仍需通过 IK、碰撞和路径规划检查。

### approach：移动到交互前的接近位姿

**接口用法**

先选择目标交互位姿，再沿接近轴反向偏移，搜索可到达的接近点。竖直抓放时，接近点通常位于交互点上方。它负责接近移动，夹爪状态保持不变。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "approach", "parameters": {"target": 7, "search": {"min_distance": 0.02, "max_distance": 0.1, "step": 0.005}}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `target` | 必填 | 要接近的场景对象 ID |
| `search.min_distance` | `0.03` | 最小接近距离，即 3 cm |
| `search.max_distance` | `0.08` | 最大接近距离，即 8 cm |
| `search.step` | `0.01` | 搜索步长，即 1 cm |

`search` 可整体省略。默认按 8、7、6、5、4、3 cm，从远到近尝试，找到可执行路径后执行。只有尚未产生真实运动的规划失败才继续尝试下一档。

### retreat：沿原交互方向撤离

**接口用法**

读取本臂对 `target` 最近一次成功的 `approach`、`pick` 或 `put` 的交互朝向，结合当前实际末端位置与撤退距离生成终点，保持当前末端朝向并直线撤离。它沿用原交互方向，从当前状态出发；没有成功交互记录时无法确定方向。

```json
{"command_id": "4", "arm": "single", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 7, "search": {"min_distance": 0.03, "max_distance": 0.1, "step": 0.005}}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `target` | 必填 | 用于查询原交互记录的场景对象 ID |
| `search.min_distance` | `0.03` | 最小撤退距离，即 3 cm |
| `search.max_distance` | `0.08` | 最大撤退距离，即 8 cm |
| `search.step` | `0.01` | 搜索步长，即 1 cm |
| `pose_axis` | 默认使用工具标定轴 | 可选的原交互局部参考轴，如 `+z`、`-z`；实际撤退沿其反向 |

`search` 可整体省略。默认从当前实际位置依次尝试撤退 8～3 cm。

### pull / push：直线推拉抽屉

**接口用法**

先用 `Pick`（`approach → pick`）抓住抽屉把手，再执行直线 `pull` 拉开或 `push` 推回。推拉从当前实测末端位姿出发，保持末端朝向。`pull` / `push` 不负责选择把手抓取点。

成功后保持对当前把手的夹持。任务要求松开时，由 Brain 单独编排 `release`；推拉失败时，以控制端回传的实际持物状态为准。

```json
{"command_id": "3", "arm": "single", "depends_on": [], "skill_name": "pull", "parameters": {"distance": 0.15}}
```

| 参数 | 必填 / 默认 | 含义 |
| --- | --- | --- |
| `distance` | 必填 | 正数，单位 m。用户省略距离时填写 0.15（15 厘米）；明确给出距离时按原值换算 |
| `direction` | `pull` 为 `[0, 0, -1]`；`push` 为 `[0, 0, 1]` | 相对于运动开始时推拉坐标系的非零方向向量；显式指定时即为实际运动方向 |

已抓住门把手时，圆弧推拉可以传入门的活动 `link` 和有符号的 `angle_deg`，例如 `{"link":"door_link","angle_deg":15}`。执行时从该 link 的唯一铰链读取当前世界轴心与轴向，按右手定则转动。也支持显式传入世界坐标轴心与轴向的旧格式。

直线方向使用从资产标定得到的推拉坐标系：+Z 为 tool 原点指向夹爪闭合中心（`grasp_center`）的单位方向；+X 为抓取坐标 X 轴在垂直于 Z 的平面上的归一化投影；+Y = Z × X，构成右手坐标系。若抓取 X 与 Z 平行，则用抓取 Y 的投影确定 +Y，再计算 +X。该坐标系在运动开始时确定，`distance` 始终填正数。缺少闭合中心标定或其与 tool 原点重合时，直线推拉报错。圆弧使用世界坐标 `arc_center`、世界方向 `arc_axis` 和右手定则有符号角度 `angle_deg`，不接受 `frame` 或 `arc_center_offset`。推拉对象由前面的抓持确定，本条 command 无需填写 `target`。

### move_tcp：相对移动末端

根据当前末端位姿、相对方向和距离计算终点，然后执行直线或关节运动。

该技能尚未完全实现，参数暂未定义，因此 `parameters` 填 `{}`。

**接口用法**

仅用于在任务链中标记相对移动步骤。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "move_tcp", "parameters": {}}
```

### grasp：闭合夹爪

在当前位置闭合夹爪到指定开度。

**接口用法**

先将夹爪移到抓取位姿。`target` 为场景对象 ID，`strategy_params.close_width` 为闭合开度（m），`constraints.maximum_force` 为闭合时的力上限（N）。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "grasp", "parameters": {"target": 7, "strategy_params": {"close_width": 0.02}, "constraints": {"maximum_force": 15}}}
```

### release：释放夹爪

打开夹爪到指定开度。

**接口用法**

在释放位姿调用。`target` 填当前持物的场景 ID，`strategy_params.open_width` 指定释放时的张开宽度（m）。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "release", "parameters": {"target": 7, "strategy_params": {"open_width": 0.07}}}
```

### press：按压目标

移到目标按压位置，再沿按压方向直线运动。

该技能尚未完全实现，参数暂未定义，因此 `parameters` 填 `{}`。

**接口用法**

仅用于在任务链中标记按压步骤。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "press", "parameters": {}}
```

### lift_up：竖直抬升

沿世界坐标系 +Z 直线抬升指定距离。

**接口用法**

当前执行入口读取 `distance`，单位 m，默认 0.02，必须为有限正数。以下命令从当前末端位置向上抬升 5 cm。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "lift_up", "parameters": {"distance": 0.05}}
```

### lay_down：竖直下降

沿世界坐标系 −Z 直线下降。

该技能尚未完全实现，参数暂未定义，因此 `parameters` 填 `{}`。

**接口用法**

仅用于在任务链中标记下降步骤。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "lay_down", "parameters": {}}
```

### pour：倾倒

感知倾倒口与容器口，先将两者对准，再绕倾倒口执行圆弧运动。

**接口用法**

执行臂须已持有倾倒物。当前接口用 `source` 指定倾倒物、`target` 指定接收容器，两者均填场景对象名称。示例假定场景已注册名为 kettle 和 cup 的对象。

```json
{"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "pour", "parameters": {"source": "kettle", "target": "cup"}}
```

### 原子操作

| 操作 | 必需参数 | 可选参数 | 行为 |
|---|---|---|---|
| `move_joint` | joints | points | 移动到目标关节角 |
| `move_linear` | pose | points, keep_orient | 末端直线移动到目标位姿 |
| `move_circle` | pose, arc_parameters | points, keep_orient | 末端沿圆弧到达目标位姿 |
| `gripper_control` | width | force | 调整夹爪开度 |
| `rotate` | joint_name, rad | — | 旋转指定关节，角度单位为弧度 |
| `wait` | time | — | 指定臂等待一段时间 |
| `stop` | — | — | 停止指定臂的运动 |
| `get_state` | — | — | 获取机械臂当前状态 |
| `get_frame` | — | — | 获取相机当前图像 |

## 3. Commands 如何装配

任务文件包含场景信息和一个按依赖拓扑顺序排列的 `commands` 数组。下面以“把物体 7 放到容器 12”为例；ID 和场景版本须对应实际注册场景。

```json
{
  "schema_version": "2.0",
  "request_id": "pick-and-place-example",
  "scene_id": 3,
  "scene_version": 3,
  "commands": [
    {"command_id": "1", "arm": "single", "depends_on": [], "skill_name": "approach", "parameters": {"target": 7}},
    {"command_id": "2", "arm": "single", "depends_on": [], "skill_name": "pick", "parameters": {"target": 7, "hold_force": 15.0}},
    {"command_id": "3", "arm": "single", "depends_on": [], "skill_name": "lift_up", "parameters": {"distance": 0.02}},
    {"command_id": "4", "arm": "single", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 7}},
    {"command_id": "5", "arm": "single", "depends_on": [], "skill_name": "approach", "parameters": {"target": 12}},
    {"command_id": "6", "arm": "single", "depends_on": [], "skill_name": "put", "parameters": {"target": 12}},
    {"command_id": "7", "arm": "single", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 12}}
  ]
}
```

装配时遵循以下规则：

- 同一任务统一使用单臂或双臂命名。每条命令只选一只臂；当前末端、夹爪、持物和 home 均按该臂解析。
- 按拓扑顺序列出 commands。每只臂按其命令在数组中的出现顺序执行，上一条成功后才轮到下一条。同臂顺序由队列保证；depends_on 只填写必须先成功的异臂命令。依赖必须引用本任务内已有的唯一命令，禁止自引用、重复依赖和环。
- 所有前序成功后命令才可开始；前序失败时阻止依赖它的后续命令。无依赖关系的两臂命令可由控制端串行调度，也可在支持并行且通过碰撞检查时同时执行。
- 当前 VLM 流程根据 commands 自动推断感知类型，默认相机为 `global`，无需额外填写 `visual_estimates`。
- 抓取位姿在首次需要且没有缓存时感知，后续随目标运动维护；每轮放置在对应 `approach` 开始时重新感知，同轮 `put` 共用结果。直接调用 `put` 时在其开始时感知。
- 抓取后默认直接接近目的地，非必要不插入 `move_to(home)`。完整commands任务结束后可以回到 home，便于下一次commands全局感知；明确需要中转姿态时也可显式插入。使用前须配置 `named_targets.home`，并按当前夹持状态通过正常碰撞与路径检查。

### 双臂示例：左臂开抽屉，右臂放入物体

假设右臂已确认持有待放物体，场景对象 9 为抽屉交互目标。左臂拉开并撤离后，右臂才进入抽屉区域。下面是任务的 `commands` 数组。

```json
[
    {"command_id": "L1", "arm": "left", "depends_on": [], "skill_name": "approach", "parameters": {"target": 9}},
    {"command_id": "L2", "arm": "left", "depends_on": [], "skill_name": "pick", "parameters": {"target": 9, "hold_force": 15.0}},
    {"command_id": "L3", "arm": "left", "depends_on": [], "skill_name": "pull", "parameters": {"direction": [0, 0, -1], "distance": 0.12}},
    {"command_id": "L4", "arm": "left", "depends_on": [], "skill_name": "release", "parameters": {"target": 9}},
    {"command_id": "L5", "arm": "left", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 9}},
    {"command_id": "R1", "arm": "right", "depends_on": ["L5"], "skill_name": "approach", "parameters": {"target": 9}},
    {"command_id": "R2", "arm": "right", "depends_on": [], "skill_name": "put", "parameters": {"target": 9}},
    {"command_id": "R3", "arm": "right", "depends_on": [], "skill_name": "retreat", "parameters": {"target": 9}}
  ]
```

若右臂还要先抓取物体，可在其抓取链末尾命令和 L5 均成功后开始 R1。例如右臂抓取链以 R0 结束，将 R0 排在 R1 前面即可；R1 只填 `"depends_on":["L5"]`。两条独立链的首步都可填 `[]`。每条命令仅描述一个臂的技能；要求双手同步托举等协同动作时，需要控制端提供相应协同技能。

## 4. 常用任务级 Skill Graph

箭头表示前一步成功后才可执行下一步。大写名称是任务模板；生成 commands 时递归展开为子任务命令。括号中的 retreat 按任务需要插入。

### 抓住某物

**Pick**

```text
approach → pick
```

### 抓起来某物

**PickUp**

```text
approach → pick → lift_up
```

### 放置到某处

**PlaceOn**

```text
approach → put → retreat
```

### 把某物放置某处

**PickAndPlace**

```text
PickUp  (approach → pick → lift_up)
PlaceOn (approach → put → retreat)
```

首次接近前，先从当前关节位置规划抓取段，再从预测的抬升终点和持物姿态规划放置段。
若当前抓法接不上放置和撤退，继续搜索抓取候选。两段都通过后依次执行已选轨迹，抬升后直接使用保存的放置段。

### 开关抽屉

**Open**

```text
Pick → pull → release → retreat
```

**Close**

```text
Pick → push → release → retreat
```

### 中转抓取

**PickTransmit**

```text
协助臂 PickAndPlace 到中转位 → 协助臂 move_to(home) → 请求臂 PickUp
```

### 中转放置

**PutTransmit**

```text
请求臂 PlaceOn 到中转位 → 请求臂 move_to(home) → 协助臂 PickAndPlace 到最终目的地
```

### 双臂交接

**HoldTransmit**

```text
交出臂 move_to 交接位 → 接收臂 Pick → 交出臂 release → 交出臂 retreat → 接收臂 retreat
```

### 双臂倒水

**PourWater**

```text
接收容器臂 PickUp → 倾倒臂 PickUp → 接收容器臂 move_to → 倾倒臂 pour → 接收容器臂 PlaceOn → 倾倒臂 PlaceOn → 接收容器臂 move_to(home) → 倾倒臂 move_to(home)
```

各角色在装配时绑定为 left 或 right。跨臂箭头连接前一段末条命令与后一段首条命令。HoldTransmit 中接收臂确认抓持成功后，交出臂才可释放。
