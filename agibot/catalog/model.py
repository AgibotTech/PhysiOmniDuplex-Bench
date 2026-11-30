"""能力清单（`capability.json`）的数据模型。

规范是上游 `capability_platform/11_contracts.md` §2–§3（上游源仓库文档、未随导出带入），本模块只做它的可执行版本；
字段以 `data/schemas/capability.schema.json` 为准。
两条约定：

1. **往返无损**：`Capability.from_dict(raw).to_dict()` 与 `raw` 的规范化形式相等
   （规范化 = 省略默认值、键按 §2.1 顺序）。`export` 写盘用这份规范化形式，
   所以仓库里的清单只要被 export 写过一次就与它逐字节一致。
2. **结构性约束归这里，跨字段约束归 checks**：一个 Param 必须有 `type` 与 `description`、
   `params` 里除 `$open` 外每个键都是一个 Param——这些 `capability.schema.json` 表达不了
   （校验器没有 oneOf），由 `Param.from_dict` 抛 `ManifestError`。而"kind 与名字前缀对应"
   "verify ⇒ read_only"这类跨字段规则在 `agibot/checks/` 里（C1/C10）。

`Capability` 是 frozen 的：拿到手就不要改，改就构造新的。清单是一个版本化契约，
就地修改会让"这份清单是哪一版"说不清。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

__all__ = [
    "MANIFEST_FILENAME",
    "ManifestError",
    "Port",
    "Param",
    "Invocation",
    "Artifacts",
    "Effects",
    "Cost",
    "RuntimeSpec",
    "Compose",
    "Evidence",
    "Discovery",
    "NAV_KEYS",
    "Refs",
    "Lifecycle",
    "Capability",
    "KINDS",
    "ROLES",
    "DOMAINS",
    "MEDIA",
    "MODES",
    "STABILITY",
    "TOOL_NAME_PREFIX",
]

MANIFEST_FILENAME = "capability.json"

KINDS = ("task", "tool", "workflow", "agent", "adapter", "page")
ROLES = ("execute", "verify", "support")
DOMAINS = ("simulation", "evaluation", "workflow")
MEDIA = ("text", "json", "audio", "image", "path", "dir", "records", "value")
MODES = ("run_case", "call", "program", "agent_loop", "adapt", "http")
STABILITY = ("stable", "experimental", "deprecated", "legacy-bootstrap")
COST_CLASSES = ("free", "cheap", "standard", "expensive")
MODEL_CALLS = ("none", "probe", "one", "many")
CONCURRENCY = ("per_case", "per_run", "serial")
WRITE_TARGETS = ("registry", "data", "external")
NETWORKS = ("dashscope", "moss", "doubao", "azure_openai", "google_gemini", "gpt_oss")
NAMING = ("default", "case_id", "custom")
STEP_STATUSES = (
    "completed", "failed", "skipped_dry_run", "skipped_when",
    "stale_skipped", "adopted", "running",
)

# kind → 能力名前缀（task 无前缀），见 11 §2.1 / §4 命名
TOOL_NAME_PREFIX = {
    "task": "",
    "tool": "",
    "agent": "",
    "adapter": "adapter__",   # adapter 与 task 常同名（function_call_eval 两种都有，11 §6）
    "page": "",
    "workflow": "workflow__",
}
KIND_PREFIXES = {
    "task": "",
    "tool": "tool.",
    "workflow": "workflow.",
    "agent": "agent.",
    "adapter": "adapter.",
    "page": "page.",
}


class ManifestError(ValueError):
    """清单不合法。`errors` 是逐条可读的错误，直接打印即可。"""

    def __init__(self, errors, where=""):
        self.errors = list(errors)
        prefix = f"{where}: " if where else ""
        super().__init__(prefix + "；".join(self.errors))


def _require(obj, key, where, errors):
    if key not in obj:
        errors.append(f"{where} 缺少必填字段 {key!r}")
        return None
    return obj[key]


def _check_enum(value, allowed, key, where, errors):
    if value not in allowed:
        errors.append(f"{where}.{key} 取值 {value!r} 不在 {list(allowed)} 内")
        return False
    return True


def _check_type(value, expected, key, where, errors):
    """`expected` 是 JSON 类型名或它们的元组；None 视为合法（可选字段缺省）。"""
    if value is None:
        return True
    names = expected if isinstance(expected, tuple) else (expected,)
    pairs = {
        "string": str,
        "object": dict,
        "array": (list, tuple),
        "boolean": bool,
        "integer": int,
        "number": (int, float),
    }
    for name in names:
        py = pairs[name]
        if name != "boolean" and isinstance(value, bool) and name in ("integer", "number"):
            continue
        if isinstance(value, py):
            return True
    errors.append(f"{where}.{key} 类型应为 {'/'.join(names)}，实际是 {type(value).__name__}")
    return False


def _check_keys(obj, allowed, where, errors):
    extra = sorted(set(obj) - set(allowed))
    if extra:
        errors.append(f"{where} 出现未定义字段 {extra}")


def _drop_none(payload):
    return {key: value for key, value in payload.items() if value is not None}


# ---------------------------------------------------------------- 端口与参数


@dataclass(frozen=True)
class Port:
    media: str
    description: str
    required: bool = False
    multi: bool = False
    schema: dict | None = None
    mapping: dict | None = None

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("media", "description", "required", "multi", "schema", "mapping"), where, errors)
        media = _require(raw, "media", where, errors)
        description = _require(raw, "description", where, errors)
        if media is not None:
            _check_enum(media, MEDIA, "media", where, errors)
        if description is not None:
            _check_type(description, "string", "description", where, errors)
        for key in ("required", "multi"):
            if key in raw:
                _check_type(raw[key], "boolean", key, where, errors)
        for key in ("schema", "mapping"):
            if key in raw:
                _check_type(raw[key], "object", key, where, errors)
        return cls(
            media=media,
            description=description or "",
            required=bool(raw.get("required", False)),
            multi=bool(raw.get("multi", False)),
            schema=raw.get("schema"),
            mapping=raw.get("mapping"),
        )

    def to_dict(self):
        payload = {
            "media": self.media,
            "description": self.description,
            "required": self.required or None,
            "multi": self.multi or None,
            "schema": self.schema,
            "mapping": self.mapping,
        }
        return _drop_none(payload)


PARAM_KEYS = ("type", "required", "default", "enum", "description", "cli")
OPEN_KEY = "$open"


@dataclass(frozen=True)
class Param:
    type: object  # JSON 类型名或它们的列表
    description: str
    required: bool = False
    default: object = None
    has_default: bool = False  # 区分"没写 default"与"default 就是 null"
    enum: list | None = None
    cli: dict | None = None

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, PARAM_KEYS, where, errors)
        type_ = _require(raw, "type", where, errors)
        description = _require(raw, "description", where, errors)
        if type_ is not None and not isinstance(type_, (str, list)):
            errors.append(f"{where}.type 应为字符串或字符串列表")
        if isinstance(type_, list):
            for name in type_:
                if name not in ("string", "object", "array", "boolean", "integer", "number", "null"):
                    errors.append(f"{where}.type 含未知 JSON 类型 {name!r}")
        if description is not None:
            _check_type(description, "string", "description", where, errors)
        if "required" in raw:
            _check_type(raw["required"], "boolean", "required", where, errors)
        if "enum" in raw:
            _check_type(raw["enum"], "array", "enum", where, errors)
        if "cli" in raw:
            _check_type(raw["cli"], "object", "cli", where, errors)
        return cls(
            type=type_,
            description=description or "",
            required=bool(raw.get("required", False)),
            default=raw.get("default"),
            has_default="default" in raw,
            enum=list(raw["enum"]) if isinstance(raw.get("enum"), list) else raw.get("enum"),
            cli=raw.get("cli"),
        )

    def to_dict(self):
        payload = {
            "type": self.type,
            "required": self.required or None,
            "enum": self.enum,
            "default": self.default if self.has_default else None,
            "description": self.description,
            "cli": self.cli,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class OpenParams:
    """`run_case(self, text, **params)` 的清单表达：接受任意额外关键字。

    `injected` 列出由组装方注入、不可序列化的对象名（toolbox / memory / index …）；
    它们是**注入项**，不是端口，不进 Run Store（11 §2.3）。
    """

    injected: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        _check_keys(raw, (OPEN_KEY, "injected"), where, errors)
        injected = raw.get("injected") or []
        if not isinstance(injected, (list, tuple)) or any(not isinstance(x, str) for x in injected):
            errors.append(f"{where}.injected 应为字符串列表")
            injected = []
        return cls(injected=tuple(injected))

    def to_dict(self):
        payload = {OPEN_KEY: True, "injected": list(self.injected) or None}
        return _drop_none(payload)


def parse_params(raw, where, errors):
    """`params` 块：普通键是 Param，`$open` 是 OpenParams。返回 dict（保持键序）。"""
    if not isinstance(raw, dict):
        errors.append(f"{where} 应为对象")
        return {}
    parsed = {}
    for key, value in raw.items():
        if key == OPEN_KEY:
            parsed[OPEN_KEY] = OpenParams.from_dict(value, f"{where}.{OPEN_KEY}", errors)
            continue
        param = Param.from_dict(value, f"{where}.{key}", errors)
        if param is not None:
            parsed[key] = param
    return parsed


def params_to_dict(params):
    return {key: (value.to_dict() if hasattr(value, "to_dict") else value) for key, value in params.items()}


def parse_ports(raw, where, errors):
    if not isinstance(raw, dict):
        errors.append(f"{where} 应为对象")
        return {}
    ports = {}
    for key, value in raw.items():
        port = Port.from_dict(value, f"{where}.{key}", errors)
        if port is not None:
            ports[key] = port
    return ports


# ---------------------------------------------------------------- 子对象


@dataclass(frozen=True)
class Invocation:
    mode: str
    legacy_handler: str | None = None

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("mode", "legacy_handler"), where, errors)
        mode = _require(raw, "mode", where, errors)
        if mode is not None:
            _check_enum(mode, MODES, "mode", where, errors)
        handler = raw.get("legacy_handler")
        if handler is not None and ":" not in str(handler):
            errors.append(f"{where}.legacy_handler 应为 'module:attr'")
        return cls(mode=mode, legacy_handler=handler)

    def to_dict(self):
        return _drop_none({"mode": self.mode, "legacy_handler": self.legacy_handler})


@dataclass(frozen=True)
class ArtifactSlot:
    port: str
    suffix: str | None = None
    suffix_pattern: str | None = None
    suffix_declared_in_code: bool | None = None

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("port", "suffix", "suffix_pattern", "suffix_declared_in_code"), where, errors)
        port = _require(raw, "port", where, errors)
        declared_in_code = raw.get("suffix_declared_in_code")
        if declared_in_code is False:
            # suffix_declared_in_code=false 时允许连 suffix 都不写（bootstrap 阶段无法不执行任务
            # 就知道后缀，11 §2.4）；但反过来写了 suffix 就必须与类上 main_suffix 一致（C4 比）
            if "suffix" in raw and "suffix_pattern" in raw:
                errors.append(f"{where} suffix 与 suffix_pattern 不能同时出现")
        elif ("suffix" in raw) == ("suffix_pattern" in raw):
            errors.append(f"{where} 必须且只能有 suffix 或 suffix_pattern 之一")
        if "suffix_pattern" in raw and "{key}" not in str(raw.get("suffix_pattern")):
            errors.append(f"{where}.suffix_pattern 必须含 {{key}} 占位符")
        return cls(
            port=port,
            suffix=raw.get("suffix"),
            suffix_pattern=raw.get("suffix_pattern"),
            suffix_declared_in_code=raw.get("suffix_declared_in_code"),
        )

    def to_dict(self):
        payload = {
            "port": self.port,
            "suffix": self.suffix,
            "suffix_pattern": self.suffix_pattern,
            "suffix_declared_in_code": self.suffix_declared_in_code,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Artifacts:
    main: ArtifactSlot
    extras: tuple = ()
    naming: str = "default"
    extras_open: bool = False
    """为 True 时，任务产出的、清单里没逐条登记的 extras 会被适配器按后缀自动起端口名
    （`.audacity.emotion.txt` → `audacity_emotion`）。用于导出格式随配置变化的产物
    （旧任务的 audacity 一组有 10 种）；默认 False——**默认必须报错**，否则漏登记永远发现不了。"""

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("main", "extras", "naming", "extras_open"), where, errors)
        main = ArtifactSlot.from_dict(_require(raw, "main", where, errors), f"{where}.main", errors)
        extras = []
        for index, item in enumerate(raw.get("extras") or ()):
            slot = ArtifactSlot.from_dict(item, f"{where}.extras[{index}]", errors)
            if slot is not None:
                extras.append(slot)
        naming = raw.get("naming", "default")
        _check_enum(naming, NAMING, "naming", where, errors)
        if main is None:
            return None
        if "extras_open" in raw:
            _check_type(raw["extras_open"], "boolean", "extras_open", where, errors)
        return cls(main=main, extras=tuple(extras), naming=naming, extras_open=bool(raw.get("extras_open", False)))

    def to_dict(self):
        payload = {"main": self.main.to_dict(), "extras": [slot.to_dict() for slot in self.extras],
                   "naming": self.naming, "extras_open": self.extras_open or None}
        if not self.extras:
            del payload["extras"]
        if self.naming == "default":
            del payload["naming"]
        return _drop_none(payload)


@dataclass(frozen=True)
class Effects:
    read_only: bool = True
    writes: tuple = ()
    network: tuple = ()
    external_process: bool = False
    requires: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("read_only", "writes", "network", "external_process", "requires"), where, errors)
        if "read_only" in raw:
            _check_type(raw["read_only"], "boolean", "read_only", where, errors)
        for key, allowed in (("writes", WRITE_TARGETS), ("network", NETWORKS)):
            values = raw.get(key, [])
            if not isinstance(values, list):
                errors.append(f"{where}.{key} 应为数组")
                continue
            for item in values:
                _check_enum(item, allowed, key.removesuffix("s") if key == "writes" else key, where, errors)
        requires = raw.get("requires", [])
        if not isinstance(requires, list):
            errors.append(f"{where}.requires 应为数组")
            requires = []
        for item in requires:
            if not isinstance(item, str) or ":" not in item:
                errors.append(f"{where}.requires 元素 {item!r} 应为 'credential:|binary:|service:<name>'")
        return cls(
            read_only=bool(raw.get("read_only", True)),
            writes=tuple(raw.get("writes") or ()),
            network=tuple(raw.get("network") or ()),
            external_process=bool(raw.get("external_process", False)),
            requires=tuple(requires),
        )

    def to_dict(self):
        payload = {
            "read_only": self.read_only,
            "writes": list(self.writes) or None,
            "network": list(self.network) or None,
            "external_process": self.external_process or None,
            "requires": list(self.requires) or None,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Cost:
    klass: str
    model_calls: str
    billable: bool

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("class", "model_calls", "billable"), where, errors)
        klass = _require(raw, "class", where, errors)
        calls = _require(raw, "model_calls", where, errors)
        billable = _require(raw, "billable", where, errors)
        if klass is not None:
            _check_enum(klass, COST_CLASSES, "class", where, errors)
        if calls is not None:
            _check_enum(calls, MODEL_CALLS, "model_calls", where, errors)
        if billable is not None:
            _check_type(billable, "boolean", "billable", where, errors)
        return cls(klass=klass, model_calls=calls, billable=billable)

    def to_dict(self):
        return {"class": self.klass, "model_calls": self.model_calls, "billable": self.billable}


@dataclass(frozen=True)
class RuntimeSpec:
    uses_model: bool
    auto_wires_client: bool
    probes_on_init: bool = False
    timeout_s: int | None = None
    resumable: bool = True
    concurrency: str = "per_case"
    stateful_instance: bool = False
    injected: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        keys = ("uses_model", "auto_wires_client", "probes_on_init", "timeout_s",
                "resumable", "concurrency", "stateful_instance", "injected")
        _check_keys(raw, keys, where, errors)
        uses_model = _require(raw, "uses_model", where, errors)
        auto_wires = _require(raw, "auto_wires_client", where, errors)
        for key in ("uses_model", "auto_wires_client", "probes_on_init", "resumable", "stateful_instance"):
            if key in raw:
                _check_type(raw[key], "boolean", key, where, errors)
        if "timeout_s" in raw and raw["timeout_s"] is not None:
            _check_type(raw["timeout_s"], "integer", "timeout_s", where, errors)
        concurrency = raw.get("concurrency", "per_case")
        _check_enum(concurrency, CONCURRENCY, "concurrency", where, errors)
        injected = raw.get("injected") or []
        if not isinstance(injected, list) or any(not isinstance(x, str) for x in injected):
            errors.append(f"{where}.injected 应为字符串列表")
            injected = []
        return cls(
            uses_model=uses_model,
            auto_wires_client=auto_wires,
            probes_on_init=bool(raw.get("probes_on_init", False)),
            timeout_s=raw.get("timeout_s"),
            resumable=bool(raw.get("resumable", True)),
            concurrency=concurrency,
            stateful_instance=bool(raw.get("stateful_instance", False)),
            injected=tuple(injected),
        )

    def to_dict(self):
        payload = {
            "uses_model": self.uses_model,
            "auto_wires_client": self.auto_wires_client,
            "probes_on_init": self.probes_on_init or None,
            "timeout_s": self.timeout_s,
            "resumable": None if self.resumable else False,
            "concurrency": None if self.concurrency == "per_case" else self.concurrency,
            "stateful_instance": self.stateful_instance or None,
            "injected": list(self.injected) or None,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Compose:
    uses: tuple = ()
    shared: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("uses", "shared"), where, errors)
        return cls(
            uses=tuple(raw.get("uses") or ()),
            shared=tuple(raw.get("shared") or ()),
        )

    def to_dict(self):
        payload = {
            "uses": list(self.uses),
            "shared": list(self.shared) or None,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Evidence:
    verified_by: tuple = ()
    verifies: tuple = ()
    output_contracts: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("verified_by", "verifies", "output_contracts"), where, errors)
        for key in ("verified_by", "verifies", "output_contracts"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
                errors.append(f"{where}.{key} 应为字符串列表")
        return cls(
            verified_by=tuple(raw.get("verified_by") or ()),
            verifies=tuple(raw.get("verifies") or ()),
            output_contracts=tuple(raw.get("output_contracts") or ()),
        )

    def to_dict(self):
        payload = {
            "verified_by": list(self.verified_by) or None,
            "verifies": list(self.verifies) or None,
            "output_contracts": list(self.output_contracts) or None,
        }
        return _drop_none(payload)


WRAPPER_KINDS = ("rate_limits", "verify_summary")


@dataclass(frozen=True)
class CliSpec:
    """CLI 子命令的形状（11 §2.3）。`parser.py` 只读这份声明建 parser，不读旧 `build_parser`。

    - `help`：父列表里那一行说明。与 `title`/`summary` 是**不同**的文本，各有读者；
    - `order`：子命令在 `--help` 列表里的位次（UI 决定，与能力名排序无关）；
    - `groups`：argparse 的互斥组，元素形如 `{"required": true, "dest": ["script", "scenario"]}`；
    - `wrappers`：调用前后要套的横切层（限速 / 校验汇总），见 `agibot/cli/commands/runtime.py`。
    """

    run_args: bool = True
    extra_args: tuple = ()
    help: str | None = None
    order: int | None = None
    groups: tuple = ()
    wrappers: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("run_args", "extra_args", "help", "order", "groups", "wrappers"), where, errors)
        if "run_args" in raw:
            _check_type(raw["run_args"], "boolean", "run_args", where, errors)
        if "help" in raw:
            _check_type(raw["help"], "string", "help", where, errors)
        if "order" in raw:
            _check_type(raw["order"], "integer", "order", where, errors)
        extra = raw.get("extra_args") or []
        if not isinstance(extra, list) or any(not isinstance(x, dict) for x in extra):
            errors.append(f"{where}.extra_args 应为对象列表")
            extra = []
        groups = raw.get("groups") or []
        if not isinstance(groups, list) or any(not isinstance(x, dict) for x in groups):
            errors.append(f"{where}.groups 应为对象列表")
            groups = []
        wrappers = raw.get("wrappers") or []
        if not isinstance(wrappers, list) or any(not isinstance(x, dict) for x in wrappers):
            errors.append(f"{where}.wrappers 应为对象列表")
            wrappers = []
        for item in wrappers:
            if item.get("kind") not in WRAPPER_KINDS:
                errors.append(f"{where}.wrappers 的 kind {item.get('kind')!r} 不在 {list(WRAPPER_KINDS)} 内")
        return cls(
            run_args=bool(raw.get("run_args", True)),
            extra_args=tuple(extra),
            help=raw.get("help"),
            order=raw.get("order"),
            groups=tuple(groups),
            wrappers=tuple(wrappers),
        )

    def to_dict(self):
        payload = {
            "run_args": None if self.run_args else False,
            "help": self.help,
            "order": self.order,
            "groups": [dict(item) for item in self.groups] or None,
            "wrappers": [dict(item) for item in self.wrappers] or None,
            "extra_args": [dict(item) for item in self.extra_args] or None,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Discovery:
    cli_name: str | None = None
    tags: tuple = ()
    examples: tuple = ()
    subject_capabilities: tuple = ()
    cli: CliSpec | None = None
    #: `kind=page` 的导航入口（`{"key","label","href","parent","order"}`）。一个页面能力可以贡献
    #: 多条入口（方言页是 `/specialization` 的一个筛选视角，不是独立路由）；C1 核对 key 唯一。
    nav: tuple = ()

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("cli_name", "tags", "examples", "subject_capabilities", "cli", "nav"), where, errors)
        cli_name = raw.get("cli_name")
        if cli_name is not None and not isinstance(cli_name, str):
            errors.append(f"{where}.cli_name 应为字符串或 null")
        for key in ("tags", "examples", "subject_capabilities"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
                errors.append(f"{where}.{key} 应为字符串列表")
        cli = None
        if "cli" in raw and raw["cli"] is not None:
            cli = CliSpec.from_dict(raw["cli"], f"{where}.cli", errors)
        nav = raw.get("nav") or []
        if not isinstance(nav, list):
            errors.append(f"{where}.nav 应为对象列表")
            nav = []
        for index, item in enumerate(nav):
            _validate_nav(item, f"{where}.nav[{index}]", errors)
        return cls(
            cli_name=cli_name,
            tags=tuple(raw.get("tags") or ()),
            examples=tuple(raw.get("examples") or ()),
            subject_capabilities=tuple(raw.get("subject_capabilities") or ()),
            cli=cli,
            nav=tuple(nav),
        )

    def to_dict(self):
        payload = {
            "cli_name": self.cli_name,
            "tags": list(self.tags) or None,
            "examples": list(self.examples) or None,
            "subject_capabilities": list(self.subject_capabilities) or None,
            "cli": self.cli.to_dict() if self.cli else None,
            "nav": [dict(item) for item in self.nav] or None,
        }
        return _drop_none(payload)


NAV_KEYS = ("key", "label", "href", "parent", "order")


def _validate_nav(item, where, errors):
    if not isinstance(item, dict):
        errors.append(f"{where} 应为对象")
        return
    _check_keys(item, NAV_KEYS, where, errors)
    for key in ("key", "label", "href"):
        if not isinstance(item.get(key), str) or not item.get(key):
            errors.append(f"{where}.{key} 必填且应为非空字符串")
    if item.get("parent") is not None and not isinstance(item["parent"], str):
        errors.append(f"{where}.parent 应为字符串或 null")
    if item.get("order") is not None and not isinstance(item["order"], int):
        errors.append(f"{where}.order 应为整数或 null")


@dataclass(frozen=True)
class Refs:
    config: str | None = None
    prompts: tuple = ()
    agent_spec: str | None = None
    schemas: tuple = ()
    shared: tuple = ()  # 只读借用的他人配置/契约（11 §2.7）

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("config", "prompts", "agent_spec", "schemas", "shared"), where, errors)
        for key in ("config", "agent_spec"):
            if raw.get(key) is not None:
                _check_type(raw[key], "string", key, where, errors)
        for key in ("prompts", "schemas", "shared"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
                errors.append(f"{where}.{key} 应为字符串列表")
        return cls(
            config=raw.get("config"),
            prompts=tuple(raw.get("prompts") or ()),
            agent_spec=raw.get("agent_spec"),
            schemas=tuple(raw.get("schemas") or ()),
            shared=tuple(raw.get("shared") or ()),
        )

    def to_dict(self):
        payload = {
            "config": self.config,
            "prompts": list(self.prompts) or None,
            "agent_spec": self.agent_spec,
            "schemas": list(self.schemas) or None,
            "shared": list(self.shared) or None,
        }
        return _drop_none(payload)


@dataclass(frozen=True)
class Lifecycle:
    stability: str
    since: str | None = None
    supersedes: str | None = None
    notes: str = ""

    @classmethod
    def from_dict(cls, raw, where, errors):
        if not isinstance(raw, dict):
            errors.append(f"{where} 应为对象")
            return None
        _check_keys(raw, ("stability", "since", "supersedes", "notes"), where, errors)
        stability = _require(raw, "stability", where, errors)
        if stability is not None:
            _check_enum(stability, STABILITY, "stability", where, errors)
        return cls(
            stability=stability,
            since=raw.get("since"),
            supersedes=raw.get("supersedes"),
            notes=raw.get("notes", "") or "",
        )

    def to_dict(self):
        payload = {
            "stability": self.stability,
            "since": self.since,
            "supersedes": self.supersedes,
            "notes": self.notes or None,
        }
        return _drop_none(payload)


# ---------------------------------------------------------------- 顶层


_TOP_KEYS = (
    "schema_version", "name", "version", "kind", "role", "domain", "title", "summary",
    "entrypoint", "api", "dataset", "invocation", "inputs", "params", "outputs", "artifacts",
    "effects", "cost", "runtime", "compose", "evidence", "discovery", "refs", "lifecycle",
)

_NAME_RE = r"^((workflow|tool|agent|adapter|page)\.)?[a-z][a-z0-9_]*$"
_VERSION_RE = r"^\d+\.\d+\.\d+$"
_ENTRYPOINT_RE = r"^[a-zA-Z_][\w.]*\.[A-Za-z_]\w*:[A-Za-z_]\w*$|^[a-zA-Z_][\w]*:[A-Za-z_]\w*$"


@dataclass(frozen=True)
class Capability:
    schema_version: str
    name: str
    version: str
    kind: str
    role: str
    domain: str
    title: str
    summary: str
    entrypoint: str
    invocation: Invocation
    inputs: dict
    params: dict
    outputs: dict
    effects: Effects
    cost: Cost
    runtime: RuntimeSpec
    evidence: Evidence
    discovery: Discovery
    refs: Refs
    lifecycle: Lifecycle
    api: str | None = None
    dataset: str | None = None
    artifacts: Artifacts | None = None
    compose: Compose | None = None
    path: str = ""  # 清单目录相对仓库根，供 C1/C3 核对；不写回清单

    # ---- 派生属性

    @property
    def leaf_name(self):
        return self.name.split(".", 1)[1] if "." in self.name else self.name

    @property
    def name_prefix(self):
        return self.name.split(".", 1)[0] if "." in self.name else ""

    @property
    def tool_name(self):
        """暴露给模型时的函数名（11 §6；OpenAI 函数名不允许 `.`，F30）。"""
        return TOOL_NAME_PREFIX[self.kind] + self.leaf_name

    @property
    def cli_name(self):
        return self.discovery.cli_name

    @property
    def injected(self):
        """`**params` 的注入项名（来自 params.$open 与 runtime.injected 的并集，保持顺序）。"""
        names = []
        open_params = self.params.get(OPEN_KEY)
        for source in (open_params.injected if open_params else (), self.runtime.injected):
            for name in source:
                if name not in names:
                    names.append(name)
        return tuple(names)

    @property
    def input_ports(self):
        return tuple(self.inputs)

    @property
    def param_names(self):
        """能作为实参传给 `run_case` 的参数名（不含 `$open`）。"""
        return tuple(key for key in self.params if key != OPEN_KEY)

    # ---- 构造与序列化

    @classmethod
    def from_dict(cls, raw, path=""):
        """解析一份清单。任何不合法都抛 `ManifestError`（errors 一次报全）。"""
        errors = []
        where = path or "capability"
        if not isinstance(raw, dict):
            raise ManifestError(["清单应为 JSON 对象"], where)
        _check_keys(raw, _TOP_KEYS, where, errors)

        def require(key):
            return _require(raw, key, where, errors)

        schema_version = require("schema_version")
        if schema_version is not None and schema_version != "1":
            errors.append(f"{where}.schema_version 必须是 \"1\"，实际 {schema_version!r}")
        name = require("name")
        if isinstance(name, str):
            import re

            if not re.fullmatch(_NAME_RE, name):
                errors.append(f"{where}.name {name!r} 不匹配 {_NAME_RE}")
        version = require("version")
        if isinstance(version, str):
            import re

            if not re.fullmatch(_VERSION_RE, version):
                errors.append(f"{where}.version {version!r} 不是 semver")
        kind = require("kind")
        role = require("role")
        domain = require("domain")
        title = require("title")
        summary = require("summary")
        entrypoint = require("entrypoint")
        for value, allowed, key in ((kind, KINDS, "kind"), (role, ROLES, "role"), (domain, DOMAINS, "domain")):
            if value is not None:
                _check_enum(value, allowed, key, where, errors)
        if isinstance(title, str) and not 1 <= len(title) <= 40:
            errors.append(f"{where}.title 长度应为 1–40，实际 {len(title)}")
        if isinstance(summary, str):
            if not 10 <= len(summary) <= 1000:
                errors.append(f"{where}.summary 长度应为 10–1000，实际 {len(summary)}")
            if "别用" not in summary and "区别" not in summary:
                errors.append(f"{where}.summary 必须含\"别用\"或\"区别\"（11 §2.1）")
        if isinstance(entrypoint, str):
            import re

            if not re.fullmatch(_ENTRYPOINT_RE, entrypoint):
                errors.append(f"{where}.entrypoint {entrypoint!r} 应为 'module:attr'")

        invocation = Invocation.from_dict(require("invocation"), f"{where}.invocation", errors)
        inputs = parse_ports(raw.get("inputs", {}), f"{where}.inputs", errors)
        params = parse_params(raw.get("params", {}), f"{where}.params", errors)
        outputs = parse_ports(raw.get("outputs", {}), f"{where}.outputs", errors)
        effects = Effects.from_dict(require("effects"), f"{where}.effects", errors)
        cost = Cost.from_dict(require("cost"), f"{where}.cost", errors)
        runtime = RuntimeSpec.from_dict(require("runtime"), f"{where}.runtime", errors)
        evidence = Evidence.from_dict(raw.get("evidence", {}), f"{where}.evidence", errors)
        discovery = Discovery.from_dict(raw.get("discovery", {}), f"{where}.discovery", errors)
        refs = Refs.from_dict(raw.get("refs", {}), f"{where}.refs", errors)
        lifecycle = Lifecycle.from_dict(require("lifecycle"), f"{where}.lifecycle", errors)

        artifacts = None
        if kind == "task":
            artifacts = Artifacts.from_dict(require("artifacts"), f"{where}.artifacts", errors)
        elif raw.get("artifacts") is not None:
            artifacts = Artifacts.from_dict(raw["artifacts"], f"{where}.artifacts", errors)

        compose = None
        if raw.get("compose") is not None:
            compose = Compose.from_dict(raw["compose"], f"{where}.compose", errors)
        elif kind in ("workflow", "agent"):
            errors.append(f"{where} kind={kind} 必须有 compose")

        dataset = raw.get("dataset")
        if kind == "adapter" and not dataset:
            errors.append(f"{where}.dataset 在 kind=adapter 时必填")
        api = raw.get("api")

        if errors:
            raise ManifestError(errors, where)
        return cls(
            schema_version=schema_version, name=name, version=version, kind=kind, role=role,
            domain=domain, title=title, summary=summary, entrypoint=entrypoint,
            invocation=invocation, inputs=inputs, params=params, outputs=outputs,
            artifacts=artifacts, effects=effects, cost=cost, runtime=runtime, compose=compose,
            evidence=evidence, discovery=discovery, refs=refs, lifecycle=lifecycle,
            api=api, dataset=dataset, path=path,
        )

    def to_dict(self):
        payload = {
            "schema_version": self.schema_version,
            "name": self.name,
            "version": self.version,
            "kind": self.kind,
            "role": self.role,
            "domain": self.domain,
            "title": self.title,
            "summary": self.summary,
            "entrypoint": self.entrypoint,
            "api": self.api,
            "dataset": self.dataset,
            "invocation": self.invocation.to_dict(),
            "inputs": {key: port.to_dict() for key, port in self.inputs.items()},
            "params": params_to_dict(self.params),
            "outputs": {key: port.to_dict() for key, port in self.outputs.items()},
            "artifacts": self.artifacts.to_dict() if self.artifacts else None,
            "effects": self.effects.to_dict(),
            "cost": self.cost.to_dict(),
            "runtime": self.runtime.to_dict(),
            "compose": self.compose.to_dict() if self.compose else None,
            "evidence": self.evidence.to_dict(),
            "discovery": self.discovery.to_dict(),
            "refs": self.refs.to_dict(),
            "lifecycle": self.lifecycle.to_dict(),
        }
        return _drop_none(payload)

    def with_changes(self, **changes):
        """返回改了指定字段的新清单（不就地修改）。"""
        return replace(self, **changes)

    def describe(self):
        """一行摘要，`catalog list` 用。"""
        return f"{self.name:<34} {self.kind:<9} {self.role:<8} {self.domain:<13} {self.title}"
