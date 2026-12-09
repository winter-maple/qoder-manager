"""npm-free 守卫：Dockerfile 必须 COPY 到所有被 import 的 qoder_* 模块（#142 回归）。"""
import ast
import glob
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["Dockerfile", "qoder_proxy.py"])

_docker = io.open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()


def _collect_qoder_imports(root_dir):
    """AST 扫描全部 qoder_*.py 的顶层与延迟 import / from ... import。"""
    mods = set()
    for path in sorted(glob.glob(os.path.join(root_dir, "qoder_*.py"))):
        tree = ast.parse(io.open(path, encoding="utf-8").read(), filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name.split(".")[0]
                    if name.startswith("qoder_"):
                        mods.add(name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                name = node.module.split(".")[0]
                if name.startswith("qoder_"):
                    mods.add(name)
    return sorted(mods)


print("[docker] 镜像里的模块必须与应用导入一致（含 from qoder_* 与延迟导入）")
_mods = _collect_qoder_imports(ROOT)
check("至少导入 10 个模块", len(_mods) >= 10, len(_mods))
_missing = [m for m in _mods if (m + ".py") not in _docker]
check("Dockerfile 覆盖所有被 import 的 qoder_* 模块", _missing == [], _missing)

print("[docker] 新增模块（#142 的教训）")
check("qoder_keepalive.py 在 COPY 列表里", "qoder_keepalive.py" in _docker)
_dpub = io.open(
    os.path.join(ROOT, ".github", "workflows", "docker-publish.yml"),
    encoding="utf-8").read()
check("smoke 检查用的是「AST 推导全部 import」，不需要手维护清单",
      "ast.parse" in _dpub and "ast.ImportFrom" in _dpub)

print("[docker] COPY 列表里的每个文件都存在")
_files = []
for blk in re.findall(r"^COPY (.*?)(?=\n\w|\n\n|\Z)", _docker, re.S | re.M):
    # 去掉行尾注释，避免把中文说明当成文件名
    blk = re.sub(r"#.*", "", blk)
    for tok in blk.replace("\\", " ").split():
        if tok.startswith("--"):
            continue
        if (tok.endswith((".py", ".json", ".html", ".md")) or tok == "LICENSE") \
                and not tok.startswith("/") \
                and tok not in ("不在镜像内，", "不在镜像内"):
            _files.append(tok)
_miss_files = [f for f in _files if not os.path.exists(os.path.join(ROOT, f))]
check("COPY 引用的文件都存在", _miss_files == [], _miss_files)

finish()
