"""Package recorded reference geometry and an independent generation handoff."""
from __future__ import annotations
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "tests/output/collision_generation_delivery_20261122_v1"

README = """远端 Agent 交付说明：可复现碰撞资产生成与 005 差异定位
============================================================

目标：让接收方独立生成、验证和管理新资产的碰撞几何，不再每个新场景索取 OBJ。
本包同时提供本地成功运行参考几何，作为现有问题的对照基准。
参考几何尚未作为经过完整安全审核的 canonical 模板发布。

本包不是完整应用，不包含原生 SimPlatform 构建、VLM 密钥或完整 Python 环境。
没有修改 OLS 原始资产、生产缓存、历史 output 或任何自碰撞豁免。
本次未在 Linux 实际构建容器、生成完整 005 资产或运行机械臂验收。

一、先验收交付包
1. 在独立目录解压，不直接解压覆盖现有仓库。
2. 执行 python tools/verify_delivery.py；所有文件 SHA256 必须通过。
3. 阅读 reference/local_fingerprint.json 和 reference_bundle/bundle.json。
4. reference/source_state.json 记录打包时提交、代码状态及依赖。
   报告反映当前文件状态；原始输出没有记录的历史环境不能事后补证。
5. 本地缓存存在相同凸块内容匹配多个 manifest/schema 的现象。
   所有缓存 manifest 都只是追溯证据，不应全部导入或按时间猜测实际缓存。
   reference_bundle 按编译场景实际引用内容取 OBJ，hash 相同的凸块去重。

二、先统一输入再做归因
将本包 inputs 中任务、场景与接收端逐项比较 SHA256。
发生差异时先做语义 diff；若采用本包作为对照输入，在独立请求目录中运行。
source_assets 提供本地对应的机器人、夹爪及物体资产镜像，不覆盖对方 OLS 原件。
generator_source 和 policy_source 提供本地代码快照用于比对，不能盲目覆盖接收端更新。
源 URDF / mesh / 代码 / 依赖 / 参数 / 规则未对齐前，不把结果归因于 0.30 mm 点位。

三、立即诊断 commands.005
1. 先保存失败 output、环境版本与原缓存证据，不重新运行覆盖原输出。
2. 把 tools/collision_fingerprint.py 放入接收端仓库 demo/tools 下。
   如果文件已存在，先比较，不直接覆盖已有修改。
3. 使用任务运行环境，从仓库根目录执行：
   python -B -m demo.tools.collision_fingerprint --commands requests/commands.005/commands.005.json --output tests/output/collision_fingerprint_remote.json
4. 在交付包目录运行（将远端报告路径替换为实际位置）：
   python tools/compare_collision_fingerprints.py reference/local_fingerprint.json /path/to/collision_fingerprint_remote.json --output comparison_remote.json
5. 优先比较 URDF、源网格、生成参数、原始凸块与规则，不只比较 AABB。
   对照 source_assets、reference_bundle 的实际文件，而非仅靠哈希推断形状。
6. 本包 runtime 输出中的 XML 含原机器绝对路径，只供历史证据，不直接当成可移植模型。
   bundle.json 和 robot_portable.urdf 使用包内相对引用。
   XML exclude 是物理模型规则，不能替代动态规划豁免或审核记录。

四、长期方案：统一 Linux 生成，所有端消费经过验证的资产
生成器与运行器分离。选定一个受控 Linux CPU 架构和容器镜像生成碰撞资产，
Windows/Linux 运行端只校验并加载已发布结果，不在运行时静默重新凸分解。
新场景只改变摆放或任务：复用相同资产模板，更新实例变换。
新网格、源 URDF、缩放、生成参数或生成器代码变化：生成新的候选版本。
安装关系和规则变化：重新验证装配及碰撞策略。
姿态、位姿等实例变换与资产级几何分开管理，scale 的应用位置必须明确。
模板可复用不等于所有新布局都能通过规划，需要检查初始碰撞及目标路径。

容器示例：
  docker build -t collision-generator:review-candidate -f generation/Dockerfile generation
  docker run --rm --network none --user "$(id -u):$(id -g)" -v "$PWD:/work:ro" -v "$PWD/generated:/artifacts" collision-generator:review-candidate --jobs /work/generation/jobs.example.json --asset-root /work/source_assets --generator-root /work/generator_source/collision/assets --output /artifacts/candidate_001
执行前先 mkdir generated；candidate_001 必须不存在。
生成器只用生产 mesh.py / robot_visual.py 快照，不加载完整应用或原生碰撞后端。
jobs.example.json 是机器人及独立网格的 API 使用示例，不是完整 005 场景编译清单。
不要直接把夹爪当机械臂执行 visual 替换；夹爪/机构 URDF 仍应沿现有场景编译路径处理。
完整场景的 mesh scale、URDF origin、夹爪安装必须由接收端集成任务统一处理并测试。

环境固定边界：
Dockerfile 使用固定 Python 次版本标签及顶层依赖版本，是候选基线，不是最终锁定镜像。
审核环境时需记录基础镜像 digest、最终 image ID、CPU 架构和完整 pip freeze。
保存 wheels 及其 SHA256，形成带 --require-hashes 的完整依赖锁后再正式发布。
固定 seed 不承诺跨 Windows/Linux 或不同 CPU 的 CoACD 输出逐字节相同。
要在选定的同一构建环境中做两次全新目录生成并比较凸块，验证确定性。
如果仍不确定，保留审核过的生成产物作为分发基准，不在运行端追求重新生成相同结果。

五、接收端需要实现的集成（本包没有假装已经完成）
现有 prepare_mesh / prepare_robot_visual_collisions 使用带路径身份和绝对引用的缓存，
直接复制本机 .cache 到另一端不能保证命中，更不能保证不会触发重生成。
因此需要在接收端新增显式的 collision bundle 加载模式：
1. 由配置指定 bundle ID 和目录，与原缓存根目录隔离。
2. 校验 manifest 中源资产、生成器、参数、依赖与每个凸块哈希。
3. 按稳定 asset ID / link / collision slot 绑定具体几何，不能只按 basename 猜测。
4. URDF 和所有几何引用限制在 bundle/source mirror 内，拒绝越界与缺失文件。
5. 加载预生成凸块时跳过二次凸分解；碰撞检查、距离阈值、真实自碰撞仍保留。
6. 明确坐标空间：机器人 visual-derived 凸块已包含 visual origin 和 mesh scale，
   这两项不能再应用；普通 prepare_mesh 凸块已包含作业 scale，但没有包含物体世界位姿。
   MJCF mesh 额外变换仍以原运行记录为准，不将各层 scale 盲目相乘两次。
7. 发布后的 bundle 只读；缺失、版本不符或哈希错误应显式失败，不静默回退生成。
8. 在运行输出记录实际加载 bundle ID、各文件 SHA、完整生效规划规则、采样参数。
   调试复现还应记录准确起点、目标、候选关节、随机种子与运行依赖。
9. 保持既有路径可回滚，新增模式需专门验证，不能以存在 OBJ 文件代替加载验证。

建议正式 bundle manifest 至少含：
schema_version、bundle_id、review_status、生成代码 SHA、镜像 digest、依赖锁哈希、
源 URDF/源 mesh SHA、decomposition options、asset_id、link_name、convex parts、
每个 OBJ SHA、坐标空间及已烘焙变换、源到碰撞映射、审核过的规则版本和验收记录。
bundle_id 应由去除机器绝对路径后的规范化身份及产物哈希计算，而非本地路径决定。
本包 bundle.json 是诊断参考映射，不宣称已实现上述正式发布格式。

六、审核与验收
A. 输入校验：两端代码、任务、场景、资产哈希一致或有明确审批过的差异。
B. 几何校验：凸块存在、可解析、有限坐标、正体积、映射完整、哈希一致。
   原始 SHA 不同可能只是 OBJ 排序/文本格式，进一步比对几何；AABB 相同不够。
C. 变换校验：单位、轴约定、visual origin、mesh scale、安装关系逐项验证。
D. 规则校验：base/upper_arm_link 是否应豁免必须依据已审核规则，禁止凭报错添加。
   物理 contact/exclude、焊接邻接与规划动态策略分别记录，确认两后端一致性。
E. 受控复测：固定相同初始关节和目标，对比直接路径与关键采样点的碰撞对和距离。
   本地首个成功目标和轨迹可从 reference/run_output/commands/results.jsonl 追踪。
F. 接着执行首个 approach，再完整运行 005；输出另存独立目录。
   检查每条命令 status/completion/抓持验证及物体末态，不能只看总 success。
   记录运行次数与失败，不凭一次成功声称所有碰撞规则或几何已验证。
G. 失败时停用候选 bundle，保留诊断；不得关闭自碰撞、降低安全距离或仅增加超时过关。

七、交付结果要求
请输出：逐项差异报告、根因证据、改动文件列表、正式生成/加载命令、
隔离缓存和输出路径、实际加载指纹、两次干净生成对比、approach 与完整任务验收结果。
若碰撞动态规则缺失、Linux 原生库不可用或尚未完成运行验收，应明确列出缺口。

已知参考结论：远端失败包首个 approach 耗尽 60s，VLM/目标解析/IK 有正常结果。
本地既有成功输出 15 条命令、1296 帧；这只是参考样本，不是新 Linux 流程验收。
首个目标约差 0.30mm；两端上臂凸块数量 3 对 6，需先对齐几何和规则再判断规划器。
"""

VERIFY = '''"""Verify packaged bytes without importing or executing application code."""
import hashlib,json
from pathlib import Path
root=Path(__file__).resolve().parents[1]
record=json.loads((root/'SHA256_MANIFEST.json').read_text(encoding='utf-8'))
errors=[]
for name,expected in record.items():
 p=(root/name).resolve()
 if not p.is_relative_to(root) or not p.is_file():
  errors.append(name+': missing or unsafe path')
 elif hashlib.sha256(p.read_bytes()).hexdigest()!=expected:
  errors.append(name+': hash mismatch')
if errors:
 raise SystemExit('\\n'.join(errors))
print('Verified',len(record),'files')
'''


def main():
    DEST.mkdir(parents=True, exist_ok=False)
    report = json.loads((ROOT / "tests/output/collision_fingerprint_local_20261122.json").read_text(encoding="utf-8"))
    def put(name, data):
        target = DEST / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    def copy(source, name):
        put(name, source.read_bytes())
    def doc(name, text):
        put(name, text.encode("utf-8"))
    doc("远端Agent请先阅读.txt", README)
    doc("tools/verify_delivery.py", VERIFY)
    for name in ("collision_fingerprint.py", "compare_collision_fingerprints.py", "generate_collision_assets.py"):
        copy(ROOT / "demo/tools" / name, "tools/" + name)
    copy(ROOT / "planning/tests/test_collision_fingerprint.py", "tests/test_collision_fingerprint.py")
    copy(ROOT / "planning/tests/test_collision_delivery.py", "tests/test_collision_delivery.py")
    copy(ROOT / "docs/碰撞指纹报告使用说明.txt", "docs/碰撞指纹报告使用说明.txt")
    copy(ROOT / "tests/output/collision_fingerprint_local_20261122.json", "reference/local_fingerprint.json")
    for file in ("commands.005.json", "ur5_table_sorting.json"):
        copy(ROOT / "requests/commands.005" / file, "inputs/commands.005/" + file)
    for name in ("global.json", "arm_posture.json"):
        copy(ROOT / "config" / name, "inputs/config/" + name)
    asset_mapping = {}
    for asset in report["source_assets"]:
        if "entrance" not in asset:
            raise ValueError("Incomplete source asset report")
        entrance = ROOT / asset["entrance"]["path"]
        if hashlib.sha256(entrance.read_bytes()).hexdigest() != asset["entrance"]["sha256"]:
            raise ValueError("Source asset changed after fingerprint")
        for source in entrance.parent.rglob("*"):
            if source.is_file():
                relative = source.relative_to(ROOT / "services/object_library_server/data").as_posix()
                name = "source_assets/" + relative
                copy(source, name)
                asset_mapping[str(source.resolve())] = name
    for key in report["code_sha256"]:
        source = ROOT / key
        if hashlib.sha256(source.read_bytes()).hexdigest() != report["code_sha256"][key]:
            raise ValueError("Generator/policy source changed after fingerprint")
        copy(source, ("generator_source/" if key.startswith("collision/assets/") else "policy_source/") + key)
    # Preserve raw matching manifests as provenance, not as portable live caches.
    for record in report["cache"]["matched_manifests"]:
        copy(ROOT / record["manifest"]["path"], "reference/cache_evidence/" + record["manifest"]["path"].removeprefix(".cache/collision/"))
        for item in record["files"]:
            source = Path(item["recorded_file"])
            if not source.is_absolute():
                source = (ROOT / record["manifest"]["path"]).parent / source
            if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != item["expected_sha256"]:
                raise ValueError("Cache evidence changed after fingerprint")
            relative = source.resolve().relative_to(ROOT / ".cache/collision").as_posix()
            copy(source, "reference/cache_evidence/" + relative)
    bundle = {"schema_version": 1, "review_status": "local_success_reference_unreviewed",
              "provenance": "compiled run output; not a runtime loader contract", "links": [],
              "physics_exemptions": report["runtime"]["collision_exemptions"],
              "planning_dynamic_exemptions": "not captured by historical output", "robot_urdf": "robot_portable.urdf"}
    blob_mapping = {}
    for link in report["runtime"]["links"]:
        entry = {**link, "convex_parts": []}
        for part in link["convex_parts"]:
            item = dict(part)
            if part.get("mesh"):
                source = ROOT / part["mesh"]["path"]
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                if digest != part["convex_part_sha256"]:
                    raise ValueError("Runtime geometry changed after fingerprint")
                filename = "blobs/" + digest + source.suffix.lower()
                copy(source, "reference_bundle/" + filename)
                blob_mapping[digest] = filename
                item["portable_file"] = filename
            entry["convex_parts"].append(item)
        bundle["links"].append(entry)
    robot = next(r for r in report["cache"]["matched_manifests"] if r["kind"] == "robot")
    robot_path = ROOT / robot["manifest"]["path"]
    tree = ET.parse(robot_path.parent / "robot.urdf")
    for node in tree.getroot().findall(".//mesh"):
        source = Path(node.get("filename"))
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest in blob_mapping:
            target = "reference_bundle/" + blob_mapping[digest]
        elif str(source.resolve()) in asset_mapping:
            target = asset_mapping[str(source.resolve())]
        else:
            target = "reference_bundle/blobs/" + digest + source.suffix.lower()
            copy(source, target)
        node.set("filename", os.path.relpath(DEST / target, DEST / "reference_bundle").replace("\\", "/"))
    put("reference_bundle/robot_portable.urdf", ET.tostring(tree.getroot(), encoding="utf-8", xml_declaration=True))
    doc("reference_bundle/bundle.json", json.dumps(bundle, ensure_ascii=False, indent=2))
    run = ROOT / "requests/commands.005/output"
    selected = [run / "summary.json", run / "commands/results.jsonl", run / "metrics/planning.jsonl",
                run / "snapshots/state.json", run / "snapshots/final_scene.json", run / "snapshots/blackboard.json"]
    selected.extend((run / "trajectories/planned").glob("*.json"))
    selected.extend((run / "runtime/mujoco").rglob("*"))
    for source in selected:
        if source.is_file():
            copy(source, "reference/run_output/" + source.relative_to(run).as_posix())
    doc("generation/requirements-generation.txt", "\n".join(p + "==" + importlib.metadata.version(p)
        for p in ("numpy", "scipy", "trimesh", "coacd", "fast-simplification")) + "\n")
    copy(ROOT / "demo/tools/generate_collision_assets.py", "generation/generate_collision_assets.py")
    doc("generation/Dockerfile", '''FROM python:3.10-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
WORKDIR /opt/collision-generator
COPY requirements-generation.txt .
RUN python -m pip install --no-cache-dir -r requirements-generation.txt
COPY generate_collision_assets.py .
ENTRYPOINT ["python", "/opt/collision-generator/generate_collision_assets.py"]
''')
    robot_asset = next(a for a in report["source_assets"] if a["object_name"] == "ur5")
    apple = next(a for a in report["source_assets"] if a["object_name"] == "Apple")
    def relative_source(record):
        return (ROOT / record["path"]).relative_to(ROOT / "services/object_library_server/data").as_posix()
    jobs = {"status": "example_jobs_not_complete_scene_recipe", "jobs": [
        {"id": "ur5_reference_options", "kind": "robot", "source": relative_source(robot_asset["entrance"]),
         "source_sha256": robot_asset["entrance"]["sha256"], "options": robot["identity"]["options"]},
        {"id": "apple_api_example", "kind": "mesh", "source": relative_source(apple["entrance"]),
         "source_sha256": apple["entrance"]["sha256"], "scale": [1, 1, 1], "options": {}}]}
    doc("generation/jobs.example.json", json.dumps(jobs, indent=2))
    state = {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, encoding="utf-8", errors="replace").strip(),
             "working_tree_status": subprocess.check_output(["git", "status", "--short"], cwd=ROOT, text=True, encoding="utf-8", errors="replace"),
             "dependency_versions": report["dependency_versions"], "linux_workflow_tested": False,
             "production_runtime_loader_implemented": False}
    doc("reference/source_state.json", json.dumps(state, ensure_ascii=False, indent=2))
    manifest = {p.relative_to(DEST).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(DEST.rglob("*")) if p.is_file()}
    doc("SHA256_MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    subprocess.run([__import__("sys").executable, str(DEST / "tools/verify_delivery.py")], check=True)
    archive = DEST.with_suffix(".zip")
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as z:
        for source in sorted(DEST.rglob("*")):
            if source.is_file():
                z.write(source, source.relative_to(DEST).as_posix())
    with ZipFile(archive) as z:
        if z.testzip() is not None:
            raise ValueError("ZIP integrity failure")
    print(archive)
    print("files", len(manifest) + 1, "zip_bytes", archive.stat().st_size)


if __name__ == "__main__":
    main()
