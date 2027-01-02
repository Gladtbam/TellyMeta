"""守住模块分层：依赖只能从上往下，数据库查询只写在仓储层。"""

import ast
import subprocess
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from random import SystemRandom

import pytest
from apscheduler.util import ref_to_obj

from core import randomness

ROOT = Path(__file__).resolve().parent.parent

# 由低到高；每一层只能导入同层或更低的层
LAYERS = (
    ("core",),
    ("models",),
    ("repositories",),
    ("clients",),
    ("services",),
    ("workers", "jobs"),
    ("bot", "routes"),
    ("bootstrap",),
    ("main",),
)
RANK = {package: rank for rank, layer in enumerate(LAYERS) for package in layer}

# 旧版本把任务以这个模块名存进了数据库，只能留在原处转发到 jobs
LEGACY_JOBS = "core.scheduler_jobs"

# 不属于业务查询：健康检查的 SELECT 1、数据库整理与备份文件的版本标记
RAW_SQL_ALLOWED = {
    "bootstrap.initialization",
    "routes.health",
    "services.backup_service",
}


# 可以直接使用标准库随机数的模块：随机源自身，以及需要固定种子的验证码图片与选项
RANDOM_ALLOWED = {
    "core.randomness",
    "services.captcha",
    "services.verification_service",
}


def _module_name(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _load_modules() -> dict[str, ast.Module]:
    paths = [ROOT / "main.py"]
    for package in RANK:
        paths += (ROOT / package).rglob("*.py")
    return {
        _module_name(path): ast.parse(path.read_text(encoding="utf-8"))
        for path in paths
    }


MODULES = _load_modules()


def _runtime_nodes(node: ast.AST):
    """遍历语法树，跳过只供类型检查使用的 ``if TYPE_CHECKING`` 分支。"""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
            for other in child.orelse:
                yield other
                yield from _runtime_nodes(other)
            continue
        yield child
        yield from _runtime_nodes(child)


def _imports(name: str) -> set[str]:
    """返回模块导入的项目内模块，包括写在函数里的导入。"""
    found: set[str] = set()
    for node in _runtime_nodes(MODULES[name]):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                is_package = (ROOT / Path(*name.split("."))).is_dir()
                parts = name.split(".")
                parent = parts[: len(parts) - node.level + is_package]
                base = ".".join([*parent, *filter(None, [node.module])])
            targets = [
                full if (full := f"{base}.{alias.name}") in MODULES else base
                for alias in node.names
            ]
        else:
            continue
        found.update(target for target in targets if target in MODULES)
    return found - {name}


IMPORTS = {name: _imports(name) for name in MODULES}


def test_scan_covers_the_program():
    """扫描范围出错时，其余检查会在什么都没看的情况下通过。"""
    assert len(MODULES) > 150
    assert "bootstrap.lifespan" in IMPORTS["main"]
    assert "services.watch_time.ledger" in IMPORTS["services.watch_time.playback"]
    assert "jobs.games" in IMPORTS["jobs"]


def test_every_package_has_a_layer():
    """新建的顶层目录要先决定放在哪一层。"""
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if tracked.returncode:
        pytest.skip("不在 Git 仓库中")
    packages = {line.split("/")[0] for line in tracked.stdout.split() if "/" in line}
    assert packages - {"alembic", "scripts", "tests", ".github"} <= RANK.keys()


def test_lower_layers_do_not_import_higher_ones():
    violations = [
        f"{name} → {target}"
        for name, targets in IMPORTS.items()
        for target in targets
        if name != LEGACY_JOBS and RANK[target.split(".")[0]] > RANK[name.split(".")[0]]
    ]
    assert not violations, "低层导入了高层：" + "、".join(sorted(violations))


def test_no_import_cycles():
    try:
        TopologicalSorter(IMPORTS).prepare()
    except CycleError as exc:
        pytest.fail("循环导入：" + " → ".join(exc.args[1]))


def test_ai_library_loads_only_when_translation_is_used():
    """OpenAI 库约占 20 MB 内存，没有开启 AI 翻译时不应加载。"""
    code = """
import sys
import main
from clients.ai_client import AIClientWarper

print("openai" in sys.modules)
AIClientWarper("http://ai.test/v1", "key", "model")
print("openai" in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout.split() == ["False", "True"], result.stderr


def test_nobody_uses_the_legacy_job_module():
    users = [name for name, targets in IMPORTS.items() if LEGACY_JOBS in targets]
    assert not users


def test_queries_live_in_repositories():
    """业务代码通过仓储读写数据库，同一条查询不会散落在多处。"""
    builders = {"select", "insert", "update", "delete", "text", "exists", "union"}
    offenders = {
        name
        for name, tree in MODULES.items()
        if RANK[name.split(".")[0]] > RANK["repositories"]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("sqlalchemy")
        and builders & {alias.name for alias in node.names}
    }
    assert offenders == RAW_SQL_ALLOWED


def _job_references() -> set[str]:
    return {
        node.value
        for tree in MODULES.values()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("jobs.")
        and ":" in node.value
    }


def test_scheduled_job_references_resolve():
    """以文本登记的任务写错名称时，要到执行那一刻才会失败。"""
    references = _job_references()
    assert len(references) >= 12
    for reference in references:
        assert callable(ref_to_obj(reference)), reference


@pytest.mark.parametrize(
    "reference",
    [
        "core.scheduler_jobs:run_account_expiry_ban",
        "core.scheduler_jobs:run_account_grace_delete",
        "core.scheduler_jobs:run_account_grace_delete_reminder",
        "core.scheduler_jobs:run_account_pre_expiry_check",
        "core.scheduler_jobs:run_account_traffic_reset",
        "core.scheduler_jobs:run_account_traffic_unsuspend",
        "core.scheduler_jobs:run_points_discount_end",
        "core.scheduler_jobs:run_points_discount_start",
        "core.scheduler_jobs:run_registration_close",
        "services.verification_service:kick_unverified_user",
        "services.verification_service:remove_welcome_message",
        "workers.translator_worker:translate_media_item",
    ],
)
def test_jobs_saved_by_older_versions_still_resolve(reference: str):
    """升级后找不到函数的任务会被调度器直接删除，账号就不会按时处理。"""
    assert callable(ref_to_obj(reference))


@pytest.mark.parametrize(
    ("package", "decorator"),
    [("bot", "TelethonClientWarper.handler"), ("jobs", "scheduled_job")],
)
def test_startup_registers_everything(package: str, decorator: str):
    """启动代码必须自己导入 Bot 与周期任务，不能依赖其他模块顺带加载。"""
    registering = {
        name
        for name, tree in MODULES.items()
        if name.startswith(f"{package}.")
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            ast.unparse(item).startswith(f"{decorator}(")
            for item in node.decorator_list
        )
    }
    assert len(registering) >= 3
    assert registering <= IMPORTS[package]
    assert package in IMPORTS["bootstrap.lifespan"]


def _code_lines(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """函数的行数，不含文档字符串。"""
    documentation = ast.get_docstring(function, clean=False)
    total = (function.end_lineno or 0) - function.lineno + 1
    return total - (documentation.count("\n") + 1 if documentation else 0)


@pytest.mark.parametrize(("package", "limit"), [("routes", 90), ("", 200)])
def test_functions_stay_readable(package: str, limit: int):
    """接口只解析请求并调用服务；其他过长的函数也应当拆开。"""
    too_long = {
        f"{name}.{node.name}": lines
        for name, tree in MODULES.items()
        if name.startswith(package)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (lines := _code_lines(node)) > limit
    }
    assert not too_long


def test_routes_leave_unexpected_errors_to_the_shared_handler():
    """接口不自行捕获所有异常，否则程序错误会以英文原文显示给用户。"""
    offenders = {
        name
        for name, tree in MODULES.items()
        if name.startswith("routes.")
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler)
        and (node.type is None or ast.unparse(node.type) == "Exception")
    }
    assert not offenders


def test_draws_use_the_secure_random_source():
    """标准库的随机数可以从以往的结果推算出来，不能用于签到、掉落和开奖。"""
    offenders = {
        name
        for name, tree in MODULES.items()
        if name not in RANDOM_ALLOWED
        for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and node.module == "random")
        or (
            isinstance(node, ast.Import)
            and any(alias.name == "random" for alias in node.names)
        )
    }
    assert not offenders
    for name in ("random", "randint", "choice", "choices", "sample", "shuffle"):
        assert isinstance(getattr(randomness, name).__self__, SystemRandom), name


def test_every_miniapp_router_is_registered():
    """没有在 routes.registry 登记的接口不会生效，也不会生成前端类型。"""
    routers = {
        name
        for name, tree in MODULES.items()
        if name.startswith("routes.") and "/api/" in ast.unparse(tree)
        for node in tree.body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "router"
    }
    assert len(routers) >= 10
    assert routers <= IMPORTS["routes.registry"]
