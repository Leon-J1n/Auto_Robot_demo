# From RobotAgent_Server (1).zip, with package-relative imports.
"""开发者通知与输出的外层契约；四类设备业务JSON保持原格式。"""
import re
from .protocol import validate_device_config, validate_observation, validate_plan, validate_result


ROLES = ("task_agent", "atomic_action")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def keys(value, expected, name):
    require(isinstance(value, dict) and set(value) == set(expected), name + "字段不符")


def validate_reference(value):
    require(isinstance(value.get("task_key"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}/[0-9a-f]{32}", value["task_key"]), "task_key无效")
    require(isinstance(value.get("event_id"), str) and re.fullmatch(r"[0-9a-f]{32}", value["event_id"]), "event_id无效")


def validate_event(event, role):
    keys(event, ("message_type", "event_id", "task_key", "recipient", "event_type",
                 "observation_revision", "result_revision", "can_publish_plan", "next_plan_revision", "data"), "通知")
    validate_reference(event)
    require(event["message_type"] == "developer_event" and event["recipient"] == role and role in ROLES, "通知接收方不符")
    require(event["event_type"] in ("task_started", "observation_updated", "execution_reported"), "通知类型无效")
    require(type(event["observation_revision"]) is int and event["observation_revision"] > 0, "观测编号无效")
    require(type(event["result_revision"]) is int and event["result_revision"] >= 0, "结果编号无效")
    require(type(event["can_publish_plan"]) is bool, "发布状态无效")
    if event["can_publish_plan"]:
        require(type(event["next_plan_revision"]) is int and event["next_plan_revision"] == event["result_revision"] + 1, "下一计划编号无效")
    else:
        require(event["next_plan_revision"] is None, "下一计划编号须为空")
    data = event["data"]
    if role == "task_agent":
        keys(data, ("task_description", "images"), "Agent输入")
        require(event["event_type"] == "task_started" and event["observation_revision"] == 1, "Agent只接收首轮")
        require(isinstance(data["task_description"], str) and bool(data["task_description"].strip()), "任务文字不能为空")
        require(isinstance(data["images"], list) and bool(data["images"]), "图片不能为空")
        # 复用观测图片字段规则，不添加设备状态到Agent输入。
        for image in data["images"]:
            keys(image, ("id", "name", "rgb", "depth"), "图片")
            require(type(image["id"]) is int and image["id"] > 0 and isinstance(image["name"], str), "相机编号无效")
            for channel in ("rgb", "depth"):
                if channel == "depth" and image[channel] is None:
                    continue
                keys(image[channel], ("data_base64",), channel)
                require(isinstance(image[channel]["data_base64"], str) and bool(image[channel]["data_base64"]), "图片内容为空")
    else:
        keys(data, ("device_config", "observation", "result"), "原子操作输入")
        validate_device_config(data["device_config"])
        validate_observation(data["observation"], data["device_config"])
        require(data["observation"]["revision"] == event["observation_revision"], "观测编号不一致")
        if data["result"] is None:
            require(event["result_revision"] == 0, "结果编号不一致")
        else:
            validate_result(data["result"])
            require(data["result"]["revision"] == event["result_revision"], "结果编号不一致")


def validate_output(output):
    require(isinstance(output, dict), "输出必须为对象")
    kind = output.get("output_type")
    extra = {"plan"} if kind == "plan" else {"error"} if kind == "failed" else set()
    keys(output, {"event_id", "task_key", "output_type"} | extra, "输出")
    validate_reference(output)
    require(kind in ("plan", "task_completed", "failed"), "输出类型无效")
    if kind == "plan":
        validate_plan(output["plan"])
        require(len(output["plan"]["steps"]) <= 100, "一份计划最多100步")
    if kind == "failed":
        keys(output["error"], ("code", "message"), "失败信息")
        require(isinstance(output["error"]["code"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", output["error"]["code"]), "错误代码无效")
        require(isinstance(output["error"]["message"], str) and 0 < len(output["error"]["message"]) <= 1000, "错误说明须为1至1000个字符")
