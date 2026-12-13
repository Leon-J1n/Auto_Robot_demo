# From RobotAgent_Server (1).zip, with package-relative imports.
"""四类JSON的固定格式约定；只检查数据结构和对应关系，不判断现场可达性。"""
import math


__all__ = ["validate_device_config", "validate_observation", "validate_plan", "validate_result"]


ACTION_ARGS = {
    "move_joint": frozenset({"robot_id"}),
    "move_linear": frozenset({"robot_id", "pose"}),
    "move_circular": frozenset({"robot_id", "pose", "arc_center", "arc_axis"}),
    "grasp": frozenset({"gripper_id"}),
    "release": frozenset({"gripper_id"}),
    "rotate": frozenset({"robot_id", "joint_name", "angle_deg"}),
    "observe": frozenset(),
}
_OPTIONAL_ARGS = frozenset({"speed_scale", "timeout_s"})
_EMPTY_ARGS = frozenset()
_CATEGORIES = ("robot", "gripper", "camera")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _keys(value, expected, name: str) -> None:
    _require(isinstance(value, dict) and value.keys() == set(expected), f"{name}字段缺失或包含未约定字段")


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def _is_number(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _vector(value, size: int, name: str) -> None:
    _require(isinstance(value, list) and len(value) == size
             and all(_is_number(number) for number in value), f"{name}需要{size}个有限数值")


def _matrix(value, size: int, name: str) -> None:
    _require(isinstance(value, list) and len(value) == size, f"{name}需要{size}×{size}矩阵")
    for row in value:
        _vector(row, size, name)
    if size == 4:
        _require(value[-1] == [0, 0, 0, 1], f"{name}最后一行须为[0,0,0,1]")


def _message(value, message_type: str, fields) -> None:
    _keys(value, fields, message_type)
    _require(value["message_type"] == message_type, f"message_type须为{message_type}")
    if "revision" in fields:
        _require(_positive_int(value["revision"]), "revision须为从1开始的整数")


def _devices(group, name: str) -> list[dict]:
    _keys(group, ("count", "items"), name)
    _require(_positive_int(group["count"]) and isinstance(group["items"], list)
             and group["count"] == len(group["items"]), f"{name}.count须等于非空items的数量")
    ids, names = set(), set()
    for item in group["items"]:
        _require(isinstance(item, dict) and _positive_int(item.get("id"))
                 and isinstance(item.get("name"), str) and bool(item["name"].strip()),
                 f"{name}每台设备须有正整数id和非空name")
        _require(item["id"] not in ids and item["name"] not in names, f"{name}设备id或name重复")
        ids.add(item["id"])
        names.add(item["name"])
    return group["items"]


def _image_format(value, *, depth: bool = False) -> None:
    fields = {"mime_type", "width_px", "height_px"}
    if depth:
        fields |= {"pixel_type", "depth_scale_m", "aligned_to_rgb"}
    _keys(value, fields, "depth" if depth else "rgb")
    _require(_positive_int(value["width_px"]) and _positive_int(value["height_px"]), "图片宽高须为正整数")
    if depth:
        _require(value["mime_type"] == "image/png" and value["pixel_type"] == "uint16"
                 and value["aligned_to_rgb"] is True, "深度图须为PNG、uint16且已对齐RGB")
        _require(_is_number(value["depth_scale_m"]) and value["depth_scale_m"] > 0,
                 "depth_scale_m须为有限正数")
    else:
        _require(value["mime_type"] in ("image/jpeg", "image/png"), "RGB须为JPEG或PNG")


def validate_device_config(config: dict) -> None:
    """初始化时检查一次设备说明、矩阵形状、图像格式与设备关联。"""
    _message(config, "device_config", ("message_type", *_CATEGORIES))
    robots = _devices(config["robot"], "robot")
    _require(len(robots) in (1, 2), "本版支持单臂或双臂")
    robot_ids = set(range(1, len(robots) + 1))
    expected_names = ["single_arm"] if len(robots) == 1 else ["right_arm", "left_arm"]
    for index, item in enumerate(robots, 1):
        fields = {"id", "name", "dof", "joint_limits_rad"}
        if len(robots) == 2 and index == 2:
            fields.add("base_to_right_base")
        _keys(item, fields, "robot设备")
        _require(item["id"] == index and item["name"] == expected_names[index - 1], "机械臂编号、名称或顺序不符合配置约定")
        _require(_positive_int(item["dof"]), "dof须为正整数")
        limits = item["joint_limits_rad"]
        _require(isinstance(limits,list) and len(limits)==item["dof"], "关节范围数量须与dof一致")
        for pair in limits:
            _vector(pair,2,"joint_limits_rad")
            _require(pair[0]<pair[1], "关节下限须小于上限")
        if "base_to_right_base" in item:
            _matrix(item["base_to_right_base"], 4, "base_to_right_base")

    grippers = _devices(config["gripper"], "gripper")
    _require(len(grippers) == len(robots), "每台机械臂对应一个夹爪")
    parents = []
    for index, item in enumerate(grippers, 1):
        _keys(item, ("id", "name", "parent_arm_id", "tcp_to_flange", "max_width_m"), "gripper设备")
        _require(item["id"] == index and item["name"] == f"gripper_{index}", "夹爪编号或名称不符合约定")
        _require(type(item["parent_arm_id"]) is int and item["parent_arm_id"] in robot_ids, "夹爪父机械臂不存在")
        _require(_is_number(item["max_width_m"]) and item["max_width_m"]>0, "最大开口须为正数")
        parents.append(item["parent_arm_id"])
        _matrix(item["tcp_to_flange"], 4, "tcp_to_flange")
    _require(set(parents) == robot_ids, "每台机械臂须分别对应一个夹爪")

    for index, item in enumerate(_devices(config["camera"], "camera"), 1):
        extrinsic_name = ("camera_to_robot_base_extrinsic_matrix" if item.get("parent_arm_id") is None
                          else "camera_to_end_extrinsic_matrix")
        _keys(item, ("id", "name", "parent_arm_id", extrinsic_name, "intrinsic_matrix", "rgb", "depth"), "camera设备")
        _require(item["id"] == index and item["name"] == f"camera_{index}", "相机编号或名称不符合约定")
        parent = item["parent_arm_id"]
        _require(parent is None or (type(parent) is int and parent in robot_ids), "相机父机械臂不存在")
        _matrix(item[extrinsic_name], 4, extrinsic_name)
        _matrix(item["intrinsic_matrix"], 3, "intrinsic_matrix")
        _image_format(item["rgb"])
        if item["depth"] is not None:
            _image_format(item["depth"], depth=True)
            _require(all(item["depth"][key] == item["rgb"][key] for key in ("width_px", "height_px")), "对齐深度须与RGB尺寸一致")


def validate_observation(observation: dict, config: dict | None = None) -> None:
    """检查每轮观测结构与配置对应；不重复解码大图片或验证标定精度。"""
    _message(observation, "observation", ("message_type", "revision", "task_description", *_CATEGORIES))
    _require(isinstance(observation["task_description"], str) and bool(observation["task_description"].strip()), "任务文字须为非空字符串")
    for category in _CATEGORIES:
        items = _devices(observation[category], category)
        configured = None if config is None else {item["id"]: item for item in config[category]["items"]}
        if configured is not None:
            _require({item["id"] for item in items} == configured.keys(), f"{category}观测设备须与配置一致")
        for item in items:
            reference = None if configured is None else configured[item["id"]]
            if reference is not None:
                _require(item["name"] == reference["name"], "观测设备名称与配置不一致")
            if category == "robot":
                _keys(item, ("id", "name", "dof", "joint_positions_rad", "tcp_pose"), "robot观测")
                _require(_positive_int(item["dof"]), "dof须为正整数")
                if reference is not None:
                    _require(item["dof"] == reference["dof"], "观测dof与配置不一致")
                _vector(item["joint_positions_rad"], item["dof"], "joint_positions_rad")
                _keys(item["tcp_pose"], ("position_m", "quaternion_xyzw"), "tcp_pose")
                _vector(item["tcp_pose"]["position_m"], 3, "position_m")
                quaternion = item["tcp_pose"]["quaternion_xyzw"]
                _vector(quaternion, 4, "quaternion_xyzw")
                _require(math.isclose(math.hypot(*quaternion), 1.0, abs_tol=1e-3), "姿态四元数须归一化")
            elif category == "gripper":
                _keys(item, ("id", "name", "parent_arm_id", "width_m"), "gripper观测")
                _require(_positive_int(item["parent_arm_id"]) and _is_number(item["width_m"])
                         and item["width_m"] >= 0, "夹爪父编号或开口格式不正确")
                if reference is not None:
                    _require(item["parent_arm_id"] == reference["parent_arm_id"], "夹爪父编号与配置不一致")
            else:
                _keys(item, ("id", "name", "rgb", "depth"), "camera观测")
                for channel in ("rgb", "depth"):
                    image = item[channel]
                    if channel == "depth":
                        if reference is not None:
                            _require((image is None) == (reference["depth"] is None), "深度图有无须与配置一致")
                        if image is None:
                            continue
                    _keys(image, ("data_base64",), channel)
                    _require(isinstance(image["data_base64"], str) and bool(image["data_base64"]), "图片data_base64须为非空字符串")


def validate_plan(plan: dict, config: dict | None = None) -> None:
    """Piper实机版动作契约；网络HTTP约定不变，动作名称/参数已更新。"""
    _message(plan, "plan", ("message_type", "revision", "steps"))
    _require(isinstance(plan["steps"],list) and bool(plan["steps"]), "计划不能为空")
    for index,step in enumerate(plan["steps"]):
        _keys(step,("atomic_action","args"),"step")
        action,args = step["atomic_action"],step["args"]
        _require(isinstance(action,str) and action in ACTION_ARGS,"不支持的原子操作")
        optional = {"speed_scale","timeout_s"}
        if action.startswith("move_"):
            optional |= {"keep_end_effector_orientation"}
        if action=="move_joint": optional |= {"joints","pose"}
        if action=="grasp": optional = {"grasp_force","open_width","timeout_s"}
        if action=="release": optional = {"open_width","timeout_s"}
        if action=="observe": optional = set()
        _require(isinstance(args,dict) and ACTION_ARGS[action]<=args.keys()
                 and args.keys()<=ACTION_ARGS[action]|optional,"原子操作参数不符")
        if action=="observe":
            _require(index==len(plan["steps"])-1,"observe只能在最后")
            continue
        category = "gripper" if action in {"grasp","release"} else "robot"
        key = category+"_id"
        _require(_positive_int(args[key]),"设备ID须为正整数")
        if config is not None:
            _require(args[key] in {d["id"] for d in config[category]["items"]},"设备未配置")
        if action=="move_joint":
            _require(("joints" in args) != ("pose" in args),"joints和pose须二选一")
        for field in ("pose","joints","arc_center","arc_axis"):
            if field in args: _vector(args[field],3 if field.startswith("arc_") else 6,field)
        if "keep_end_effector_orientation" in args:
            _require(type(args["keep_end_effector_orientation"]) is bool,"保持朝向标记须为bool")
        if "speed_scale" in args:
            _require(_is_number(args["speed_scale"]) and 0<args["speed_scale"]<=1,"速度范围(0,1]")
        for field in ("timeout_s","grasp_force"):
            if field in args: _require(_is_number(args[field]) and args[field]>0,field+"须为正数")
        if "open_width" in args:
            _require(_is_number(args["open_width"]) and args["open_width"]>=0,"开口须为非负米数")
        if action=="rotate":
            _require(args["joint_name"] in tuple(f"joint_{i}" for i in range(1,7)),"关节名称不符")
            _require(_is_number(args["angle_deg"]),"旋转角度须为有限数")


def validate_result(result: dict, plan: dict | None = None) -> None:
    """核对反馈结构、成功/失败前缀，以及它是否对应收到的计划。"""
    _message(result, "result", ("message_type", "revision", "status", "steps"))
    _require(result["status"] in ("success", "failed"), "result.status须为success或failed")
    _require(isinstance(result["steps"], list) and bool(result["steps"]), "result.steps须为非空执行记录")
    for step in result["steps"]:
        _keys(step, ("atomic_action", "status", "data"), "result步骤")
        _require(isinstance(step["atomic_action"], str) and step["atomic_action"] in ACTION_ARGS, "结果包含未知原子操作")
        _require(step["status"] in ("success", "failed") and step["data"] is None, "结果步骤须有明确状态且data为null")
    statuses = [step["status"] for step in result["steps"]]
    expected = ["success"] * len(statuses)
    if result["status"] == "failed":
        expected[-1] = "failed"
    _require(statuses == expected, "失败后不能继续记录后续步骤，顶层状态须与步骤一致")
    if plan is not None:
        _require(result["revision"] == plan["revision"], "result.revision须对应当前plan")
        count = len(result["steps"])
        _require(count <= len(plan["steps"]), "结果步骤不能超过计划")
        _require(all(step["atomic_action"] == plan["steps"][index]["atomic_action"]
                     for index, step in enumerate(result["steps"])), "反馈须按原计划顺序和名称逐项对应")
        if result["status"] == "success":
            _require(count == len(plan["steps"]), "成功反馈须包含计划全部步骤")
