"""Bridge resource addresses.

`parse()` is the only reader and `canonical()` the only serialiser of an
address. The `/api/<username>/` prefix is discarded on parse and is never
stored, so a key can never travel inside an `Address`.

one v2 class, `entertainment_configuration`,
addressed `/clip/v2/resource/entertainment_configuration/<uuid>` (lower-case
UUID text, 36 chars: the only id allowed past `MAX_ID_LEN`; no subpath).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = [
    "Address",
    "AddressError",
    "Class",
    "Resource",
    "LOCALTIME_FORMS",
    "LocaltimeForm",
    "REF_PREFIX",
    "V2_CLASSES",
    "V2_PREFIX",
    "canonical",
    "generation_token",
    "key_token",
    "localtime_form",
    "parse",
]


class Class(StrEnum):
    lights = "lights"
    groups = "groups"
    scenes = "scenes"
    rules = "rules"
    schedules = "schedules"
    sensors = "sensors"
    resourcelinks = "resourcelinks"
    config = "config"
    entertainment_configuration = "entertainment_configuration"  # v2 only


# classes addressed through the v2 path; everything else is v1
V2_CLASSES: frozenset[Class] = frozenset({Class.entertainment_configuration})


class AddressError(ValueError):
    """Text is not a v1 resource address this package understands."""


REF_PREFIX = "$ref:"
MAX_ID_LEN = 32
V2_PREFIX = "/clip/v2/resource/"

_SCENE_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_DECIMAL_ID = re.compile(r"^[0-9]{1,32}$")
_REF_ID = re.compile(r"^\$ref:[a-z_][a-z0-9_]{0,26}$")
_SUBPATH_SEG = re.compile(r"^[a-z_]{1,32}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True, slots=True)
class Address:
    """`(cls, id, subpath)`. `config` is a singleton and carries `id == ""`."""

    cls: Class
    id: str
    subpath: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_id(self.cls, self.id)
        if self.cls in V2_CLASSES and self.subpath:
            raise AddressError(f"{self.cls} carries no subpath")
        for seg in self.subpath:
            if not _SUBPATH_SEG.match(seg):
                raise AddressError(f"bad subpath segment {seg!r}")

    @property
    def is_ref(self) -> bool:
        """True for a `$ref:<symbol>` placeholder (valid only inside an uninstalled Plan)."""
        return self.id.startswith(REF_PREFIX)

    @property
    def resource(self) -> Address:
        """The address of the resource itself (subpath dropped)."""
        return Address(self.cls, self.id, ())


def _check_id(cls: Class, id_: str) -> None:
    if cls is Class.config:
        if id_ != "":
            raise AddressError("config carries no id")
        return
    if id_.startswith(REF_PREFIX):
        if not _REF_ID.match(id_):
            raise AddressError(f"bad $ref placeholder {id_!r}")
        return
    if not id_:
        raise AddressError("empty id")
    if cls in V2_CLASSES:
        if not _UUID.match(id_):
            raise AddressError(f"bad v2 id {id_!r} (lower-case UUID)")
        return
    if len(id_) > MAX_ID_LEN:
        raise AddressError(f"id longer than {MAX_ID_LEN} chars")
    if cls is Class.scenes:
        if not _SCENE_ID.match(id_):
            raise AddressError(f"bad scene id {id_!r}")
    elif not _DECIMAL_ID.match(id_) or (id_ != "0" and id_.startswith("0")):
        raise AddressError(f"bad decimal id {id_!r} (must be canonical, no leading zeros)")


def _canon_id(cls: Class, raw: str) -> str:
    if cls is Class.scenes or raw.startswith(REF_PREFIX):
        return raw
    if _DECIMAL_ID.match(raw):
        return raw.lstrip("0") or "0"
    raise AddressError(f"bad decimal id {raw!r}")


def parse(text: str) -> Address:
    """`/cls/id[/sub...]` or `/api/<anything>/cls/id[/sub...]` -> Address.

    The username segment is discarded. Anything else raises `AddressError`.
    """
    if not isinstance(text, str) or not text.startswith("/"):
        raise AddressError(f"not an absolute address: {text!r}")
    if text.startswith(V2_PREFIX):
        rest = text[len(V2_PREFIX):].split("/")
        try:
            v2 = Class(rest[0])
        except ValueError:
            raise AddressError(f"unknown v2 class {rest[0]!r}") from None
        if v2 not in V2_CLASSES or len(rest) != 2:
            raise AddressError(f"not a v2 resource address: {text!r}")
        return Address(v2, rest[1])
    segs = text[1:].split("/")
    if segs and segs[0] == "api":
        if len(segs) < 3 or segs[1] == "":
            raise AddressError("'/api/' prefix without username and class")
        segs = segs[2:]
    if any(s == "" for s in segs):
        raise AddressError(f"empty segment in {text!r}")
    if not segs:
        raise AddressError("no class")
    try:
        cls = Class(segs[0])
    except ValueError:
        raise AddressError(f"unknown class {segs[0]!r}") from None
    if cls in V2_CLASSES:
        raise AddressError(f"{cls} is addressed through {V2_PREFIX}")
    if cls is Class.config:
        return Address(cls, "", tuple(segs[1:]))
    if len(segs) < 2:
        raise AddressError(f"{cls} address without id")
    if len(segs[1]) > MAX_ID_LEN:
        raise AddressError(f"id longer than {MAX_ID_LEN} chars")
    return Address(cls, _canon_id(cls, segs[1]), tuple(segs[2:]))


def canonical(addr: Address) -> str:
    """The only serialiser. Two addresses are equal iff their canonical strings are."""
    if addr.cls in V2_CLASSES:
        return V2_PREFIX + addr.cls.value + "/" + addr.id
    parts = [addr.cls.value]
    if addr.cls is not Class.config:
        parts.append(addr.id)
    parts.extend(addr.subpath)
    return "/" + "/".join(parts)


# ---------------------------------------------------------------- schedule localtime
# The five compiled forms. F5 is any of F1..F4 plus a jitter suffix `Ahh:mm:ss` (measured two-sided on
# a bridge). The bridge stores a W mask as 1-3 digits; we emit 3.
_HMS = r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
_DUR = r"\d\d:[0-5]\d:[0-5]\d"
LOCALTIME_FORMS: Mapping[str, re.Pattern[str]] = {
    "F1": re.compile(rf"^W(?P<mask>[0-9]{{1,3}})/T(?P<time>{_HMS})$"),
    "F2": re.compile(rf"^(?P<date>\d{{4}}-[01]\d-[0-3]\d)T(?P<time>{_HMS})$"),
    "F3": re.compile(rf"^R/PT(?P<every>{_DUR})$"),
    "F4": re.compile(rf"^R(?P<times>[0-9]{{2}})/PT(?P<every>{_DUR})$"),
    "F5": re.compile(rf"^(?P<base>.+)A(?P<jitter>{_DUR})$"),
}


@dataclass(frozen=True, slots=True)
class LocaltimeForm:
    """A parsed compiled `localtime`: `form` is F1..F4 (the base); `jitter_s` > 0 makes it F5."""

    form: str
    mask: int | None = None  # F1
    time: str | None = None  # F1 hh:mm:ss, F2 date + time
    every_s: int | None = None  # F3, F4
    times: int | None = None  # F4
    jitter_s: int = 0

    @property
    def one_shot(self) -> bool:
        """F2 and F4 end `disabled` after their last fire (measured on a test bridge)."""
        return self.form in ("F2", "F4")


def _secs(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def localtime_form(text: object) -> LocaltimeForm | None:
    """The ONE parser of a schedule `localtime` in the compiled grammar; None for anything else."""
    if not isinstance(text, str):
        return None
    base: str = text
    jitter = 0
    m5 = LOCALTIME_FORMS["F5"].match(base)
    if m5 is not None:
        jitter = _secs(m5.group("jitter"))
        if jitter == 0:
            return None
        base = m5.group("base")
    if (m := LOCALTIME_FORMS["F1"].match(base)) is not None:
        mask = int(m.group("mask"))
        return LocaltimeForm("F1", mask=mask, time=m.group("time"), jitter_s=jitter) if 1 <= mask <= 127 else None
    if (m := LOCALTIME_FORMS["F2"].match(base)) is not None:
        return LocaltimeForm("F2", time=f"{m.group('date')}T{m.group('time')}", jitter_s=jitter)
    if (m := LOCALTIME_FORMS["F3"].match(base)) is not None:
        every = _secs(m.group("every"))
        return LocaltimeForm("F3", every_s=every, jitter_s=jitter) if every > 0 else None
    if (m := LOCALTIME_FORMS["F4"].match(base)) is not None:
        every, n = _secs(m.group("every")), int(m.group("times"))
        return LocaltimeForm("F4", every_s=every, times=n, jitter_s=jitter) if every > 0 and 1 <= n <= 99 else None
    return None


# ---------------------------------------------------------------- generation-qualified key tokens
# In a schedule's `command.address` ONLY, every whitelist username is tokenised `key:<label>@<hmac8>`
# (two generations of one label stay distinct). Owner fields keep `key:<label-or-hmac8>`.
_GEN_ADDRESS = re.compile(r"^/api/key:(?P<label>[A-Za-z0-9_-]{1,32})@(?P<hmac8>[0-9a-f]{8})/")
_GEN_TOKEN = re.compile(r"^key:(?P<label>[A-Za-z0-9_-]{1,32})@(?P<hmac8>[0-9a-f]{8})$")


def key_token(text: object) -> tuple[str, str] | None:
    """`(label, hmac8)` of a generation-qualified token, given either the token itself
    (`key:sched@1a2b3c4d`) or a schedule command address carrying it (`/api/key:sched@1a2b3c4d/...`).
    The only reader of that string shape; None for anything else."""
    if not isinstance(text, str):
        return None
    m = _GEN_TOKEN.match(text) or _GEN_ADDRESS.match(text)
    return (m.group("label"), m.group("hmac8")) if m else None


def generation_token(label: str, hmac8: str) -> str:
    """The only serialiser of a generation-qualified token (round trip with `key_token`)."""
    tok = f"key:{label}@{hmac8}"
    if key_token(tok) != (label, hmac8):
        raise AddressError(f"not a generation token: {tok!r}")
    return tok


@dataclass(frozen=True, slots=True)
class Resource:
    """One bridge resource as read from v1: class, id and the (tokenised) body."""

    cls: Class
    id: str
    body: Mapping[str, Any] = field(default_factory=dict)

    @property
    def address(self) -> Address:
        return Address(self.cls, self.id, ())
