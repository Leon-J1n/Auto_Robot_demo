"""Joint order of a single-arm runner's robot, tool, or passive model."""


def joint_names(driver):
    sequence = driver.get("joint_sequence", [])
    if isinstance(sequence, list):
        return sequence
    if not isinstance(sequence, dict):
        raise ValueError("RobotDriver joint_sequence must be an array or grouped object")
    groups = []
    for name, value in sequence.items():
        if name in ("arms", "grippers"):
            if not isinstance(value, dict) or set(value) - {"arm1"}:
                raise ValueError("Only arm1 is supported by the single-arm runner")
            value = value.get("arm1", [])
        if not isinstance(value, list) or not all(isinstance(j, str) for j in value):
            raise ValueError(f"Invalid RobotDriver joint group {name}")
        if value:
            groups.append(value)
    if len(groups) > 1:
        raise ValueError("Multiple active joint groups require a multi-group runner")
    return groups[0] if groups else []
