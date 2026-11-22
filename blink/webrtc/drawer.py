"""A WebRTC room's audio as a call in the audio call drawer.

A room joined over WebRTC (blink.webrtc.videoroom) is no SIP session, so it had no tile among the calls. Here each
room gets one, above the SIP calls, drawn as theirs (AudioSessionWidget), and the drawer's rule applies to it: one
audio call has the focus, the others are on hold.

- The tile selected (clicked, or when the room is joined): the SIP calls are deselected and so put on hold, as for
  any call taking the focus (SessionManager's selection), the other rooms too; the room is taken off hold.
- A SIP call selected (clicked, a new call started or answered): the rooms are put on hold. WebRTC has no hold: our
  microphone and the room's audio are muted locally (VideoroomSession.set_on_hold), nothing is signalled to the room.
  The microphone comes back as the user left it (the mute button, the room window's mute).
- Its buttons: Conference info, the room's window, hold (resume), leave (the room, its window and its chat). No
  mute: hold already mutes our microphone (and the room's audio), the room window has its own mute.
"""

import time

from datetime import timedelta

from PyQt6.QtCore import QObject, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPalette, QPen
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from blink.logging import ActivityLog
from blink.resources import Resources
from blink.sessions import AudioSessionWidget
from blink.util import translate
from blink.widgets.buttons import MiddleSegment, SegmentButton
from blink.widgets.labels import Status


__all__ = ['RoomAudio']


class _RoomView(object):
    """What AudioSessionWidget reads of a call, for a room."""

    def __init__(self, name):
        self.name = name
        self.type = 'Video conference'
        self.codec_info = 'WebRTC'
        self.duration = timedelta(0)
        self.media_connected = False
        self.latency = 0
        self.packet_loss = 0
        self.status = Status(translate('sessions', 'Connecting...'))
        self.tls = True             # the websocket and DTLS-SRTP: always encrypted to the server
        self.srtp = False
        self.stereo = False


class RoomAudioWidget(AudioSessionWidget):
    clicked = pyqtSignal()
    doubleClicked = pyqtSignal()

    def update_rtp_encryption_icon(self):
        self.srtp_label.setPixmap(self.pixmaps.grey_lock)      # (no SIP audio stream: never shown)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super(RoomAudioWidget, self).mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.doubleClicked.emit()
        super(RoomAudioWidget, self).mouseDoubleClickEvent(event)


class RoomParticipants(QWidget):
    """Who is in the room, attached under its tile: a row each, the name, a small level meter (left and right for
    stereo), muted shown; the bridge, our own SIP leg and the extra videos left out."""

    ROW = 22

    def __init__(self, session, parent=None):
        super(RoomParticipants, self).__init__(parent)
        self.session = session
        self._watched = set()
        session.participantsChanged.connect(self.refresh)
        self.refresh()

    def people(self):
        return [participant for participant in list(self.session.participants.values())
                if participant.visible and not getattr(participant, 'parent', None)]

    def refresh(self):
        people = self.people()
        for participant in people:
            if participant not in self._watched:
                self._watched.add(participant)
                participant.levelsChanged.connect(self.update)
                participant.changed.connect(self.update)
        self._watched &= set(people)
        self.setFixedHeight(self.ROW * len(people) + (6 if people else 0))
        self.setVisible(bool(people))
        self.update()

    def paintEvent(self, event):
        from blink.sessions import audio_tile_colors
        from blink.webrtc.videoroomwindow import VU_COLORS, VU_RED, VU_YELLOW
        colors = audio_tile_colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2, -3, -2, -2)      # up into the tile's bottom border: one piece with it
        painter.setPen(QPen(colors.border, 2.0))
        painter.setBrush(colors.body)
        painter.drawRoundedRect(rect, 3, 3)
        text_color = self.palette().color(QPalette.ColorRole.WindowText)
        dim = QColor(text_color)
        dim.setAlpha(110)
        metrics = self.fontMetrics()
        for row, participant in enumerate(self.people()):
            top = 3 + row * self.ROW
            line = QRectF(12, top, self.width() - 24, self.ROW)
            meter_width = 46
            muted = bool(participant.muted)
            painter.setPen(dim if muted else text_color)
            name = metrics.elidedText(participant.name, Qt.TextElideMode.ElideRight, int(line.width() - meter_width - 50))
            painter.drawText(line.adjusted(0, 0, -meter_width - 50, 0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)
            if muted:
                painter.setPen(QColor('#e5484d'))
                painter.drawText(line.adjusted(0, 0, -meter_width - 6, 0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 translate('sessions', 'muted'))
            # the meter: horizontal LED bars, one per channel
            levels = list(participant.levels or [0.0]) if not muted else [0.0] * max(1, len(participant.levels or []))
            segments, bar_height = 12, 4 if len(levels) == 2 else 6
            meter = QRectF(line.right() - meter_width, line.center().y() - (bar_height * len(levels) + 2 * (len(levels) - 1)) / 2,
                           meter_width, bar_height)
            painter.setPen(Qt.PenStyle.NoPen)
            for channel, level in enumerate(levels):
                y = meter.top() + channel * (bar_height + 2)
                lit = int(round(max(0.0, min(1.0, level)) * segments))
                step = meter_width / segments
                for segment in range(segments):
                    fraction = (segment + 1) / segments
                    color = QColor(VU_COLORS[2] if fraction > VU_RED else VU_COLORS[1] if fraction > VU_YELLOW else VU_COLORS[0])
                    if segment >= lit:
                        color.setAlpha(45)
                    painter.setBrush(color)
                    painter.drawRect(QRectF(meter.left() + segment * step, y, step - 1, bar_height))
        painter.end()

    def close(self):
        try:
            self.session.participantsChanged.disconnect(self.refresh)
        except TypeError:
            pass
        for participant in self._watched:
            for signal in (participant.levelsChanged, participant.changed):
                try:
                    signal.disconnect(self.update)
                except TypeError:
                    pass
        self._watched = set()


class RoomAudioTile(QObject):
    """One room's tile."""

    def __init__(self, session, owner):
        super(RoomAudioTile, self).__init__()
        self.session = session
        self.owner = owner
        self.joined_at = time.monotonic() if session.state == 'established' else None
        self.view = _RoomView(self.display_name() or session.room)
        self.view.stereo = bool(getattr(session, 'stereo', False))
        self.widget = RoomAudioWidget(self.view)
        self.widget.setToolTip(session.room)
        self.widget.setFixedHeight(self.widget.sizeHint().height())
        # the tile and, attached under it, who is in the room: one block in the drawer
        self.container = QWidget()
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.widget)
        self.participants = RoomParticipants(session, self.container)
        layout.addWidget(self.participants)
        widget = self.widget
        widget.record_button.hide()
        # the info button as a SIP call's (its own icon): the room's Conference info, with its audio graphs; the room's
        # window from a button of its own, right of it
        widget.info_button.setToolTip(translate('sessions', 'Conference info: participants, round trip and loss'))
        self.window_button = SegmentButton(widget)
        self.window_button.setFixedSize(QSize(22, 22))
        self.window_button.type = MiddleSegment
        self.window_button.setIcon(QIcon(Resources.get('icons/video.png')))
        self.window_button.setToolTip(translate('sessions', 'Show the video conference window'))
        widget.button_layout.insertWidget(widget.button_layout.indexOf(widget.info_button) + 1, self.window_button)
        # no mute button: a room has no hold of its own (WebRTC), its hold is our microphone and the room's audio muted
        # here, so Hold alone does it for the user, as in Blink for macOS (the room window keeps its own mute)
        widget.mute_button.hide()
        widget.hold_button.setToolTip(translate('sessions', 'Put the conference on hold'))
        widget.hangup_button.setToolTip(translate('sessions', 'Leave the conference'))
        widget.hangup_button.setEnabled(True)
        widget.info_button.clicked.connect(self._SH_InfoButtonClicked)
        self.window_button.clicked.connect(self._SH_WindowButtonClicked)
        widget.mute_button.clicked.connect(self._SH_MuteButtonClicked)
        widget.hold_button.clicked.connect(self._SH_HoldButtonClicked)
        widget.hangup_button.clicked.connect(self.hangup)
        widget.clicked.connect(lambda: owner.select(self))
        widget.doubleClicked.connect(self._SH_WindowButtonClicked)
        session.stateChanged.connect(self._SH_StateChanged)
        session.audioMutedChanged.connect(lambda muted: self.update())
        session.holdChanged.connect(lambda on_hold: self.update())
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.update)
        self.timer.start()
        self.update()

    def display_name(self):
        """The name of a contact with the room's address, '' when there is none (the address says it then)."""
        try:
            from blink.contacts import URIUtils
            contact, contact_uri = URIUtils.find_contact(self.session.sip_room)
            name = str(getattr(contact, 'name', '') or '')
        except Exception:
            return ''
        room = self.session.sip_room.lower()
        return '' if name.lower() in (room, room.split('@', 1)[0]) else name

    def started(self):
        """When the room was joined, epoch seconds, None before."""
        return None if self.joined_at is None else time.time() - (time.monotonic() - self.joined_at)

    def _SH_StateChanged(self, state, reason):
        if state == 'established' and self.joined_at is None:
            self.joined_at = time.monotonic()
        self.update()
        if state == 'terminated':
            self.owner.remove(self)

    def _SH_InfoButtonClicked(self, *args):
        # (an audio-only podcast's window is made, not shown: the panel is placed beside where it would be)
        from blink.webrtc.infopanel import ConferenceInfoPanel
        from blink.webrtc.videoroomwindow import VideoroomWindow
        ConferenceInfoPanel.show_for(VideoroomWindow.for_session(self.session))

    def _SH_WindowButtonClicked(self, *args):
        from blink.webrtc.videoroomwindow import VideoroomWindow
        VideoroomWindow.for_session(self.session).raise_and_activate()

    def _SH_MuteButtonClicked(self, checked):
        self.session.set_audio_muted(checked)

    def _SH_HoldButtonClicked(self, checked):
        # as a SIP call's: resuming takes the focus (the others go on hold)
        if checked:
            self.session.set_on_hold(True)
            if self.owner.selected is self:
                self.owner.selected = None
                self.widget.selected = False
        else:
            self.owner.select(self)

    def hangup(self, *args):
        """The whole conference torn down: the room left and its window closed (as its own Leave button), its chat with it."""
        session = self.session
        ActivityLog().info(f'[videoroom] {session.room}: hung up from the audio call drawer, the conference ends')
        from blink.webrtc.videoroomwindow import VideoroomWindow
        window = VideoroomWindow.windows.get(session)
        if window is not None:
            window.close()      # leaves the room, ends the chat opened with it
        session.leave()         # no window, or already closing: left all the same

    def update(self):
        session, view, widget = self.session, self.view, self.widget
        state = session.state
        if state in ('idle', 'connecting'):
            text = translate('sessions', 'Connecting...')
        elif state == 'accepted':
            text = translate('sessions', 'Joining...')
        elif state == 'terminated':
            text = translate('sessions', 'Ended')
        elif session.on_hold:
            text = translate('sessions', 'On hold')
        elif session.audio_muted:
            text = translate('sessions', 'Video conference, muted')
        else:
            text = translate('sessions', 'Video conference')
        view.status = Status(text)
        widget.status_label.value = view.status
        connected = state == 'established'
        view.media_connected = connected and self.joined_at is not None
        if view.media_connected:
            view.duration = timedelta(seconds=int(time.monotonic() - self.joined_at))
            widget.duration_label.value = view.duration
        widget.duration_label.setVisible(view.media_connected)
        widget.hold_button.setEnabled(connected)
        widget.hold_button.setChecked(bool(session.on_hold))
        widget.hold_button.setToolTip(translate('sessions', 'Resume the conference') if session.on_hold else translate('sessions', 'Put the conference on hold'))

    def close(self):
        self.timer.stop()
        for signal, slot in ((self.session.stateChanged, self._SH_StateChanged),):
            try:
                signal.disconnect(slot)
            except TypeError:
                pass
        self.participants.close()
        self.container.hide()
        self.container.setParent(None)
        self.container.deleteLater()


class RoomAudio(QObject):
    """The rooms' tiles in the main window's audio call drawer (MainWindow.room_audio_panel), one per room."""

    _instance = None

    @classmethod
    def instance(cls, main_window=None):
        if cls._instance is None:
            cls._instance = cls(main_window)
        return cls._instance

    def __init__(self, main_window):
        super(RoomAudio, self).__init__(main_window)
        self.main_window = main_window
        self.tiles = []
        self.selected = None

    def find(self, room_id):
        return next((tile for tile in self.tiles if tile.session.id == room_id), None)

    def add(self, session):
        if session.state == 'terminated' or any(tile.session is session for tile in self.tiles):
            return
        tile = RoomAudioTile(session, self)
        self.tiles.append(tile)
        panel = self.main_window.room_audio_panel
        panel.layout().addWidget(tile.container)
        panel.show()
        ActivityLog().info(f'[videoroom] {session.room}: in the audio call drawer, the other calls on hold')
        self.select(tile)
        self.main_window.rooms_changed(joined=True)

    def remove(self, tile):
        if tile not in self.tiles:
            return
        self.tiles.remove(tile)
        if self.selected is tile:
            self.selected = None
        tile.close()
        if not self.tiles:
            self.main_window.room_audio_panel.hide()
        self.main_window.rooms_changed(joined=False)

    def select(self, tile):
        """The room takes the focus: the SIP calls deselected (on hold), the other rooms on hold, it off hold."""
        self.selected = tile
        for other in self.tiles:
            other.widget.selected = other is tile
            if other is not tile:
                other.session.set_on_hold(True)
        session_list = self.main_window.session_list
        if session_list.selectionModel().selectedIndexes():
            session_list.clearSelection()       # the SIP call with the focus deselected: on hold (SessionManager)
        tile.session.set_on_hold(False)

    def hold_all(self):
        """A SIP call took the focus: every room on hold."""
        self.selected = None
        for tile in self.tiles:
            tile.widget.selected = False
            tile.session.set_on_hold(True)

    def leave_all(self):
        for tile in list(self.tiles):
            tile.hangup()
