# 同一次苹果入篮任务的两种 Python 表示

本目录保留最初的苹果入篮示例。日常运行由仿真入口自动生成通用版本，使用方法见[任务输出说明](../../../requests/README.md#成功后生成的两份代码)。

场景取自 `requests/commands.005/ur5_table_sorting.json`，使用 UR5 和 Robotiq 2F85。苹果为 7，篮子为 12。原请求另有香蕉且目标 13 是托盘，本例只执行一次苹果入篮。以下命令从仓库根目录运行，使用项目现有仿真环境及本地物体库。

## 1. 原子操作版

```powershell
.\.venv\Scripts\python.exe -m demo.examples.apple_basket.atomic_actions --viewer
```

[atomic_actions.py](atomic_actions.py) 公开 8 个动作。执行器按顺序从 `paths.npz` 读取 6 段已规划的关节路点和时间戳，核对目标后驱动 MuJoCo，夹爪重新执行物理抓取和释放。这里没有读取 `execution.traj` 或直接修改苹果位置。去掉 `--viewer` 可以无窗口执行。

动作名、设备编号和目标单位沿用真机协议。关节角为弧度，TCP 为机器人基座系下的位置（米）和固定 XYZ 欧拉角（度）。抓取的 `open_width` 表示闭合目标。抓取力 20 N、保持力 25 N 和开口 85 mm 是示例仿真参数，不适用于现有 Piper。真机协议只传动作目标，不能保证复现本例搬运的绕障关节路径。

本版绑定原场景和配套轨迹，不能只改程序中的目标数字。改场景或目标后需要重新规划。

## 2. 技能链版

```powershell
.\.venv\Scripts\python.exe -m demo.examples.apple_basket.skill_chain --viewer
```

[skill_chain.py](skill_chain.py) 用 [skills.py](skills.py) 提供的示例构造函数生成有序技能树。执行前将树与仓库实际的 `expand_tasks` 逐项比对，再交给 `demo.run_demo.run` 做真实的感知、联合规划和仿真。需要已配置的视觉服务和仿真依赖。每次重新感知，实际落点可能变化。

控制台打印 `.cache/apple_basket/<运行编号>/`。其中 `skill_tree.json` 保存父子关系和兄弟顺序，`task.json` 保存任务请求。用叶节点 `command_id` 关联 `output/commands/results.jsonl` 的实际结果及轨迹。两次 approach 对应不同节点。当前树只支持已有 PickAndPlace 展开结构，尚未实现自动学习或图搜索。

## 3. 从新的成功记录重新生成

```powershell
.\.venv\Scripts\python.exe -m demo.examples.apple_basket.export ".cache/apple_basket/<运行编号>/output"
```

将路径替换为上一步的实际输出目录。该命令会重写本示例的两个 Python 文件和 `paths.npz`。导出器目前只接受此场景的单条苹果入篮 PickAndPlace 请求，未挂到全局仿真结束流程。

两个入口均检查苹果最终位置是否位于篮子中心附近的预期范围。该检查是本场景的近似验收条件，未做通用容器几何包含判定。
