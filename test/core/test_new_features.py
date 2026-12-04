"""Pure logic of the controller graph, image conversion and the teach pendant (no ROS)."""

from __future__ import annotations

import array
import math
import types

import numpy as np
import pytest

from ros2_robot_dashboard.core.domain.control import (ControllerInfo, HwComponentInfo,
                                                      HwInterfaceInfo, build_control_graph,
                                                      layer_graph)
from ros2_robot_dashboard.core.domain.motion import (CartesianPose, Waypoint, parse_srdf,
                                                     rank_solutions, waypoint_from_dict,
                                                     waypoint_to_dict, within_limits)
from ros2_robot_dashboard.core.domain.robot import parse_urdf
from ros2_robot_dashboard.core.msgs.image import (UnsupportedEncoding, apply_colormap,
                                                  convert_image, depth_png_payload)

# --------------------------------------------------------------------------- control graph


def _itf(name, kind, available=True, claimed=False):
    return HwInterfaceInfo(name, kind, available, claimed)


def _cell():
    ctrls = [
        ControllerInfo('top', 'T', 'active', ('pid/j1/position',), ('pid/j1/position',),
                       ('j1/position',)),
        ControllerInfo('pid', 'PID', 'active', ('j1/effort',), ('j1/effort',),
                       ('j1/position',), is_chainable=True, is_chained=True,
                       reference_interfaces=('pid/j1/position',)),
        ControllerInfo('jsb', 'JSB', 'active', (), (), ('j1/position', 'j1/velocity')),
        ControllerInfo('idle', 'X', 'inactive', (), ('j1/effort',), ()),
    ]
    comp = HwComponentInfo('arm', 'system', 'mock', 3, 'active',
                           (_itf('j1/effort', 'command', claimed=True),),
                           (_itf('j1/position', 'state'), _itf('j1/velocity', 'state'),
                            _itf('gpio/unused', 'state')))
    return ctrls, [_itf('j1/effort', 'command', claimed=True)], [comp]


def test_control_graph_edges_and_ports():
    g = build_control_graph(*_cell())
    edges = {(e.src, e.dst, e.interface, e.kind, e.active) for e in g.edges}
    assert ('ctrl:top', 'ctrl:pid', 'pid/j1/position', 'command', True) in edges   # chaining
    assert ('ctrl:pid', 'hw:arm', 'j1/effort', 'command', True) in edges
    assert ('hw:arm', 'ctrl:jsb', 'j1/velocity', 'state', True) in edges
    assert ('ctrl:idle', 'hw:arm', 'j1/effort', 'command', False) in edges          # inactive
    arm = g.node('hw:arm')
    assert arm.port('j1/effort', 'in').claimed
    assert not arm.port('gpio/unused', 'out').connected
    assert g.node('ctrl:pid').port('pid/j1/position', 'in').kind == 'reference'


def test_control_graph_prefix_fallback_and_hardware_node():
    """Old distros: no reference_interfaces, no components."""
    ctrls = [ControllerInfo('top', 'T', 'active', ('pid/x',), ('pid/x',), ()),
             ControllerInfo('pid', 'PID', 'active', ('j/eff',), ('j/eff',), ())]
    g = build_control_graph(ctrls, [_itf('pid/x', 'command'), _itf('j/eff', 'command')])
    edges = {(e.src, e.dst) for e in g.edges}
    assert ('ctrl:top', 'ctrl:pid') in edges and ('ctrl:pid', 'hw:hardware') in edges


def test_layer_graph_columns():
    lay = layer_graph(build_control_graph(*_cell()))
    assert lay['ctrl:top'][0] < lay['ctrl:pid'][0] < lay['hw:arm'][0] < lay['ctrl:jsb'][0]


# --------------------------------------------------------------------------- images

def _img(enc, h, w, step, data, big=False):
    return types.SimpleNamespace(encoding=enc, height=h, width=w, step=step, data=data,
                                 is_bigendian=big)


def test_image_bgr_with_row_padding():
    a = np.zeros((2, 8), np.uint8)
    a[:, :6] = np.arange(12).reshape(2, 6)
    f = convert_image(_img('bgr8', 2, 2, 8, array.array('B', a.tobytes())))
    assert f.display.shape == (2, 2, 3)
    assert f.display[0, 0].tolist() == [2, 1, 0]            # BGR -> RGB
    assert f.value_at(1, 1) == (9, 10, 11)                   # raw values kept


def test_image_depth_big_endian_scaled_and_colormap():
    d = np.array([[0, 1000], [2000, 3000]], dtype='>u2')
    f = convert_image(_img('16UC1', 2, 2, 4, d.tobytes(), big=True))
    assert f.value_range == (1000.0, 3000.0)                 # zeros ignored
    assert f.display.tolist() == [[0, 0], [127, 255]]
    assert f.value_at(1, 1) == (3000,)
    f = convert_image(_img('32FC1', 1, 2, 8, np.array([[np.nan, 2.0]], '<f4').tobytes()),
                      value_range=(0.0, 4.0), colormap='jet')
    assert f.display.shape == (1, 2, 3)
    assert apply_colormap(np.zeros((1, 1), np.uint8), 'gray').shape == (1, 1)


def test_image_bayer_yuv_and_errors():
    f = convert_image(_img('bayer_rggb8', 2, 2, 2, bytes([10, 20, 30, 40])))
    assert f.display.tolist() == [[[10, 25, 40]]]
    f = convert_image(_img('yuv422', 1, 2, 4, bytes([128, 100, 128, 200])))
    assert f.display[0, :, 0].tolist() == [100, 200]
    with pytest.raises(UnsupportedEncoding):
        convert_image(_img('weird', 1, 1, 1, b'\0'))
    with pytest.raises(ValueError):
        convert_image(_img('rgb8', 2, 2, 6, b'\0' * 5))
    assert depth_png_payload(b'x' * 12 + b'\x89PNGrest') == b'\x89PNGrest'


# --------------------------------------------------------------------------- motion

URDF = """<robot name="r">
  <link name="world"/><link name="base"/><link name="l1"/><link name="l2"/><link name="tool"/>
  <joint name="fix" type="fixed"><parent link="world"/><child link="base"/></joint>
  <joint name="j1" type="revolute"><parent link="base"/><child link="l1"/>
    <limit lower="-1" upper="1" velocity="1" effort="1"/></joint>
  <joint name="j2" type="continuous"><parent link="l1"/><child link="l2"/></joint>
  <joint name="j3" type="prismatic"><parent link="l2"/><child link="tool"/>
    <limit lower="0" upper="0.5" velocity="1" effort="1"/></joint>
</robot>"""

SRDF = """<robot name="r">
  <virtual_joint name="v" type="fixed" parent_frame="map" child_link="world"/>
  <group name="arm"><chain base_link="world" tip_link="l2"/></group>
  <group name="slide"><joint name="j3"/></group>
  <group name="all"><group name="arm"/><group name="slide"/></group>
  <group_state name="home" group="arm"><joint name="j1" value="0.5"/>
    <joint name="j2" value="0"/></group_state>
</robot>"""


def test_parse_srdf_groups_and_states():
    model = parse_urdf(URDF)
    groups = {g.name: g for g in parse_srdf(SRDF, model)}
    assert groups['arm'].joints == ('j1', 'j2')               # fixed joint dropped
    assert groups['arm'].tip_link == 'l2'
    assert groups['all'].joints == ('j1', 'j2', 'j3')
    assert groups['slide'].tip_link == 'tool'
    assert groups['arm'].named_state('home') == {'j1': 0.5, 'j2': 0.0}
    from ros2_robot_dashboard.core.services.motion_service import srdf_planning_frame
    assert srdf_planning_frame(SRDF) == 'map'


def test_rank_solutions_dedup_unwrap_and_limits():
    model = parse_urdf(URDF)
    cur = {'j1': 0.0, 'j2': 0.1}
    sols = [{'j1': 0.9, 'j2': 0.1}, {'j1': 0.1, 'j2': 0.1 + 2 * math.pi},
            {'j1': 0.1, 'j2': 0.1}, {'j1': 0.5}]
    ranked, dist = rank_solutions(sols, cur, ('j1', 'j2'), model)
    assert len(ranked) == 2                                  # unwrap made two equal
    assert ranked[0] == pytest.approx({'j1': 0.1, 'j2': 0.1})
    assert dist == sorted(dist)
    assert within_limits({'j1': 1.5, 'j2': 9.0, 'j3': 0.2}, model) == ['j1']


def test_waypoint_roundtrip():
    w = Waypoint('p', 'arm', pose=CartesianPose.from_rpy('base', (1, 2, 3), (0, 0, math.pi / 2)),
                 ik_link='tool')
    back = waypoint_from_dict(waypoint_to_dict(w))
    assert back.pose.position == (1.0, 2.0, 3.0)
    assert back.pose.rpy[2] == pytest.approx(math.pi / 2)
    j = waypoint_from_dict(waypoint_to_dict(Waypoint('q', 'arm', (('j1', 0.25),))))
    assert dict(j.joints) == {'j1': 0.25}
    with pytest.raises(ValueError):
        waypoint_from_dict({'name': 'empty'})


def test_merge_planners():
    from ros2_robot_dashboard.core.domain.motion import merge_planners
    cat = merge_planners(
        [('OMPL', 'ompl', ['arm']), ('Pilz', 'pilz', ['PTP', 'LIN', 'CIRC'])],
        {'ompl': ['RRTConnect', 'arm'], 'unknown': ['X']}, ['ompl', 'chomp'],
        {'pilz': 'LIN'}, 'ompl')
    assert [p.id for p in cat.pipelines] == ['ompl', 'pilz', 'chomp']
    assert cat.pipeline('ompl').planners == ('arm', 'RRTConnect')
    assert cat.pipeline('pilz').planners[0] == 'LIN'          # default first
    assert cat.pipeline('chomp').planners == () and cat.default_pipeline == 'ompl'
