# 任务编排指南

大脑把用户意图转换成 `demo.run_demo` 可执行的 `commands`。先确定场景中有哪些臂、每只臂持有什么、任务结束时物体应在哪里，再选择能完成相应状态变化的技能。

## 1. 技能的三个层级

| 层级 | 职责 | 大脑如何使用 |
| --- | --- | --- |
| [任务技能 `task_skill`](task_skill/) | 将一次完整操作展开成若干子任务，衔接抓取、移动、释放或双臂协作的各个阶段。 | 用户要求“拿起”“放好”“开门”“倒水”时，优先在 `skill_name` 中直接写对应的任务技能。 |
| [子任务技能 `atomic_skill`](atomic_skill/) | 完成一次有明确起止状态的操作，如接近、抓住、相对移动或撤离。 | 需要在中途停下、插入别的操作，或单独回位时，把所需子任务写进 `commands`。 |
| [底层动作 `atomic_action`](atomic_action/) | 提供感知、运动和夹爪控制，供上两层调用。 | 在请求中描述对象、相对位置和操作目标。具体抓取位姿、关节轨迹和夹爪控制由执行器处理。 |

例如，“抓住杯子，停在桌面高度”可用 `approach → pick`。“把杯子拿起来”可直接用 `PickUp`，它还会抬升杯子。技能名称区分大小写，`Pour` 是双臂任务，`pour` 是倾倒臂执行的子任务。

## 2. 任务技能与子任务的职责、参数

以下参数均写入 `parameters`，臂名和依赖写在 command 顶层。距离与开度用米，力用牛顿，倾角用度，等待时间用仿真秒。对象 ID 指当前场景的 `object_id_in_scene`。

### 任务技能

| `skill_name` | 调用前 → 成功后 | 参数与装配要点 |
| --- | --- | --- |
| `PickUp` | 空爪 → 抓住目标并竖直抬升，继续持有 | `target` 为待抓物 ID。`distance` 为正的抬升距离，任务层默认 `0.05`，双臂请求显式填写。可用 `hold_force`、`close_speed` 调整抓持。 |
| `PlaceOn` | 持物 → 放到指定位置、松爪并撤离 | 常规放置的 `target` 为**目的地 ID**，可传 `put` 的 `relation`、`distance_m`。双臂任务放回原位时，`target` 改填**手中物体 ID**，`return_to_pickup` 填同一只臂抓起该物体的 `PickUp.command_id`。 |
| `PickAndPlace` | 空爪 → 拿起物体、送到目的地、松爪并撤离 | 在 `parameters.PickUp` 写抓取参数，在 `parameters.PlaceOn` 写放置参数。一次连续搬运用这个任务，执行器会一起检查抓取和放置路径。 |
| `Open` / `Close` | 空爪 → 抓住把手，拉开或推回，释放并撤离 | `target` 为柜体等场景对象 ID，`link` 为其活动部件名。直线抽屉填正的 `distance`，可选 `direction`。铰链门填有符号的 `angle_deg`。两种行程选其一，可传 `hold_force`。 |
| `Pour` | 两臂分别持有倾倒物和接收容器 → 倾倒物回正并撤回预备位，两臂继续持物 | `source` 为倾倒物 ID，`target` 为接收容器 ID。顶层必填不同的 `pouring_arm` 和 `receiving_arm`。抓起、放回和回 `home` 由外层任务链按需编排。 |

**`Pour` 的可调参数**

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `receive_distance_m` | `0.26` | 接收臂向就位方向移动的距离。接收夹爪朝向对侧机械臂。 |
| `clearance_m` | `0.17` | 到达接收口上方时请求的竖直间距。执行器也会考虑倾倒口半径和安全距离。 |
| `start_tilt_deg` / `pour_tilt_deg` | `30` / `100` | 分别为出水口到达接收口上方时的倾角和最终倾角，均从竖直方向量起。默认继续倾倒的行程为 `70°`。 |
| `tilt_step_deg` | `5` | 圆弧姿态的采样步长。轨迹连续执行，倾倒速度单独指定。 |
| `pour_speed_deg_s` | `25` | 倾倒角速度，单位 °/s，须大于零。 |
| `pour_hold_time_s` | `2` | 达到最终倾角后的停留时间，可为零。等待结束后以正向轨迹两倍的参考速度回正并撤回。 |
| `gripper_configuration` | 先 `opposed`，再尝试 `orthogonal` | 省略时优先对向。显式填 `orthogonal` 可优先正交并回退到对向。显式填 `opposed` 只尝试对向。 |

### 子任务技能

| `skill_name` | 职责与调用时机 | 常用参数 |
| --- | --- | --- |
| `move_to` | 保持夹持状态，移动到场景对象、命名目标或相对位置。`home` 使用场景的回位目标，`end_effector` 以本条命令开始时的实测末端位姿为基准。 | `target` 必填。相对移动填 `relation` 和 `distance_m`。需要直线保角移动时填 `planning_method: "linear"`、`keep_end_effector_orientation: true`。 |
| `approach` | 沿交互轴搜索可达的接近位姿，用于随后抓取或放置。 | `target` 为交互对象 ID。可选 `search.min_distance`、`search.max_distance`、`search.step`，默认分别为 `0.03`、`0.08`、`0.01`。 |
| `pick` | 移动到抓取位姿并闭爪，确认已抓住目标。 | `target` 为待抓物 ID。可选 `hold_force`、`close_speed`。抓取活动部件时可传 `link`。 |
| `grasp` / `release` | 末端已在交互位置时，原地闭爪抓持或张爪释放。 | `target` 标识操作对象。闭爪开度用 `strategy_params.close_width`，力上限用 `constraints.maximum_force`。张开宽度用 `strategy_params.open_width`。 |
| `lift_up` / `put_down` / `shift_down` | `lift_up` 沿世界 +Z 抬升，后两者沿世界 −Z 下降，夹持状态保持。 | `distance` 为有限正数，默认 `0.02`。如需下降后松爪，接 `release`。 |
| `put` | 将手中物体移到放置位姿并释放。 | `target` 为目的地 ID。`relation` 默认 `at`，可选 `front`、`behind`、`left`、`right`、`above`、`below`。`distance_m` 是从对应边界向外的非负距离，默认 `0`。`above`、`below` 表示空间释放。 |
| `retreat` | 从当前位姿沿此前交互的反方向撤离。需要本臂对同一目标已有成功的交互记录。 | `target` 为原交互对象 ID，`search` 的字段和默认值同 `approach`。可选 `pose_axis` 指定局部参考轴。 |
| `pull` / `push` | 抓住把手后沿直线或铰链圆弧推拉，保持抓持。 | 直线用正的 `distance`，可选推拉坐标系下的 `direction`。圆弧用活动 `link` 和按右手定则取符号的 `angle_deg`。 |
| `pour` | 倾倒臂持有 `source` 时执行倾倒。双臂任务展开后，使用两臂的就位结果对准两个开口，执行倾倒、等待、回正和撤回。 | 原子接口的 `source`、`target` 填 `object_name_in_scene`。任务 `Pour` 会由对象 ID 转换名称，并传入 `opening_geometry: "aabb_top"`、两臂的位姿引用及倾倒参数。 |

## 3. Command 格式与装配方法

下面是一份完整请求。`schema_version` 指请求格式版本，`request_id` 标识本次请求，`scene_file` 指向同一请求目录下的场景文件。`scene_id` 和 `scene_version` 应与该文件一致。此例的两个 `target` 分别是苹果和托盘。[场景 3 单臂搬运请求](../requests/commands.005/commands.005.json)

```json
{
  "schema_version": "2.0",
  "request_id": "apple-to-tray",
  "scene_id": 3,
  "scene_version": 4,
  "scene_file": "ur5_table_sorting.json",
  "commands": [
    {
      "command_id": "1",
      "arm": "arm1",
      "skill_name": "PickAndPlace",
      "parameters": {
        "PickUp": {"target": 7, "hold_force": 25, "distance": 0.04},
        "PlaceOn": {"target": 13}
      },
      "depends_on": []
    }
  ]
}
```

| command 字段 | 填写方法 |
| --- | --- |
| `command_id` | 从 `"1"` 开始按数组顺序编号，每条命令使用唯一的字符串 ID。 |
| `skill_name`、`parameters` | 写第 2 节中的技能名及对应参数对象。任务技能直接占一条命令，其内部步骤由执行器展开。 |
| `arm` | 单臂操作填场景 `scene_config.arms` 中的 `arm_name`。双臂一起回位用 `arm: "both"` 配 `move_to`、`target: "home"`。 |
| `pouring_arm`、`receiving_arm` | 对 `Pour` 用这两个顶层字段分配角色，分别指向实际持有 `source` 和 `target` 的臂。 |
| `depends_on` | 填需要先完成的顶层命令 ID 数组，如 `["1", "2"]`。无显式前置依赖填 `[]`。 |

**装配顺序**

1. 从场景读取臂名、对象 ID、活动 `link` 和命名目标。根据用户要的终态选任务技能，例如“搬到托盘”选 `PickAndPlace`，“拿起后等待另一只臂”选 `PickUp`。
2. 按命令更新每只臂的预计持物状态。`PickUp` 建立“臂 → 物体”的对应关系，`PlaceOn` 在释放后清空它。给 `Pour` 分配角色时，对照此时的持物关系填写两个 ID 和两只臂。
3. 同一臂按数组顺序执行。跨臂有前置条件时写入 `depends_on`，引用父任务 ID。两个独立抓取可同时就绪。两手都要持物才能倒水，所以 `Pour` 依赖两个 `PickUp`。双臂调度器会预演共享轨迹，并在有干扰时检查串行执行是否可行。
4. 按终态决定收尾。需要放回原位时，`return_to_pickup` 引用抓取记录以恢复位置，`depends_on` 引用必须先完成的操作以决定时序。需要双臂回位时，让回位命令依赖两次放回。

## 4. 常用任务链路与装配示例

以下代码块是各请求的 `commands` 数组或其中连续的片段。对象 ID、臂名和部件名均属于链接所指的场景。

### 单臂搬运到目的地

第 3 节的 `PickAndPlace` 展开为 `approach(苹果) → pick(苹果) → lift_up → approach(托盘) → put(托盘) → retreat(托盘)`。若用户要求中途执行其他操作，可分别编排 `PickUp`、中间操作和 `PlaceOn`。若只要求拿起，任务停在 `PickUp` 即满足终态。

### 开门后关门

场景 4 中，同一只臂先开再关。`Open` 的子任务为 `approach → pick → pull → retreat`，`Close` 将 `pull` 换成 `push`。执行器在撤离把手前松爪。示例门沿同一铰链先转 `80°` 再转 `−80°`。换门时应按新门的铰链轴确定符号。[commands.008 完整请求](../requests/commands.008/commands.008.json)

```json
[
  {"command_id": "1", "skill_name": "Open", "parameters": {"target": 9, "link": "cabinet0132_door01", "hold_force": 10, "angle_deg": 80}, "arm": "arm1", "depends_on": []},
  {"command_id": "2", "skill_name": "Close", "parameters": {"target": 9, "link": "cabinet0132_door01", "hold_force": 10, "angle_deg": -80}, "arm": "arm1", "depends_on": []}
]
```

### 双臂各拿一个物体

场景 5 中，`arm1` 抓螺丝刀（11），`arm2` 抓苹果（7）。两条 `PickUp` 都以 `lift_up` 结束，且没有跨臂依赖，调度器可尝试同时执行。[commands.009 完整请求](../requests/commands.009/commands.009.json)

```json
[
  {"command_id": "1", "skill_name": "PickUp", "parameters": {"target": 11, "hold_force": 25, "distance": 0.04}, "arm": "arm1", "depends_on": []},
  {"command_id": "2", "skill_name": "PickUp", "parameters": {"target": 7, "hold_force": 25, "distance": 0.04}, "arm": "arm2", "depends_on": []}
]
```

### 双臂倒水、放回原位并回位

场景 6 中，`arm1` 拿马克杯（15），`arm2` 拿水瓶（10）。外层依次为两臂分别抓起物体 → `Pour` → 两臂分别放回原位 → 双臂回 `home`。[commands.010 完整请求](../requests/commands.010/commands.010.json)

```json
[
  {"command_id": "1", "skill_name": "PickUp", "arm": "arm1", "parameters": {"target": 15, "hold_force": 25, "distance": 0.04, "close_speed": 0.25}, "depends_on": []},
  {"command_id": "2", "skill_name": "PickUp", "arm": "arm2", "parameters": {"target": 10, "hold_force": 25, "distance": 0.04, "close_speed": 0.25}, "depends_on": []},
  {"command_id": "3", "skill_name": "Pour", "parameters": {"source": 10, "target": 15, "pour_speed_deg_s": 25, "pour_hold_time_s": 2}, "pouring_arm": "arm2", "receiving_arm": "arm1", "depends_on": ["1", "2"]},
  {"command_id": "4", "skill_name": "PlaceOn", "arm": "arm1", "parameters": {"target": 15, "return_to_pickup": "1"}, "depends_on": ["3"]},
  {"command_id": "5", "skill_name": "PlaceOn", "arm": "arm2", "parameters": {"target": 10, "return_to_pickup": "2"}, "depends_on": ["3"]},
  {"command_id": "6", "skill_name": "move_to", "parameters": {"target": "home"}, "arm": "both", "depends_on": ["4", "5"]}
]
```

命令 `"3"` 内部的先后关系决定了何时可以放杯、放瓶。

1. **双臂就位。** 接收臂执行 `move_to(end_effector)`，保持杯口朝上并让夹爪面向对侧。倾倒臂执行 `move_to(pour_staging)`，持瓶直立到预备位。共享轨迹允许时，两臂可同时就位。
2. **单臂倾倒。** 两臂就位后，接收臂保持位置。倾倒臂以源物体 AABB（轴对齐包围盒）的顶部中心作为出水口，边靠近边倾斜，到达接收口上方时已倾斜 `30°`。随后绕出水口继续倾至 `100°`。出水口最多下降初始间距的一半。若后段下降不可行，可在可行高度继续转动。
3. **等待、回正与撤回。** 本例在 `100°` 停留 `2` 个仿真秒，再以两倍参考速度回正并撤回预备位。确认回正后 `"3"` 完成，`"4"`、`"5"` 才能放回各自的持物，`"6"` 等两者都完成才回位。

若保持抓取分工，改为**马克杯向水瓶倒**，只需调整命令 `"3"` 的四个字段，将`pouring_arm` 改为 `"arm1"`、`source` 改为 `15`、`receiving_arm` 改为 `"arm2"`、`target` 改为 `10`。放回命令仍引用各自原来的抓取记录。反向倾倒的接收位和轨迹会按新角色重新规划。
