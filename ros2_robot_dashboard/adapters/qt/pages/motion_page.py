"""Teach pendant: joint or Cartesian targets, MoveIt planning, execution, waypoints."""

from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox,
                               QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QTabWidget, QVBoxLayout, QWidget)

from ....core.domain.events import GraphChanged, JointStatesUpdated, RobotModelChanged
from ....core.domain.motion import (CartesianPose, IkResult, MotionOptions, PlannedTrajectory,
                                    PlannerCatalog, PlanningGroup, Waypoint, joint_bounds,
                                    within_limits)
from ....core.domain.robot import JointInfo, RobotModel
from ....core.services.motion_service import MotionStatus, MoveGroupInfo
from .. import theme
from ..widgets.common import StatusDot, button, tool_button
from ..widgets.plot import HAS_PG, PALETTE, pg
from .base_page import BasePage

AXES = ('x', 'y', 'z', 'roll', 'pitch', 'yaw')


class JointRow:
    """Name, current value, target spin box with − / + jog buttons."""

    def __init__(self, page: 'MotionPage', grid: QGridLayout, row: int, name: str,
                 info: Optional[JointInfo]):
        self.page = page
        self.name = name
        self.info = info
        self.rotational = info is None or info.is_rotational
        self.label = QLabel(name)
        self.current = QLabel('—')
        self.current.setObjectName('bigValue')
        self.current.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.current.setMinimumWidth(90)
        self.spin = QDoubleSpinBox()
        self.spin.setKeyboardTracking(False)
        self.spin.setMinimumWidth(110)
        self.minus = QPushButton('−')
        self.plus = QPushButton('+')
        for b in (self.minus, self.plus):
            b.setFixedWidth(32)
            b.setAutoRepeat(True)
            b.setAutoRepeatDelay(400)
            b.setAutoRepeatInterval(120)
        self.minus.clicked.connect(lambda: self.jog(-1))
        self.plus.clicked.connect(lambda: self.jog(1))
        self.limits = QLabel('')
        self.limits.setStyleSheet('color: gray;')
        grid.addWidget(self.label, row, 0)
        grid.addWidget(self.current, row, 1)
        grid.addWidget(self.minus, row, 2)
        grid.addWidget(self.spin, row, 3)
        grid.addWidget(self.plus, row, 4)
        grid.addWidget(self.limits, row, 5)
        self.value = 0.0                     # SI units (rad or m)
        self.spin.valueChanged.connect(self._spin_changed)
        self.apply_units()

    def widgets(self):
        return (self.label, self.current, self.spin, self.minus, self.plus, self.limits)

    def _deg(self) -> bool:
        return self.rotational and self.page.degrees

    def to_ui(self, v: float) -> float:
        return math.degrees(v) if self._deg() else v

    def from_ui(self, v: float) -> float:
        return math.radians(v) if self._deg() else v

    def apply_units(self) -> None:
        lo, hi = joint_bounds(self.info)
        if self.info is not None and self.info.type == 'continuous':
            lo, hi = -4 * math.pi, 4 * math.pi
        self.spin.blockSignals(True)
        self.spin.setDecimals(2 if self._deg() else 4)
        self.spin.setSingleStep(1.0 if self._deg() else 0.01)
        self.spin.setRange(self.to_ui(lo), self.to_ui(hi))
        self.spin.setSuffix(' °' if self._deg() else (' rad' if self.rotational else ' m'))
        self.spin.setValue(self.to_ui(self.value))
        self.spin.blockSignals(False)
        unit = '°' if self._deg() else ('rad' if self.rotational else 'm')
        if self.info is not None and self.info.type != 'continuous' and \
                self.info.limits.lower is not None:
            self.limits.setText(f'[{self.to_ui(lo):.1f}, {self.to_ui(hi):.1f}] {unit}')
        else:
            self.limits.setText('continuous' if self.info is not None else '')

    def set_value(self, v: float) -> None:
        self.value = float(v)
        self.spin.blockSignals(True)
        self.spin.setValue(self.to_ui(self.value))
        self.spin.blockSignals(False)

    def _spin_changed(self, v: float) -> None:
        self.value = self.from_ui(v)
        self.page.target_edited()

    def jog(self, direction: int) -> None:
        step = self.page.joint_step.value()
        step = math.radians(step) if self.rotational else step / 1000.0
        lo, hi = joint_bounds(self.info)
        if self.info is not None and self.info.type == 'continuous':
            lo, hi = -4 * math.pi, 4 * math.pi
        self.set_value(min(hi, max(lo, self.value + direction * step)))
        self.page.target_edited()

    def set_current(self, v: Optional[float]) -> None:
        if v is None:
            self.current.setText('—')
            return
        self.current.setText(f'{self.to_ui(v):.2f} °' if self._deg() else
                             f'{v:.4f}' + (' rad' if self.rotational else ' m'))


class MotionPage(BasePage):
    page_id = 'motion'
    title = 'Teach pendant'
    writes = True

    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        self.svc = self.rt.motion
        self.info: Optional[MoveGroupInfo] = None
        self.group: Optional[PlanningGroup] = None
        self.rows: list[JointRow] = []
        self.plan: Optional[PlannedTrajectory] = None
        self.ik: Optional[IkResult] = None
        self.degrees = bool(self.setting('degrees', True))
        self.waypoints: list[Waypoint] = []
        self._current: dict[str, float] = {}
        self._loading = False
        self._build()
        self.on_event(JointStatesUpdated, self._on_joints)
        self.on_event(MoveGroupInfo, self._on_info)
        self.on_event(MotionStatus, self._on_status)
        self.on_event(GraphChanged, lambda _ev: self._update_availability())
        self.on_event(RobotModelChanged, lambda _ev: self._update_availability())

    # ----------------------------------------------------------------- ui

    def _build(self) -> None:
        self.mg_dot = StatusDot('move_group')
        self.group_combo = QComboBox()
        self.group_combo.setMinimumWidth(180)
        self.group_combo.currentTextChanged.connect(self._group_changed)
        reload_btn = button('Reload', self._load, 'Read the planning groups again from '
                            'move_group (robot_description_semantic)')
        self.units = QComboBox()
        self.units.addItems(['degrees', 'radians'])
        self.units.setCurrentIndex(0 if self.degrees else 1)
        self.units.currentIndexChanged.connect(self._units_changed)
        top = QHBoxLayout()
        top.addWidget(self.mg_dot)
        top.addWidget(QLabel('Planning group'))
        top.addWidget(self.group_combo)
        top.addWidget(reload_btn)
        top.addStretch(1)
        top.addWidget(QLabel('Units'))
        top.addWidget(self.units)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_joint_tab(), 'Joint target')
        self.tabs.addTab(self._build_cartesian_tab(), 'Cartesian target')
        self.tabs.currentChanged.connect(lambda _i: self.target_edited())

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.tabs, 3)
        ll.addWidget(self._build_waypoints(), 2)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self._build_options())
        rl.addWidget(self._build_actions())
        rl.addWidget(self._build_plot(), 1)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(split, 1)

    def _build_joint_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        bar.addWidget(button('Copy current', self.copy_current_joints,
                             'Set the target to the current joint positions'))
        self.named_combo = QComboBox()
        self.named_combo.setMinimumWidth(140)
        self.named_combo.setToolTip('Named states of the group (SRDF group_state)')
        bar.addWidget(QLabel('Named state'))
        bar.addWidget(self.named_combo)
        bar.addWidget(button('Load', self._load_named))
        bar.addStretch(1)
        bar.addWidget(QLabel('Jog step'))
        self.joint_step = QDoubleSpinBox()
        self.joint_step.setRange(0.01, 90.0)
        self.joint_step.setValue(float(self.setting('joint_step', 5.0)))
        self.joint_step.setSuffix(' ° / mm')
        self.joint_step.setToolTip('Step of the − / + buttons: degrees for rotational joints, '
                                   'millimetres for prismatic joints')
        self.joint_step.valueChanged.connect(lambda x: self.set_setting('joint_step', x))
        bar.addWidget(self.joint_step)
        v.addLayout(bar)
        self.joint_grid_w = QWidget()
        self.joint_grid = QGridLayout(self.joint_grid_w)
        self.joint_grid.setColumnStretch(6, 1)
        self.joint_grid.setAlignment(Qt.AlignTop)
        for c, h in enumerate(('Joint', 'Current', '', 'Target', '', 'Limits')):
            lbl = QLabel(f'<b>{h}</b>')
            self.joint_grid.addWidget(lbl, 0, c)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.joint_grid_w)
        v.addWidget(scroll, 1)
        self.joint_warning = QLabel('')
        self.joint_warning.setStyleSheet(f'color: {theme.COLORS["error"]};')
        v.addWidget(self.joint_warning)
        return w

    def _build_cartesian_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        form = QFormLayout()
        self.frame_edit = QLineEdit()
        self.frame_edit.setPlaceholderText('planning frame')
        self.frame_edit.setToolTip('Frame of the target pose (default: the planning frame)')
        self.ik_link = QComboBox()
        self.ik_link.setEditable(True)
        self.ik_link.setToolTip('Link that must reach the pose (default: tip of the group)')
        form.addRow('Reference frame', self.frame_edit)
        form.addRow('IK link', self.ik_link)
        v.addLayout(form)
        grid = QGridLayout()
        self.cart: dict[str, QDoubleSpinBox] = {}
        for i, axis in enumerate(AXES):
            lin = i < 3
            spin = QDoubleSpinBox()
            spin.setKeyboardTracking(False)
            spin.setDecimals(4 if lin else 2)
            spin.setRange(-100.0, 100.0) if lin else spin.setRange(-360.0, 360.0)
            spin.setSingleStep(0.001 if lin else 1.0)
            spin.setSuffix(' m' if lin else ' °')
            spin.setMinimumWidth(120)
            spin.valueChanged.connect(lambda _v: self.target_edited())
            minus, plus = QPushButton('−'), QPushButton('+')
            for b, d in ((minus, -1), (plus, 1)):
                b.setFixedWidth(32)
                b.setAutoRepeat(True)
                b.setAutoRepeatDelay(400)
                b.setAutoRepeatInterval(150)
                b.clicked.connect(lambda _c=False, a=axis, dd=d: self.jog_cartesian(a, dd))
            grid.addWidget(QLabel(axis), i, 0)
            grid.addWidget(minus, i, 1)
            grid.addWidget(spin, i, 2)
            grid.addWidget(plus, i, 3)
            self.cart[axis] = spin
        grid.setColumnStretch(4, 1)
        v.addLayout(grid)
        bar = QHBoxLayout()
        bar.addWidget(button('Copy current pose', self.copy_current_pose,
                             'Read the current pose of the IK link (compute_fk)'))
        bar.addStretch(1)
        bar.addWidget(QLabel('Jog step'))
        self.lin_step = QDoubleSpinBox()
        self.lin_step.setRange(0.1, 500.0)
        self.lin_step.setValue(float(self.setting('lin_step', 10.0)))
        self.lin_step.setSuffix(' mm')
        self.lin_step.valueChanged.connect(lambda x: self.set_setting('lin_step', x))
        self.rot_step = QDoubleSpinBox()
        self.rot_step.setRange(0.1, 90.0)
        self.rot_step.setValue(float(self.setting('rot_step', 5.0)))
        self.rot_step.setSuffix(' °')
        self.rot_step.valueChanged.connect(lambda x: self.set_setting('rot_step', x))
        bar.addWidget(self.lin_step)
        bar.addWidget(self.rot_step)
        v.addLayout(bar)
        v.addWidget(QLabel('IK solutions (nearest to the current joints first):'))
        self.ik_list = QListWidget()
        self.ik_list.setToolTip('Plan uses the selected solution. Compute IK to refresh.')
        self.ik_list.currentRowChanged.connect(self._ik_selected)
        v.addWidget(self.ik_list, 1)
        bar2 = QHBoxLayout()
        bar2.addWidget(button('Compute IK', self.compute_ik,
                              'Call compute_ik with the current joints and random seeds'))
        bar2.addWidget(button('Use as joint target', self._ik_to_joints,
                              'Copy the selected solution to the joint target tab'))
        bar2.addStretch(1)
        v.addLayout(bar2)
        return w

    def _build_waypoints(self) -> QWidget:
        box = QGroupBox('Waypoints')
        v = QVBoxLayout(box)
        self.wp_list = QListWidget()
        self.wp_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.wp_list.itemDoubleClicked.connect(lambda _i: self._wp_load())
        v.addWidget(self.wp_list, 1)
        row = QHBoxLayout()
        row.addWidget(button('Save target…', self._wp_save, 'Save the current target (joint or '
                             'Cartesian, depending on the tab) as a waypoint'))
        row.addWidget(button('Load', self._wp_load, 'Load the selected waypoint as target '
                             '(also: double-click)'))
        row.addWidget(button('Delete', self._wp_delete))
        row.addWidget(button('Up', lambda: self._wp_move(-1)))
        row.addWidget(button('Down', lambda: self._wp_move(1)))
        row.addStretch(1)
        v.addLayout(row)
        self.wp_path = QLabel('')
        self.wp_path.setStyleSheet('color: gray;')
        self.wp_path.setWordWrap(True)
        v.addWidget(self.wp_path)
        return box

    def _build_options(self) -> QWidget:
        box = QGroupBox('Planning')
        f = QFormLayout(box)
        d = self.svc.default_options()
        self.vel = QSpinBox()
        self.vel.setRange(1, 100)
        self.vel.setSuffix(' %')
        self.vel.setValue(int(self.setting('velocity', int(round(d.velocity_scaling * 100)))))
        self.acc = QSpinBox()
        self.acc.setRange(1, 100)
        self.acc.setSuffix(' %')
        self.acc.setValue(int(self.setting('acceleration',
                                           int(round(d.acceleration_scaling * 100)))))
        self.vel.valueChanged.connect(lambda x: self.set_setting('velocity', x))
        self.acc.valueChanged.connect(lambda x: self.set_setting('acceleration', x))
        self.ptime = QDoubleSpinBox()
        self.ptime.setRange(0.1, 120.0)
        self.ptime.setValue(d.planning_time_s)
        self.ptime.setSuffix(' s')
        self.pattempts = QSpinBox()
        self.pattempts.setRange(1, 100)
        self.pattempts.setValue(d.planning_attempts)
        self.pipeline = QComboBox()
        self.pipeline.setEditable(True)
        self.pipeline.setToolTip('Planning pipeline (pipeline_id). The list comes from '
                                 'move_group; you can also type a name.')
        self.planner = QComboBox()
        self.planner.setEditable(True)
        self.planner.setToolTip('Planner of the pipeline (planner_id): OMPL planner '
                                'configurations, Pilz PTP / LIN / CIRC, ...')
        self._pref_pipeline = str(self.setting('pipeline', d.pipeline_id))
        self._pref_planner = str(self.setting('planner', d.planner_id))
        self.catalog = PlannerCatalog()
        self._fill_pipelines()
        self.pipeline.currentIndexChanged.connect(lambda _i: self._pipeline_changed())
        self.pipeline.lineEdit().editingFinished.connect(self._pipeline_changed)
        self.planner.currentIndexChanged.connect(lambda _i: self._remember_planner())
        self.planner.lineEdit().editingFinished.connect(self._remember_planner)
        refresh = tool_button('⟳', self.load_planners, 'Read the pipelines and planners '
                              'again from move_group')
        pipe_row = QHBoxLayout()
        pipe_row.setContentsMargins(0, 0, 0, 0)
        pipe_row.addWidget(self.pipeline, 1)
        pipe_row.addWidget(refresh)
        self.ik_attempts = QSpinBox()
        self.ik_attempts.setRange(1, 500)
        self.ik_attempts.setValue(d.ik_attempts)
        self.ik_attempts.setToolTip('Number of IK seeds: the current joints plus random ones')
        self.ik_timeout = QDoubleSpinBox()
        self.ik_timeout.setRange(0.005, 10.0)
        self.ik_timeout.setDecimals(3)
        self.ik_timeout.setValue(d.ik_timeout_s)
        self.ik_timeout.setSuffix(' s')
        self.collisions = QCheckBox('Avoid collisions in IK')
        self.collisions.setChecked(d.avoid_collisions)
        f.addRow('Velocity scaling', self.vel)
        f.addRow('Acceleration scaling', self.acc)
        f.addRow('Planning time', self.ptime)
        f.addRow('Planning attempts', self.pattempts)
        f.addRow('Pipeline', pipe_row)
        f.addRow('Planner', self.planner)
        f.addRow('IK seeds', self.ik_attempts)
        f.addRow('IK timeout (each)', self.ik_timeout)
        f.addRow('', self.collisions)
        return box

    def _build_actions(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.plan_btn = button('Plan', self.plan_target, 'Plan from the current state to the '
                               'target of the open tab (Cartesian: IK first)')
        self.exec_btn = button('Execute', self.execute_plan, 'Run the last plan on the robot')
        self.plan_exec_btn = button('Plan && execute', lambda: self.plan_target(execute=True))
        self.stop_btn = button('STOP', self.stop_motion, 'Cancel the executing trajectory')
        self.stop_btn.setStyleSheet(f'QPushButton {{ background: {theme.COLORS["error"]}; '
                                    'color: white; font-weight: bold; padding: 4px 16px; }')
        self.exec_btn.setEnabled(False)
        for b in (self.plan_btn, self.exec_btn, self.plan_exec_btn):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.stop_btn)
        v.addLayout(row)
        self.register_write_widget(self.plan_exec_btn)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        return w

    def _build_plot(self) -> QWidget:
        box = QGroupBox('Planned trajectory')
        v = QVBoxLayout(box)
        self.plan_label = QLabel('No plan')
        self.plan_label.setStyleSheet('color: gray;')
        v.addWidget(self.plan_label)
        if HAS_PG:
            self.plot = pg.PlotWidget()
            self.plot.setLabel('bottom', 'time', 's')
            self.plot.showGrid(x=True, y=True, alpha=0.3)
            self.plot.addLegend(offset=(5, 5))
            v.addWidget(self.plot, 1)
        else:
            self.plot = None
            v.addWidget(QLabel('Install pyqtgraph to see the trajectory plot'), 1)
        return box

    # ----------------------------------------------------------------- planners

    @staticmethod
    def _combo_value(combo: QComboBox) -> str:
        """'' for the '(default…)' entry, else the selected or typed name."""
        text = combo.currentText().strip()
        if combo.count() and text == combo.itemText(0) and combo.itemData(0) == '':
            return ''
        idx = combo.findText(text)
        if idx >= 0 and combo.itemData(idx) is not None:
            return combo.itemData(idx)
        return text

    @staticmethod
    def _select(combo: QComboBox, value: str) -> None:
        idx = combo.findData(value) if value else 0
        if idx >= 0:
            combo.setCurrentIndex(idx)
        else:
            combo.setEditText(value)

    def load_planners(self) -> None:
        group = self.group.name if self.group else ''

        def ok(cat: PlannerCatalog) -> None:
            self.catalog = cat
            self._fill_pipelines()

        self.call(self.svc.planners(group), ok,
                  lambda e: self._set_status(f'Planners: {e}', 'warn'))

    def _fill_pipelines(self) -> None:
        cat = self.catalog
        self.pipeline.blockSignals(True)
        self.pipeline.clear()
        default = cat.default_pipeline
        self.pipeline.addItem(f'(default: {default})' if default else '(default)', '')
        for p in cat.pipelines:
            self.pipeline.addItem(p.id, p.id)
            self.pipeline.setItemData(self.pipeline.count() - 1, p.name, Qt.ToolTipRole)
        self._select(self.pipeline, self._pref_pipeline)
        self.pipeline.blockSignals(False)
        self._fill_planners()

    def _pipeline_changed(self) -> None:
        self._pref_pipeline = self._combo_value(self.pipeline)
        self.set_setting('pipeline', self._pref_pipeline)
        self._fill_planners()

    def _fill_planners(self) -> None:
        pid = self._combo_value(self.pipeline) or self.catalog.default_pipeline
        p = self.catalog.pipeline(pid)
        keep = self._pref_planner
        self.planner.blockSignals(True)
        self.planner.clear()
        d = p.default_planner if p else ''
        self.planner.addItem(f'(default: {d})' if d else '(default)', '')
        for name in (p.planners if p else ()):
            self.planner.addItem(name, name)
        if keep and p is not None and keep not in p.planners:
            keep = ''                  # the planner belongs to another pipeline
        self._select(self.planner, keep)
        self.planner.blockSignals(False)

    def _remember_planner(self) -> None:
        self._pref_planner = self._combo_value(self.planner)
        self.set_setting('planner', self._pref_planner)

    # ----------------------------------------------------------------- lifecycle

    def on_enter(self) -> None:
        self.rt.robot.acquire('motion_page')
        self._update_availability()        # loads the groups once move_group is found
        if not self.waypoints:
            self._wp_reload()

    def on_leave(self) -> None:
        self.rt.robot.release('motion_page')

    def _update_availability(self) -> None:
        ok = self.svc.available()
        self.mg_dot.set_state('ok' if ok else 'error',
                              'move_group' if ok else 'move_group not found')
        self.mg_dot.setToolTip(f'{self.svc.namespace}/plan_kinematic_path '
                               + ('available' if ok else 'not found: start MoveIt'))
        if ok and (self.info is None or not self.info.groups) and self.active and \
                not self._loading:
            self._load()
        elif not ok and self.info is None and self.active:
            self._set_status('Waiting for move_group (start MoveIt for the robot)', 'warn')

    def _load(self) -> None:
        self._loading = True

        def done(_r=None):
            self._loading = False

        self.call(self.svc.load(), done, lambda exc: (done(), self._set_status(str(exc), 'error')))

    def _on_info(self, info: MoveGroupInfo) -> None:
        self.info = info
        if info.error:
            self._set_status(info.error, 'warn' if info.error.startswith('waiting') else 'error')
        else:
            self._set_status(f'{len(info.groups)} planning group(s) from {info.node}, '
                             f'planning frame {info.planning_frame or "?"}', 'ok')
        cur = self.group_combo.currentText() or self.setting('group', '')
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItems([g.name for g in info.groups])
        if cur in [g.name for g in info.groups]:
            self.group_combo.setCurrentText(cur)
        self.group_combo.blockSignals(False)
        if info.planning_frame and not self.frame_edit.text():
            self.frame_edit.setText(info.planning_frame)
        self._group_changed(self.group_combo.currentText())

    def _model(self) -> Optional[RobotModel]:
        return self.svc.model()

    def _group_changed(self, name: str) -> None:
        g = next((x for x in (self.info.groups if self.info else ()) if x.name == name), None)
        self.group = g
        if name:
            self.set_setting('group', name)
        for r in self.rows:
            for w in r.widgets():
                self.joint_grid.removeWidget(w)
                w.deleteLater()
        self.rows = []
        self.named_combo.clear()
        self.ik_link.clear()
        self.plan = None
        self.ik = None
        self.ik_list.clear()
        self.exec_btn.setEnabled(False)
        if g is None:
            return
        model = self._model()
        for i, j in enumerate(g.joints):
            self.rows.append(JointRow(self, self.joint_grid, i + 1, j,
                                      model.joint(j) if model else None))
        self.named_combo.addItems([n for n, _ in g.named_states])
        links = list(model.links) if model else []
        self.ik_link.addItems(([g.tip_link] if g.tip_link else []) +
                              [ln for ln in links if ln != g.tip_link])
        self._current = self.svc.current_joints()
        self.copy_current_joints()
        self._refresh_current()
        self._refresh_waypoints()
        self.load_planners()             # default planners can depend on the group

    def _units_changed(self, idx: int) -> None:
        self.degrees = idx == 0
        self.set_setting('degrees', self.degrees)
        for r in self.rows:
            r.apply_units()
        self._refresh_current()

    # ----------------------------------------------------------------- joints

    def _on_joints(self, ev: JointStatesUpdated) -> None:
        if not self.active:
            return
        self._current = {j.name: j.position for j in ev.joints if j.position is not None}
        self._refresh_current()

    def _refresh_current(self) -> None:
        for r in self.rows:
            r.set_current(self._current.get(r.name))

    def joint_target(self) -> dict[str, float]:
        return {r.name: r.value for r in self.rows}

    def set_joint_target(self, values: dict[str, float]) -> None:
        for r in self.rows:
            if r.name in values:
                r.set_value(values[r.name])
        self.target_edited()

    def copy_current_joints(self) -> None:
        missing = [r.name for r in self.rows if r.name not in self._current]
        self.set_joint_target({r.name: self._current[r.name] for r in self.rows
                               if r.name in self._current})
        if missing and self.rows:
            self._set_status(f'no joint state yet for {", ".join(missing)} '
                             f'(topic {self.rt.robot.joint_states_topic})', 'warn')

    def _load_named(self) -> None:
        if self.group is None:
            return
        values = self.group.named_state(self.named_combo.currentText())
        if values:
            self.set_joint_target(values)
            self.tabs.setCurrentIndex(0)

    def target_edited(self) -> None:
        """Any target change makes the last plan obsolete."""
        if self.plan is not None:
            self.plan = None
            self.exec_btn.setEnabled(False)
            self.plan_label.setText('Target changed: plan again')
        bad = within_limits(self.joint_target(), self._model())
        self.joint_warning.setText(f'outside the joint limits: {", ".join(bad)}' if bad else '')

    # ----------------------------------------------------------------- cartesian

    def cartesian_target(self) -> CartesianPose:
        c = self.cart
        frame = self.frame_edit.text().strip() or (self.info.planning_frame if self.info else '')
        return CartesianPose.from_rpy(frame, [c[a].value() for a in ('x', 'y', 'z')],
                                      [math.radians(c[a].value())
                                       for a in ('roll', 'pitch', 'yaw')])

    def set_cartesian_target(self, pose: CartesianPose) -> None:
        if pose.frame:
            self.frame_edit.setText(pose.frame)
        rpy = pose.rpy
        values = dict(zip(AXES, list(pose.position) + [math.degrees(a) for a in rpy]))
        for a, spin in self.cart.items():
            spin.blockSignals(True)
            spin.setValue(values[a])
            spin.blockSignals(False)
        self.target_edited()

    def jog_cartesian(self, axis: str, direction: int) -> None:
        spin = self.cart[axis]
        step = self.lin_step.value() / 1000.0 if axis in ('x', 'y', 'z') else \
            self.rot_step.value()
        spin.setValue(spin.value() + direction * step)

    def copy_current_pose(self) -> None:
        link = self.ik_link.currentText().strip() or (self.group.tip_link if self.group else '')
        if not link:
            self._set_status('No IK link', 'warn')
            return
        frame = self.frame_edit.text().strip()
        self.call(self.svc.fk(link, None, frame), self.set_cartesian_target,
                  lambda e: self._set_status(f'compute_fk: {e}', 'error'))

    def compute_ik(self, then_plan: bool = False, execute: bool = False) -> None:
        if self.group is None:
            self._set_status('No planning group', 'warn')
            return
        pose = self.cartesian_target()
        self._set_status(f'Computing IK ({self.ik_attempts.value()} seeds)…', 'info')

        def ok(res: IkResult) -> None:
            self.ik = res
            self.ik_list.blockSignals(True)
            self.ik_list.clear()
            for i, (sol, d) in enumerate(zip(res.solutions, res.distances)):
                vals = ', '.join(f'{math.degrees(v):.1f}' if self.degrees else f'{v:.3f}'
                                 for _, v in sol)
                it = QListWidgetItem(f'#{i + 1}  distance {d:.3f}  [{vals}]')
                it.setData(Qt.UserRole, dict(sol))
                self.ik_list.addItem(it)
            self.ik_list.setCurrentRow(0)
            self.ik_list.blockSignals(False)
            self._set_status(f'IK: {len(res.solutions)} distinct solution(s) from '
                             f'{res.attempts} seeds', 'ok')
            if then_plan:
                self._plan_joints(res.best, execute)

        self.call(self.svc.ik(self.group, pose, self.ik_link.currentText().strip(),
                              self.options()), ok,
                  lambda e: self._set_status(f'IK: {e}', 'error'))

    def _ik_selected(self, row: int) -> None:
        self.target_edited()

    def _selected_ik(self) -> Optional[dict[str, float]]:
        it = self.ik_list.currentItem()
        return it.data(Qt.UserRole) if it is not None else None

    def _ik_to_joints(self) -> None:
        sol = self._selected_ik()
        if sol:
            self.set_joint_target(sol)
            self.tabs.setCurrentIndex(0)

    # ----------------------------------------------------------------- plan / execute

    def options(self) -> MotionOptions:
        return MotionOptions(
            velocity_scaling=self.vel.value() / 100.0,
            acceleration_scaling=self.acc.value() / 100.0,
            planning_time_s=self.ptime.value(),
            planning_attempts=self.pattempts.value(),
            planner_id=self._combo_value(self.planner),
            pipeline_id=self._combo_value(self.pipeline),
            ik_attempts=self.ik_attempts.value(),
            ik_timeout_s=self.ik_timeout.value(),
            avoid_collisions=self.collisions.isChecked())

    def plan_target(self, execute: bool = False) -> None:
        if self.group is None:
            self._set_status('No planning group (is move_group running?)', 'warn')
            return
        if execute and not self.can_write():
            return
        if self.tabs.currentIndex() == 1:
            sol = self._selected_ik()
            if sol is not None and self.ik is not None:
                self._plan_joints(sol, execute)
            else:
                self.compute_ik(then_plan=True, execute=execute)
            return
        self._plan_joints(self.joint_target(), execute)

    def _plan_joints(self, goal: Optional[dict[str, float]], execute: bool) -> None:
        if not goal or self.group is None:
            return
        bad = within_limits(goal, self._model())
        if bad:
            self._set_status(f'Target outside the joint limits: {", ".join(bad)}', 'error')
            return
        self._set_status('Planning…', 'info')
        self.plan_btn.setEnabled(False)

        def ok(plan: PlannedTrajectory) -> None:
            self.plan_btn.setEnabled(True)
            self.plan = plan
            self._show_plan(plan)
            self.exec_btn.setEnabled(not self.rt.safety.read_only)
            self._set_status(f'Planned: {len(plan.times)} points, {plan.duration:.2f} s '
                             f'(planning {plan.planning_time:.2f} s)', 'ok')
            if execute:
                self.execute_plan()

        def err(exc) -> None:
            self.plan_btn.setEnabled(True)
            self._set_status(str(exc), 'error')

        self.call(self.svc.plan(self.group, goal, self.options()), ok, err)

    def _show_plan(self, plan: PlannedTrajectory) -> None:
        start = dict(plan.start)
        goal = plan.goal
        moves = [abs(goal[j] - start[j]) for j in plan.joint_names if j in start]
        biggest = max(moves, default=0.0)
        self.plan_label.setText(
            f'{plan.group}: {len(plan.times)} points, {plan.duration:.2f} s, largest joint '
            f'motion {math.degrees(biggest):.1f}°' if self.degrees else
            f'{plan.group}: {len(plan.times)} points, {plan.duration:.2f} s, largest joint '
            f'motion {biggest:.3f} rad')
        if self.plot is None:
            return
        self.plot.clear()
        for i, name in enumerate(plan.joint_names):
            ys = [p[i] for p in plan.positions]
            if self.degrees:
                ys = [math.degrees(y) for y in ys]
            self.plot.plot(list(plan.times), ys, name=name,
                           pen=pg.mkPen(PALETTE[i % len(PALETTE)], width=2))
        self.plot.setLabel('left', 'position', '°' if self.degrees else 'rad')

    def execute_plan(self) -> None:
        plan = self.plan
        if plan is None:
            self._set_status('Plan first', 'warn')
            return
        if not self.confirm_action('Execute trajectory',
                                   f'Move the robot ({plan.group}): {len(plan.times)} points, '
                                   f'{plan.duration:.2f} s?',
                                   'The trajectory is sent to move_group (execute_trajectory) '
                                   'and runs on the real controllers. Keep the emergency stop '
                                   'at hand.'):
            return
        self.exec_btn.setEnabled(False)

        def ok(res) -> None:
            success, msg = res
            self._set_status(f'Execution: {msg}', 'ok' if success else 'error')

        self.call(self.svc.execute(plan.plan_id), ok,
                  lambda e: self._set_status(f'Execution: {e}', 'error'))
        self.plan = None              # a plan runs once: the robot is no longer at its start

    def stop_motion(self) -> None:
        try:
            done = self.svc.stop_motion()
        except Exception as exc:  # noqa: BLE001
            self._set_status(f'STOP failed: {exc}', 'error')
            return
        self._set_status('Stop sent (' + '; '.join(done) + ')', 'warn')

    def _on_status(self, ev: MotionStatus) -> None:
        if ev.state == 'executing':
            self._set_status(f'Executing: {ev.message}', 'info')

    def _set_status(self, text: str, level: str = 'info') -> None:
        color = theme.COLORS.get({'ok': 'ok', 'warn': 'warn', 'error': 'error'}.get(level, 'info'))
        self.status.setStyleSheet(f'color: {color};')
        self.status.setText(text)
        if level == 'error':
            self.message(text, 8000)

    def _apply_read_only(self) -> None:
        super()._apply_read_only()
        if hasattr(self, 'exec_btn') and self.rt.safety.read_only:
            self.exec_btn.setEnabled(False)

    # ----------------------------------------------------------------- waypoints

    def _wp_reload(self) -> None:
        try:
            self.waypoints = self.svc.load_waypoints()
        except Exception as exc:  # noqa: BLE001
            self.waypoints = []
            self._set_status(f'Waypoints: {exc}', 'error')
        self._refresh_waypoints()

    def _refresh_waypoints(self) -> None:
        self.wp_path.setText(f'Stored in {self.svc.waypoints_path()}')
        self.wp_list.clear()
        for w in self.waypoints:
            kind = 'pose' if w.pose is not None else 'joints'
            it = QListWidgetItem(f'{w.name}   [{kind}, {w.group}]')
            it.setData(Qt.UserRole, w)
            if self.group is not None and w.group != self.group.name:
                it.setForeground(theme.color('stale'))
            self.wp_list.addItem(it)

    def _wp_save(self) -> None:
        if self.group is None:
            return
        name, ok = QInputDialog.getText(self, 'Save waypoint', 'Name:',
                                        text=f'wp{len(self.waypoints) + 1}')
        name = name.strip()
        if not ok or not name:
            return
        if self.tabs.currentIndex() == 1:
            w = Waypoint(name, self.group.name, pose=self.cartesian_target(),
                         ik_link=self.ik_link.currentText().strip())
        else:
            w = Waypoint(name, self.group.name, tuple(self.joint_target().items()))
        self.waypoints = [x for x in self.waypoints if x.name != name] + [w]
        self._wp_store()

    def _wp_store(self) -> None:
        try:
            path = self.svc.save_waypoints(self.waypoints)
            self.message(f'Waypoints saved to {path}')
        except Exception as exc:  # noqa: BLE001
            self.error('Waypoints', exc)
        self._refresh_waypoints()

    def _wp_selected(self) -> Optional[Waypoint]:
        it = self.wp_list.currentItem()
        return it.data(Qt.UserRole) if it is not None else None

    def _wp_load(self) -> None:
        w = self._wp_selected()
        if w is None:
            return
        if self.group is None or w.group != self.group.name:
            if w.group in [self.group_combo.itemText(i) for i in range(self.group_combo.count())]:
                self.group_combo.setCurrentText(w.group)
        if w.pose is not None:
            self.set_cartesian_target(w.pose)
            if w.ik_link:
                self.ik_link.setCurrentText(w.ik_link)
            self.ik = None
            self.ik_list.clear()
            self.tabs.setCurrentIndex(1)
        else:
            self.set_joint_target(dict(w.joints))
            self.tabs.setCurrentIndex(0)
        self.message(f'Waypoint {w.name} loaded: press Plan')

    def _wp_delete(self) -> None:
        w = self._wp_selected()
        if w is None:
            return
        self.waypoints = [x for x in self.waypoints if x.name != w.name]
        self._wp_store()

    def _wp_move(self, d: int) -> None:
        row = self.wp_list.currentRow()
        new = row + d
        if row < 0 or not 0 <= new < len(self.waypoints):
            return
        self.waypoints[row], self.waypoints[new] = self.waypoints[new], self.waypoints[row]
        self._wp_store()
        self.wp_list.setCurrentRow(new)
