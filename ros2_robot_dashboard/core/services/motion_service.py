"""MotionService: teach pendant backend on top of a running MoveIt ``move_group``.

Uses only the standard ``move_group`` interfaces, so it works with any robot:

- ``<ns>/plan_kinematic_path`` (GetMotionPlan): plan from the current state to joint goals;
- ``<ns>/compute_ik`` (GetPositionIK): called with several seeds (the current joints and
  random ones); the distinct solutions are sorted by distance from the current joints;
- ``<ns>/compute_fk`` (GetPositionFK): the current pose of a link;
- ``<ns>/execute_trajectory`` (ExecuteTrajectory action): run a plan, cancel to stop.

Planning groups and named states come from the ``robot_description_semantic``
parameter of the move_group node.
"""

from __future__ import annotations

import itertools
import random
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Optional

from ..domain.events import Event
from ..domain.motion import (CartesianPose, IkResult, MotionOptions, PlannedTrajectory,
                             PlannerCatalog, PlanningGroup, Waypoint, merge_planners, parse_srdf,
                             random_seed, rank_solutions, waypoint_from_dict, waypoint_to_dict)
from ..domain.robot import RobotModel, parse_urdf
from ..futures import gather, then, try_set_exception, try_set_result
from ..runtime import BaseService


@dataclass(frozen=True)
class MotionStatus(Event):
    # idle | planning | planned | executing | succeeded | failed | stopped
    state: str
    message: str = ''
    plan_id: str = ''


@dataclass(frozen=True)
class MoveGroupInfo(Event):
    """What the teach pendant needs from move_group (published after ``load``)."""

    node: str
    groups: tuple[PlanningGroup, ...]
    planning_frame: str
    model: Optional[RobotModel] = None
    error: str = ''


class MotionError(RuntimeError):
    pass


def _error_names() -> dict[int, str]:
    try:
        from moveit_msgs.msg import MoveItErrorCodes
    except ImportError:
        return {}
    return {v: k for k, v in vars(MoveItErrorCodes).items()
            if k.isupper() and isinstance(v, int)}


def srdf_planning_frame(xml: str) -> str:
    """Parent frame of the SRDF virtual joint ('' if none)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ''
    vj = root.find('virtual_joint')
    return vj.get('parent_frame', '') if vj is not None else ''


class MotionService(BaseService):
    name = 'motion'

    def __init__(self, rt):
        super().__init__(rt)
        self._plans: dict[str, tuple[PlannedTrajectory, Any]] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._action_client = None
        self._goal = None
        self._info: Optional[MoveGroupInfo] = None
        self._event_pub = None
        self._codes: Optional[dict[int, str]] = None

    def stop(self) -> None:
        if self._goal is not None:
            try:
                self._goal.cancel_goal_async()
            except Exception:  # noqa: BLE001
                pass
        if self._action_client is not None:
            try:
                self._action_client.destroy()
            except Exception:  # noqa: BLE001
                pass
            self._action_client = None

    # ----------------------------------------------------------------- names

    @property
    def namespace(self) -> str:
        return str(self.config.get('motion.namespace', '') or '').rstrip('/')

    def _name(self, base: str) -> str:
        return f'{self.namespace}/{base}'

    @property
    def move_group_node(self) -> str:
        return str(self.config.get('motion.move_group_node', '/move_group'))

    def available(self) -> bool:
        """True when the graph shows move_group's planning service."""
        snap = self.rt.graph.snapshot() if self.rt.has_service('graph') else None
        if snap is None:
            return False
        name = self._name('plan_kinematic_path')
        return any(s.name == name for s in snap.services)

    def info(self) -> Optional[MoveGroupInfo]:
        return self._info

    def default_options(self) -> MotionOptions:
        c = self.config
        return MotionOptions(
            velocity_scaling=float(c.get('motion.velocity_scaling', 0.1)),
            acceleration_scaling=float(c.get('motion.acceleration_scaling', 0.1)),
            planning_time_s=float(c.get('motion.planning_time_s', 5.0)),
            planning_attempts=int(c.get('motion.planning_attempts', 1)),
            planner_id=str(c.get('motion.planner_id', '')),
            pipeline_id=str(c.get('motion.pipeline_id', '')),
            ik_attempts=int(c.get('motion.ik_attempts', 20)),
            ik_timeout_s=float(c.get('motion.ik_timeout_s', 0.1)),
            avoid_collisions=bool(c.get('motion.avoid_collisions', True)))

    def error_name(self, code: int) -> str:
        if self._codes is None:
            self._codes = _error_names()
        return self._codes.get(int(code), str(code))

    # ----------------------------------------------------------------- model

    def load(self) -> Future:
        """Future of :class:`MoveGroupInfo` (groups from the SRDF); also published."""
        node = self.move_group_node
        out: Future = Future()
        srdf_f = self.rt.params.get_value(node, 'robot_description_semantic')
        urdf_f = self.rt.params.get_value(node, 'robot_description')

        def safe(f: Future) -> Future:
            o: Future = Future()
            f.add_done_callback(lambda x: try_set_result(o, None if x.exception() else
                                                         x.result()))
            return o

        def done(f: Future) -> None:
            exc = f.exception()
            if exc is not None:
                info = MoveGroupInfo(node=node, groups=(), planning_frame='',
                                     error=f'cannot read robot_description_semantic from {node}: '
                                     f'{exc}')
                self._info = info
                self.publish(info)
                try_set_exception(out, MotionError(info.error))
                return
            srdf, urdf = f.result()
            model = None
            if isinstance(urdf, str) and urdf:
                try:
                    model = parse_urdf(urdf, f'parameter {node}')
                except ValueError:
                    model = None
            if model is None and self.rt.has_service('robot'):
                model = self.rt.robot.model()
            try:
                groups = tuple(g for g in parse_srdf(srdf or '', model) if g.joints)
            except ValueError as e:
                groups = ()
                err = str(e)
            else:
                err = '' if groups else (
                    'waiting for the robot description (URDF) to resolve the SRDF groups'
                    if model is None else 'the SRDF has no planning group with joints')
            frame = srdf_planning_frame(srdf or '') or \
                (model.root_links()[0] if model and model.root_links() else '')
            info = MoveGroupInfo(node=node, groups=groups, planning_frame=frame, model=model,
                                 error=err)
            self._info = info
            self.publish(info)
            try_set_result(out, info)

        gather([srdf_f, safe(urdf_f)]).add_done_callback(done)
        return out

    def planners(self, group: str = '') -> Future:
        """Future of a :class:`PlannerCatalog`: pipelines and planners of move_group.

        Reads ``query_planner_interface``, the planner configurations listed for the
        group (``<pipeline>.<group>.planner_configs``), the default pipeline and the
        default planner of each pipeline (for ``group`` when given).
        """
        node = self.move_group_node

        def get(name: str, default=None):
            try:
                return self.rt.params.get_value(node, name).result(3.0)
            except Exception:  # noqa: BLE001 - not set / not reachable
                return default

        def run() -> PlannerCatalog:
            interfaces = []
            try:
                from moveit_msgs.srv import QueryPlannerInterfaces
                res = self.rt.call_service(QueryPlannerInterfaces,
                                           self._name('query_planner_interface'),
                                           QueryPlannerInterfaces.Request(),
                                           timeout=3.0).result(5.0)
                interfaces = [(d.name, d.pipeline_id or d.name, list(d.planner_ids))
                              for d in res.planner_interfaces]
            except Exception:  # noqa: BLE001 - older MoveIt or capability not loaded
                pass
            pipeline_ids = list(get('planning_pipelines', []) or [])
            ids = list(dict.fromkeys([i[1] for i in interfaces] + pipeline_ids))
            defaults, configs = {}, {}
            for p in ids:
                d = (group and get(f'{p}.{group}.default_planner_config', '')) or \
                    get(f'{p}.default_planner_config', '')
                if isinstance(d, str) and d:
                    defaults[p] = d
                if group:
                    c = get(f'{p}.{group}.planner_configs', [])
                    if c and not isinstance(c, str):
                        configs[p] = [str(x) for x in c]
            if not interfaces and not ids:
                raise MotionError('move_group reports no planning pipeline '
                                  '(query_planner_interface, planning_pipelines)')
            return merge_planners(interfaces, configs, pipeline_ids, defaults,
                                  str(get('default_planning_pipeline', '') or ''))

        return self.rt.submit(run)

    def model(self) -> Optional[RobotModel]:
        if self._info is not None and self._info.model is not None:
            return self._info.model
        return self.rt.robot.model() if self.rt.has_service('robot') else None

    def current_joints(self) -> dict[str, float]:
        if not self.rt.has_service('robot'):
            return {}
        return {j.name: j.position for j in self.rt.robot.joints() if j.position is not None}

    # ----------------------------------------------------------------- messages

    @staticmethod
    def _joint_state(values: dict[str, float]):
        from sensor_msgs.msg import JointState
        js = JointState()
        js.name = list(values)
        js.position = [float(v) for v in values.values()]
        return js

    @staticmethod
    def _pose_stamped(pose: CartesianPose):
        from geometry_msgs.msg import PoseStamped
        ps = PoseStamped()
        ps.header.frame_id = pose.frame
        ps.pose.position.x, ps.pose.position.y, ps.pose.position.z = pose.position
        (ps.pose.orientation.x, ps.pose.orientation.y, ps.pose.orientation.z,
         ps.pose.orientation.w) = pose.orientation
        return ps

    @staticmethod
    def _duration(seconds: float):
        from builtin_interfaces.msg import Duration
        d = Duration()
        d.sec = int(seconds)
        d.nanosec = int((seconds - int(seconds)) * 1e9)
        return d

    # ----------------------------------------------------------------- FK / IK

    def fk(self, link: str, joints: Optional[dict[str, float]] = None,
           frame: str = '') -> Future:
        """Future of the :class:`CartesianPose` of ``link`` (default: current joints)."""
        from moveit_msgs.srv import GetPositionFK
        req = GetPositionFK.Request()
        req.header.frame_id = frame or (self._info.planning_frame if self._info else '')
        req.fk_link_names = [link]
        req.robot_state.joint_state = self._joint_state(joints if joints is not None
                                                        else self.current_joints())

        def conv(res) -> CartesianPose:
            if res.error_code.val != 1 or not res.pose_stamped:
                raise MotionError(f'FK failed: {self.error_name(res.error_code.val)}')
            ps = res.pose_stamped[0]
            p, o = ps.pose.position, ps.pose.orientation
            return CartesianPose(ps.header.frame_id, (p.x, p.y, p.z), (o.x, o.y, o.z, o.w))

        return then(self.rt.call_service(GetPositionFK, self._name('compute_fk'), req), conv)

    def ik(self, group: PlanningGroup, pose: CartesianPose, ik_link: str = '',
           options: Optional[MotionOptions] = None,
           current: Optional[dict[str, float]] = None, seed: Optional[int] = None) -> Future:
        """Future of an :class:`IkResult`: solutions from several seeds, nearest first."""
        from moveit_msgs.srv import GetPositionIK
        opts = options or self.default_options()
        current = dict(current if current is not None else self.current_joints())
        missing = [j for j in group.joints if j not in current]
        if missing:
            f: Future = Future()
            f.set_exception(MotionError(f'no joint state for {", ".join(missing)}'))
            return f
        model = self.model()
        rng = random.Random(seed)
        seeds = [dict(current)]
        for _ in range(max(0, opts.ik_attempts - 1)):
            s = dict(current)
            s.update(random_seed(group.joints, model, rng))
            seeds.append(s)
        n = len(seeds)
        link = ik_link or group.tip_link

        def request(s: dict[str, float]):
            req = GetPositionIK.Request()
            ik = req.ik_request
            ik.group_name = group.name
            ik.robot_state.joint_state = self._joint_state(s)
            ik.avoid_collisions = bool(opts.avoid_collisions)
            ik.ik_link_name = link
            ik.pose_stamped = self._pose_stamped(pose)
            ik.timeout = self._duration(opts.ik_timeout_s)
            return req

        def run() -> IkResult:
            # One request at a time: move_group serves them in sequence anyway, and
            # parallel requests would only pile up behind each other and time out.
            found: list[dict[str, float]] = []
            errors: set[str] = set()
            for s in seeds:
                try:
                    res = self.rt.call_service(
                        GetPositionIK, self._name('compute_ik'), request(s),
                        timeout=opts.ik_timeout_s + 2.0).result(opts.ik_timeout_s + 4.0)
                except Exception as exc:  # noqa: BLE001
                    errors.add(str(exc) or type(exc).__name__)
                    if 'not available' in str(exc):
                        break
                    continue
                if res.error_code.val != 1:
                    errors.add(self.error_name(res.error_code.val))
                    continue
                js = res.solution.joint_state
                found.append(dict(zip(js.name, js.position)))
            sols, dist = rank_solutions(found, current, group.joints, model)
            if not sols:
                raise MotionError('no IK solution found with {} seed(s){}'.format(
                    n, f' ({", ".join(sorted(errors))})' if errors else ''))
            return IkResult(tuple(tuple((j, s[j]) for j in group.joints) for s in sols),
                            tuple(dist), n, tuple(sorted(errors)))

        return self.rt.submit(run)

    # ----------------------------------------------------------------- planning

    def plan(self, group: PlanningGroup, goal: dict[str, float],
             options: Optional[MotionOptions] = None) -> Future:
        """Plan from the current state to joint ``goal``. Future of PlannedTrajectory."""
        from moveit_msgs.msg import Constraints, JointConstraint
        from moveit_msgs.srv import GetMotionPlan
        opts = options or self.default_options()
        req = GetMotionPlan.Request()
        mp = req.motion_plan_request
        mp.group_name = group.name
        mp.start_state.is_diff = True                    # start from the current state
        mp.num_planning_attempts = max(1, int(opts.planning_attempts))
        mp.allowed_planning_time = float(opts.planning_time_s)
        mp.max_velocity_scaling_factor = float(opts.velocity_scaling)
        mp.max_acceleration_scaling_factor = float(opts.acceleration_scaling)
        mp.planner_id = opts.planner_id
        mp.pipeline_id = opts.pipeline_id
        c = Constraints()
        c.name = 'teach_pendant_goal'
        for j in group.joints:
            if j not in goal:
                continue
            jc = JointConstraint()
            jc.joint_name = j
            jc.position = float(goal[j])
            jc.tolerance_above = jc.tolerance_below = 1e-4
            jc.weight = 1.0
            c.joint_constraints.append(jc)
        mp.goal_constraints = [c]
        start = tuple(sorted(self.current_joints().items()))
        self.publish(MotionStatus(state='planning', message=f'planning {group.name}'))

        def conv(res) -> PlannedTrajectory:
            r = res.motion_plan_response
            if r.error_code.val != 1:
                raise MotionError(f'planning failed: {self.error_name(r.error_code.val)}')
            jt = r.trajectory.joint_trajectory
            if not jt.points:
                raise MotionError('planning returned an empty trajectory')
            pid = f'plan{next(self._ids)}'
            plan = PlannedTrajectory(
                pid, group.name, tuple(jt.joint_names),
                tuple(p.time_from_start.sec + p.time_from_start.nanosec * 1e-9
                      for p in jt.points),
                tuple(tuple(p.positions) for p in jt.points), start, float(r.planning_time))
            with self._lock:
                self._plans = {pid: (plan, r.trajectory)}        # keep only the last plan
            self.publish(MotionStatus(state='planned', plan_id=pid,
                                      message=f'{len(jt.points)} points, '
                                      f'{plan.duration:.2f} s'))
            return plan

        fut = then(self.rt.call_service(GetMotionPlan, self._name('plan_kinematic_path'), req,
                                        timeout=opts.planning_time_s + 5.0), conv)
        fut.add_done_callback(lambda f: f.exception() is not None and self.publish(
            MotionStatus(state='failed', message=str(f.exception()))))
        return fut

    def plan_stale(self, plan: PlannedTrajectory, tolerance: float = 0.01) -> list[str]:
        """Joints that moved more than ``tolerance`` since the plan was made."""
        cur = self.current_joints()
        start = dict(plan.start)
        return [j for j in plan.joint_names
                if j in start and j in cur and abs(cur[j] - start[j]) > tolerance]

    # ----------------------------------------------------------------- execution

    def _client(self):
        if self._action_client is None:
            from moveit_msgs.action import ExecuteTrajectory
            from rclpy.action import ActionClient
            self._action_client = ActionClient(self.rt.node, ExecuteTrajectory,
                                               self._name('execute_trajectory'),
                                               callback_group=self.rt.callback_group)
        return self._action_client

    def executing(self) -> bool:
        return self._goal is not None

    def execute(self, plan_id: str) -> Future:
        """Run a plan; future of ``(ok, message)``. Refused in read-only mode."""
        out: Future = Future()
        with self._lock:
            entry = self._plans.get(plan_id)
        try:
            self.rt.safety.check_write('execute_trajectory', self._name('execute_trajectory'))
            if entry is None:
                raise MotionError('unknown or outdated plan: plan again')
            if self._goal is not None:
                raise MotionError('a trajectory is already executing')
            moved = self.plan_stale(entry[0])
            if moved:
                raise MotionError('the robot moved since the plan was made '
                                  f'({", ".join(moved)}): plan again')
        except Exception as exc:  # noqa: BLE001
            out.set_exception(exc)
            return out
        plan, traj = entry
        from moveit_msgs.action import ExecuteTrajectory
        goal = ExecuteTrajectory.Goal()
        goal.trajectory = traj
        target = self._name('execute_trajectory')
        detail = f'{plan.group}: {len(plan.times)} points, {plan.duration:.2f} s'

        def finish(ok: bool, message: str, state: str) -> None:
            self._goal = None
            self.rt.safety.log('execute_trajectory', target, ok, f'{detail} -> {message}')
            self.publish(MotionStatus(state=state, message=message, plan_id=plan_id))
            try_set_result(out, (ok, message))

        def run() -> None:
            client = self._client()
            if not client.wait_for_server(timeout_sec=float(
                    self.config.get('timeouts.wait_for_service_s', 1.0)) + 1.0):
                finish(False, f'action server {target} not available', 'failed')
                return
            self.publish(MotionStatus(state='executing', message=detail, plan_id=plan_id))
            client.send_goal_async(goal).add_done_callback(on_goal)

        def on_goal(f) -> None:
            try:
                handle = f.result()
            except Exception as exc:  # noqa: BLE001
                finish(False, str(exc), 'failed')
                return
            if not handle.accepted:
                finish(False, 'goal rejected', 'failed')
                return
            if isinstance(self._goal, str) and self._goal == 'cancel':
                handle.cancel_goal_async()
            self._goal = handle
            handle.get_result_async().add_done_callback(on_result)

        def on_result(f) -> None:
            try:
                res = f.result()
            except Exception as exc:  # noqa: BLE001
                finish(False, str(exc), 'failed')
                return
            code = res.result.error_code.val
            if res.status == 5 or self.error_name(code) == 'PREEMPTED':
                finish(False, 'stopped', 'stopped')
            elif code == 1:
                finish(True, 'done', 'succeeded')
            else:
                finish(False, self.error_name(code), 'failed')

        self.rt.safety.log('execute_trajectory', target, True, f'{detail} (sent)')
        self._goal = 'sending'
        self.rt.submit(run)
        return out

    def stop_motion(self) -> list[str]:
        """Stop the robot. Always allowed, also in read-only mode.

        move_group does not serve a cancel request of ``execute_trajectory`` while it
        is executing, so the stop goes through its ``trajectory_execution_event``
        topic ("stop"), which preempts any execution of move_group, ours or not. With
        ``motion.stop_cancels_controller_goals`` the goals of every
        FollowJointTrajectory action server (the trajectory controllers) are cancelled
        too. Returns what was done.
        """
        from std_msgs.msg import String
        done = []
        if self._event_pub is None:
            self._event_pub = self.rt.node.create_publisher(
                String, self._name('trajectory_execution_event'), 10)
        self._event_pub.publish(String(data='stop'))
        done.append(f'{self._name("trajectory_execution_event")}: stop')
        g = self._goal
        if isinstance(g, str):
            self._goal = 'cancel'        # not accepted yet: cancelled when it is
        elif g is not None:
            try:
                g.cancel_goal_async()
            except Exception:  # noqa: BLE001
                pass
        if self.config.get('motion.stop_cancels_controller_goals', True):
            try:
                done += self._cancel_controller_goals()
            except Exception as exc:  # noqa: BLE001 - the stop above is already sent
                self.error(f'cancelling the controller goals failed: {exc}', exc)
        self.rt.safety.log('stop_motion', self._name('execute_trajectory'), True,
                           '; '.join(done))
        return done

    def _cancel_controller_goals(self) -> list[str]:
        from action_msgs.srv import CancelGoal
        snap = self.rt.graph.snapshot() if self.rt.has_service('graph') else None
        out = []
        for a in (snap.actions if snap is not None else ()):
            if a.type == 'control_msgs/action/FollowJointTrajectory':
                # Zero goal id and zero stamp: cancel all the goals of the server.
                self.rt.call_service(CancelGoal, f'{a.name}/_action/cancel_goal',
                                     CancelGoal.Request(), timeout=2.0)
                out.append(f'{a.name}: cancel all goals')
        return out

    # ----------------------------------------------------------------- waypoints

    def waypoints_path(self) -> str:
        import os
        from ..config import user_dir
        return os.path.expanduser(str(self.config.get('motion.waypoints_file', '')) or
                                  os.path.join(user_dir(), 'teach_waypoints.yaml'))

    def load_waypoints(self, path: Optional[str] = None) -> list[Waypoint]:
        import os
        import yaml
        path = path or self.waypoints_path()
        if not os.path.isfile(path):
            return []
        with open(path, encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        items = data.get('waypoints', []) if isinstance(data, dict) else data
        return [waypoint_from_dict(d) for d in items or []]

    def save_waypoints(self, waypoints: list[Waypoint], path: Optional[str] = None) -> str:
        import os
        import yaml
        path = path or self.waypoints_path()
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            yaml.safe_dump({'waypoints': [waypoint_to_dict(w) for w in waypoints]}, f,
                           sort_keys=False)
        os.replace(tmp, path)
        return path
