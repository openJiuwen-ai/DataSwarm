# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 接口的字段声明：同一份声明既用来校验请求，也用来生成 OpenAPI。

接口的请求体、查询参数和响应都按这套声明写。校验和 OpenAPI 文档因此不会各说各话：
声明之外的写入字段会被拒绝（422），OpenAPI 里列出的就是服务端真正接受的。
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

_UNSET = object()


@dataclass(frozen=True)
class Field:
    """一个字段或一个 JSON 值的形状。

    Attributes:
        type: ``string``、``integer``、``number``、``boolean``、``array``、``object`` 或 ``any``。
        required: 在所属对象里是否必填。
        default: 缺省值；没有缺省值时不出现这个属性。
        enum: 允许取值的集合。
        ge/le: 数值的下界和上界（含）。
        min_length/max_length: 字符串或数组的长度范围。
        pattern: 字符串必须匹配的正则。
        items: 数组元素的形状。
        properties: 对象的已知字段。
        additional: 对象是否接受声明之外的字段。
        description: 给人看的说明。
        example: 示例值。
        nullable: 是否允许 ``null``。
    """

    type: str = "any"
    required: bool = False
    default: Any = dc_field(default=_UNSET, compare=False)
    enum: tuple[Any, ...] | None = None
    ge: float | None = None
    le: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    items: Field | None = None
    properties: dict[str, Field] = dc_field(default_factory=dict)
    additional: bool = True
    description: str = ""
    example: Any = dc_field(default=_UNSET, compare=False)
    nullable: bool = False

    def has_default(self) -> bool:
        """Return whether a default value was declared."""
        return self.default is not _UNSET


def Str(**options: Any) -> Field:
    """Declare a string field."""
    return Field("string", **options)


def Int(**options: Any) -> Field:
    """Declare an integer field."""
    return Field("integer", **options)


def Num(**options: Any) -> Field:
    """Declare a number field."""
    return Field("number", **options)


def Bool(**options: Any) -> Field:
    """Declare a boolean field."""
    return Field("boolean", **options)


def Arr(items: Field, **options: Any) -> Field:
    """Declare an array field whose elements have the shape ``items``."""
    return Field("array", items=items, **options)


def Obj(properties: dict[str, Field] | None = None, *, additional: bool = True, **options: Any) -> Field:
    """Declare an object field.

    Args:
        properties: Known members.
        additional: Whether members that are not declared are accepted.
        **options: Other :class:`Field` options.
    """
    return Field("object", properties=dict(properties or {}), additional=additional, **options)


def Any_(**options: Any) -> Field:
    """Declare a field that accepts any JSON value (for pass-through payloads)."""
    return Field("any", **options)


@dataclass(frozen=True)
class Issue:
    """一处校验问题。

    Attributes:
        name: 出问题的位置，例如 ``binding.source_table``。
        reason: 问题的种类：``unknown_field``、``missing``、``type``、``enum``、``range``、
            ``length``、``pattern``、``null``。
        message: 给调用方看的说明。
    """

    name: str
    reason: str
    message: str


class OneOf:
    """按一个判别字段选择形状的对象，例如按 ``action`` 区分的请求体。"""

    def __init__(self, discriminator: str, variants: dict[str, Field], *, description: str = "") -> None:
        if not variants:
            raise ValueError("OneOf needs at least one variant")
        for name, variant in variants.items():
            if variant.type != "object" or not variant.properties or discriminator not in variant.properties:
                raise ValueError(f"variant {name!r} must be an object declaring {discriminator!r}")
        self.discriminator = discriminator
        self.variants = dict(variants)
        self.description = description


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off", ""}


def validate(spec: Field | OneOf, value: Any, name: str = "body", *, coerce: bool = False) -> tuple[Any, list[Issue]]:
    """Check ``value`` against ``spec``.

    Args:
        spec: The declared shape.
        value: The value to check.
        name: Where the value sits, used in error positions.
        coerce: Accept ``"12"`` for an integer, ``"true"`` for a boolean and ``"1.5"`` for a
            number. Query parameters arrive as strings and need this; JSON bodies do not.

    Returns:
        The validated value with defaults filled in, and the list of problems (empty when valid).
    """
    issues: list[Issue] = []
    result = _validate(spec, value, name, issues, coerce)
    return result, issues


def _pos(name: str, key: str | int) -> str:
    return f"{name}.{key}" if isinstance(key, str) else f"{name}[{key}]"


def _label(spec: Field) -> str:
    return spec.type


def _validate(spec: Field | OneOf, value: Any, name: str, issues: list[Issue], coerce: bool) -> Any:
    if isinstance(spec, OneOf):
        if not isinstance(value, dict):
            issues.append(Issue(name, "type", f"必须是对象（按 {spec.discriminator} 区分）"))
            return value
        key = value.get(spec.discriminator)
        variant = spec.variants.get(str(key)) if isinstance(key, str) else None
        if variant is None:
            allowed = ", ".join(sorted(spec.variants))
            issues.append(Issue(_pos(name, spec.discriminator), "enum", f"{spec.discriminator} 必须是 {allowed} 之一"))
            return value
        return _validate(variant, value, name, issues, coerce)

    if value is None:
        if spec.nullable:
            return None
        issues.append(Issue(name, "null", "不能为 null"))
        return None
    kind = spec.type
    if kind == "any":
        return value

    if coerce and kind in {"integer", "number", "boolean"} and isinstance(value, str):
        text = value.strip()
        if kind == "boolean":
            if text.lower() in _TRUTHY:
                value = True
            elif text.lower() in _FALSY:
                value = False
        else:
            try:
                value = int(text) if kind == "integer" else float(text)
            except ValueError:
                pass

    actual = _type_name(value)
    if kind == "number":
        ok = actual in {"integer", "number"}
    else:
        ok = actual == kind
    if not ok:
        issues.append(Issue(name, "type", f"必须是 {_label(spec)}，实际是 {actual}"))
        return value

    if spec.enum is not None and value not in spec.enum:
        allowed = ", ".join(str(item) for item in spec.enum)
        issues.append(Issue(name, "enum", f"必须是 {allowed} 之一"))
        return value
    if kind in {"integer", "number"}:
        if (spec.ge is not None and value < spec.ge) or (spec.le is not None and value > spec.le):
            issues.append(Issue(name, "range", f"必须在 {_bounds(spec)} 之间"))
        return value
    if kind == "boolean":
        return value
    if kind == "string":
        length = len(value)
        if (spec.min_length is not None and length < spec.min_length) or (
            spec.max_length is not None and length > spec.max_length
        ):
            issues.append(Issue(name, "length", f"长度必须在 {_bounds(spec, '长度')} 之间"))
            return value
        if spec.pattern is not None:
            import re

            if re.search(spec.pattern, value) is None:
                issues.append(Issue(name, "pattern", "格式不正确"))
        return value
    if kind == "array":
        if (spec.min_length is not None and len(value) < spec.min_length) or (
            spec.max_length is not None and len(value) > spec.max_length
        ):
            issues.append(Issue(name, "length", f"元素个数必须在 {_bounds(spec, '个数')} 之间"))
        if spec.items is not None:
            return [_validate(spec.items, item, _pos(name, index), issues, coerce) for index, item in enumerate(value)]
        return value
    if kind == "object":
        out: dict[str, Any] = {}
        for key, member in spec.properties.items():
            if key not in value or value[key] is None and member.has_default():
                if member.has_default():
                    out[key] = member.default
                elif member.required:
                    issues.append(Issue(_pos(name, key), "missing", "缺少必填字段"))
                elif key in value:
                    out[key] = None
                continue
            out[key] = _validate(member, value[key], _pos(name, key), issues, coerce)
        for key, item in value.items():
            if key in spec.properties:
                continue
            if not spec.additional:
                issues.append(Issue(_pos(name, key), "unknown_field", "接口不接受这个字段"))
            else:
                out[key] = item
        return out
    return value


def _bounds(spec: Field, unit: str = "") -> str:
    if unit:
        # 长度/个数类说明读 min_length/max_length；ge/le 是数值界，字符串声明里是 None
        low = "-∞" if spec.min_length is None else str(spec.min_length)
        high = "∞" if spec.max_length is None else str(spec.max_length)
    else:
        low = "-∞" if spec.ge is None else str(spec.ge)
        high = "∞" if spec.le is None else str(spec.le)
    return f"{low} 到 {high}{('（' + unit + '）') if unit else ''}"


def to_schema(spec: Field | OneOf, *, prefix: str = "") -> dict[str, Any]:
    """Convert a declaration into a JSON Schema object (OpenAPI 3.1 dialect).

    Args:
        spec: The declaration to convert.
        prefix: For a :class:`OneOf`, the schema-name prefix of its variants (see :func:`components`).
    """
    if isinstance(spec, OneOf):
        return {
            "oneOf": [to_schema(variant) for variant in spec.variants.values()],
            "discriminator": {"propertyName": spec.discriminator, "mapping": {
                name: f"#/components/schemas/{prefix}{_schema_name(name)}" for name in spec.variants
            }},
            **({"description": spec.description} if spec.description else {}),
        }
    if spec.type == "any":
        return {**({"description": spec.description} if spec.description else {}),
                **({"example": spec.example} if spec.example is not _UNSET else {})}
    schema: dict[str, Any] = {"type": spec.type}
    if spec.nullable:
        schema["type"] = [spec.type, "null"]
    if spec.description:
        schema["description"] = spec.description
    if spec.example is not _UNSET:
        schema["example"] = spec.example
    if spec.enum is not None:
        schema["enum"] = list(spec.enum)
    if spec.ge is not None:
        schema["minimum"] = spec.ge
    if spec.le is not None:
        schema["maximum"] = spec.le
    if spec.min_length is not None:
        schema["minLength"] = spec.min_length
    if spec.max_length is not None:
        schema["maxLength"] = spec.max_length
    if spec.pattern is not None:
        schema["pattern"] = spec.pattern
    if spec.items is not None:
        schema["items"] = to_schema(spec.items)
    if spec.type == "object":
        if spec.properties:
            schema["properties"] = {key: to_schema(member) for key, member in spec.properties.items()}
        required = [key for key, member in spec.properties.items() if member.required]
        if required:
            schema["required"] = required
        schema["additionalProperties"] = spec.additional
    if spec.default is not _UNSET:
        schema["default"] = spec.default
    return schema


def _schema_name(key: str) -> str:
    return "".join(part.capitalize() for part in key.replace("-", "_").replace(":", "_").split("_") if part)


def components(spec: Field | OneOf, prefix: str) -> dict[str, dict[str, Any]]:
    """Return the named schemas a declaration needs for its discriminated variants.

    Args:
        spec: A declaration that may be a :class:`OneOf`.
        prefix: Schema name prefix, usually derived from the operation id.

    Returns:
        Schemas keyed by name; empty when ``spec`` has no variants.
    """
    if not isinstance(spec, OneOf):
        return {}
    return {f"{prefix}{_schema_name(name)}": to_schema(variant) for name, variant in spec.variants.items()}
