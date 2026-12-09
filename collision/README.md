# Collision 模块

所有机械臂统一从 URDF 的各 link `<visual>` 自动生成碰撞几何。资源加载时合并同一
link 的视觉部件并应用 `origin` / `scale`，简化输入面数，再生成 CoACD 凸分解；
不会跨关节合并，不修改源 URDF、视觉网格、关节或惯性。没有 visual 的 link
若只有 collision 则报错要求补齐 visual，纯坐标 link 保留为空；独立夹爪仍沿用自己的碰撞资产。

默认预算：每个 link 输入最多 3000 个三角面，输出最多 8 个凸块，每块最多
64 个顶点。开放表面会经过 CoACD 预处理，结果是近似几何；预算较紧时不能
保证凹陷、薄壁或细节与视觉网格完全一致。球代理保守覆盖的是生成的凸块，
不是原始视觉网格。

凸块预算由生成器统一收敛：CoACD 先按凹形阈值分解，超出块数预算时合并
最近的凸块；合并后的顶点数仍超预算时使用该块的外包盒。合并结果覆盖
合并前的凸块，但可能填充空隙，因此较紧的预算会增加保守程度。

派生 URDF 缓存于 `.cache/collision/robots/<hash>/robot.urdf`，凸块存于
`.cache/collision/<hash>/`。缓存包含内容校验和，网格、变换、缩放、参数或
生成库版本改变后重新生成。`manifest.json` 记录各 link 的来源和凸块数量。
FCL 和 MuJoCo 使用同一份派生 URDF；显示仍使用原视觉资产。

可在场景机械臂的 `RobotModelRef.collision_geometry` 中设置：

```json
{
  "mode": "visual",
  "max_input_faces": 3000,
  "max_convex_hulls": 8,
  "max_vertices": 64,
  "threshold": 0.05,
  "exclude_links": [],
  "package_paths": {}
}
```

`mode: "visual"` 是唯一有效生成策略；旧配置的 `auto`、`authored` 兼容读取后均归一为
`visual`，不会直接使用原 URDF collision。碰撞缓存 schema 为 3。
交付包必须在 `bundle.json.robot_collision_geometry` 声明与当前完整有效配置一致的
视觉生成参数，否则拒绝加载，防止旧的混合来源几何绕过统一策略。`exclude_links` 为明确不参与碰撞的
link 名单（例如专用装饰 link），名称拼错会报错。`package_paths` 将
`package://` 的包名映射到本地绝对目录；普通相对路径按源 URDF 目录解析。

可通过 `link_overrides` 仅提高局部复杂关节的预算，例如
`"link_overrides": {"link5": {"max_convex_hulls": 32, "max_vertices": 256,
"max_input_faces": 6000, "threshold": 0.03}}`。其余 link 保持默认值。
尚未装配 OLS 资产的场景也可声明只含 `collision_geometry` 的 `RobotModelRef`；
资源解析会补齐 URDF 和安装配置。

### 可选 CuACD GPU 生成后端

默认仍为 CoACD。可在机械臂 `RobotModelRef.collision_geometry` 或夹爪
`GripperModel.collision_geometry` 中选择 CuACD；生成后仍使用相同的 OBJ/URDF，
CPU 和 GPU 规划都可加载，不与 `demo.run_demo --gpu` 的规划模式绑定。

```json
{
  "mode": "visual",
  "backend": "cuacd",
  "max_input_faces": 3000,
  "max_convex_hulls": 8,
  "max_vertices": 64,
  "threshold": 0.05,
  "cuacd": {
    "preprocess_resolution": 64,
    "pool_bytes": 2147483648,
    "timeout_seconds": 120
  }
}
```

独立 mesh 调用为 `prepare_mesh(path, settings={"backend": "cuacd"})`。
离线生成器 `demo.tools.generate_collision_assets` 的每个 job 同样在 `options`
中指定 `backend`，支持一批任务分别选择不同后端。未指定或指定 `coacd`
继续使用原算法和原 CoACD 缓存键。

安装可选依赖：`.\.venv\Scripts\python.exe -m pip install -r requirements-collision-cuacd.txt`。
要求 NVIDIA GPU/驱动及 Python >=3.10。PyPI 0.1.0 在本机 RTX 5060 Ti 的圆环
分解中复现 CUDA 非法内存访问；本机改用上游提交
`8aa697953cf00d97bd84af61c330dadc42f99383` 编译安装。该源码构建还需要
CUDA Toolkit 和 C 编译器，运行已编译包时无需 Toolkit 或 PyTorch：

```powershell
# 在已配置 CUDA Toolkit 和 Visual Studio C 编译器的终端中执行。
$env:CUACD_GPU_ARCHS = '120'  # 本机 Blackwell；其他显卡应设置对应架构。
.\.venv\Scripts\python.exe -m pip install --force-reinstall --no-deps `
  "cuacd @ git+https://github.com/eliphatfs/cuacd.git@8aa697953cf00d97bd84af61c330dadc42f99383"
```

适配器在源坐标缩放后归一化到最长边为 2，输出还原为原坐标。
`threshold` 默认使用归一化单位；独立 mesh 的 `real_metric=true` 将米制阈值
换算后传入。CuACD 使用独立的预处理分辨率和搜索参数，不映射 CoACD 的
`mcts_*` / `resolution`。机械臂仍沿用强制预处理策略；独立 mesh 默认自动检查。
GPU 特有参数可在 `cuacd` 中覆盖：`device`、`pool_bytes`、`timeout_seconds`、
`preprocess_resolution`、`max_iters`、`width`、`width2`、`depth`、`quick_depth`、
`max_n_cutting`、`n_concave_edges`、`decompose_components`、`merge_hulls`。

每次实际分解在独立子进程运行，默认预留 2 GiB 显存，结束后释放；复杂资产可能
需要提高预算。超时、GPU 错误或原生崩溃会明确失败，不退回 CoACD，不发布部分缓存。
凸块合并、顶点预算和体积校验与 CoACD 共用。缓存包含后端、参数、包版本和
CuACD Python/原生扩展/内核文件哈希，避免同版本的不同源码构建混用结果。
CuACD 重跑结果可能不同，交付时应固定生成产物并验证凹槽、薄壁及接触几何。

当 CuACD 超出凸块预算时，可选 `budget_merge_strategy: "min_volume_growth"`，
逐步选择合并后新增凸包体积最小的一对；默认 `nearest_center` 保持旧结果不变。
可在 `link_overrides` 为单个关节设置此策略。它只降低局部凸包体积增长，不能保证
与 CoACD 的空间占据一致；仍须比较目标 link 的占据重合和任务碰撞结果。

运行 GPU 几何回归（只生成资产，不执行机器人运动）：

```powershell
$env:ROBOT_AGENT_CUACD_GPU_TESTS = '1'
.\.venv\Scripts\python.exe -B -m pytest tests/test_cuacd_collision.py -q
```

2026-11-30 本机 RTX 5060 Ti 实测上述修复版本：完整 UR3 机械臂首次生成
CoACD 106.10 s / CuACD 20.66 s（含逐 link 子进程启动，约 5.1 倍）；缓存命中
均约 0.018 s。结果分别为 55 / 53 个凸块，均满足每 link 8 块、每块 64 顶点
且为有效实体，可由 MuJoCo 导入；源 URDF 未改写。真实 GPU 圆环回归验证了
中心孔未被填满。但 UR3 各 link 的 CuACD 凸块体积之和约为 CoACD 的
1.07–1.90 倍，受不同分解、重网格和顶点预算外包盒影响；速度提升不代表
几何等价或窄缝通过率提高，因此仍作为可选后端，未替换默认碰撞几何。

同日扩展到 OLS 中 UR5、UR10、Piper、CR5 的机械臂资产。以最终派生碰撞网格
包围盒上 22³ 规则采样点的占据集合计算每个对应 link 的 IoU；这是粗略的体积
相似度，不是表面距离或路径安全证明。默认 8 凸块 / 64 顶点下，各机器人的
link IoU 中位数 / 最小值分别为：UR5 0.533 / 0.282、UR10 0.741 / 0.553、
Piper 0.731 / 0.484、CR5 0.796 / 0.522。默认 CuACD 并不普遍等价。
Piper 默认搜索在一个 link 上触发 CUDA 错误；降低搜索宽度和批量后完成该组
比较。该故障不会回退到 CoACD。

仅对低 IoU link 把 `max_vertices` 提高到 224 的 A/B 结果：UR10 forearm /
upper-arm IoU 为 0.558→0.611 / 0.577→0.625；Piper link2 / link3 为
0.483→0.742 / 0.528→0.779；CR5 Link3 / Link2 为 0.545→0.629 /
0.562→0.666。相应 link 顶点数可从 32–64 升至约 100–570；Piper 两个
link 超过 1000 顶点，碰撞查询成本会显著增加。UR5 wrist3 / wrist1 /
upper-arm 在 4 GiB 池、较小并行批量及 224 顶点下只从 0.295 / 0.462 /
0.532 提升到 0.351 / 0.520 / 0.557；将其凸块上限提高到 16 后又出现无效
几何并被拒绝。提高顶点预算可减轻部分外包盒误差，但不能让所有资产等价，
不应全局启用。

`min_volume_growth` 预算合并只在 CuACD 原始凸块数量超过 link 上限时生效；
CR5 的问题 link 本身只有 4 块，A/B 与默认结果相同。它不是绕过内部搜索差异
或顶点上限外包盒的通用修复。推荐继续以 CoACD 为兼容基准，只对经过几何与
任务回归验收的单独 link 配置 CuACD 及更高 `max_vertices`，并记录查询耗时。

### UR10 实际仿真对照

使用 `commands.004` 的 UR10「抓取 Apple 并放入 Basket」任务，分别以相同初始场景
运行 CoACD 基线和 CuACD 碰撞 URDF。CoACD 完成 7/7 条指令；CuACD 默认、
仅 forearm / upper-arm 提至 224 顶点、全部 link 提至 224 顶点三种配置，均在
第 5 条 `approach(Basket)` 执行后失去 Apple 抓持，未进入 `put`。三种配置前四条
指令均成功。运行时仍启用相同的 planning collision proxy，失败发生于 MuJoCo
执行后的持物状态校验。每个配置各运行一次；这是一次观察，不是统计性结论，
但足以说明当前 CuACD UR10 碰撞几何不能作为该任务的直接替换件。

隔离的任务副本、输入场景和输出位于
`.cache/cuacd-verification/ur10-sim-comparison/`；原始 request 和 scene 未修改。

规划时先使用球代理/包围盒批量粗筛，仅对重叠候选调用源凸几何距离精检，
覆盖机械臂自碰撞、环境及携带物体。沿用原来的允许碰撞对和安全距离；
同一刚体内部、直接相邻 link 的过滤不会因切换碰撞资产而取消。

固定基座统一豁免与所有环境物体的碰撞，无需场景配置或安装底座识别。
固定基座指 URDF 根节点及经 fixed 关节连接的 link，遇到活动关节即停止。
该规则包括桌面、普通障碍物和动态物体；基座与这些物体的穿透也不会报告，
MuJoCo 不产生对应接触响应。活动连杆、夹爪和携带物体与其他环境的碰撞仍检查。
相同规则应用于 FCL、规划代理的源几何策略和 MuJoCo 物理接触过滤。

## 1. 职责与边界

`collision` 为规划阶段提供统一的碰撞检测能力。它接收规范化场景、机器人模型和关节轨迹，返回统一的碰撞结果；不负责任务解析、运动规划、轨迹执行或仿真运行时控制。

碰撞检查只在规划和规划结果复核阶段使用。轨迹进入 `execution` 后，由执行后端推进物理状态，不再调用碰撞规划器。

边界规则：

1. 任务和场景由 `requests/<request>/` 管理，碰撞模块只接收场景文件或 `CollisionScene`。
2. OLS `data` 负责机器人、夹爪和物体资产；碰撞模块负责解析和使用，不复制资产目录。
3. 场景格式保持唯一。格式升级必须先提供版本迁移，再交给 `scene_loader.py`。
4. 后端差异只能存在于 `backends/`，不能泄漏到 `demo`、`execution` 或规划器。
5. 采样分辨率、安全距离、允许碰撞对和缓存容量通过配置传入，不散落在调用方。

## 2. 目录结构与职责

```text
collision/
├── api.py                     # 稳定公共接口与后端工厂
├── scene/                     # 场景和机器人模型
│   ├── scene_loader.py
│   ├── scene_model.py
│   └── robot_model.py
├── assets/                    # 资产解析和网格处理
│   ├── asset_resolver.py
│   └── mesh.py
├── common/                    # 后端共享校验和缓存
│   ├── validation.py
│   └── cache.py
└── backends/                  # 具体碰撞算法适配器
    ├── simplatform_fcl.py
    ├── mujoco.py
    └── bullet.py
```

## 3. 数据流

```text
scene.json / planned trajectory
        ↓
scene_loader.py → CollisionScene
        ↓
api.py → selected backend
        ↓
check(configuration) / check_path(trajectory)
        ↓
统一 CollisionResult
```

## 4. 对外接口

调用方应优先使用稳定接口：

```python
from collision import CollisionChecker, load_scene

scene = load_scene("requests/commands.001/ur3_table_empty.json")
checker = CollisionChecker.create("simplatform_fcl", scene=scene)
result = checker.check(joints)
```

- `load_scene(path)`：读取唯一格式的场景 JSON 并构造 `CollisionScene`。
- `CollisionChecker.create(name, scene=...)`：按名称创建后端检查器。
- `check(joints)`：检查单个关节构型。
- `check_path(trajectory)`：检查关节轨迹及采样参数。
- 返回值必须使用统一的碰撞结果结构，不能暴露后端内部对象。

### 各层职责

### `scene/`

- `scene_loader.py`：读取场景 JSON，检查版本、文件和 `objects`。
- `scene_model.py`：定义后端无关的 `CollisionScene`。
- `robot_model.py`：定义 URDF、关节、base link 和 tip link 元数据。

这里不执行碰撞检测，也不加载具体仿真器。

### `assets/`

- `asset_resolver.py`：从 OLS `data` 目录解析机器人和模型文件。
- `mesh.py`：校验 OBJ/STL 网格，执行凸分解和内容寻址缓存。

### `common/`

- `validation.py`：校验关节向量、采样参数和碰撞配置。
- `cache.py`：提供有界缓存基础类。

### `backends/`

- `simplatform_fcl.py`：当前主用的 SimPlatform FCL 后端。
- `mujoco.py`：MuJoCo 距离和接触检查后端。
- `bullet.py`：Bullet 适配器预留入口；未安装依赖时明确抛出 `NotImplementedError`。

新增后端只需增加 `backends/<name>.py` 并在 `api.py` 注册，不修改场景解析和规划代码。

## 5. 配置、输入与输出

安全距离、采样分辨率、允许碰撞对和缓存容量由调用方配置。缓存键和失效策略由具体后端实现，但不能改变统一接口语义。

离散采样可能漏掉采样点之间的短暂碰撞；需要更高可靠性时，应缩小采样间隔或使用后端的连续碰撞检测能力。

## 6. 验证与限制

当前实现以 SimPlatform FCL 为主，MuJoCo 和 Bullet 属于可替换后端。不同后端的网格预处理、凸分解和接触算法可能产生差异，因此跨后端只保证接口和坐标约定一致，不保证每个网格接触结果逐点相同。

## 7. 统一简化规划代理（sorting 场景试用）

`collision/proxy.py` 维护独立于视觉／物理网格的规划碰撞模型。
所有场景解析时默认启用；场景可通过 `planning_collision_proxy` 覆盖参数，
显式指定 `enabled: false` 可恢复原检查链路。默认值位于
`execution/resources/resolver.py` 的 `DEFAULT_SCENE_SETTINGS`，已有场景无需逐个修改。

```json
"planning_collision_proxy": {
  "enabled": true,
  "sphere_cell_size": 0.035,
  "container_names": ["Tray", "Basket"],
  "batch_size": 32
}
```

`GraspCollisionChecker` 绑定实时后端后启用代理。Direct、IK 候选的普通
`check/check_path`、cuRobo 导出和最终路径复核均读取它；不在每次规划后再强制
运行原精细 FCL。原检查器仍用于启动一致性检查、部分专用抓取探针和离线对照。
仿真接触／动力学几何保持不变。`--show-collision-geometry` 仍显示物理几何，不是代理。

代理规则：

- 仅合并同一实际 body、且对所有计划几何具有完全相同豁免／距离规则的碎片；
  source IDs 保留在 `source_geoms`，不按旧编号直接复制规则。
- 所有环境物体共用定向包围盒拟合。每个刚体在碰撞规则相同的源件内按空间分组，
  优先拆出能减少最多包络体积的部分。一次拆分至少节省父盒体积的 2%，每组上限 25 盒。
  `container_names` 为已知开口容器提供底部与四壁的初始分组，其他形状也会按几何收益细分。
  每个源凸件完整分配给一个盒子。盒体在物体局部坐标中拟合，随物体一起平移、旋转。
- 运行时按装配模型识别机械臂本体的所有连杆。每个源凸块独立生成外包球，边缘网格
  按凸包平面收紧。盒体在自身坐标系内覆盖，椭球和较粗的圆柱按曲面裁剪网格，
  胶囊和细圆柱沿轴布球，球体直接使用原半径。默认本体网格取全局网格尺寸和
  25 mm 中较小者。单个部件加密后超过 20000 个网格时，网格覆盖回退到全局尺寸，
  圆柱使用轴向覆盖。普通场景位姿更新复用已生成的连杆几何。
- 持物按各个源碰撞部件的局部坐标生成保守球覆盖。凸块使用裁剪后的边界网格，默认网格上限 25 mm。抓取时按实际球数分配容量，同一容量内更换持物或更新场景可以复用 planner。
- 机械臂通过 URDF 的 `<robot name>` 匹配 `proxies/arms/` 下的可选配置。
  `mesh_cell_sizes_m` 为指定部件进一步限制网格尺寸。缺少本体标识的旧快照
  仍按 `convex_mesh_links` 和部件名选择凸块。Nero 的 `convex_self_pairs` 对指定的腕部
  自碰撞对使用 CUDA 凸块投影判定，保留原净空阈值。只有找到足够的分离间距才通过，
  不新增豁免；其他几何对仍使用球代理。未知机型使用通用覆盖。修改配置后需重启进程。
  导出的 `planning_proxy.arm_model` 和 `planning_proxy.arm_profile` 分别记录识别和命中结果。
- Robotiq 的细小机构空隙不能直接用大盒填充。`proxies/robotiq_2f85.json` 保留了
  上一版已验证的 VOXEL 球拟合，并按形状／网格内容 SHA256 匹配。更换资产后不匹配
  会报错，需要重新制作和验证模板；不依赖本机 `.cache` 才能读取现有模板。
- 新增盒／球为外包络，但**保留的夹爪球拟合仍是近似**，不能声称完整覆盖精细网格。
  `sphere_cell_size` 是覆盖网格尺寸，不是允许误差；包络额外占据空间与请求间距分开。
  3 mm 请求阈值保持，不能据此承诺相对原网格恰好 3 mm。过窄通道可能被代理拒绝。
- CPU 路径检查先计算独立 MuJoCo FK，再按几何组包围球保守筛选，批量计算球—球、
  球—盒距离；GPU 直接使用同一批球心、半径和盒体，不重新拟合。
- 有限圆柱的轴向覆盖球会突出平端面。CPU 对圆柱—环境的代理碰撞候选，使用当前
  候选关节姿态下的原始 MuJoCo 凸几何距离复核，并应用源几何的冻结阈值／豁免规则。
  阈值比较容差为 1 nm，恰好达到安全距离视为通过。其他代理对仍沿用球／盒检查；
  cuRobo GPU 仍使用外包络，可能比 CPU 更保守。
- Direct 一次规划内共享场景快照，进入和退出时各做一次完整状态校验。路径缓存有界，
  场景、策略、夹爪构型、抓取／释放或代理设置变化即失效，校验期间状态漂移会拒绝结果。
- 代理的几何／碰撞对编译与逐帧状态分开缓存。仅 `qpos`、mocap 或场景同步序号变化时，
  重新计算当前机械臂、夹爪、持物、世界盒体及导出运动链变换，清空旧路径结果，
  不重复简化网格或冻结相同规则。最多保留四份模型／策略编译结果；临时豁免恢复时，
  只有完整模型、抓取、阈值及规则签名匹配才复用编译，碰撞结果仍按当前状态重新计算。
  新规则／新形状未命中缓存时仍完整构建。`planning_proxy_cache` 诊断记录本次 direct
  的 `builds`、`structure_hits`、`state_refreshes`，方便区分首次构建与状态刷新。
- 支撑／lift 规则保留。lift 开始时在代理上重新测量已有接触距离，之后不随运动重置，
  不把精细网格的初始间距直接当作代理间距。释放后持物恢复为世界障碍物。

`planning_proxy` 诊断记录代理来源、源／代理几何数量、球数、盒数和包络说明。
关闭场景中的 `enabled` 并重新加载，即恢复原检查链路。

离线模板导出工具：

```powershell
python collision/proxies/export_templates.py --snapshot raw_runtime.json --robot-yaml validated_robot.yml --output reviewed_templates.json
```

输出只供审核和验证后替换；工具不会执行运动。CPU 测试为
`python -B -m unittest planning.tests.test_collision_proxy -v`。

## 8. 可复现碰撞资产交付包

生产环境可以选择一个经过审核的、内容寻址的碰撞交付包。包由独立的生成环境产生，必须同时固定生成代码版本、依赖版本、生成参数、输入资产 SHA256 和审核状态。运行时只读取包内已经审核的 OBJ/URDF，不在本机重新做 CoACD/网格简化，也不会在包缺失资产时回退到 `.cache` 或现场生成。

设置：

```bash
export COLLISION_BUNDLE_ROOT=/绝对路径/collision_generation_delivery_20261122_v1
```

该目录应包含 `reference_bundle/bundle.json`、`reference_bundle/blobs/`、`reference/cache_evidence/` 和 `reference/local_fingerprint.json`。上线前先运行：

```bash
python tools/verify_collision_bundle.py "$COLLISION_BUNDLE_ROOT"
```

只有 `review_status=verified` 的包会被默认加载。交付包若仍标记为 `local_success_reference_unreviewed`，只能在隔离复现时显式使用：

```bash
export COLLISION_BUNDLE_ALLOW_UNREVIEWED=1
```

这个开关不会把候选包变成生产资产；审核完成后应移除该环境变量并重新运行校验。包的每个凸块和缓存证据都按 SHA256 校验，任何缺失或篡改都会 fail closed。

新资产的标准流程是：固定 Docker/依赖和生成器 commit，收集 OLS 源文件及哈希，生成 manifest 和凸分解结果，运行独立验证器，再由控制端审核几何、碰撞对和回归场景，最后把 `review_status` 改为 `verified`。不要直接覆盖已有 `.cache`。

### 抬升间隙更新与代理复用

抓取后的 `lift_up` 分别测量夹爪及负载到环境的原始凸件间隙和规划代理间隙。对起步时已低于该碰撞对阈值的情况，规划使用起始间隙作为临时下限。执行前按顺序检查轨迹采样点，每对的下限随已达到的间隙提高，达到正常阈值后即恢复该阈值。比较使用 1 微米数值容差。其他碰撞对继续使用原规则。

规划代理将已经捕获的源碰撞规则和代理测得的抬升间隙分开处理。仅 `PlanningProxy.lift_bounds` 变化时，复用几何、球体及配对索引，重新计算距离阈值并使路径结果缓存失效；不再次导出完整碰撞规则或加载/简化所有网格。退出抬升范围后从未修改的基础规则恢复阈值，新的有效阈值仍进入导出指纹。

真实源规则、几何、携带对象或相关结构变化仍使用原有完整签名触发必要的重建。模型与状态的前后校验继续保留。夹爪备用包围体复用已加载顶点，凸网格球覆盖按顶点内容及覆盖尺寸缓存；修改网格文件内容会失效，不复用旧形状。

撤退临时切换夹爪环境接触许可时，仍重新冻结当前碰撞规则，但只要源几何/装配签名一致且旧代理分组在新规则下保持等价，就复用已有几何代理。规则恢复也重新检查分组；如果规则变化要求拆分旧分组，则自动回退完整几何构建。路径结果缓存始终失效，更新后的配对关系和阈值用于 CPU 查询及导出，不能复用旧规则的判定结果。

配对规则生成使用 `_pair_topology` 缓存源几何所属刚体、焊接关系、相邻连杆和内部夹爪关系。目标、携带对象及撤退许可变化时，对缓存配对数组应用当前规则，避免重新运行几何对的双重 Python 循环。模型身份、几何列表/归属、焊接关系、排除关系等发生变化时重新生成；运动状态和碰撞查询结果不在此缓存内。
