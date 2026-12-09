"""Configurable CDC synchronizer helpers for Regbank parity fault injection."""

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from uhdl import AnyConstant, Component, Input, Output, Parameter, Reg, UInt, Wire
from uhdl.core.Terminal import Terminal


VALID_PARITY_INJECT_MODES = ("comparator_bist", "legacy")
DEFAULT_PARITY_INJECT_MODE = "comparator_bist"
DEFAULT_PARITY_INJECT_PORT = "parity_err_inject"
DEFAULT_PARITY_INJECT_SYNC = "2ff"

ENV_PARITY_INJECT_MODE = "ADDR_PLANNER_PARITY_INJECT_MODE"
ENV_PARITY_INJECT_PORT = "ADDR_PLANNER_PARITY_INJECT_PORT"
ENV_PARITY_INJECT_SYNC = "ADDR_PLANNER_PARITY_INJECT_SYNC"

_VERILOG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

_DEFAULT_PORT_MAP = {
    "data": "D",
    "clk": "CP",
    "rst": "RSTN",
    "out": "Q",
}


def _validate_identifier(name: Any, label: str) -> str:
    if not isinstance(name, str) or not _VERILOG_IDENT_RE.match(name):
        raise ValueError(f"{label} must be a valid Verilog identifier, got {name!r}")
    return name


def _format_param_value(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ValueError(f"Unsupported CDC sync parameter value: {value!r}")


def _validate_tie_bit(value: Any, port_name: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ValueError(f"Tie value for port {port_name!r} must be 0 or 1, got {value!r}")


@dataclass(frozen=True)
class CdcSyncCellConfig:
    """Vendor-agnostic specification for an external 1-bit CDC synchronizer cell."""

    module_name: str
    instance_name: Optional[str] = None
    parameters: Dict[str, Any] = field(default_factory=dict)
    ports: Dict[str, Optional[str]] = field(default_factory=lambda: dict(_DEFAULT_PORT_MAP))
    tie_ports: Dict[str, int] = field(default_factory=dict)
    port_order: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        _validate_identifier(self.module_name, "module_name")
        if self.instance_name is not None:
            _validate_identifier(self.instance_name, "instance_name")

        merged_ports: Dict[str, Optional[str]] = dict(_DEFAULT_PORT_MAP)
        if self.ports is not None:
            if not isinstance(self.ports, Mapping):
                raise ValueError("ports must be a mapping")
            unknown_keys = set(self.ports.keys()) - set(_DEFAULT_PORT_MAP.keys())
            if unknown_keys:
                raise ValueError(f"Unsupported CDC sync port roles: {sorted(unknown_keys)}")
            merged_ports.update(self.ports)

        for role in ("data", "clk", "out"):
            _validate_identifier(merged_ports.get(role), f"ports[{role!r}]")
        if merged_ports.get("rst") is not None:
            _validate_identifier(merged_ports["rst"], "ports['rst']")

        clean_params: Dict[str, str] = {}
        for k, v in (self.parameters or {}).items():
            _validate_identifier(k, "parameter name")
            clean_params[k] = _format_param_value(v)

        clean_ties: Dict[str, int] = {}
        for k, v in (self.tie_ports or {}).items():
            _validate_identifier(k, "tie port name")
            clean_ties[k] = _validate_tie_bit(v, k)

        expected_ports = [merged_ports["data"]]
        expected_ports.extend(clean_ties.keys())
        expected_ports.append(merged_ports["clk"])
        if merged_ports["rst"] is not None:
            expected_ports.append(merged_ports["rst"])
        expected_ports.append(merged_ports["out"])

        if len(set(expected_ports)) != len(expected_ports):
            raise ValueError(f"Duplicate port names in CDC sync cell config: {expected_ports}")

        if self.port_order is not None:
            order = tuple(_validate_identifier(p, "port_order entry") for p in self.port_order)
            if len(set(order)) != len(order) or set(order) != set(expected_ports):
                raise ValueError(
                    f"port_order {list(order)} must contain the exact ports {expected_ports}"
                )
        else:
            order = tuple(expected_ports)

        object.__setattr__(self, "parameters", clean_params)
        object.__setattr__(self, "ports", merged_ports)
        object.__setattr__(self, "tie_ports", clean_ties)
        object.__setattr__(self, "port_order", order)

    @property
    def default_instance_name(self) -> str:
        return self.instance_name or f"u_{self.module_name}"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "CdcSyncCellConfig":
        if not isinstance(data, Mapping):
            raise ValueError("CDC sync cell configuration must be a mapping")
        allowed = {"module_name", "instance_name", "parameters", "ports", "tie_ports", "port_order"}
        unknown = set(data.keys()) - allowed
        if unknown:
            raise ValueError(f"Unknown CDC sync cell config keys: {sorted(unknown)}")
        if "module_name" not in data:
            raise ValueError("CDC sync cell config requires 'module_name'")
        port_order = data.get("port_order")
        return cls(
            module_name=data["module_name"],
            instance_name=data.get("instance_name"),
            parameters=dict(data.get("parameters") or {}),
            ports=dict(data.get("ports") or {}),
            tie_ports=dict(data.get("tie_ports") or {}),
            port_order=tuple(port_order) if port_order is not None else None,
        )

    @classmethod
    def from_json(cls, raw: str) -> "CdcSyncCellConfig":
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for CDC sync cell config: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise ValueError("CDC sync cell JSON config must decode to a JSON object")
        return cls.from_mapping(parsed)


class _ExternalCellOutput(Output):
    """Output port for an external blackbox cell.

    Always declares and connects its dedicated outer wire (`u_<inst>_<port>`)
    so single-fanout assignments to a parent Wire never emit undeclared nets.
    """

    @property
    def verilog_inst(self):
        return [f".{self.name_before_component}({self.name_until_component})"]

    @property
    def verilog_outer_def_as_list_io(self):
        width = "" if self.attribute.width == 1 else f"[{self.attribute.width - 1}:0]"
        return ["wire", width, self.name_until_component]


class ExternalCdcSyncCell(Component):
    """Blackbox UHDL wrapper for a parameterized external 1-bit CDC sync cell."""

    def __init__(self, spec: CdcSyncCellConfig):
        super().__init__()
        self._ext_module_name = spec.module_name
        self._spec = spec

        for param_name, param_val in spec.parameters.items():
            self.set(param_name, Parameter(AnyConstant(param_val)))

        out_port = spec.ports["out"]
        for port_name in spec.port_order:
            if port_name == out_port:
                self.set(port_name, _ExternalCellOutput(UInt(1)))
            else:
                self.set(port_name, Input(UInt(1)))

    @property
    def module_name(self):
        return self._ext_module_name

    def _create_this_vfile(self, path):
        pass

    def _generate_filelist_core(self, prefix=""):
        return []

    def _run_lint_single_lvl(self, is_top=False):
        if not is_top:
            for lvalue in self.input_list:
                if lvalue.rvalue is None:
                    Terminal.lint_unconnect(lvalue)


def resolve_parity_inject_mode(explicit: Optional[str], cfg: Any) -> str:
    raw = explicit
    if raw is None:
        raw = getattr(cfg, "parity_inject_mode", None)
    if raw is None:
        raw = os.environ.get(ENV_PARITY_INJECT_MODE)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_PARITY_INJECT_MODE
    mode = str(raw).strip().lower()
    if mode not in VALID_PARITY_INJECT_MODES:
        raise ValueError(
            f"Unsupported parity_inject_mode {raw!r}; expected one of {VALID_PARITY_INJECT_MODES}"
        )
    return mode


def resolve_parity_inject_port(explicit: Optional[str], cfg: Any) -> str:
    raw = explicit
    if raw is None:
        raw = getattr(cfg, "parity_inject_port", None)
    if raw is None:
        raw = os.environ.get(ENV_PARITY_INJECT_PORT)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_PARITY_INJECT_PORT
    return _validate_identifier(raw.strip(), "parity_inject_port")


def resolve_parity_inject_sync(
    explicit: Any,
    cfg: Any,
    mode: str,
) -> Union[str, CdcSyncCellConfig]:
    raw = explicit
    if raw is None:
        raw = getattr(cfg, "parity_inject_sync", None)
    if raw is None:
        env_raw = os.environ.get(ENV_PARITY_INJECT_SYNC)
        if env_raw is not None and env_raw.strip():
            raw = env_raw.strip()

    if raw is None:
        return "none" if mode == "legacy" else DEFAULT_PARITY_INJECT_SYNC

    if isinstance(raw, CdcSyncCellConfig):
        return raw
    if isinstance(raw, Mapping):
        return CdcSyncCellConfig.from_mapping(raw)
    if isinstance(raw, str):
        token = raw.strip()
        lower = token.lower()
        if lower in ("2ff", "none"):
            return lower
        if token.startswith("{"):
            return CdcSyncCellConfig.from_json(token)
        raise ValueError(
            f"Unsupported parity_inject_sync {raw!r}; expected '2ff', 'none', "
            "a CdcSyncCellConfig, a dict, or a JSON object string"
        )
    raise ValueError(f"Unsupported parity_inject_sync type: {type(raw).__name__}")


def build_parity_inject_sync(
    parent: Component,
    src_sig,
    clk,
    rst,
    sync_cfg: Union[str, CdcSyncCellConfig],
    port_name: str,
    rst_suffix: str = "",
):
    """Create synchronizer logic for `src_sig` and return the synchronized 1-bit signal."""
    if sync_cfg == "none":
        return src_sig

    if sync_cfg == "2ff":
        stage0 = parent.set(f"{port_name}_sync_d0{rst_suffix}", Reg(UInt(1), clk, rst))
        stage0 += src_sig
        stage1 = parent.set(f"{port_name}_ff{rst_suffix}", Reg(UInt(1), clk, rst))
        stage1 += stage0
        return stage1

    if isinstance(sync_cfg, CdcSyncCellConfig):
        inst_name = f"{sync_cfg.default_instance_name}{rst_suffix}"
        cell = parent.set(inst_name, ExternalCdcSyncCell(sync_cfg))

        getattr(cell, sync_cfg.ports["data"]).__iadd__(src_sig)
        for tie_port, tie_val in sync_cfg.tie_ports.items():
            getattr(cell, tie_port).__iadd__(UInt(1, tie_val))
        getattr(cell, sync_cfg.ports["clk"]).__iadd__(clk)
        if sync_cfg.ports["rst"] is not None:
            getattr(cell, sync_cfg.ports["rst"]).__iadd__(rst)

        synced = parent.set(f"{port_name}_ff{rst_suffix}", Wire(UInt(1)))
        synced += getattr(cell, sync_cfg.ports["out"])
        return synced

    raise ValueError(f"Unsupported resolved parity_inject_sync: {sync_cfg!r}")
