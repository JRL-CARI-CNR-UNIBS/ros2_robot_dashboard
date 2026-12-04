"""Graphical view of ros2_control: controllers and hardware components as cards.

Each card lists its interfaces: inputs on the left (reference interfaces, state
interfaces read), outputs on the right (command interfaces, exported states).
Edges join the exact interface rows: solid for commands, dashed for states, faded
when the controller using them is not active. Cards can be dragged; the layout is
kept across refreshes while the set of cards does not change.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath,
                           QPen, QPolygonF)
from PySide6.QtWidgets import (QGraphicsItem, QGraphicsObject, QGraphicsPathItem, QGraphicsScene,
                               QGraphicsView)

from ....core.domain.control import ControlGraph, GraphNode, GraphPort, layer_graph
from .. import theme

STATE_COLOR = {'active': 'ok', 'inactive': 'warn', 'unconfigured': 'stale', 'finalized': 'error'}
SECTION_TITLE = {
    ('in', 'reference'): 'reference inputs',
    ('in', 'state'): 'state inputs',
    ('in', 'command'): 'command inputs',
    ('out', 'command'): 'command outputs',
    ('out', 'exported_state'): 'exported states',
    ('out', 'state'): 'state outputs',
}
EDGE_COLOR = {'command': '#3a7bd5', 'state': '#8a8a8a'}

ROW_H = 17.0
HEADER_H = 40.0
SECTION_H = 15.0
PAD = 10.0
MIN_W = 200.0
MAX_W = 380.0
COL_GAP = 150.0
ROW_GAP = 28.0
GROUP_MIN = 3          # interfaces with a common prefix shown as one row from this count
MIN_FIT_SCALE = 0.45   # below this, Fit shows the top of the graph at a readable size


def _short_type(t: str) -> str:
    return t.rsplit('/', 1)[-1] if t else ''


class Card(QGraphicsObject):
    """A controller or a hardware component."""

    def __init__(self, view: 'ControlGraphView', node: GraphNode):
        super().__init__()
        self.view = view
        self.node = node
        self.dimmed = False
        self.highlight = False
        # ('section', title) | ('port', GraphPort, count): count > 1 for a group row
        self._rows: list[tuple] = []
        self._hidden = 0
        self._port_y: dict[tuple[str, str], float] = {}
        self._row_key: dict[tuple[str, str], str] = {}   # (interface, side) -> row name
        self._rect = QRectF()
        self.setFlags(QGraphicsItem.ItemIsMovable | QGraphicsItem.ItemIsSelectable |
                      QGraphicsItem.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.OpenHandCursor)
        self.setZValue(2)
        self.set_node(node)

    @property
    def id(self) -> str:
        return self.node.id

    def set_node(self, node: GraphNode) -> None:
        self.prepareGeometryChange()
        self.node = node
        v = self.view
        rows: list[tuple] = []
        self._hidden = 0
        self._row_key = {}
        if not v.compact:
            for side in ('in', 'out'):
                sections: dict[str, list[GraphPort]] = {}
                for p in node.ports:
                    if p.side != side:
                        continue
                    if not v.show_all and not p.connected:
                        self._hidden += 1
                        continue
                    sections.setdefault(p.kind, []).append(p)
                for kind, ports in sections.items():
                    rows.append(('section', SECTION_TITLE.get((side, kind), kind)))
                    rows += self._group_rows(ports) if v.group else \
                        [('port', p, 1) for p in ports]
        for r in rows:
            if r[0] == 'port' and r[2] == 1:
                self._row_key[(r[1].name, r[1].side)] = r[1].name
        self._rows = rows
        fm = QFontMetricsF(v.row_font)
        fh = QFontMetricsF(v.title_font)
        w = max([MIN_W, fh.horizontalAdvance(node.name) + 2 * PAD + 70,
                 QFontMetricsF(v.small_font).horizontalAdvance(node.type) * 0.8 + 2 * PAD] +
                [fm.horizontalAdvance(r[1].name) + 3 * PAD + (30 if r[2] > 1 else 0)
                 for r in rows if r[0] == 'port'])
        w = min(w, MAX_W)
        y = HEADER_H
        self._port_y = {}
        for r in rows:
            if r[0] == 'section':
                y += SECTION_H
            else:
                self._port_y[(r[1].name, r[1].side)] = y + ROW_H / 2
                y += ROW_H
        if self._hidden:
            y += SECTION_H
        h = y + (6 if rows or self._hidden else 0)
        self._rect = QRectF(0, 0, w, h)
        self.setToolTip(self._tooltip())
        self.update()

    def _group_rows(self, ports: list[GraphPort]) -> list[tuple]:
        """Interfaces sharing a prefix (``force_mode/...``, ``joint1/...``) in one row."""
        heads: dict[str, list[GraphPort]] = {}
        for p in ports:
            heads.setdefault(p.name.split('/', 1)[0] if '/' in p.name else p.name, []).append(p)
        rows = []
        done = set()
        for p in ports:
            h = p.name.split('/', 1)[0] if '/' in p.name else p.name
            members = heads[h]
            if len(members) < GROUP_MIN or '/' not in p.name:
                rows.append(('port', p, 1))
                continue
            if h in done:
                continue
            done.add(h)
            name = f'{h}/*'
            g = GraphPort(name, p.side, p.kind,
                          False if any(m.available is False for m in members) else
                          (True if any(m.available for m in members) else None),
                          any(bool(m.claimed) for m in members),
                          any(m.connected for m in members))
            rows.append(('port', g, len(members)))
            for m in members:
                self._row_key[(m.name, m.side)] = name
        return rows

    def row_key(self, interface: str, side: str) -> str:
        """Name of the row that shows ``interface`` ('' when hidden)."""
        return self._row_key.get((interface, side), '')

    def _tooltip(self) -> str:
        n = self.node
        lines = [f'<b>{n.name}</b>', n.type or '', f'state: {n.state or "?"}']
        if self._hidden:
            lines.append(f'{self._hidden} interface(s) not connected (hidden)')
        return '<br>'.join(x for x in lines if x)

    # ----------------------------------------------------------------- geometry

    def boundingRect(self) -> QRectF:
        return self._rect.adjusted(-6, -6, 6, 6)

    def rect(self) -> QRectF:
        return self._rect

    def port_pos(self, name: str, side: str) -> QPointF:
        y = self._port_y.get((self._row_key.get((name, side), name), side))
        if y is None:                       # compact card or hidden row: header anchor
            y = HEADER_H / 2
        x = 0.0 if side == 'in' else self._rect.width()
        return self.mapToScene(QPointF(x, y))

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged:
            self.view.card_moved(self)
        return super().itemChange(change, value)

    # ----------------------------------------------------------------- painting

    def paint(self, painter: QPainter, option, widget=None) -> None:
        dark = theme.current() == 'dark'
        n = self.node
        r = self._rect
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(0.25 if self.dimmed else 1.0)
        body = QColor('#2f2f34') if dark else QColor('#ffffff')
        text = QColor('#e6e6e6') if dark else QColor('#202020')
        muted = QColor('#9a9a9a') if dark else QColor('#707070')
        state_c = theme.color(STATE_COLOR.get(n.state, 'stale'))
        if n.kind == 'component':
            border = QColor('#b0b0b0') if dark else QColor('#505050')
            head = QColor('#45454d') if dark else QColor('#e8e8ec')
        else:
            border = QColor('#6ea0e6') if dark else QColor('#3a7bd5')
            head = QColor('#2d4a73') if dark else QColor('#dce9fb')
        pen = QPen(border, 2.6 if (self.isSelected() or self.highlight) else 1.3)
        if self.isSelected():
            pen.setColor(QColor('#e67e22'))
        if n.kind == 'controller' and n.state != 'active':
            pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(QBrush(body))
        radius = 3.0 if n.kind == 'component' else 8.0
        painter.drawRoundedRect(r, radius, radius)
        # header
        hp = QPainterPath()
        hr = QRectF(r.left(), r.top(), r.width(), HEADER_H)
        hp.addRoundedRect(hr, radius, radius)
        if self._rows or self._hidden:
            hp.addRect(QRectF(r.left(), HEADER_H - radius, r.width(), radius))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(head))
        painter.drawPath(hp.simplified())
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(r, radius, radius)
        # state badge
        label = n.state or ''
        painter.setFont(self.view.small_font)
        fm = QFontMetricsF(self.view.small_font)
        if label:
            bw = fm.horizontalAdvance(label) + 12
            badge = QRectF(r.right() - bw - 6, 6, bw, 15)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(state_c))
            painter.drawRoundedRect(badge, 7, 7)
            painter.setPen(QColor('white'))
            painter.drawText(badge, Qt.AlignCenter, label)
        else:
            bw = 0
        painter.setPen(text)
        painter.setFont(self.view.title_font)
        title_r = QRectF(PAD, 3, r.width() - 2 * PAD - bw - 6, 20)
        painter.drawText(title_r, Qt.AlignLeft | Qt.AlignVCenter,
                         QFontMetricsF(self.view.title_font).elidedText(
                             n.name, Qt.ElideMiddle, title_r.width()))
        painter.setFont(self.view.small_font)
        painter.setPen(muted)
        kind = 'hardware ' + (n.type or 'component') if n.kind == 'component' else \
            _short_type(n.type)
        painter.drawText(QRectF(PAD, 21, r.width() - 2 * PAD, 15), Qt.AlignLeft | Qt.AlignVCenter,
                         fm.elidedText(kind, Qt.ElideMiddle, r.width() - 2 * PAD))
        # rows
        y = HEADER_H
        rf = self.view.row_font
        rfm = QFontMetricsF(rf)
        flt = self.view.filter_text
        for row_ in self._rows:
            if row_[0] == 'section':
                painter.setFont(self.view.small_font)
                painter.setPen(muted)
                painter.drawText(QRectF(PAD, y, r.width() - 2 * PAD, SECTION_H),
                                 Qt.AlignHCenter | Qt.AlignBottom, row_[1])
                y += SECTION_H
                continue
            p: GraphPort = row_[1]
            count = row_[2]
            row = QRectF(PAD + 4, y, r.width() - 2 * PAD - 8, ROW_H)
            color = text
            if p.available is False:
                color = theme.color('error')
            elif not p.connected:
                color = muted
            f = QFont(rf)
            f.setBold(bool(p.claimed) or bool(flt and flt in p.name.lower()))
            painter.setFont(f)
            painter.setPen(color)
            align = (Qt.AlignLeft if p.side == 'in' else Qt.AlignRight) | Qt.AlignVCenter
            label = f'{p.name}  ({count})' if count > 1 else p.name
            painter.drawText(row, align, rfm.elidedText(label, Qt.ElideMiddle, row.width()))
            # port dot
            cx = 0.0 if p.side == 'in' else r.width()
            dot_c = QColor(EDGE_COLOR['command' if p.kind in ('command', 'reference')
                                      else 'state'])
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(QBrush(dot_c if p.connected else body))
            painter.drawEllipse(QPointF(cx, y + ROW_H / 2), 3.6, 3.6)
            y += ROW_H
        if self._hidden:
            painter.setFont(self.view.small_font)
            painter.setPen(muted)
            painter.drawText(QRectF(PAD, y, r.width() - 2 * PAD, SECTION_H), Qt.AlignCenter,
                             f'+{self._hidden} not connected')

    # ----------------------------------------------------------------- hover

    def hoverEnterEvent(self, event) -> None:
        self.view.set_hover(self.id)
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self.view.set_hover(None)
        super().hoverLeaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        self.view.card_released(self)


class Edge(QGraphicsPathItem):
    """One curve per pair of rows; a grouped row carries several interfaces."""

    def __init__(self, src: Card, dst: Card, interfaces: list[str], kind: str, active: bool):
        super().__init__()
        self.src, self.dst = src, dst
        self.interfaces = interfaces
        self.interface = interfaces[0]
        self.kind = kind
        self.active = active
        self.setZValue(1)
        more = f'\n… {len(interfaces) - 20} more' if len(interfaces) > 20 else ''
        names = '\n'.join(interfaces[:20]) + more
        self.setToolTip(f'{names}\n{kind} · {src.node.name} → {dst.node.name}')
        self.setAcceptHoverEvents(True)
        self._hover = False
        self.emphasis = 0          # -1 dimmed, 0 normal, 1 highlighted
        self.update_path()

    def update_path(self) -> None:
        p1 = self.src.port_pos(self.interface, 'out')
        p2 = self.dst.port_pos(self.interface, 'in')
        dx = abs(p2.x() - p1.x()) * 0.5
        if p2.x() < p1.x() + 30:            # backwards: loop around
            dx = 90 + dx * 0.25
        dx = max(dx, 40.0)
        end = p2 - QPointF(7, 0)
        path = QPainterPath(p1)
        path.cubicTo(p1 + QPointF(dx, 0), end - QPointF(dx, 0), end)
        path.addPolygon(QPolygonF([p2, p2 + QPointF(-8, -4), p2 + QPointF(-8, 4), p2]))
        self.setPath(path)
        self._restyle()

    def _restyle(self) -> None:
        c = QColor(EDGE_COLOR[self.kind])
        width = 1.4
        if not self.active:
            c.setAlpha(110)
        if self.emphasis < 0:
            c.setAlpha(35)
        if self.emphasis > 0 or self._hover:
            width = 2.6
            c.setAlpha(255)
        pen = QPen(c, width)
        if self.kind == 'state':
            pen.setStyle(Qt.DashLine)
        if not self.active:
            pen.setStyle(Qt.DotLine)
        self.setPen(pen)
        self.setBrush(Qt.NoBrush)

    def set_emphasis(self, value: int) -> None:
        if value != self.emphasis:
            self.emphasis = value
            self._restyle()

    def paint(self, painter: QPainter, option, widget=None) -> None:
        # Fill only the arrow head (the closed sub-path), not the curve.
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(self.pen())
        painter.setBrush(Qt.NoBrush)
        polys = self.path().toSubpathPolygons()
        if polys:
            painter.drawPolyline(polys[0])
        if len(polys) > 1:
            painter.setBrush(QBrush(self.pen().color()))
            pen = QPen(self.pen())
            pen.setStyle(Qt.SolidLine)
            painter.setPen(pen)
            painter.drawPolygon(polys[1])

    def shape(self) -> QPainterPath:
        from PySide6.QtGui import QPainterPathStroker
        s = QPainterPathStroker()
        s.setWidth(8)
        return s.createStroke(self.path())

    def hoverEnterEvent(self, event) -> None:
        self._hover = True
        self._restyle()
        self.setZValue(3)

    def hoverLeaveEvent(self, event) -> None:
        self._hover = False
        self._restyle()
        self.setZValue(1)


class ControlGraphView(QGraphicsView):
    """Shows a :class:`ControlGraph`. ``node_menu`` gives a node id and a global position."""

    node_menu = Signal(str, object)
    node_double_clicked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.BoundingRectViewportUpdate)
        self.title_font = QFont()
        self.title_font.setPointSize(10)
        self.title_font.setBold(True)
        self.small_font = QFont()
        self.small_font.setPointSize(7)
        self.row_font = QFont()
        self.row_font.setPointSize(8)
        self.compact = False
        self.show_all = False
        self.group = True
        self.filter_text = ''
        self.graph = ControlGraph()
        self.cards: dict[str, Card] = {}
        self.edges: list[Edge] = []
        self._user_moved = False
        self._fitted = False
        self._hover: Optional[str] = None
        self._layouting = False

    # ----------------------------------------------------------------- data

    def set_graph(self, graph: ControlGraph) -> None:
        if graph == self.graph and self.cards:
            return
        old_ids = set(self.cards)
        self.graph = graph
        new_ids = {n.id for n in graph.nodes}
        scene = self.scene()
        for nid in old_ids - new_ids:
            scene.removeItem(self.cards.pop(nid))
        resized = False
        for n in graph.nodes:
            card = self.cards.get(n.id)
            if card is None:
                card = Card(self, n)
                scene.addItem(card)
                self.cards[n.id] = card
            elif card.node != n:
                size = card.rect().size()
                card.set_node(n)
                resized = resized or card.rect().size() != size
        self._rebuild_edges()
        if new_ids != old_ids or resized:
            if self._user_moved and old_ids:
                self._place_new(new_ids - old_ids)
            else:
                self.relayout(fit=False)
        self._apply_filter()
        if not self._fitted and self.cards:
            self.fit()
            self._fitted = True

    def set_compact(self, value: bool) -> None:
        self.compact = value
        self._refresh_cards()

    def set_show_all(self, value: bool) -> None:
        self.show_all = value
        self._refresh_cards()

    def set_grouped(self, value: bool) -> None:
        self.group = value
        self._refresh_cards()

    def set_filter(self, text: str) -> None:
        self.filter_text = text.strip().lower()
        self._apply_filter()

    def _refresh_cards(self) -> None:
        for c in self.cards.values():
            c.set_node(c.node)
        self._rebuild_edges()
        self.relayout(fit=False)

    # ----------------------------------------------------------------- layout

    def relayout(self, fit: bool = True) -> None:
        layers = layer_graph(self.graph)
        cols: dict[int, list[Card]] = {}
        for nid, (c, r) in sorted(layers.items(), key=lambda kv: kv[1]):
            if nid in self.cards:
                cols.setdefault(c, []).append(self.cards[nid])
        # Columns much taller than the hardware column are wrapped into sub-columns.
        hw_cols = {c for c, cards in cols.items() if any(k.node.kind == 'component'
                                                         for k in cards)}
        hw_h = max((sum(k.rect().height() + ROW_GAP for k in cols[c]) for c in hw_cols),
                   default=0.0)
        limit = max(900.0, hw_h * 1.1)
        wrapped: dict[float, list[Card]] = {}
        for c in sorted(cols):
            sub, h = 0, 0.0
            for card in cols[c]:
                ch = card.rect().height() + ROW_GAP
                if h > 0 and h + ch > limit and c not in hw_cols:
                    sub, h = sub + 1, 0.0
                wrapped.setdefault(c + sub * 0.01, []).append(card)
                h += ch
        cols = wrapped
        self._layouting = True
        x = 0.0
        heights = {c: sum(card.rect().height() for card in cards) + ROW_GAP * (len(cards) - 1)
                   for c, cards in cols.items()}
        tallest = max(heights.values(), default=0.0)
        for c in sorted(cols):
            cards = cols[c]
            y = (tallest - heights[c]) / 2
            width = max(card.rect().width() for card in cards)
            for card in cards:
                card.setPos(x + (width - card.rect().width()) / 2, y)
                y += card.rect().height() + ROW_GAP
            x += width + COL_GAP
        self._layouting = False
        self._user_moved = False
        self._update_edges()
        self._update_scene_rect()
        if fit:
            self.fit()

    def _place_new(self, ids: set[str]) -> None:
        bottom = max((c.sceneBoundingRect().bottom() for nid, c in self.cards.items()
                      if nid not in ids), default=0.0)
        x = 0.0
        for nid in sorted(ids):
            card = self.cards[nid]
            card.setPos(x, bottom + 2 * ROW_GAP)
            x += card.rect().width() + COL_GAP / 2

    def _rebuild_edges(self) -> None:
        scene = self.scene()
        for e in self.edges:
            scene.removeItem(e)
        self.edges = []
        merged: dict[tuple, list] = {}
        for ge in self.graph.edges:
            src, dst = self.cards.get(ge.src), self.cards.get(ge.dst)
            if src is None or dst is None:
                continue
            key = (ge.src, ge.dst, ge.kind, src.row_key(ge.interface, 'out'),
                   dst.row_key(ge.interface, 'in'))
            entry = merged.setdefault(key, [src, dst, [], False])
            entry[2].append(ge.interface)
            entry[3] = entry[3] or ge.active
        for (_s, _d, kind, _a, _b), (src, dst, itfs, active) in merged.items():
            item = Edge(src, dst, itfs, kind, active)
            scene.addItem(item)
            self.edges.append(item)
        self._update_scene_rect()

    def _update_edges(self) -> None:
        for e in self.edges:
            e.update_path()

    def _update_scene_rect(self) -> None:
        rect = self.scene().itemsBoundingRect().adjusted(-200, -200, 200, 200)
        self.scene().setSceneRect(rect)

    def card_moved(self, card: Card) -> None:
        if self._layouting:
            return
        self._user_moved = True
        for e in self.edges:
            if e.src is card or e.dst is card:
                e.update_path()

    def card_released(self, card: Card) -> None:
        self._update_scene_rect()

    # ----------------------------------------------------------------- emphasis

    def set_hover(self, node_id: Optional[str]) -> None:
        self._hover = node_id
        for e in self.edges:
            if node_id is None:
                e.set_emphasis(0)
            elif e.src.id == node_id or e.dst.id == node_id:
                e.set_emphasis(1)
            else:
                e.set_emphasis(-1)
        for c in self.cards.values():
            c.highlight = node_id is not None and any(
                (e.src.id == node_id and e.dst is c) or (e.dst.id == node_id and e.src is c)
                for e in self.edges)
            c.update()

    def _matches(self, card: Card) -> bool:
        t = self.filter_text
        if not t:
            return True
        n = card.node
        return (t in n.name.lower() or t in n.type.lower()
                or any(t in p.name.lower() for p in n.ports))

    def _apply_filter(self) -> None:
        for c in self.cards.values():
            c.dimmed = not self._matches(c)
            c.update()
        for e in self.edges:
            e.setOpacity(0.15 if (e.src.dimmed and e.dst.dimmed) else 1.0)

    def select(self, node_id: str) -> None:
        self.scene().clearSelection()
        card = self.cards.get(node_id)
        if card is not None:
            card.setSelected(True)
            self.ensureVisible(card)

    # ----------------------------------------------------------------- interaction

    def fit(self) -> None:
        rect = self.scene().itemsBoundingRect().adjusted(-20, -20, 20, 20)
        if not rect.isEmpty():
            self.fitInView(rect, Qt.KeepAspectRatio)
            s = self.transform().m11()
            if s > 1.0:
                self.resetTransform()
                self.centerOn(rect.center())
            elif s < MIN_FIT_SCALE:
                # Too big to read when fitted: readable size, top of the graph.
                self.resetTransform()
                self.scale(MIN_FIT_SCALE, MIN_FIT_SCALE)
                view_h = self.viewport().height() / MIN_FIT_SCALE
                self.centerOn(rect.center().x(), rect.top() + view_h / 2)

    def _card_at(self, pos) -> Optional[Card]:
        for item in self.items(pos):
            if isinstance(item, Card):
                return item
        return None

    def contextMenuEvent(self, event) -> None:
        card = self._card_at(event.pos())
        if card is not None:
            self.select(card.id)
            self.node_menu.emit(card.id, event.globalPos())

    def mouseDoubleClickEvent(self, event) -> None:
        card = self._card_at(event.position().toPoint())
        if card is not None:
            self.node_double_clicked.emit(card.id)
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event) -> None:
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)

    # ----------------------------------------------------------------- export

    def export(self, path: str) -> None:
        scene = self.scene()
        rect = scene.itemsBoundingRect().adjusted(-20, -20, 20, 20)
        if path.endswith('.svg'):
            from PySide6.QtSvg import QSvgGenerator
            gen = QSvgGenerator()
            gen.setFileName(path)
            gen.setSize(rect.size().toSize())
            gen.setViewBox(QRectF(0, 0, rect.width(), rect.height()))
            p = QPainter(gen)
            scene.render(p, QRectF(0, 0, rect.width(), rect.height()), rect)
            p.end()
            return
        scale = 2.0
        while rect.width() * rect.height() * scale * scale > 32e6 and scale > 0.5:
            scale /= 1.4
        img = QImage((rect.size() * scale).toSize(), QImage.Format_ARGB32)
        img.fill(Qt.white if theme.current() == 'light' else QColor(42, 42, 46))
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        scene.render(p, QRectF(0, 0, img.width(), img.height()), rect)
        p.end()
        if not img.save(path):
            raise OSError(f'cannot write {path}')
