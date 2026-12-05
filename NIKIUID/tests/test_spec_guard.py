"""规范守卫:把贡献文档里可机械验证的规则变成测试。

事实源是代码,文档只是复述;这里保证复述不漂移、低级事故不复发。
每条守卫对应 CONTRIBUTING.md 里曾出现过的真实事故。
"""

import re
import ast
from pathlib import Path

from gsuid_core.sv import SL

PLUGIN_ROOT = Path(__file__).resolve().parents[1]  # .../plugins/NIKIUID/NIKIUID
README_PATH = PLUGIN_ROOT.parent / "README.md"

# 触发器注册所在的模块(与 test_deep_audit 的清单保持一致,新增命令模块时两处都要加)
_TRIGGER_MODULES = (
    "niki_blessing",
    "niki_card",
    "niki_calendar",
    "niki_explore",
    "niki_gacha_page.page_router",
    "niki_help",
    "niki_login",
    "niki_pool",
    "niki_refresh",
    "niki_resources",
    "niki_stamina",
    "niki_status",
)


def _plugin_py_files() -> list[Path]:
    return [p for p in PLUGIN_ROOT.rglob("*.py") if "__pycache__" not in p.parts]


# ---------------------------------------------------------------------------
# README ↔ 注册命令:文档复述命令表,漂移时这里先红
# ---------------------------------------------------------------------------

_ALIAS_TOKEN_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9]*$")


def _registered_niki_keywords() -> set[str]:
    import importlib

    for mod in _TRIGGER_MODULES:
        importlib.import_module(f"gsuid_core.plugins.NIKIUID.NIKIUID.{mod}")

    keywords: set[str] = set()
    for sv_name, sv in SL.lst.items():
        if not sv_name.startswith("niki"):
            continue
        for by_type in sv.TL.values():
            for trig in by_type.values():
                keywords.add(str(trig.keyword))
    return keywords


def _readme_command_aliases() -> list[str]:
    """从 README 命令表(表头首列为「命令」)除说明列外的各列提取别名 token。"""
    tokens: list[str] = []
    in_command_table = False
    for line in README_PATH.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            in_command_table = False
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(set(c) <= {"-", ":"} for c in cells):  # 分隔行
            continue
        if not in_command_table:
            if cells and cells[0] == "命令":
                in_command_table = True
            continue
        for cell in cells[:-1]:  # 末列是说明,不提取
            for span in re.findall(r"`([^`]*)`", cell):
                pieces = re.split(r"[\s/,]+", span.strip())
                if "/" not in cell and len(pieces) > 1:
                    # 「命令 参数」形态的用法模板(如 `登录 账号,密码`),只取命令本体
                    pieces = pieces[:1]
                for piece in pieces:
                    if piece and not piece.isdigit() and _ALIAS_TOKEN_RE.match(piece):
                        tokens.append(piece)
    return tokens


def test_readme_command_aliases_are_resolvable():
    from gsuid_core.plugins.NIKIUID.NIKIUID.utils.parser import parse_prefixed_command

    tokens = _readme_command_aliases()
    assert len(tokens) >= 25, f"README 命令表解析异常,只取到 {tokens!r}"

    keywords = _registered_niki_keywords()
    regex_patterns = [k for k in keywords if k.startswith("^") or "(" in k]
    unresolvable = []
    for token in tokens:
        if token in keywords:
            continue
        # 抽卡详情/抽卡页面 这类「基础命令+子词」走前缀解析而非独立触发词
        if any(parse_prefixed_command(p + token) is not None for p in ("niki", "nk")):
            continue
        # on_regex 注册的触发词(祝福闪光)keyword 存的是 pattern 本体
        if any(_safe_fullmatch(pat, token) for pat in regex_patterns):
            continue
        unresolvable.append(token)
    assert not unresolvable, f"README 声称支持但无法解析出的命令别名: {unresolvable}"


def _safe_fullmatch(pattern: str, token: str) -> bool:
    try:
        return re.fullmatch(pattern, token) is not None
    except re.error:
        return False


# ---------------------------------------------------------------------------
# README 配置表 ↔ config_default.py:默认值漂移守卫(TTL 曾 180 vs 实际 600)
# ---------------------------------------------------------------------------


def _readme_config_rows() -> dict[str, str]:
    rows: dict[str, str] = {}
    in_section = False
    for line in README_PATH.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            in_section = line.strip().startswith("## 配置项")
            continue
        if not in_section or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or cells[0] in ("配置项", "") or set(cells[0]) <= {"-", ":"}:
            continue
        key = cells[0].strip("`")
        rows[key] = cells[1].strip("`")
    return rows


def test_readme_config_table_matches_config_default():
    from gsuid_core.plugins.NIKIUID.NIKIUID.niki_config.config_default import CONFIG_DEFAULT

    rows = _readme_config_rows()
    assert set(rows) == set(CONFIG_DEFAULT), (
        f"README 配置表与代码不一致: 文档多出 {sorted(set(rows) - set(CONFIG_DEFAULT))}, "
        f"文档缺失 {sorted(set(CONFIG_DEFAULT) - set(rows))}"
    )

    mismatches = {}
    for key, gsc in CONFIG_DEFAULT.items():
        default = gsc.data
        cell = rows[key]
        if default == "":
            ok = cell in ("", '""', "``")
        else:
            ok = cell == str(default)
        if not ok:
            mismatches[key] = {"doc": cell, "code": str(default)}
    assert not mismatches, f"README 配置默认值漂移: {mismatches}"


# ---------------------------------------------------------------------------
# 单一 Jinja Environment(RESOURCE_PATH.py 之外的模板环境会绕过统一的字体/加载器)
# ---------------------------------------------------------------------------


def test_single_jinja_environment():
    offenders: list[str] = []
    for py in _plugin_py_files():
        rel = py.relative_to(PLUGIN_ROOT).as_posix()
        if rel == "utils/resource/RESOURCE_PATH.py":
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Environment":
                offenders.append(rel)
    assert not offenders, f"禁止在 RESOURCE_PATH.py 之外新建 Jinja Environment: {sorted(set(offenders))}"


# ---------------------------------------------------------------------------
# 触发器装饰器参数禁止写死 niki/nk 前缀(前缀只能来自 niki_prefix() 动态拼接)
# ---------------------------------------------------------------------------

_DECORATOR_ATTRS = {"on_command", "on_fullmatch", "on_regex", "on_prefix", "on_suffix", "on_keyword"}


def _string_consts(node: ast.AST) -> list[str]:
    found: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            found.append(child.value)
    return found


def test_no_module_style_datetime_import():
    """`import datetime` 会炸 AttributeError(datetime.datetime.now);统一 from-import。"""
    offenders: list[str] = []
    for py in _plugin_py_files():
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                alias.name == "datetime" or alias.name.startswith("datetime.") for alias in node.names
            ):
                offenders.append(py.relative_to(PLUGIN_ROOT).as_posix())
    assert not offenders, f"禁用 import datetime(用 from datetime import ...): {offenders}"


def test_no_hardcoded_prefix_in_trigger_args():
    offenders: list[tuple[str, str]] = []
    for py in _plugin_py_files():
        rel = py.relative_to(PLUGIN_ROOT).as_posix()
        if rel.startswith("tests/"):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr not in _DECORATOR_ATTRS:
                    continue
                # 只看位置参数(触发词元组);to_ai 等 kwargs 是给 AI 的文案,允许提及
                for arg in dec.args:
                    for value in _string_consts(arg):
                        low = value.lower()
                        if "niki" in low or low.startswith("nk"):
                            offenders.append((rel, value))
    assert not offenders, f"触发词里写死了 niki/nk 前缀(应使用 niki_prefix()): {offenders}"


# ---------------------------------------------------------------------------
# logger f-string 禁止裸插值敏感变量(允许 _mask_*() / token[:6] 切片 / *** 常量)
# ---------------------------------------------------------------------------

_SECRET_BARE_NAMES = {"password", "passwd", "pwd", "token", "sms_code", "verify_code", "payload", "cookies"}


def test_no_raw_secret_names_in_logger_fstrings():
    offenders: list[tuple[str, int, str]] = []
    for py in _plugin_py_files():
        rel = py.relative_to(PLUGIN_ROOT).as_posix()
        if rel.startswith("tests/"):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
            ):
                continue
            for arg in node.args:
                if not isinstance(arg, ast.JoinedStr):
                    continue
                for piece in arg.values:
                    if not isinstance(piece, ast.FormattedValue):
                        continue
                    expr = piece.value
                    name = None
                    if isinstance(expr, ast.Name):
                        name = expr.id
                    elif isinstance(expr, ast.Attribute):
                        name = expr.attr
                    if name in _SECRET_BARE_NAMES:
                        offenders.append((rel, node.lineno, name))
    assert not offenders, f"日志 f-string 裸插值了敏感变量(请用 _mask_phone/_mask_text 或切片): {offenders}"
