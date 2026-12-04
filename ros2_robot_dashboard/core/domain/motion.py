"""Motion planning types for the teach pendant (MoveIt): planning groups from the SRDF,
Cartesian targets, IK solution choice, planned trajectories and saved waypoints."""

from __future__ import annotations

import math
import random
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

from .base import Serializable
from .robot import JointInfo, RobotModel
from .tf import quaternion_to_rpy, rpy_to_quaternion


@dataclass(frozen=True)
class PlanningGroup(Serializable):
    name: str
    joints: tuple[str, ...]                     # movable joints, from base to tip
    base_link: str = ''
    tip_link: str = ''                          # default IK link
    named_states: tuple[tuple[str, tuple[tuple[str, float], ...]], ...] = ()

    def named_state(self, name: str) -> Optional[dict[str, float]]:
        for n, values in self.named_states:
            if n == name:
                return dict(values)
        return None


@dataclass(frozen=True)
class CartesianPose(Serializable):
    frame: str
    position: tuple[float, float, float]
    orientation: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)   # x y z w

    @property
    def rpy(self) -> tuple[float, float, float]:
        return quaternion_to_rpy(*self.orientation)

    @classmethod
    def from_rpy(cls, frame: str, xyz: Sequence[float], rpy: Sequence[float]) -> 'CartesianPose':
        return cls(frame, (float(xyz[0]), float(xyz[1]), float(xyz[2])),
                   rpy_to_quaternion(*[float(v) for v in rpy]))


@dataclass(frozen=True)
class IkResult(Serializable):
    """Distinct IK solutions sorted by distance from the current joints."""

    solutions: tuple[tuple[tuple[str, float], ...], ...]
    distances: tuple[float, ...]
    attempts: int
    errors: tuple[str, ...] = ()

    @property
    def best(self) -> Optional[dict[str, float]]:
        return dict(self.solutions[0]) if self.solutions else None


@dataclass(frozen=True)
class PlannedTrajectory(Serializable):
    plan_id: str
    group: str
    joint_names: tuple[str, ...]
    times: tuple[float, ...]
    positions: tuple[tuple[float, ...], ...]
    start: tuple[tuple[str, float], ...] = ()      # joints when the plan was made
    planning_time: float = 0.0

    @property
    def duration(self) -> float:
        return self.times[-1] if self.times else 0.0

    @property
    def goal(self) -> dict[str, float]:
        return dict(zip(self.joint_names, self.positions[-1])) if self.positions else {}


@dataclass(frozen=True)
class Waypoint(Serializable):
    """A saved target: joint positions (``joints``) or a Cartesian pose (``pose``)."""

    name: str
    group: str
    joints: tuple[tuple[str, float], ...] = ()
    pose: Optional[CartesianPose] = None
    ik_link: str = ''


# --------------------------------------------------------------------------- SRDF

def _chain(model: RobotModel, base: str, tip: str) -> list[JointInfo]:
    by_child = {j.child: j for j in model.joints}
    out: list[JointInfo] = []
    link = tip
    seen = set()
    while link != base:
        j = by_child.get(link)
        if j is None or link in seen:
            raise ValueError(f"no kinematic chain from '{base}' to '{tip}'")
        seen.add(link)
        out.append(j)
        link = j.parent
    return list(reversed(out))


def parse_srdf(xml_text: str, model: Optional[RobotModel] = None) -> list[PlanningGroup]:
    """Planning groups of an SRDF, with their movable joints and named states.

    ``chain`` and ``link`` elements need the URDF ``model`` to be resolved into joints.
    Raises ``ValueError`` for invalid XML.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f'invalid SRDF: {exc}') from None
    joints_by_name = {j.name: j for j in model.joints} if model else {}
    by_child = {j.child: j for j in model.joints} if model else {}
    raw: dict[str, ET.Element] = {g.get('name', ''): g for g in root.findall('group')}
    cache: dict[str, tuple[list[str], str, str]] = {}

    def resolve(name: str, stack: tuple = ()) -> tuple[list[str], str, str]:
        if name in cache:
            return cache[name]
        g = raw.get(name)
        if g is None or name in stack:
            return [], '', ''
        names: list[str] = []
        base = tip = ''
        for el in g:
            if el.tag == 'joint':
                names.append(el.get('name', ''))
            elif el.tag == 'chain' and model is not None:
                base, tip = el.get('base_link', ''), el.get('tip_link', '')
                try:
                    names += [j.name for j in _chain(model, base, tip)]
                except ValueError:
                    pass
            elif el.tag == 'link' and model is not None:
                j = by_child.get(el.get('name', ''))
                if j is not None:
                    names.append(j.name)
            elif el.tag == 'group':
                sub, b, t = resolve(el.get('name', ''), stack + (name,))
                names += sub
                base, tip = base or b, tip or t
        names = list(dict.fromkeys(n for n in names if n))
        if model is not None:
            names = [n for n in names if n in joints_by_name and joints_by_name[n].is_movable]
            if names and not tip:
                tip = joints_by_name[names[-1]].child
            if names and not base:
                base = joints_by_name[names[0]].parent
        cache[name] = (names, base, tip)
        return cache[name]

    states: dict[str, list] = {}
    for st in root.findall('group_state'):
        values = []
        for j in st.findall('joint'):
            try:
                values.append((j.get('name', ''), float(j.get('value', '').split()[0])))
            except (ValueError, IndexError):
                continue
        states.setdefault(st.get('group', ''), []).append((st.get('name', ''), tuple(values)))
    groups = []
    for name in raw:
        joints, base, tip = resolve(name)
        groups.append(PlanningGroup(name, tuple(joints), base, tip, tuple(states.get(name, ()))))
    return groups


# --------------------------------------------------------------------------- IK helpers

def joint_bounds(info: Optional[JointInfo]) -> tuple[float, float]:
    if info is None or info.type == 'continuous':
        return -math.pi, math.pi
    lo, hi = info.limits.lower, info.limits.upper
    if lo is None or hi is None or not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
        return (-math.pi, math.pi) if info.is_rotational else (-1.0, 1.0)
    return lo, hi


def random_seed(joints: Iterable[str], model: Optional[RobotModel],
                rng: Optional[random.Random] = None) -> dict[str, float]:
    rng = rng or random.Random()
    out = {}
    for j in joints:
        lo, hi = joint_bounds(model.joint(j) if model else None)
        out[j] = rng.uniform(lo, hi)
    return out


def unwrap_continuous(solution: dict[str, float], reference: dict[str, float],
                      model: Optional[RobotModel]) -> dict[str, float]:
    """Continuous joints: pick the 2π-equivalent value closest to the reference."""
    out = dict(solution)
    for j, v in solution.items():
        info = model.joint(j) if model else None
        if info is not None and info.type == 'continuous' and j in reference:
            r = reference[j]
            out[j] = v + 2 * math.pi * round((r - v) / (2 * math.pi))
    return out


def joint_distance(a: dict[str, float], b: dict[str, float],
                   joints: Optional[Iterable[str]] = None) -> float:
    names = list(joints) if joints is not None else [k for k in a if k in b]
    return math.sqrt(sum((a[j] - b[j]) ** 2 for j in names if j in a and j in b))


def rank_solutions(solutions: Iterable[dict[str, float]], current: dict[str, float],
                   joints: Sequence[str], model: Optional[RobotModel] = None,
                   tolerance: float = 1e-3) -> tuple[list[dict[str, float]], list[float]]:
    """Unwrap, remove duplicates and sort by distance from ``current``."""
    uniq: list[dict[str, float]] = []
    for s in solutions:
        s = unwrap_continuous({j: s[j] for j in joints if j in s}, current, model)
        if len(s) != len(joints):
            continue
        if any(max(abs(s[j] - u[j]) for j in joints) < tolerance for u in uniq):
            continue
        uniq.append(s)
    dist = [joint_distance(s, current, joints) for s in uniq]
    order = sorted(range(len(uniq)), key=lambda i: dist[i])
    return [uniq[i] for i in order], [dist[i] for i in order]


def within_limits(values: dict[str, float], model: Optional[RobotModel],
                  margin: float = 1e-6) -> list[str]:
    """Names of the joints outside their URDF limits."""
    bad = []
    for j, v in values.items():
        info = model.joint(j) if model else None
        if info is None or info.type == 'continuous':
            continue
        lo, hi = info.limits.lower, info.limits.upper
        if lo is not None and hi is not None and hi > lo and not (lo - margin <= v <= hi + margin):
            bad.append(j)
    return bad


# --------------------------------------------------------------------------- waypoints

def waypoint_to_dict(w: Waypoint) -> dict:
    d: dict = {'name': w.name, 'group': w.group}
    if w.joints:
        d['joints'] = {k: float(v) for k, v in w.joints}
    if w.pose is not None:
        d['pose'] = {'frame': w.pose.frame, 'position': list(w.pose.position),
                     'orientation': list(w.pose.orientation)}
        if w.ik_link:
            d['ik_link'] = w.ik_link
    return d


def waypoint_from_dict(d: dict) -> Waypoint:
    if not isinstance(d, dict) or not d.get('name'):
        raise ValueError(f'invalid waypoint: {d!r}')
    pose = None
    p = d.get('pose')
    if p:
        pos = [float(v) for v in p.get('position', [0, 0, 0])]
        ori = [float(v) for v in p.get('orientation', [0, 0, 0, 1])]
        if len(pos) != 3 or len(ori) != 4:
            raise ValueError(f"waypoint '{d['name']}': bad pose")
        pose = CartesianPose(str(p.get('frame', '')), tuple(pos), tuple(ori))
    joints = tuple((str(k), float(v)) for k, v in (d.get('joints') or {}).items())
    if not joints and pose is None:
        raise ValueError(f"waypoint '{d['name']}' has neither joints nor pose")
    return Waypoint(str(d['name']), str(d.get('group', '')), joints, pose,
                    str(d.get('ik_link', '')))


@dataclass
class MotionOptions:
    """Planner settings sent with each request."""

    velocity_scaling: float = 0.1
    acceleration_scaling: float = 0.1
    planning_time_s: float = 5.0
    planning_attempts: int = 1
    planner_id: str = ''
    pipeline_id: str = ''
    ik_attempts: int = 20
    ik_timeout_s: float = 0.1
    avoid_collisions: bool = True
    extra: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- planners

@dataclass(frozen=True)
class PlannerPipeline(Serializable):
    id: str                                      # pipeline_id of MotionPlanRequest
    name: str = ''
    planners: tuple[str, ...] = ()               # planner_id values
    default_planner: str = ''


@dataclass(frozen=True)
class PlannerCatalog(Serializable):
    pipelines: tuple[PlannerPipeline, ...] = ()
    default_pipeline: str = ''

    def pipeline(self, pid: str) -> Optional[PlannerPipeline]:
        for p in self.pipelines:
            if p.id == pid:
                return p
        return None


def merge_planners(interfaces: Iterable[tuple[str, str, Sequence[str]]],
                   group_configs: Optional[dict[str, Sequence[str]]] = None,
                   pipeline_ids: Iterable[str] = (),
                   defaults: Optional[dict[str, str]] = None,
                   default_pipeline: str = '') -> PlannerCatalog:
    """Planner catalog from ``query_planner_interface`` and the move_group parameters.

    ``interfaces``: ``(name, pipeline_id, planner_ids)`` as reported by move_group.
    ``group_configs``: per pipeline, the ``<pipeline>.<group>.planner_configs`` list
    (the OMPL configurations usable by the group; the global ``planner_configs`` are
    not, unless the group lists them). ``pipeline_ids`` (the ``planning_pipelines``
    parameter) adds pipelines the query did not report; ``defaults`` maps a pipeline to
    its default planner, which is listed first.
    """
    group_configs = group_configs or {}
    defaults = defaults or {}
    order: list[str] = []
    names: dict[str, str] = {}
    planners: dict[str, list[str]] = {}

    def add(pid: str, ids: Iterable[str]) -> None:
        if pid not in planners:
            order.append(pid)
            planners[pid] = []
        planners[pid] += [i for i in ids if i and i not in planners[pid]]

    for name, pid, ids in interfaces:
        names[pid] = name
        add(pid, ids)
    for pid in pipeline_ids:
        if pid:
            add(pid, ())
    for pid, ids in group_configs.items():
        if pid in planners:
            add(pid, ids)
    pipes = []
    for pid in order:
        d = defaults.get(pid, '')
        lst = planners[pid]
        if d and d in lst:
            lst = [d] + [x for x in lst if x != d]
        pipes.append(PlannerPipeline(pid, names.get(pid, pid), tuple(lst), d))
    return PlannerCatalog(tuple(pipes), default_pipeline)
