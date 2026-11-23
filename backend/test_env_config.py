import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


ORIGINS = {
    "manual": "https://ontology.lvh.me",
    "auto": "https://ontology-auto.lvh.me",
    "empty": "https://ontology-empty.lvh.me",
}
# Cassandra requires a short keyspace name. Excluding underscores also keeps the Qdrant workspace prefix unambiguous.
WORKSPACE_ID_PATTERN = r"[a-z][a-z0-9-]{0,47}"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AdminConfig:
    username: str
    display_name: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class CompanyConfig:
    id: str
    name: str
    kind: str
    workspace: str
    admins: tuple[AdminConfig, ...]


@dataclass(frozen=True)
class LaneConfig:
    lane: str
    origin: str
    database: str
    platform_admin: AdminConfig
    companies: tuple[CompanyConfig, ...]

    def __post_init__(self):
        if self.lane not in ORIGINS or self.origin != ORIGINS[self.lane]:
            raise ConfigError("验收入口与本地环境不匹配")
        pattern = r"ontology_empty_[a-z0-9][a-z0-9_]{0,47}" if self.lane == "empty" else f"ontology_{self.lane}"
        if not re.fullmatch(pattern, self.database):
            raise ConfigError("数据库标识与本地环境不匹配")
        _unique((company.id for company in self.companies), "环境内的公司 ID")
        _unique((company.workspace for company in self.companies), "环境内的 Workspace")
        admins = (self.platform_admin, *(admin for company in self.companies for admin in company.admins))
        _unique((admin.username.lower() for admin in admins), "环境内的用户名")


@dataclass(frozen=True)
class TestConfig:
    manual: LaneConfig
    auto: LaneConfig


def _unique(values, label):
    values = tuple(values)
    if len(values) != len(set(values)):
        raise ConfigError(f"{label}不能重复")


def _private_text(path, label, modes):
    try:
        if not path.is_file():
            raise ConfigError(f"{label}必须是普通文件")
        with path.open(encoding="utf-8") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ConfigError(f"{label}必须是普通文件")
            if os.name == "posix" and stat.S_IMODE(mode) not in modes:
                raise ConfigError(f"{label}文件权限不符合私有配置要求")
            return stream.read()
    except (OSError, UnicodeError):
        raise ConfigError(f"无法读取{label}文件") from None


def _fields(data, required, optional=()):
    if not isinstance(data, dict) or not set(required) <= data.keys() <= set(required) | set(optional):
        raise ConfigError("配置表缺少必要字段或包含未知字段")


def _text(value, label, pattern=None):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ConfigError(f"{label}必须是非空字符串")
    if pattern and not re.fullmatch(pattern, value):
        raise ConfigError(f"{label}格式无效")
    return value


def _password(root, value):
    path = root / _text(value, "密码文件路径")
    password = _private_text(path, "密码", {0o400, 0o600}).removesuffix("\n")
    if not 12 <= len(password) <= 128 or not password.strip():
        raise ConfigError("密码必须为 12 至 128 个字符")
    return password


def _admin(root, data, default=None):
    _fields(data, ("username", "display_name"), ("password_file",))
    username = _text(data["username"], "用户名", r"[A-Za-z0-9_.-]{1,64}").lower()
    display_name = _text(data["display_name"], "账号显示名").strip()
    password = _password(root, data["password_file"]) if "password_file" in data else default
    if password is None:
        raise ConfigError("账号缺少密码文件引用")
    return AdminConfig(username, display_name, password)


def _company(root, data, default_password):
    _fields(data, ("id", "name", "kind", "workspace", "admins"))
    company_id = _text(data["id"], "公司 ID", r"[a-z][a-z0-9-]{1,39}")
    name = _text(data["name"], "公司名称").strip()
    kind = _text(data["kind"], "公司类型", r"buyer|supplier")
    workspace = _text(data["workspace"], "Workspace", WORKSPACE_ID_PATTERN)
    if not isinstance(data["admins"], list) or not data["admins"]:
        raise ConfigError("每家公司必须配置至少一个管理员")
    admins = tuple(_admin(root, admin, default_password) for admin in data["admins"])
    return CompanyConfig(company_id, name, kind, workspace, admins)


def _lane(root, lane, data):
    _fields(data, ("origin", "database", "platform_admin", "companies"), ("company_password_file",))
    default_password = _password(root, data["company_password_file"]) if "company_password_file" in data else None
    if not isinstance(data["companies"], list):
        raise ConfigError("公司清单必须使用 TOML 表数组")
    return LaneConfig(
        lane,
        _text(data["origin"], "验收入口"),
        _text(data["database"], "数据库标识"),
        _admin(root, data["platform_admin"]),
        tuple(_company(root, company, default_password) for company in data["companies"]),
    )


def load_config(path: Path) -> TestConfig:
    try:
        data = tomllib.loads(_private_text(path, "验收配置", {0o600}))
    except tomllib.TOMLDecodeError:
        raise ConfigError("验收配置 TOML 格式无效") from None
    _fields(data, ("manual", "auto"))
    manual = _lane(path.parent, "manual", data["manual"])
    auto = _lane(path.parent, "auto", data["auto"])
    _unique((company.workspace for company in (*manual.companies, *auto.companies)), "全部环境的 Workspace")
    return TestConfig(manual, auto)
