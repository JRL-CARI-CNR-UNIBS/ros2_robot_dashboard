"""ros2_control types and the pre-switch conflict check."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from .base import Serializable


@dataclass(frozen=True)
class ControllerInfo(Serializable):
    name: str
    type: str
    state: str                                   # active | inactive | unconfigured | finalized
    claimed_interfaces: tuple[str, ...] = ()
    required_command_interfaces: tuple[str, ...] = ()
    required_state_interfaces: tuple[str, ...] = ()
    update_rate: Optional[int] = None            # None when the distro does not report it
    is_chainable: bool = False
    is_chained: bool = False
    # Interfaces exported by chainable controllers (empty when the distro does not report them).
    reference_interfaces: tuple[str, ...] = ()
    exported_state_interfaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class HwInterfaceInfo(Serializable):
    name: str
    kind: str                                    # command | state
    is_available: bool
    is_claimed: bool
    data_type: str = ''
    claimed_by: str = ''


@dataclass(frozen=True)
class HwComponentInfo(Serializable):
    name: str
    type: str                                    # actuator | sensor | system
    plugin: str
    state_id: int
    state_label: str
    command_interfaces: tuple[HwInterfaceInfo, ...] = ()
    state_interfaces: tuple[HwInterfaceInfo, ...] = ()


@dataclass(frozen=True)
class SwitchConflict(Serializable):
    interface: str
    wanted_by: str
    held_by: str
    message: str


@dataclass(frozen=True)
class SwitchPlan(Serializable):
    """What a switch would do: shown in the confirmation dialog."""

    activate: tuple[str, ...]
    deactivate: tuple[str, ...]
    conflicts: tuple[SwitchConflict, ...]
    released: tuple[tuple[str, str], ...]        # (interface, previous owner)
    acquired: tuple[tuple[str, str], ...]        # (interface, new owner)
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.conflicts


# Lifecycle states of hardware components (lifecycle_msgs/State ids).
HW_STATES = {
    'unconfigured': 1,
    'inactive': 2,
    'active': 3,
    'finalized': 4,
}


def plan_switch(controllers: Iterable[ControllerInfo], activate: Iterable[str],
                deactivate: Iterable[str]) -> SwitchPlan:
    """Compute interface ownership changes and conflicts before calling switch_controller."""
    by_name = {c.name: c for c in controllers}
    act = tuple(dict.fromkeys(activate))
    deact = tuple(dict.fromkeys(deactivate))
    warnings = []
    owner: dict[str, str] = {}
    for c in by_name.values():
        if c.state == 'active':
            for itf in c.claimed_interfaces:
                owner[itf] = c.name
    released = []
    for name in deact:
        c = by_name.get(name)
        if c is None:
            warnings.append(f"unknown controller '{name}'")
            continue
        if c.state != 'active':
            warnings.append(f"'{name}' is not active ({c.state})")
        for itf, who in list(owner.items()):
            if who == name:
                released.append((itf, name))
                del owner[itf]
    conflicts = []
    acquired = []
    for name in act:
        c = by_name.get(name)
        if c is None:
            warnings.append(f"unknown controller '{name}'")
            continue
        if c.state == 'active':
            warnings.append(f"'{name}' is already active")
            continue
        if c.state not in ('inactive',):
            warnings.append(f"'{name}' is {c.state}: it must be configured (inactive) first")
        for itf in c.required_command_interfaces:
            holder = owner.get(itf)
            if holder is not None and holder != name:
                conflicts.append(SwitchConflict(
                    itf, name, holder,
                    f"'{name}' needs '{itf}', held by '{holder}' which is not being deactivated"))
            else:
                owner[itf] = name
                acquired.append((itf, name))
    return SwitchPlan(act, deact, tuple(conflicts), tuple(released), tuple(acquired),
                      tuple(warnings))


def interface_owners(controllers: Iterable[ControllerInfo]) -> dict[str, str]:
    owners = {}
    for c in controllers:
        if c.state == 'active':
            for itf in c.claimed_interfaces:
                owners[itf] = c.name
    return owners


# --------------------------------------------------------------------------- graph view

@dataclass(frozen=True)
class GraphPort(Serializable):
    """One interface row of a card. ``side`` is ``in`` (left) or ``out`` (right)."""

    name: str
    side: str
    kind: str                                    # command | state | reference | exported_state
    available: Optional[bool] = None
    claimed: Optional[bool] = None
    connected: bool = False


@dataclass(frozen=True)
class GraphNode(Serializable):
    id: str                                      # ctrl:<name> | hw:<name>
    kind: str                                    # controller | component
    name: str
    type: str
    state: str
    ports: tuple[GraphPort, ...] = ()

    def port(self, name: str, side: str) -> Optional[GraphPort]:
        for p in self.ports:
            if p.name == name and p.side == side:
                return p
        return None


@dataclass(frozen=True)
class GraphEdge(Serializable):
    src: str
    dst: str
    interface: str
    kind: str                                    # command | state
    active: bool                                 # the controller using it is active


@dataclass(frozen=True)
class ControlGraph(Serializable):
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()

    def node(self, node_id: str) -> Optional[GraphNode]:
        for n in self.nodes:
            if n.id == node_id:
                return n
        return None


HARDWARE_FALLBACK = 'hardware'


def _prefix_owner(name: str, controller_names: Iterable[str]) -> Optional[str]:
    """Controller whose name prefixes the interface (longest match), e.g. ``pid/joint1/vel``."""
    best = None
    for c in controller_names:
        if name.startswith(c + '/') and (best is None or len(c) > len(best)):
            best = c
    return best


def build_control_graph(controllers: Iterable[ControllerInfo],
                        interfaces: Iterable[HwInterfaceInfo] = (),
                        components: Iterable[HwComponentInfo] = ()) -> ControlGraph:
    """Controllers and hardware components as nodes, interfaces as edges.

    Command edges go from a controller to the owner of the command interface (a
    hardware component, or a chainable controller exporting it as a reference
    interface). State edges go from the owner of the state interface (a component or
    a controller exporting it) to the controller reading it. Older distros do not
    report exported interfaces: an interface whose name starts with ``<controller>/``
    is then attributed to that controller. Interfaces that no component reports are
    attributed to a ``hardware`` node.
    """
    ctrls = sorted(controllers, key=lambda c: c.name)
    comps = sorted(components, key=lambda c: c.name)
    itfs = list(interfaces)
    names = [c.name for c in ctrls]
    status: dict[tuple[str, str], HwInterfaceInfo] = {}
    for comp in comps:
        for i in comp.command_interfaces + comp.state_interfaces:
            status[(i.kind, i.name)] = i
    for i in itfs:                                # the global list has the claimed flags
        status[(i.kind, i.name)] = i

    cmd_owner: dict[str, str] = {}
    state_owner: dict[str, str] = {}
    refs: dict[str, list[str]] = {n: list(c.reference_interfaces) for n, c in zip(names, ctrls)}
    exps: dict[str, list[str]] = {n: list(c.exported_state_interfaces)
                                  for n, c in zip(names, ctrls)}
    for comp in comps:
        for i in comp.command_interfaces:
            cmd_owner[i.name] = f'hw:{comp.name}'
        for i in comp.state_interfaces:
            state_owner[i.name] = f'hw:{comp.name}'
    for c in ctrls:
        for r in c.reference_interfaces:
            cmd_owner.setdefault(r, f'ctrl:{c.name}')
        for e in c.exported_state_interfaces:
            state_owner.setdefault(e, f'ctrl:{c.name}')
    fallback_cmd: list[HwInterfaceInfo] = []
    fallback_state: list[HwInterfaceInfo] = []
    for i in itfs:
        owners = cmd_owner if i.kind == 'command' else state_owner
        if i.name in owners:
            continue
        ctrl = _prefix_owner(i.name, names)
        if ctrl is not None:
            owners[i.name] = f'ctrl:{ctrl}'
            (refs if i.kind == 'command' else exps)[ctrl].append(i.name)
        else:
            owners[i.name] = f'hw:{HARDWARE_FALLBACK}'
            (fallback_cmd if i.kind == 'command' else fallback_state).append(i)

    edges: list[GraphEdge] = []
    for c in ctrls:
        active = c.state == 'active'
        for itf in dict.fromkeys(c.required_command_interfaces + c.claimed_interfaces):
            owner = cmd_owner.get(itf) or (f'ctrl:{p}' if (p := _prefix_owner(itf, names))
                                           and p != c.name else None)
            if owner and owner != f'ctrl:{c.name}':
                edges.append(GraphEdge(f'ctrl:{c.name}', owner, itf, 'command', active))
        for itf in c.required_state_interfaces:
            owner = state_owner.get(itf) or (f'ctrl:{p}' if (p := _prefix_owner(itf, names))
                                             and p != c.name else None)
            if owner and owner != f'ctrl:{c.name}':
                edges.append(GraphEdge(owner, f'ctrl:{c.name}', itf, 'state', active))
    connected_out = {(e.src, e.interface) for e in edges}
    connected_in = {(e.dst, e.interface) for e in edges}

    def port(node_id: str, name: str, side: str, kind: str, hw_kind: str = '') -> GraphPort:
        st = status.get((hw_kind, name)) if hw_kind else None
        conn = (node_id, name) in (connected_in if side == 'in' else connected_out)
        return GraphPort(name, side, kind, st.is_available if st else None,
                         st.is_claimed if st else None, conn)

    nodes: list[GraphNode] = []
    for c in ctrls:
        nid = f'ctrl:{c.name}'
        ports = [port(nid, r, 'in', 'reference', 'command') for r in dict.fromkeys(refs[c.name])]
        ports += [port(nid, s, 'in', 'state', 'state') for s in c.required_state_interfaces]
        ports += [port(nid, i, 'out', 'command', 'command') for i in
                  dict.fromkeys(c.required_command_interfaces + c.claimed_interfaces)]
        ports += [port(nid, e, 'out', 'exported_state', 'state')
                  for e in dict.fromkeys(exps[c.name])]
        nodes.append(GraphNode(nid, 'controller', c.name, c.type, c.state, tuple(ports)))
    for comp in comps:
        nid = f'hw:{comp.name}'
        ports = [port(nid, i.name, 'in', 'command', 'command') for i in comp.command_interfaces]
        ports += [port(nid, i.name, 'out', 'state', 'state') for i in comp.state_interfaces]
        nodes.append(GraphNode(nid, 'component', comp.name, comp.type, comp.state_label,
                               tuple(ports)))
    if fallback_cmd or fallback_state:
        nid = f'hw:{HARDWARE_FALLBACK}'
        ports = [port(nid, i.name, 'in', 'command', 'command') for i in fallback_cmd]
        ports += [port(nid, i.name, 'out', 'state', 'state') for i in fallback_state]
        nodes.append(GraphNode(nid, 'component', HARDWARE_FALLBACK, '', '', tuple(ports)))
    known = {n.id for n in nodes}
    edges = [e for e in edges if e.src in known and e.dst in known]
    return ControlGraph(tuple(nodes), tuple(edges))


def layer_graph(graph: ControlGraph, sweeps: int = 4) -> dict[str, tuple[int, int]]:
    """Columns from left to right: controllers by chaining depth, then the hardware
    components, then the controllers that only read states (broadcasters).

    Returns ``{node_id: (column, row)}``; rows are ordered to reduce crossings
    (barycentre heuristic).
    """
    nodes = {n.id: n for n in graph.nodes}
    cmd_in: dict[str, set[str]] = {n: set() for n in nodes}
    cmd_out: dict[str, set[str]] = {n: set() for n in nodes}
    for e in graph.edges:
        if e.kind == 'command':
            cmd_out[e.src].add(e.dst)
            cmd_in[e.dst].add(e.src)
    ctrls = [n for n in nodes if nodes[n].kind == 'controller']
    depth: dict[str, int] = {}

    def d(n: str, seen: frozenset = frozenset()) -> int:
        if n in depth:
            return depth[n]
        ups = [u for u in cmd_in[n] if nodes[u].kind == 'controller' and u not in seen]
        v = 1 + max((d(u, seen | {n}) for u in ups), default=-1)
        depth[n] = v
        return v

    for n in ctrls:
        d(n)
    readers = {n for n in ctrls if not cmd_out[n] and not cmd_in[n] and
               any(e.dst == n for e in graph.edges)}
    max_ctrl = max((depth[n] for n in ctrls if n not in readers), default=-1)
    col: dict[str, int] = {}
    for n in ctrls:
        col[n] = depth[n] if n not in readers else max_ctrl + 2
    for n in nodes:
        if nodes[n].kind != 'controller':
            col[n] = max_ctrl + 1
    # Compact the columns (no empty ones).
    used = sorted(set(col.values()))
    remap = {c: i for i, c in enumerate(used)}
    col = {n: remap[c] for n, c in col.items()}

    neigh: dict[str, set[str]] = {n: set() for n in nodes}
    for e in graph.edges:
        neigh[e.src].add(e.dst)
        neigh[e.dst].add(e.src)
    columns: dict[int, list[str]] = {}
    for n in sorted(nodes):
        columns.setdefault(col[n], []).append(n)
    row = {n: i for c in columns.values() for i, n in enumerate(c)}
    order = sorted(columns)
    for s in range(sweeps):
        seq = order if s % 2 == 0 else list(reversed(order))
        for c in seq:
            def bary(n: str) -> float:
                ns = [row[m] for m in neigh[n] if col[m] != c]
                return sum(ns) / len(ns) if ns else row[n]
            columns[c].sort(key=lambda n: (bary(n), n))
            for i, n in enumerate(columns[c]):
                row[n] = i
    return {n: (col[n], row[n]) for n in nodes}
