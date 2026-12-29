
import bisect
import pickle as pickle
import contextlib
import io
import json
import os
import re
import requests
import random
import string
import sys
import shutil
import uuid

from abc import ABCMeta, abstractproperty
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from enum import Enum
from itertools import chain
from operator import attrgetter
from dateutil.tz import tzlocal

from PyQt6.QtCore import Qt, QAbstractListModel, QEasingCurve, QModelIndex, QObject, QProcess, QPropertyAnimation, pyqtSignal
from PyQt6.QtCore import QByteArray, QEvent, QMimeData, QPointF, QRect, QRectF, QSize, QTimer, QUrl, QFileInfo, QSettings
from PyQt6.QtGui import QAction, QBrush, QColor, QDesktopServices, QDrag, QIcon, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF, QScreen, QShortcut
from PyQt6.QtGui import QFont, QFontDatabase, QKeySequence, QSyntaxHighlighter, QTextCharFormat
from html import escape as escape_html
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QListView, QMenu, QMessageBox, QStyle, QStyledItemDelegate, QStyleOption, QFileIconProvider, QFileDialog
from PyQt6.QtWidgets import QDialogButtonBox, QGridLayout, QPlainTextEdit, QSizePolicy, QTabWidget, QToolTip, QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QVBoxLayout, QWidget

from application import log
from application.notification import IObserver, NotificationCenter, NotificationData, ObserverWeakrefProxy
from application.python import Null, limit
from application.python.types import MarkerType, Singleton
from application.python.weakref import weakobjectmap, defaultweakobjectmap
from application.system import makedirs, openfile, unlink, FileExistsError
from eventlib.proc import spawn
from zope.interface import implementer

from sipsimple.account import Account, AccountManager, BonjourAccount
from sipsimple.application import SIPApplication
from sipsimple.audio import AudioConference, WavePlayer
try:
    from sipsimple.streams.rtp.audio import signal_level_to_dbov
except ImportError:     # an SDK without RFC 6465 audio levels: the same conversion, for our own VU meters
    import math as _math

    def signal_level_to_dbov(level):
        """A conference bridge level (pjmedia's u-law scale, 0 silence to 127 full scale) as -dBov (0 loudest, 127 silence)."""
        level = max(0, min(127, int(level)))
        if level == 0:
            return 127
        magnitude = ((((level & 0x0f) << 3) + 0x84) << ((level >> 4) & 0x07)) - 0x84
        if magnitude <= 0:
            return 127
        return max(0, min(127, int(round(-20 * _math.log10(magnitude / 32768.0)))))
from sipsimple.configuration.datatypes import Path
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import SIPCoreError, SIPURI, ToHeader
from sipsimple.lookup import DNSLookup
from sipsimple.session import Session, IllegalStateError, IllegalDirectionError
from sipsimple.streams import MediaStreamRegistry
from sipsimple.streams.msrp.chat import OTRState, SMPStatus
from sipsimple.streams.msrp.filetransfer import FileSelector
from sipsimple.streams.msrp.screensharing import ExternalVNCServerHandler, ExternalVNCViewerHandler, ScreenSharingStream
from sipsimple.threading import run_in_thread, run_in_twisted_thread
from sipsimple.util import ISOTimestamp

from blink.logging import ActivityLog, MessagingTrace as message_log
from blink.configuration.datatypes import File
from blink.configuration.settings import BlinkSettings
from blink.resources import ApplicationData, Resources, ui_settings, load_ui_type, sharp_pixmap
from blink.screensharing.support import can_share_my_screen, can_view_screens, vnc_screen_sharing_offered
from blink.sessioninfo import SessionInfoPanel
from blink.util import call_later, call_in_gui_thread, run_in_gui_thread, translate, copy_transfer_file
from blink.widgets.buttons import LeftSegment, MiddleSegment, RightSegment
from blink.widgets.labels import Status, StateColor, lock_pixmap
from blink.widgets.color import ColorHelperMixin, ColorUtils, cache_result, background_color_key, follow_theme, is_dark_theme, readable_text_color, secondary_text_color
from blink.widgets.util import ContextMenuActions, FontScaledSize, QtDynamicProperty, badge_font
from blink.hidpi import render_widget, screen_ratio, sharpen_ui_pixmaps
from blink.widgets.zrtp import ZRTPWidget
from blink.streams.message import MessageStream
from blink.pstn_normalize import pstn_dial_username
from blink.file_transfer import MAX_ENCRYPT_BYTES
from blink.uris import bare_instance_id, placeholder_instance_id
from blink import radio_ptt     # registers <agp-conf:radio_ptt> with the conference-info parser
from blink import conference_devices     # and <agp-conf:participant_id>, user_agent, instance_id
from blink.conference_devices import normalize_id

__all__ = ['ClientConference', 'ConferenceDialog', 'AudioSessionModel', 'AudioSessionListView', 'ChatSessionModel', 'ChatSessionListView', 'SessionManager']


translation_table = dict.fromkeys(map(ord, ' \t'), None)

class Container(object):
    pass


class RTPStreamInfo(object, metaclass=ABCMeta):
    dataset_size = 5000
    average_interval = 10

    def __init__(self):
        self.ice_status = None
        self.encryption = None
        self.encryption_cipher = None
        self.zrtp_sas = None
        self.zrtp_verified = False
        self.zrtp_peer_name = ''
        self.codec_name = None
        self.sample_rate = None
        self.local_address = None
        self.remote_address = None
        self.local_port = None
        self.remote_port = None
        self.local_rtp_candidate = None
        self.remote_rtp_candidate = None
        self.latency = deque(maxlen=self.dataset_size)
        self.packet_loss = deque(maxlen=self.dataset_size)
        self.jitter = deque(maxlen=self.dataset_size)
        self.incoming_traffic = deque(maxlen=self.dataset_size)
        self.outgoing_traffic = deque(maxlen=self.dataset_size)
        self.bytes_sent = 0
        self.bytes_received = 0
        self._total_packets = 0
        self._total_packets_lost = 0
        self._total_packets_discarded = 0
        self._average_loss_queue = deque(maxlen=self.average_interval)

    @abstractproperty
    def codec(self):
        raise NotImplementedError

    def update(self, stream):
        if stream is not None:
            self.codec_name = stream.codec
            self.sample_rate = stream.sample_rate
            self.local_address = stream.local_rtp_address
            self.remote_address = stream.remote_rtp_address
            self.local_port = getattr(stream, 'local_rtp_port', None)
            self.remote_port = getattr(stream, 'remote_rtp_port', None)
            self.encryption =stream.encryption.type if stream.encryption.active else None
            self.encryption_cipher = stream.encryption.cipher if stream.encryption.active else None
            if self.encryption == 'ZRTP' and stream.encryption.zrtp and stream.encryption.zrtp.sas:
                self.zrtp_sas = stream.encryption.zrtp.sas.decode()
                self.zrtp_verified = stream.encryption.zrtp.verified
                self.zrtp_peer_name = stream.encryption.zrtp.peer_name
            if stream.session and not stream.session.account.nat_traversal.use_ice:
                self.ice_status = 'disabled'

    def update_statistics(self, statistics):
        if statistics:
            packets = statistics['rx']['packets'] - self._total_packets
            packets_lost = statistics['rx']['packets_lost'] - self._total_packets_lost
            packets_discarded = statistics['rx']['packets_discarded'] - self._total_packets_discarded
            self._average_loss_queue.append(100.0 * packets_lost / (packets + packets_lost - packets_discarded) if packets_lost else 0)
            self._total_packets += packets
            self._total_packets_lost += packets_lost
            self._total_packets_discarded += packets_discarded
            self.latency.append(statistics['rtt']['last'] / 1000)  # full RTCP round-trip time, in ms
            self.jitter.append(statistics['rx']['jitter']['last'] / 1000)
            self.incoming_traffic.append(float(statistics['rx']['bytes'] - self.bytes_received))  # bytes/second
            self.outgoing_traffic.append(float(statistics['tx']['bytes'] - self.bytes_sent))      # bytes/second
            self.bytes_sent = statistics['tx']['bytes']
            self.bytes_received = statistics['rx']['bytes']
            self.packet_loss.append(sum(self._average_loss_queue) / self.average_interval)

    def reset(self):
        self.__init__()


class MSRPStreamInfo(object, metaclass=ABCMeta):
    def __init__(self):
        self.local_address = None
        self.remote_address = None
        self.transport = None
        self.full_local_path = []
        self.full_remote_path = []

    def update(self, stream):
        if stream is not None:
            local_uri = stream.local_uri
            msrp_transport = stream.msrp
            if msrp_transport is not None:
                self.transport = stream.transport
                self.local_address = msrp_transport.local_uri.host
                self.remote_address = msrp_transport.next_host().host
                self.full_local_path = msrp_transport.full_local_path
                self.full_remote_path = msrp_transport.full_remote_path
            elif local_uri is not None:
                self.transport = stream.transport
                self.local_address = local_uri.host

    def reset(self):
        self.__init__()


class AudioStreamInfo(RTPStreamInfo):
    def __init__(self):
        super(AudioStreamInfo, self).__init__()
        self.stereo = False

    def update(self, stream):
        super(AudioStreamInfo, self).update(stream)
        if stream is not None:
            self.stereo = bool(getattr(stream, 'stereo_active', False))      # a stereo call (blink/stereo.py)

    @property
    def codec(self):
        if not self.codec_name:
            return None
        return '{} {}kHz'.format(self.codec_name.capitalize(), self.sample_rate//1000)


class VideoStreamInfo(RTPStreamInfo):
    def __init__(self):
        super(VideoStreamInfo, self).__init__()
        self.framerate = None

    @property
    def codec(self):
        return '{} {}fps'.format(self.codec_name, int(self.framerate)) if self.codec_name else None

    def update(self, stream):
        super(VideoStreamInfo, self).update(stream)
        try:
            self.framerate = stream.producer.framerate
        except AttributeError:
            pass


class ChatStreamInfo(MSRPStreamInfo):
    def __init__(self):
        super(ChatStreamInfo, self).__init__()
        self.encryption = None
        self.encryption_cipher = None
        self.otr_key_fingerprint = None
        self.otr_peer_fingerprint = None
        self.otr_peer_name = ''
        self.otr_verified = False
        self.smp_status = SMPVerification.Unavailable

    def update(self, stream):
        super(ChatStreamInfo, self).update(stream)
        if stream is not None:
            self.encryption = 'OTR' if stream.encryption.active else None
            self.encryption_cipher = stream.encryption.cipher if stream.encryption.active else None
            if self.encryption == 'OTR':
                self.otr_key_fingerprint = stream.encryption.key_fingerprint.upper()
                self.otr_peer_fingerprint = stream.encryption.peer_fingerprint.upper()
                self.otr_peer_name = stream.encryption.peer_name
                self.otr_verified = stream.encryption.verified


class ScreenSharingStreamInfo(MSRPStreamInfo):
    def __init__(self):
        super(ScreenSharingStreamInfo, self).__init__()
        self.mode = None

    def update(self, stream):
        super(ScreenSharingStreamInfo, self).update(stream)
        if stream is not None:
            self.mode = stream.handler.type


class MessageStreamInfo(object):
    def __init__(self):
        self.encryption = None
        self.private_key = None
        self.encryption_cipher = None
        self.otr_key_fingerprint = None
        self.otr_peer_fingerprint = None
        self.otr_peer_name = ''
        self.otr_verified = False
        self.smp_status = SMPVerification.Unavailable

    def update(self, stream):
        if stream is not None:
            self.encryption = 'OTR' if stream.encryption.active else None
            self.encryption_cipher = stream.encryption.cipher if stream.encryption.active else None
            if self.encryption is None:
                self.encryption = 'OpenPGP' if stream.can_encrypt else None

            if self.encryption == 'OTR':
                self.otr_key_fingerprint = stream.encryption.key_fingerprint.upper()
                self.otr_peer_fingerprint = stream.encryption.peer_fingerprint.upper()
                self.otr_peer_name = stream.encryption.peer_name
                self.otr_verified = stream.encryption.verified

    def reset(self):
        pass


class StreamsInfo(object):
    __slots__ = 'audio', 'video', 'chat', 'screen_sharing', 'messages'

    def __init__(self):
        self.audio = AudioStreamInfo()
        self.video = VideoStreamInfo()
        self.chat = ChatStreamInfo()
        self.screen_sharing = ScreenSharingStreamInfo()
        self.messages = MessageStreamInfo()

    def __getitem__(self, key):
        key = key.replace('-', '_')
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def update(self, streams, fake_streams):
        self.audio.update(streams.get('audio'))
        self.video.update(streams.get('video'))
        self.chat.update(streams.get('chat'))
        self.screen_sharing.update(streams.get('screen-sharing'))
        self.messages.update(fake_streams.get('messages'))


class SessionInfo(object):
    def __init__(self):
        self.duration = timedelta(0)
        self.local_address = None
        self.remote_address = None
        self.transport = None
        self.remote_user_agent = None
        self.streams = StreamsInfo()

    def update(self, session):
        sip_session = session.sip_session
        if sip_session is not None:
            self.transport = sip_session.transport
            try:
                self.local_address = session.account.contact[self.transport].host
            except KeyError:        # no outgoing IP address for this transport (no route, the network down): the SDK fails the session itself
                self.local_address = None
            self.remote_address = sip_session.peer_address  # consider reading from sip_session.route if peer_address is None (route can also be None) -Dan
            self.remote_user_agent = sip_session.remote_user_agent
        self.streams.update(session.streams, session.fake_streams)


def local_camera_problem():
    """Why the camera cannot be sent in a call, or None when it can. When no camera opens the
    SDK falls back to its Null device (no real name), and a camera that failed to reopen
    (another resolution, a device that went away) stays closed: attaching it to the call's
    video transport then fails the whole call."""
    device = getattr(SIPApplication, 'video_device', None)
    if device is None or device.producer is None:
        return 'no video device'
    if device.real_name in (None, 'Null video device'):
        return 'no camera could be opened'
    if not device.muted:
        try:
            device.producer.start()     # a no-op on a running camera, a closed one raises
        except SIPCoreError as e:
            return str(e) or 'the camera cannot be started'
    return None


class StreamDescription(object):
    def __init__(self, type, **kw):
        self.type = type
        self.attributes = kw

    def create_stream(self):
        cls = MediaStreamRegistry.get(self.type)
        return cls(**self.attributes)

    def __repr__(self):
        if self.attributes:
            return "%s(%r, %s)" % (self.__class__.__name__, self.type, ', '.join("%s=%r" % pair for pair in self.attributes.items()))
        else:
            return "%s(%r)" % (self.__class__.__name__, self.type)


class StreamSet(object):
    def __init__(self, streams):
        self._stream_map = {stream.type: stream for stream in streams}

    def __getitem__(self, key):
        return self._stream_map[key]

    def __contains__(self, key):
        return key in self._stream_map or key in list(self._stream_map.values())

    def __iter__(self):
        return iter(sorted(list(self._stream_map.values()), key=attrgetter('type')))

    def __reversed__(self):
        return iter(sorted(list(self._stream_map.values()), key=attrgetter('type'), reverse=True))

    __hash__ = None

    def __len__(self):
        return len(self._stream_map)

    @property
    def types(self):
        return set(self._stream_map)

    def get(self, key, default=None):
        return self._stream_map.get(key, default)


class StreamMap(dict):
    def __init__(self):
        super(StreamMap, self).__init__()
        self.active_map = {}
        self.proposed_map = {}


class StreamContainerView(object):
    def __init__(self, session, stream_map):
        self._session = session
        self._stream_map = stream_map

    def __getitem__(self, key):
        return self._stream_map[key]

    def __contains__(self, key):
        return key in self._stream_map or key in list(self._stream_map.values())

    def __iter__(self):
        return iter(sorted(list(self._stream_map.values()), key=attrgetter('type')))

    def __reversed__(self):
        return iter(sorted(list(self._stream_map.values()), key=attrgetter('type'), reverse=True))

    __hash__ = None

    def __len__(self):
        return len(self._stream_map)

    @property
    def types(self):
        return set(self._stream_map)

    def get(self, key, default=None):
        return self._stream_map.get(key, default)


class StreamContainer(StreamContainerView):
    @property
    def active(self):
        return StreamContainerView(self._session, self._stream_map.active_map)

    @property
    def proposed(self):
        return StreamContainerView(self._session, self._stream_map.proposed_map)

    def add(self, stream):
        assert stream not in self
        stream.blink_session = self._session
        self._stream_map[stream.type] = self._stream_map.proposed_map[stream.type] = stream
        notification_center = NotificationCenter()
        notification_center.add_observer(self._session, sender=stream)

    def remove(self, stream):
        assert stream in self
        self._stream_map.pop(stream.type)
        self._stream_map.active_map.pop(stream.type, None)
        self._stream_map.proposed_map.pop(stream.type, None)
        notification_center = NotificationCenter()
        notification_center.remove_observer(self._session, sender=stream)

    def set_active(self, stream):
        assert stream in self
        self._stream_map.active_map[stream.type] = self._stream_map.proposed_map.pop(stream.type)

    def extend(self, iterable):
        for item in iterable:
            self.add(item)

    def clear(self):
        for stream in list(self._stream_map.values()):
            self.remove(stream)


class StreamListDescriptor(object):
    def __init__(self):
        self.values = defaultweakobjectmap(StreamMap)

    def __get__(self, instance, owner):
        if instance is None:
            return self
        return StreamContainer(instance, self.values[instance])

    def __set__(self, obj, value):
        raise AttributeError("Attribute cannot be set")

    def __delete__(self, obj):
        raise AttributeError("Attribute cannot be deleted")


class SessionState(str):
    state    = property(lambda self: str(self.partition('/')[0]) or None)
    substate = property(lambda self: str(self.partition('/')[2]) or None)

    def __eq__(self, other):
        if isinstance(other, SessionState):
            return self.state == other.state and self.substate == other.substate
        elif isinstance(other, str):
            state    = other.partition('/')[0] or None
            substate = other.partition('/')[2] or None
            if state == '*':
                return substate in ('*', None) or self.substate == substate
            elif substate == '*':
                return self.state == state
            else:
                return self.state == state and self.substate == substate
        return NotImplemented

    def __ne__(self, other):
        return not (self == other)


class SessionItemsDescriptor(object):
    class SessionItems(object):
        def __getattr__(self, name):
            return None

    def __init__(self):
        self.values = defaultweakobjectmap(self.SessionItems)

    def __get__(self, instance, owner):
        return self.values[instance] if instance is not None else None

    def __set__(self, obj, value):
        raise AttributeError("Attribute cannot be set")

    def __delete__(self, obj):
        raise AttributeError("Attribute cannot be deleted")


class BlinkSessionType(type):
    def __call__(cls, *args, **kw):
        instance = super(BlinkSessionType, cls).__call__(*args, **kw)
        instance.__establish__()
        return instance


class BlinkSessionBase(object, metaclass=BlinkSessionType):
    def __establish__(self):
        pass


@implementer(IObserver)
class BlinkSession(BlinkSessionBase):

    streams = StreamListDescriptor()
    items = SessionItemsDescriptor()
    fake_streams = StreamListDescriptor()

    def __init__(self):
        self._initialize()

    def __establish__(self):
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionWasCreated', sender=self)

    def _initialize(self, reinitialize=False):
        if not reinitialize:
            self.state = None

            self.account = None
            self.contact = None
            self.contact_uri = None
            self.message_uri = None     # the address (contact URI) messages go to, when not contact_uri (set_message_uri)
            self.message_key_exchanges = set()  # addresses our public key was sent to and theirs asked for
            self.uri = None
            self.remote_instance_id = None
            self.server_conference = ServerConference(self)
            self.was_focus = False      # the remote party was a conference focus once (kept after it ends)

            self._delete_when_done = False
            self._delete_requested = False

            self.timer = QTimer()
            self.timer.setInterval(1000)
            self.timer.timeout.connect(self._SH_TimerFired)
        else:
            self.timer.stop()


        self.direction = None
        self.__dict__['active'] = False

        self.lookup = None
        self.client_conference = None
        self.sip_session = None
        self.stream_descriptions = None
        self.streams.clear()

        self.local_hold = False
        self.remote_hold = False
        self.recording = False
        self._pending_recording = None  # the call recording in progress, filed in the conversation when it stops
        self.video_recorder = None      # the VideoCallRecorder of a video call, while it records and finishes

        self.transfer_state = None
        self.transfer_direction = None

        self.info = SessionInfo()

        self._sibling = None

        self._smp_handler = Null
        self.routes = None
        self.routes_host = None     # the domain routes are for, when a message found them; else that of uri
        self.chat_type = None
        self.last_failed_reason = None
        self._call_descriptions = None      # the streams an outgoing call was started with
        self._audio_only_fallback = False   # this call is the audio only retry of a video call that failed on the camera
        self._audio_timed_out = False       # hung up here because no audio was received any more

    @property
    def message_address(self):
        """The address messages of this conversation go to: the one chosen last with set_message_uri,
        else the one the session was made for. Calls keep to contact_uri."""
        contact_uri = self.message_uri if self.message_uri is not None else self.contact_uri
        return str(contact_uri.uri) if contact_uri is not None else None

    def set_message_uri(self, contact_uri):
        """Send messages to this address of the contact from here on, encrypted with its key."""
        if contact_uri is None or self.contact_uri is None or self.remote_instance_id:
            return      # a Bonjour neighbour is reached at the address it has on the network
        from blink.streams.message import bare_address
        if bare_address(contact_uri.uri) == bare_address(self.message_address):
            return
        stream = self.fake_streams.get('messages')
        if stream is not None and stream.encryption.active:
            stream.disable_otr()        # it was negotiated with the previous address
        self.message_uri = contact_uri
        if stream is not None:
            stream.load_remote_key()
            self.info.streams.messages.update(stream)

    def _get_state(self):
        return self.__dict__['state']

    def _set_state(self, value):
        if value is not None and not isinstance(value, SessionState):
            value = SessionState(value)
        old_state = self.__dict__.get('state', None)
        new_state = self.__dict__['state'] = value
        if new_state != old_state:
            if str(new_state or '').startswith(('connecting', 'connected')):
                self.__dict__['_tried_to_connect'] = True
            # a tile that never connected (restored, opened and closed) has nothing worth logging:
            # its initialized -> ending -> ended (Call cancelled) -> deleted is no call at all
            if old_state is not None and self.items.chat is not None and self.__dict__.get('_tried_to_connect'):
                reason = getattr(new_state, 'reason', None)
                uri = self.contact_uri.uri if self.contact_uri is not None else '?'
                ActivityLog().info(f'[chat window] {uri}: {old_state} -> {new_state}' + (f' ({reason})' if reason else ''))
            # any progress (DNS lookup, INVITE sent, ringing, ...) restarts the connect watchdog
            self.__dict__['_watchdog_token'] = self.__dict__.get('_watchdog_token', 0) + 1
            if str(new_state or '').startswith('connecting') and str(new_state) not in ('connecting/ringing', 'connecting/early_media'):
                call_in_gui_thread(call_later, self.connect_timeout, self._connect_watchdog, self.__dict__['_watchdog_token'])
            NotificationCenter().post_notification('BlinkSessionDidChangeState', sender=self, data=NotificationData(old_state=old_state, new_state=new_state))

    state = property(_get_state, _set_state)
    del _get_state, _set_state

    connect_timeout = 60    # seconds without progress while connecting (network down, DNS hanging) before giving up

    def _connect_watchdog(self, token):
        state = str(self.state or '')
        if token != self.__dict__.get('_watchdog_token') or not state.startswith('connecting') or state in ('connecting/ringing', 'connecting/early_media'):
            return      # it moved on since
        ActivityLog().warning(f'[call] No progress connecting to {self.uri} for {self.connect_timeout}s ({self.state}): giving up' + (' [chat window]' if self.items.chat is not None else ''))
        self.end()

    def _get_contact(self):
        return self.__dict__['contact']

    def _set_contact(self, value):
        old_contact = self.__dict__.get('contact', None)
        new_contact = self.__dict__['contact'] = value
        if new_contact != old_contact:
            notification_center = NotificationCenter()
            if old_contact is not None:
                notification_center.remove_observer(self, sender=old_contact)
            if new_contact is not None:
                notification_center.add_observer(self, sender=new_contact)

    contact = property(_get_contact, _set_contact)
    del _get_contact, _set_contact

    def _get_sip_session(self):
        return self.__dict__['sip_session']

    def _set_sip_session(self, value):
        old_session = self.__dict__.get('sip_session', None)
        new_session = self.__dict__['sip_session'] = value
        if new_session != old_session:
            notification_center = NotificationCenter()
            if old_session is not None:
                notification_center.remove_observer(self, sender=old_session)
            if new_session is not None:
                notification_center.add_observer(self, sender=new_session)

    sip_session = property(_get_sip_session, _set_sip_session)
    del _get_sip_session, _set_sip_session

    def _get_active(self):
        return self.__dict__['active']

    def _set_active(self, value):
        value = bool(value)
        if self.__dict__.get('active', None) == value:
            return
        self.__dict__['active'] = value
        if self.state in ('connecting/*', 'connected/*') and self.streams.types.intersection({'audio', 'video'}):
            entity = self.client_conference or self
            if value:
                entity.unhold()
            else:
                entity.hold()

    active = property(_get_active, _set_active)
    del _get_active, _set_active

    def _get_account(self):
        account_manager = AccountManager()
        account_id = self.__dict__.get('account', None)
        if account_id is not None:
            try:
                account = account_manager.get_account(account_id)
                if account.enabled:
                    return account
            except KeyError:
                pass
        account = account_manager.default_account
        self.__dict__['account'] = account.id
        return account

    def _set_account(self, account):
        self.__dict__['account'] = account.id if account is not None else None

    account = property(_get_account, _set_account)
    del _get_account, _set_account

    def _get_client_conference(self):
        return self.__dict__['client_conference']

    def _set_client_conference(self, value):
        old_conference = self.__dict__.get('client_conference', None)
        new_conference = self.__dict__['client_conference'] = value
        if old_conference is new_conference:
            return
        if old_conference is not None:
            old_conference.remove_session(self)
        if new_conference is not None:
            new_conference.add_session(self)
            self.unhold()
        elif not self.active:
            self.hold()
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionDidChangeClientConference', sender=self, data=NotificationData(old_conference=old_conference, new_conference=new_conference))

    client_conference = property(_get_client_conference, _set_client_conference)
    del _get_client_conference, _set_client_conference

    def _get_chat_type(self):
        return self.__dict__['chat_type']

    def _set_chat_type(self, value):
        self.__dict__['chat_type'] = value

    chat_type = property(_get_chat_type, _set_chat_type)
    del _get_chat_type, _set_chat_type

    @property
    def persistent(self):
        return not self._delete_when_done and not self._delete_requested

    def _is_msrp_tile(self):
        """An MSRP tile of the chat window: it stays (ended or not) until the user closes it, so a
        call that reuses its session does not delete it when the call ends."""
        return bool(getattr(self.items.chat, 'msrp_tile', False))

    @property
    def reusable(self):
        return self.persistent and self.state in (None, 'initialized', 'ended')

    @property
    def duration(self):
        return self.info.duration

    @property
    def transport(self):
        return self.sip_session.transport if self.sip_session is not None else None

    @property
    def on_hold(self):
        return self.local_hold or self.remote_hold

    @property
    def remote_focus(self):
        return self.sip_session is not None and self.sip_session.remote_focus

    @property
    def is_conference(self):
        """A conference: the remote party is a focus (isfocus in its Contact), or its domain is the
        Conference server of an account (conference.sipBridge from SylkServer discovery, or set by
        hand). The two are equivalent; the domain is known before the call connects."""
        return self.remote_focus or getattr(self, 'was_focus', False) or (self.contact_uri is not None and _is_conference_address(self.contact_uri.uri, self.account))

    def _remember_conference(self):
        """A conference dialed: the room Join Conference offers first next time (its name alone on the account's own server)."""
        try:
            if not self.is_conference or self.contact_uri is None or self.account is BonjourAccount():
                return
            from blink.webrtc import local_room_host, remember_room
            user, host = split_uri(self.contact_uri.uri)
            if user and host:
                remember_room(user if local_room_host(host, self.account) else f'{user}@{host}', keep_form=True)
        except Exception as e:
            log.warning(f'Cannot remember the conference {self.contact_uri}: {e}')

    @property
    def conference_room(self):
        """The room, the user part of the URI, of a conference."""
        return self._uri_parts()[0] if self.is_conference else None

    @property
    def conference_title(self):
        """What a conference is called: the display name of its contact when it has one of its own,
        else 'Room <room>'; None when this is not a conference."""
        room = self.conference_room
        if room is None:
            return None
        name = (getattr(self.contact, 'name', None) or '').strip()
        uri = str(getattr(self.contact_uri, 'uri', '') or '')
        if uri.startswith(('sip:', 'sips:')):
            uri = uri.partition(':')[2]
        if name and name.lower() not in (room.lower(), uri.lower(), 'conference', 'conference call'):
            return name
        return translate('sessions', 'Room %s') % room

    def _uri_parts(self):
        return split_uri(self.contact_uri.uri) if self.contact_uri is not None else (None, None)

    def updateTimestamp(self, timestamp=None):
        if self.items.chat:
            self.items.chat.timestamp = timestamp if timestamp else ISOTimestamp.now().replace(tzinfo=tzlocal())
            # TODO should we reorder the tiles?

    @staticmethod
    def _instance_id(contact, contact_uri, remote_instance_id=None):
        # One spelling, or a neighbour is two conversations; and every session with a
        # Bonjour neighbour, online or standing in by placeholder, knows its instance
        # id, whichever action created it.
        if not remote_instance_id and getattr(contact, 'type', None) == 'bonjour':
            remote_instance_id = contact.settings.id
        if not remote_instance_id and contact_uri is not None:
            remote_instance_id = placeholder_instance_id(contact_uri.uri)
        return bare_instance_id(remote_instance_id) or None

    def init_incoming(self, sip_session, streams, contact, contact_uri, reinitialize=False, remote_instance_id=None):
        assert self.state in (None, 'initialized', 'ended')
        assert self.contact is None or contact.settings is self.contact.settings
        notification_center = NotificationCenter()
        if reinitialize:
            notification_center.post_notification('BlinkSessionWillReinitialize', sender=self)
            self._initialize(reinitialize=True)
        else:
            self._delete_when_done = len(streams) == 1 and streams[0].type == 'audio' and not self._is_msrp_tile()
        self.direction = 'incoming'
        self.sip_session = sip_session
        self.account = sip_session.account
        self.contact = contact
        self.remote_instance_id = self._instance_id(contact, contact_uri, remote_instance_id)
        self.contact_uri = contact_uri
        self.uri = self._parse_uri(contact_uri.uri)
        self.streams.extend(streams)
        self.info.update(self)
        self.state = 'connecting'
        if reinitialize:
            notification_center.post_notification('BlinkSessionDidReinitializeForIncoming', sender=self)
        else:
            notification_center.post_notification('BlinkSessionNewIncoming', sender=self)
        notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media', 'statistics'}))
        notification_center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='connecting'))
        contact_parameters = None
        if self.sip_session.remote_focus and self.sip_session.account is not BonjourAccount():
            # a focus calling us (a REFER-initiated invitation into a room): the same device id as on
            # connect (RFC 5626 +sip.instance), so the focus publishes it as this endpoint's
            # participant_id and the video room's gateway, told the same on join, knows the leg is us
            instance_id = SIPSimpleSettings().instance_id
            if instance_id:
                contact_parameters = {'+sip.instance': '"<%s>"' % instance_id}
        if contact_parameters is not None:
            self.sip_session.accept(streams, contact_parameters=contact_parameters)
        else:
            self.sip_session.accept(streams)

    def init_outgoing(self, account, contact, contact_uri, stream_descriptions, sibling=None, reinitialize=False, remote_instance_id=None):
        assert self.state in (None, 'initialized', 'ended')
        assert self.contact is None or contact.settings is self.contact.settings
        notification_center = NotificationCenter()
        if reinitialize:
            notification_center.post_notification('BlinkSessionWillReinitialize', sender=self)
            self._initialize(reinitialize=True)
        else:
            self._delete_when_done = len(stream_descriptions) == 1 and stream_descriptions[0].type == 'audio' and not self._is_msrp_tile()

        self.direction = 'outgoing'
        self.account = account
        self.contact = contact
        self.contact_uri = contact_uri
        self.remote_instance_id = self._instance_id(contact, contact_uri, remote_instance_id)
        self.uri = self._normalize_uri(contact_uri.uri)
        # reevaluate later, after we add the .active/.proposed attributes to streams, if creating the sip session and the streams at this point is desirable -Dan
        # note: creating the sip session early also need the test in hold/unhold/end to change from sip_session is (not) None to sip_session.state is (not) None -Dan
        self.stream_descriptions = StreamSet(stream_descriptions)
        for stream_description in self.stream_descriptions:
            if stream_description.type == 'chat':
                self.chat_type = 'MSRP'
            if stream_description.type == 'messages' and stream_description.type not in self.fake_streams:
                self.fake_streams.extend([stream_description.create_stream()])
        self._sibling = sibling
        self.state = 'initialized'
        self.info.update(self)
        if reinitialize:
            notification_center.post_notification('BlinkSessionDidReinitializeForOutgoing', sender=self)
        else:
            notification_center.post_notification('BlinkSessionNewOutgoing', sender=self)
        notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media', 'statistics'}))

    def init_transfer(self, sip_session, streams, contact, contact_uri, reinitialize=False):
        assert self.state in (None, 'initialized', 'ended')
        assert self.contact is None or contact.settings is self.contact.settings
        notification_center = NotificationCenter()
        if reinitialize:
            notification_center.post_notification('BlinkSessionWillReinitialize', sender=self)
            self._initialize(reinitialize=True)
        else:
            self._delete_when_done = len(streams) == 1 and streams[0].type == 'audio' and not self._is_msrp_tile()
        self.direction = 'outgoing'
        self.sip_session = sip_session
        self.account = sip_session.account
        self.contact = contact
        self.contact_uri = contact_uri
        self.uri = self._normalize_uri(contact_uri.uri)
        self.stream_descriptions = StreamSet(StreamDescription(stream.type) for stream in streams)

        self.state = 'initialized'
        if reinitialize:
            notification_center.post_notification('BlinkSessionDidReinitializeForOutgoing', sender=self)
        else:
            notification_center.post_notification('BlinkSessionNewOutgoing', sender=self)

        self.streams.extend(streams)

        self.info.update(self)
        notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media', 'statistics'}))

        self.state = 'connecting/dns_lookup'
        notification_center.post_notification('BlinkSessionWillConnect', sender=self, data=NotificationData(sibling=None))
        notification_center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='dns_lookup'))

        self.stream_descriptions = None

        self.state = 'initializing'
        notification_center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='connecting'))

    def connect(self):
        assert self.direction == 'outgoing' and self.state == 'initialized'
        if not self._check_bonjour_reach():
            return
        self._remember_conference()
        notification_center = NotificationCenter()
        descriptions = list(self.stream_descriptions)
        if 'video' in self.stream_descriptions:
            problem = local_camera_problem()
            if problem is not None:
                # a camera that cannot be opened must not fail the call: it goes on with audio
                ActivityLog().warning(f'[video] Cannot use the camera ({problem}): calling {self.uri} with audio only')
                descriptions = [description for description in descriptions if description.type != 'video']
                if not any(description.type == 'audio' for description in descriptions):
                    descriptions.append(StreamDescription('audio'))
        self._call_descriptions = descriptions
        self.streams.extend(stream_description.create_stream() for stream_description in descriptions)
        self.state = 'connecting/dns_lookup'
        notification_center.post_notification('BlinkSessionWillConnect', sender=self, data=NotificationData(sibling=self._sibling))
        self.stream_descriptions = None
        self._sibling = None
        notification_center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='dns_lookup'))
        account = self.account
        settings = SIPSimpleSettings()
        if isinstance(account, Account):
            if account.sip.outbound_proxy is not None:
                proxy = account.sip.outbound_proxy
                uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
            elif account.sip.always_use_my_proxy:
                uri = SIPURI(host=account.id.domain)
            else:
                uri = self.uri
        else:
            uri = self.uri

        self.lookup = DNSLookup()
        notification_center.add_observer(self, sender=self.lookup)
        self._lookup_target = (uri, list(settings.sip.transport_list))
        self.lookup.lookup_sip_proxy(uri, settings.sip.transport_list, tls_name=self.account.sip.tls_name or uri.host)

    def add_stream(self, stream_description):
        if stream_description.type == 'messages':
            # not a SIP stream: SIP messages need no connected session (the call may be ringing,
            # on hold or ended), so the conversation is only attached to the session
            if self.fake_streams.get('messages') is None:
                self.fake_streams.extend([stream_description.create_stream()])
                self._delete_when_done = False
                NotificationCenter().post_notification('BlinkSessionWillAddStream', sender=self, data=NotificationData(stream=stream_description))
            return
        self.add_streams([stream_description])

    def add_streams(self, stream_descriptions):
        assert self.state == 'connected'
        for stream_description in stream_descriptions:
            if stream_description.type in self.streams:
                raise RuntimeError('session already has a stream of type %s' % stream_description.type)
            self.info.streams[stream_description.type].reset()
        streams = [stream_description.create_stream() for stream_description in stream_descriptions]
        self.sip_session.add_streams(streams)
        self.streams.extend(streams)
        notification_center = NotificationCenter()
        for stream in streams:
            notification_center.post_notification('BlinkSessionWillAddStream', sender=self, data=NotificationData(stream=stream))
            notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media', 'statistics'}))

    def remove_stream(self, stream):
        self.remove_streams([stream])

    def remove_streams(self, streams):
        assert self.state == 'connected'
        if not set(self.streams).issuperset(streams):
            raise RuntimeError('not all streams are part of the session')
        self.sip_session.remove_streams(streams)
        notification_center = NotificationCenter()
        for stream in streams:
            notification_center.post_notification('BlinkSessionWillRemoveStream', sender=self, data=NotificationData(stream=stream))

    def accept_proposal(self, streams):
        assert self.state == 'connected/received_proposal'
        self.sip_session.accept_proposal(streams)
        notification_center = NotificationCenter()
        for stream in streams:
            self.info.streams[stream.type].reset()
            notification_center.post_notification('BlinkSessionWillAddStream', sender=self, data=NotificationData(stream=stream))
        notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media', 'statistics'}))

    def hold(self):
        if self.sip_session is not None and not self.local_hold:
            self.local_hold = True
            self.sip_session.hold()
            NotificationCenter().post_notification('BlinkSessionDidChangeHoldState', sender=self, data=NotificationData(originator='local', local_hold=self.local_hold, remote_hold=self.remote_hold))

    def unhold(self):
        if self.sip_session is not None and self.local_hold:
            self.local_hold = False
            self.sip_session.unhold()
            NotificationCenter().post_notification('BlinkSessionDidChangeHoldState', sender=self, data=NotificationData(originator='local', local_hold=self.local_hold, remote_hold=self.remote_hold))

    def send_dtmf(self, digit):
        audio_stream = self.streams.get('audio')
        if audio_stream is None:
            return
        try:
            audio_stream.send_dtmf(digit)
        except RuntimeError:
            pass
        else:
            digit_map = {'*': 'star'}
            filename = 'sounds/dtmf_%s_tone.wav' % digit_map.get(digit, digit)
            player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get(filename))
            if self.account.rtp.inband_dtmf:
                audio_stream.bridge.add(player)
            SIPApplication.voice_audio_bridge.add(player)
            player.start()

    def start_recording(self):
        """Record the call into the conversation with the other party: the file is kept where a
        received file of that conversation is (file_transfers/<account>/<peer>/<id>/) and, when the
        recording stops, it becomes an audio message there. The sylk-call-recording- prefix is
        what titles its bubble "Call recording"."""
        audio_stream = self.streams.get('audio')
        if audio_stream is not None and not self.recording:
            from blink.file_transfer import transfer_folder
            from blink.history import conversation_key, session_conversation_key
            direction = self.sip_session.direction
            remote_identity = self.sip_session.remote_identity.uri
            remote = "%s@%s" % (remote_identity.user.decode() if isinstance(remote_identity.user, bytes) else remote_identity.user,
                                remote_identity.host.decode() if isinstance(remote_identity.host, bytes) else remote_identity.host)
            started = datetime.now(timezone.utc)
            filename = "sylk-call-recording-%s-%s-%s.wav" % (started.astimezone().strftime("%Y%m%d-%H%M%S"), remote, direction)
            party_uri = str(self.contact_uri.uri) if self.contact_uri is not None else remote
            key = session_conversation_key(self) if self.contact_uri is not None else conversation_key(party_uri, self.account)
            transfer_id = str(uuid.uuid4())
            directory = transfer_folder(ApplicationData.get('file_transfers'), self.account.id, key, transfer_id)
            path = os.path.join(directory, filename)
            try:
                os.makedirs(directory, exist_ok=True)
                audio_stream.start_recording(path)
            except (SIPCoreError, IOError, OSError) as e:
                ActivityLog().error(f'[call] Recording the call with {key} failed: {e}')
            else:
                self.recording = True
                self._pending_recording = dict(path=path, transfer_id=transfer_id, key=key, account=self.account, uri=party_uri,
                                               display_name=self.contact.name if self.contact is not None else '',
                                               timestamp=started.replace(tzinfo=None))
                ActivityLog().info(f'[call] Recording the call with {key} to {path}')

    @property
    def recording_path(self):
        """The WAV the call recording in progress is written to, or None."""
        return self._pending_recording['path'] if self._pending_recording is not None else None

    @property
    def video_recording(self):
        return self.video_recorder is not None and self.video_recorder.recording

    def start_video_recording(self):
        """Record the remote picture with the call audio (see blink.videorecorder). Returns None, or
        why it could not start."""
        if self.state != 'connected' or 'video' not in self.streams:
            return 'the video call is not connected'
        if self.video_recording:
            return None
        from blink.videorecorder import VideoCallRecorder
        recorder = VideoCallRecorder(self)
        reason = recorder.start()
        if reason is None:
            self.video_recorder = recorder
        else:
            ActivityLog().warning(f'[video] Cannot record the video call: {reason}')
        return reason

    def stop_video_recording(self):
        if self.video_recorder is not None:
            self.video_recorder.stop()

    def _finish_recording(self, delay):
        """File the recording that stopped (once the recorder has closed the file)."""
        recording, self._pending_recording = self._pending_recording, None
        if recording is not None:
            call_later(delay, _file_call_recording, recording, self)

    def stop_recording(self):
        audio_stream = self.streams.get('audio')
        if audio_stream is not None:
            self.recording = False
            audio_stream.stop_recording()

    def transfer(self, contact_uri, replaced_session=None):
        if self.state != 'connected':
            return
        replaced_sip_session = None if replaced_session is None else replaced_session.sip_session
        try:
            self.sip_session.transfer(self._parse_uri(contact_uri.uri), replaced_session=replaced_sip_session)
        except (IllegalStateError, IllegalDirectionError) as e:
            log.error("Call transfer error: %s" % str(e))
            pass

    def end(self, delete=False):
        if self.state == 'ending':
            self._delete_requested = delete
        elif self.state == 'ended':
            self._delete_requested = delete
            if delete:
                self._delete()
        elif self.state in ('initialized', 'connecting/*', 'connected/*'):
            self._delete_requested = delete
            self.state = 'ending'
            notification_center = NotificationCenter()
            notification_center.post_notification('BlinkSessionWillEnd', sender=self)
            if self.sip_session is None:
                self._terminate(reason='Call cancelled', error=True)
            else:
                self.sip_session.end()

    def _delete(self):
        if self.state != 'ended':
            return
        self.state = 'deleted'

        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionWasDeleted', sender=self)

        self.account = None
        self.contact = None
        self.contact_uri = None
        self.message_uri = None

    def _terminate(self, reason, error=False):
        notification_center = NotificationCenter()

        if self.state != 'ending':
            self.state = 'ending'
            notification_center.post_notification('BlinkSessionWillEnd', sender=self)

        self.timer.stop()
        self.streams.clear()

        self.lookup = None
        self.sip_session = None
        self.stream_descriptions = None
        self._sibling = None

        self.local_hold = False
        self.remote_hold = False
        self.recording = False
        self._finish_recording(2)      # the call ended while recording: the stream stops the recorder

        state = SessionState('ended')
        state.reason = reason
        state.error = error

        self.state = state
        notification_center.post_notification('BlinkSessionDidEnd', sender=self, data=NotificationData(reason=reason, error=error))

        if not self.persistent:
            self._delete()

    def _check_bonjour_reach(self):
        """Whether the session may go on: from Bonjour to an address outside the neighbourhood (a real
        SIP domain) only with the Bonjour setting on; else the user picks the account to use instead
        (the session moves to it), or cancels. In the GUI thread."""
        if self.account is not BonjourAccount() or BonjourAccount().sip.outside_neighbourhood:
            return True
        if in_neighbourhood(self.uri, self.contact):
            return True
        target = '%s@%s' % (self.uri.user.decode(), self.uri.host.decode()) if self.uri.user else self.uri.host.decode()
        account = choose_account_for(target)
        if account is None:
            ActivityLog().info(f'[call] {target} is outside the Bonjour neighbourhood and no account was chosen: not connecting')
            if self.items.chat is None:
                self.end(delete=True)       # a call nobody will start: the tile of a chat stays, to connect later
            return False
        ActivityLog().info(f'[call] {target} is outside the Bonjour neighbourhood: using {account.id}')
        self.account = account
        self.uri = self._normalize_uri(self.contact_uri.uri)
        self.info.update(self)
        NotificationCenter().post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session'}))
        return True

    def _parse_uri(self, uri):
        if '@' not in uri:
            uri += '@' + self.account.id.domain
        if not uri.startswith(('sip:', 'sips:')):
            uri = 'sip:' + uri
        return SIPURI.parse(str(uri))

    def _normalize_uri(self, uri):
        from blink.contacts import URIUtils

        if '@' not in uri:
            uri += '@' + self.account.id.domain
        if not uri.startswith(('sip:', 'sips:')):
            uri = 'sip:' + uri

        uri = SIPURI.parse(str(uri).translate(translation_table))
        if URIUtils.is_number(uri.user.decode()):
            dialled = URIUtils.trim_number(uri.user.decode())
            user = dialled
            if isinstance(self.account, Account):
                # the account's dial plan: trunk-zero repair, Replace Leading 0, + -> IDD prefix, external line prefix
                pstn = self.account.pstn
                user = pstn_dial_username(dialled, idd_prefix=pstn.idd_prefix, prefix=pstn.prefix, replace_leading_zero=pstn.replace_leading_zero)
                if user != dialled:
                    ActivityLog().info(f'[call] Dial plan of {self.account.id}: {dialled} -> {user}')
            uri.user = user.encode()
        return uri

    def _sync_chat_peer_name(self):
        chat_stream = self.streams.active.get('chat', Null)
        if chat_stream.encryption.active and chat_stream.encryption.peer_name == '':
            chat_stream.encryption.peer_name = self.info.streams.audio.zrtp_peer_name

    def _SH_TimerFired(self):
        self.info.duration += timedelta(seconds=1)
        self.info.streams.audio.update_statistics(self.streams.get('audio', Null).statistics)
        self.info.streams.video.update_statistics(self.streams.get('video', Null).statistics)
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'statistics'}))

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _log_dns_lookup(self, routes=None, error=None):
        target, transports = getattr(self, '_lookup_target', (None, ()))
        if target is None:
            return
        host = target.host.decode(errors='replace') if isinstance(target.host, bytes) else target.host
        port = f':{target.port}' if target.port else ''
        what = f'[dns] {self.uri}: lookup of {host}{port} ({", ".join(transports)})'
        if error is not None:
            ActivityLog().warning(f'{what} failed: {error}')
        elif not routes:
            ActivityLog().warning(f'{what} returned no routes')
        else:
            def describe(route):
                address = route.address.decode(errors='replace') if isinstance(route.address, bytes) else route.address
                tls_name = getattr(route, 'tls_name', None)
                tls_name = tls_name.decode(errors='replace') if isinstance(tls_name, bytes) else tls_name
                return f'{route.transport}:{address}:{route.port}' + (f' (tls_name {tls_name})' if route.transport == 'tls' and tls_name else '')
            ActivityLog().info(f'{what}: {", ".join(describe(route) for route in routes)}')

    def _NH_DNSLookupDidSucceed(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        if notification.sender is self.lookup:
            routes = notification.data.result
            self._log_dns_lookup(routes)
            if routes:
                self.routes = routes
                self.routes_host = None
                self.state = 'connection/dns_lookup_succeeded'
                self.info.update(self)
                self.sip_session = Session(self.account)
                contact_parameters = None
                if self.is_conference and getattr(self.account, 'id', None) is not None:
                    # our device id (RFC 5626 +sip.instance, as on REGISTER): the focus uses it as this
                    # endpoint's participant_id, and the video room's gateway, told the same on join, knows
                    # this chat leg is us and does not show us twice (blink.webrtc.videoroom)
                    instance_id = SIPSimpleSettings().instance_id
                    if instance_id:
                        contact_parameters = {'+sip.instance': '"<%s>"' % instance_id}
                self.sip_session.connect(ToHeader(self.uri), routes, list(self.streams), contact_parameters=contact_parameters)
            else:
                self.routes = None
                self._terminate(reason='Domain not found in DNS', error=True)

    def _NH_DNSLookupDidFail(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        if notification.sender is self.lookup:
            self._log_dns_lookup(error=getattr(notification.data, 'error', None) or 'failed')
            self._terminate(reason='Domain not found in DNS', error=True)

    def _NH_SIPSessionNewOutgoing(self, notification):
        self.state = 'connecting'
        self.info.update(self)
        notification.center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='connecting'))
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session'}))

    def _NH_SIPSessionGotProvisionalResponse(self, notification):
        if notification.data.code == 180:
            self.state = 'connecting/ringing'
            notification.center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='ringing'))
        elif notification.data.code == 183:
            self.state = 'connecting/early_media'
            notification.center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='early_media'))
        self.info.update(self)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media'}))

    def _NH_SIPSessionWillStart(self, notification):
        self.state = 'connecting/starting'
        self.info.update(self)
        notification.center.post_notification('BlinkSessionConnectionProgress', sender=self, data=NotificationData(stage='starting'))
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media'}))

    def _NH_SIPSessionDidStart(self, notification):
        for stream in set(self.streams).difference(notification.data.streams):
            self.streams.remove(stream)
        for stream in self.streams:
            self.streams.set_active(stream)
        if self.state not in ('ending', 'ended', 'deleted'):
            self.state = 'connected'
            self.timer.start()
            self.info.update(self)
            notification.center.post_notification('BlinkSessionDidConnect', sender=self)
            notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'session', 'media'}))

    def _NH_SIPSessionDidFail(self, notification):
        if notification.data.failure_reason == 'user request':
            if notification.data.code == 487:
                reason = 'Call cancelled'
            else:
                reason = notification.data.reason or 'Call failed'
        else:
            reason = notification.data.failure_reason
        retry = self._audio_only_retry(notification)
        contact, contact_uri, account, uri = self.contact, self.contact_uri, self.account, self.uri
        self._terminate(reason=reason, error=True)
        if retry is not None:
            ActivityLog().warning(f'[video] The video call to {uri} failed on the camera ({reason}): calling again with audio only')

            def redial():
                session = SessionManager().create_session(contact, contact_uri, retry, account=account, connect=False)
                if session is not None:
                    session._audio_only_fallback = True
                    session.connect()
            QTimer.singleShot(0, redial)

    def _audio_only_retry(self, notification):
        """The streams to call again with when an outgoing video call failed locally on the
        camera (it could not be attached when the media started): the same call without
        video. None for any other failure, and for the retry itself."""
        if self.direction != 'outgoing' or self._audio_only_fallback or not self._call_descriptions:
            return None
        if not any(description.type == 'video' for description in self._call_descriptions):
            return None
        if notification.data.originator != 'local' or notification.data.code:
            return None
        failure = (notification.data.failure_reason or '').lower()
        if not (failure.startswith('video media stream') or (failure.startswith('sip core error') and ('video' in failure or 'camera' in failure))):
            return None
        descriptions = [description for description in self._call_descriptions if description.type != 'video']
        if not any(description.type == 'audio' for description in descriptions):
            descriptions.append(StreamDescription('audio'))
        return descriptions

    def _NH_SIPSessionDidEnd(self, notification):
        if notification.data.originator != 'local':
            reason = translate('sessions', 'Call ended by remote')
        elif self._audio_timed_out:
            reason = translate('sessions', 'Audio timeout')
        else:
            reason = translate('sessions', 'Call ended')
        self._terminate(reason)

    def _NH_SIPSessionDidChangeHoldState(self, notification):
        if notification.data.originator == 'remote':
            self.remote_hold = notification.data.on_hold
        notification.center.post_notification('BlinkSessionDidChangeHoldState', sender=self, data=NotificationData(originator=notification.data.originator, local_hold=self.local_hold, remote_hold=self.remote_hold))

    def _NH_SIPSessionNewProposal(self, notification):
        if self.state not in ('ending', 'ended', 'deleted'):
            if notification.data.originator == 'local':
                self.state = 'connected/sent_proposal'
            else:
                for stream in (stream for stream in notification.data.proposed_streams if stream.type not in self.streams):
                    self.streams.add(stream)
                self.state = 'connected/received_proposal'

    def _NH_SIPSessionProposalAccepted(self, notification):
        accepted_streams = notification.data.accepted_streams
        proposed_streams = notification.data.proposed_streams
        for stream in proposed_streams:
            if stream in accepted_streams:
                self.streams.set_active(stream)
                notification.center.post_notification('BlinkSessionDidAddStream', sender=self, data=NotificationData(stream=stream))
            else:
                self.streams.remove(stream)
                if self.state == 'connected/sent_proposal':
                    notification.center.post_notification('BlinkSessionDidNotAddStream', sender=self, data=NotificationData(stream=stream))
        if self.state not in ('ending', 'ended', 'deleted'):
            self.state = 'connected'
        if accepted_streams:
            self.info.streams.update(self.streams, self.fake_streams)
            notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_SIPSessionProposalRejected(self, notification):
        for stream in set(notification.data.proposed_streams).intersection(self.streams):
            self.streams.remove(stream)
            if self.state == 'connected/sent_proposal':
                notification.data.stream = stream
                notification.center.post_notification('BlinkSessionDidNotAddStream', sender=self, data=notification.data)
        if self.state not in ('ending', 'ended', 'deleted'):
            self.state = 'connected'

    def _NH_SIPSessionHadProposalFailure(self, notification):
        for stream in set(notification.data.proposed_streams).intersection(self.streams):
            self.streams.remove(stream)
            notification.center.post_notification('BlinkSessionDidNotAddStream', sender=self, data=NotificationData(stream=stream))
        if self.state not in ('ending', 'ended', 'deleted'):
            self.state = 'connected'

    def _NH_SIPSessionDidRenegotiateStreams(self, notification):
        if notification.data.added_streams:
            self._delete_when_done = False
        for stream in set(notification.data.removed_streams).intersection(self.streams):
            self.streams.remove(stream)
            if stream.type in ('audio', 'video'):
                self.info.streams[stream.type].reset()     # no more statistics for it: its traffic must not stay at the last values
            notification.center.post_notification('BlinkSessionDidRemoveStream', sender=self, data=NotificationData(stream=stream))
        if not self.streams:
            self.end()
        elif self.streams.types.isdisjoint({'audio', 'video'}):
            self.unhold()

    def _NH_SIPSessionTransferNewIncoming(self, notification):
        self.transfer_state = 'active'
        self.transfer_direction = 'incoming'
        notification.center.post_notification('BlinkSessionTransferNewIncoming', sender=self, data=notification.data)

    def _NH_SIPSessionTransferNewOutgoing(self, notification):
        self.transfer_state = 'active'
        self.transfer_direction = 'outgoing'
        notification.center.post_notification('BlinkSessionTransferNewOutgoing', sender=self, data=notification.data)

    def _NH_SIPSessionTransferDidStart(self, notification):
        notification.center.post_notification('BlinkSessionTransferDidStart', sender=self, data=notification.data)

    def _NH_SIPSessionTransferDidEnd(self, notification):
        self.transfer_state = 'completed'
        notification.center.post_notification('BlinkSessionTransferDidEnd', sender=self, data=notification.data)

    def _NH_SIPSessionTransferDidFail(self, notification):
        self.transfer_state = 'failed'
        notification.center.post_notification('BlinkSessionTransferDidFail', sender=self, data=notification.data)

    def _NH_SIPSessionTransferGotProgress(self, notification):
        notification.center.post_notification('BlinkSessionTransferGotProgress', sender=self, data=notification.data)

    def _NH_MediaStreamDidStart(self, notification):
        stream = notification.sender
        audio_stream = self.streams.get('audio')
        if stream.type == 'chat' and stream.session.remote_focus and 'com.ag-projects.zrtp-sas' in stream.chatroom_capabilities and audio_stream is not None:
            secure_chat = stream.transport == 'tls' and all(len(path) == 1 for path in (stream.msrp.full_local_path, stream.msrp.full_remote_path))  # tls & direct connection
            if audio_stream.encryption.type == 'ZRTP' and audio_stream.encryption.zrtp.sas is not None and not audio_stream.encryption.zrtp.verified and secure_chat:
                stream.send_message(audio_stream.encryption.zrtp.sas, 'application/blink-zrtp-sas')
        if stream.type == 'chat':
            self.chat_type = 'MSRP'

    def _NH_MediaStreamWillEnd(self, notification):
        if notification.sender.type == 'chat':
            self.chat_type = ''
            self._smp_handler.stop()
            self._smp_handler = Null

    def _NH_RTPStreamICENegotiationStateDidChange(self, notification):
        if notification.data.state in {'GATHERING', 'GATHERING_COMPLETE', 'NEGOTIATING'}:
            stream_info = self.info.streams[notification.sender.type]
            stream_info.ice_status = notification.data.state.lower()
            notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_RTPStreamICENegotiationDidSucceed(self, notification):
        stream_info = self.info.streams[notification.sender.type]
        stream_info.ice_status = 'succeeded'
        stream_info.local_rtp_candidate = notification.sender.local_rtp_candidate
        stream_info.remote_rtp_candidate = notification.sender.remote_rtp_candidate
        stream_info.update(notification.sender)  # the selected pair may differ from the SDP address
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_RTPStreamICENegotiationDidFail(self, notification):
        stream_info = self.info.streams[notification.sender.type]
        stream_info.ice_status = 'failed'
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_RTPStreamDidTimeout(self, notification):
        stream = notification.sender
        if stream.type != 'audio' or not self.account.rtp.hangup_on_timeout:
            return
        if self.state != 'connected/*' or self.local_hold or self.remote_hold:
            return
        ActivityLog().warning(f'[call] No audio received from {self.uri} for {SIPSimpleSettings().rtp.timeout}s: hanging up')
        if 'chat' in self.streams and self.state == 'connected':
            self.remove_streams([item for item in self.streams if item.type != 'chat'])
        else:
            self._audio_timed_out = True
            self.end()

    def _NH_AudioStreamGotDTMF(self, notification):
        digit_map = {'*': 'star'}
        filename = 'sounds/dtmf_%s_tone.wav' % digit_map.get(notification.data.digit, notification.data.digit)
        player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get(filename))
        SIPApplication.voice_audio_bridge.add(player)
        player.start()

    def _NH_AudioStreamDidStartRecording(self, notification):
        self.recording = True
        notification.center.post_notification('BlinkSessionDidChangeRecordingState', sender=self, data=NotificationData(recording=self.recording))

    def _NH_AudioStreamWillStopRecording(self, notification):
        self.recording = False
        self._finish_recording(1)
        notification.center.post_notification('BlinkSessionDidChangeRecordingState', sender=self, data=NotificationData(recording=self.recording))

    def _NH_RTPStreamZRTPReceivedSAS(self, notification):
        stream = notification.sender
        self.info.streams[stream.type].update(stream)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))
        chat_stream = self.streams.get('chat')
        if stream.session.remote_focus and not notification.data.verified and chat_stream is not None and 'com.ag-projects.zrtp-sas' in chat_stream.chatroom_capabilities:
            msrp_transport = chat_stream.msrp
            if msrp_transport is not None:
                secure_chat = chat_stream.transport == 'tls' and all(len(path) == 1 for path in (msrp_transport.full_local_path, msrp_transport.full_remote_path))  # tls & direct connection
                if secure_chat:
                    chat_stream.send_message(notification.data.sas, 'application/blink-zrtp-sas')
        self._sync_chat_peer_name()
        self._smp_handler.handle_notification(notification)

    def _NH_RTPStreamZRTPVerifiedStateChanged(self, notification):
        self.info.streams[notification.sender.type].update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))
        self._smp_handler.handle_notification(notification)

    def _NH_RTPStreamZRTPPeerNameChanged(self, notification):
        self.info.streams[notification.sender.type].update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))
        self._sync_chat_peer_name()

    def _NH_RTPStreamDidEnableEncryption(self, notification):
        self.info.streams[notification.sender.type].update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_RTPStreamDidNotEnableEncryption(self, notification):
        self.info.streams[notification.sender.type].update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_VideoStreamRemoteFormatDidChange(self, notification):
        self.info.streams.video.update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_ChatStreamOTREncryptionStateChanged(self, notification):
        self.info.streams.chat.update(notification.sender)
        if self.chat_type is None:
            self.info.streams.messages.update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))
        if notification.data.new_state is OTRState.Encrypted:
            self._smp_handler = SMPVerificationHandler(self)
            self._smp_handler.start()
        elif notification.data.old_state is OTRState.Encrypted:
            self._smp_handler.stop()
            self._smp_handler = Null
        self._sync_chat_peer_name()

    def _NH_ChatStreamOTRVerifiedStateChanged(self, notification):
        self.info.streams.chat.update(notification.sender)
        if self.chat_type is None:
            self.info.streams.messages.update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_ChatStreamOTRPeerNameChanged(self, notification):
        self.info.streams.chat.update(notification.sender)
        if self.chat_type is None:
            self.info.streams.messages.update(notification.sender)
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self, data=NotificationData(elements={'media'}))

    def _NH_ChatStreamSMPVerificationDidNotStart(self, notification):
        self._smp_handler.handle_notification(notification)

    def _NH_ChatStreamSMPVerificationDidStart(self, notification):
        self._smp_handler.handle_notification(notification)

    def _NH_ChatStreamSMPVerificationDidEnd(self, notification):
        self._smp_handler.handle_notification(notification)

    def _NH_MessageStreamPGPKeysDidLoad(self, notification):
        self.info.streams.messages.update(notification.sender)

    def _NH_BlinkContactDidChange(self, notification):
        notification.center.post_notification('BlinkSessionContactDidChange', sender=self)


class SMPVerification(Enum):
    Unavailable = 'Unavailable'
    InProgress = 'In progress'
    Succeeded = 'Succeeded'
    Failed = 'Failed'


@implementer(IObserver)
class SMPVerificationHandler(object):

    question = translate('zrtp_widget', 'What is the ZRTP authentication string?').encode('utf-8')

    def __init__(self, blink_session):
        """@type blink_session: BlinkSession"""
        self.blink_session = blink_session
        self.chat_stream = self.blink_session.streams.get('chat')
        if self.chat_stream is None:
            self.chat_stream = self.blink_session.fake_streams.get('messages')
        self.delay = 0 if self.chat_stream.encryption.key_fingerprint > self.chat_stream.encryption.peer_fingerprint else 1
        self.tries = 5

    @property
    def audio_stream(self):
        return self.blink_session.streams.get('audio', Null)

    def start(self):
        call_later(self.delay, self._do_smp)

    def stop(self):
        if self.blink_session.info.streams.chat.smp_status is SMPVerification.InProgress:
            self.blink_session.info.streams.chat.smp_status = SMPVerification.Unavailable
            notification_center = NotificationCenter()
            notification_center.post_notification('BlinkSessionInfoUpdated', sender=self.blink_session, data=NotificationData(elements={'media'}))
        self.chat_stream = Null

    def _do_smp(self):
        if isinstance(self.chat_stream, MessageStream):
            if self.blink_session.info.streams.messages.smp_status in (SMPVerification.InProgress, SMPVerification.Succeeded, SMPVerification.Failed):
                return
            # Set SMP succeeded for message streams until it is implemented in all other clients
            self.blink_session.info.streams.messages.smp_status = SMPVerification.Succeeded
        else:
            if self.blink_session.info.streams.chat.smp_status in (SMPVerification.InProgress, SMPVerification.Succeeded, SMPVerification.Failed):
                return
        audio_stream = self.audio_stream
        if audio_stream.encryption.active and audio_stream.encryption.type == 'ZRTP' and audio_stream.encryption.zrtp.verified:
            self.chat_stream.encryption.smp_verify(audio_stream.encryption.zrtp.sas, question=self.question)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_ChatStreamSMPVerificationDidNotStart(self, notification):
        if notification.data.reason == 'in progress' and self.blink_session.info.streams.chat.smp_status is not SMPVerification.InProgress:
            # another SMP exchange prevented us from starting, but it was not accepted. reschedule ours as to not lose our attempt.
            call_later(0, self._do_smp)

    def _NH_ChatStreamSMPVerificationDidStart(self, notification):
        if isinstance(self.chat_stream, MessageStream):
            stream_info = self.blink_session.info.streams.messages
        else:
            stream_info = self.blink_session.info.streams.chat

        if notification.data.originator == 'local':
            stream_info.smp_status = SMPVerification.InProgress
            notification.center.post_notification('BlinkSessionInfoUpdated', sender=self.blink_session, data=NotificationData(elements={'media'}))
            return
        if self.blink_session.info.streams.chat.smp_status is SMPVerification.Failed or notification.data.question != self.question:
            self.chat_stream.encryption.smp_abort()
            return
        audio_stream = self.audio_stream
        if audio_stream.encryption.active and audio_stream.encryption.type == 'ZRTP' and audio_stream.encryption.zrtp.sas is not None:
            self.chat_stream.encryption.smp_answer(audio_stream.encryption.zrtp.sas)
            if stream_info.smp_status not in (SMPVerification.Succeeded, SMPVerification.Failed):
                stream_info.smp_status = SMPVerification.InProgress
                notification.center.post_notification('BlinkSessionInfoUpdated', sender=self.blink_session, data=NotificationData(elements={'media'}))
        else:
            self.chat_stream.encryption.smp_abort()

    def _NH_ChatStreamSMPVerificationDidEnd(self, notification):
        if isinstance(self.chat_stream, MessageStream):
            stream_info = self.blink_session.info.streams.messages
        else:
            stream_info = self.blink_session.info.streams.chat

        if stream_info.smp_status in (SMPVerification.Succeeded, SMPVerification.Failed):
            return
        if notification.data.status == SMPStatus.Success:
            if notification.data.same_secrets:
                stream_info.smp_status = SMPVerification.Succeeded if self.blink_session.info.streams.audio.zrtp_verified else SMPVerification.Unavailable
            else:
                stream_info.smp_status = SMPVerification.Failed
        else:
            stream_info.smp_status = SMPVerification.Unavailable
        if notification.data.status is SMPStatus.ProtocolError and notification.data.reason == 'startup collision':
            self.tries -= 1
            self.delay *= 2
            if self.tries > 0:
                call_later(self.delay, self._do_smp)
        elif notification.data.status is SMPStatus.ProtocolError:
            log.warning("SMP exchange got protocol error: {}".format(notification.data.reason))
        notification.center.post_notification('BlinkSessionInfoUpdated', sender=self.blink_session, data=NotificationData(elements={'media'}))

    def _NH_RTPStreamZRTPReceivedSAS(self, notification):
        call_later(self.delay, self._do_smp)

    def _NH_RTPStreamZRTPVerifiedStateChanged(self, notification):
        call_later(self.delay, self._do_smp)


class ClientConference(object):
    # how often the participants get the levels of who they hear (RFC 6465 CSRC audio levels)
    csrc_levels_interval = 50   # ms

    def __init__(self):
        self.sessions = []
        self.stream_map = {}
        self.audio_conference = AudioConference()
        self.audio_conference.hold()
        self._csrc_levels_timer = QTimer()
        self._csrc_levels_timer.setInterval(self.csrc_levels_interval)
        self._csrc_levels_timer.timeout.connect(self._send_csrc_levels)

    def add_session(self, session):
        audio_stream = session.streams.get('audio')
        self.sessions.append(session)
        self.stream_map[session] = audio_stream
        if audio_stream is not None:
            self.audio_conference.add(audio_stream)
        if not self._csrc_levels_timer.isActive():
            self._csrc_levels_timer.start()

    def remove_session(self, session):
        self.sessions.remove(session)
        audio_stream = self.stream_map.pop(session)
        if audio_stream is not None:
            self.audio_conference.remove(audio_stream)
            self._set_csrc_levels(audio_stream, [])     # no longer mixed: it names nobody
        if not self.sessions:
            self._csrc_levels_timer.stop()

    def _send_csrc_levels(self):
        """Tell each participant whose audio it gets from the conference, and how loud (RFC 6465, and the left/right
        companion on a stereo mixer): the others it hears, by the SSRC they send us, and us, by the SSRC we send it."""
        streams = [stream for stream in self.stream_map.values() if stream is not None and stream.state == 'ESTABLISHED']
        targets = [stream for stream in streams if getattr(stream, 'sends_csrc_levels', False)]     # False on an SDK without RFC 6465 levels
        if not targets:
            return
        sources = []        # (stream or None for us, level, left, right)
        for stream in streams:
            if stream.on_hold or stream.muted:
                continue
            (tx_left, tx_right), (rx_left, rx_right) = stream.signal_level_channels
            sources.append((stream, signal_level_to_dbov(max(rx_left, rx_right)), signal_level_to_dbov(rx_left), signal_level_to_dbov(rx_right)))
        device = self.audio_conference.device
        if not self.audio_conference.on_hold and device.producer_slot is not None and not device.mixer.muted:
            try:
                (tx_left, tx_right), (rx_left, rx_right) = device.mixer.get_signal_level_channels(device.producer_slot)
            except Exception:
                pass
            else:
                sources.append((None, signal_level_to_dbov(max(rx_left, rx_right)), signal_level_to_dbov(rx_left), signal_level_to_dbov(rx_right)))
        sources.sort(key=lambda source: source[1])     # the loudest first
        for target in targets:
            levels = []
            for stream, level, left, right in sources:
                if stream is target:
                    continue
                csrc = target.ssrc if stream is None else stream.remote_ssrc
                if csrc is not None:
                    levels.append((csrc, level, left, right))
            self._set_csrc_levels(target, levels[:15])

    @staticmethod
    def _set_csrc_levels(stream, levels):
        if not hasattr(stream, 'set_csrc_levels'):
            return
        try:
            stream.set_csrc_levels(levels)
        except Exception as e:
            log.warning('Could not set the conference audio levels of %s: %s' % (stream, e))

    def hold(self):
        self.audio_conference.hold()

    def unhold(self):
        self.audio_conference.unhold()


from blink.conference import conference_domains, split_uri, remember_focus, is_conference_uri as _is_conference_address


def in_neighbourhood(uri, contact=None):
    """Whether a Bonjour session can reach uri as a neighbour: a Bonjour contact, a .local host or an
    IP address (the LAN, or a developer's address); anything else is a real SIP domain."""
    import ipaddress
    if contact is not None and getattr(contact, 'type', None) == 'bonjour':
        return True
    host = getattr(uri, 'host', None)
    host = host.decode() if isinstance(host, bytes) else str(host or '')
    host = host.strip('[]').rstrip('.').lower()
    if not host or host == 'localhost' or host.endswith('.local'):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def choose_account_for(target, parent=None):
    """Ask which SIP account starts a session to target, an address outside the Bonjour
    neighbourhood; the account, or None when cancelled or there is none."""
    from PyQt6.QtWidgets import QApplication, QInputDialog, QLabel, QMessageBox
    parent = parent or QApplication.activeWindow()
    accounts = [account for account in AccountManager().get_accounts() if account is not BonjourAccount() and account.enabled]
    if not accounts:
        QMessageBox.information(parent, translate('sessions', 'No SIP account'),
                                translate('sessions', '{} is outside the Bonjour neighbourhood and there is no SIP account to reach it.').format(target))
        return None
    labels = [getattr(account, 'label', None) or str(account.id) for account in accounts]
    default = AccountManager().default_account
    current = accounts.index(default) if default in accounts else 0
    dialog = QInputDialog(parent)
    dialog.setWindowTitle(translate('sessions', 'Choose an account'))
    dialog.setLabelText(translate('sessions', '{} is outside the Bonjour neighbourhood. Start the session from:').format(target))
    dialog.setComboBoxItems(labels)
    dialog.setComboBoxEditable(False)
    dialog.setTextValue(labels[current])
    for text_label in dialog.findChildren(QLabel):
        text_label.setWordWrap(True)    # a long address wraps instead of widening the dialog
    dialog.setFixedWidth(360)
    if dialog.exec() != QInputDialog.DialogCode.Accepted:
        return None
    return accounts[labels.index(dialog.textValue())]


def is_conference_uri(uri, account=None):
    """A conference room (blink.conference), or an address a session of this run has as focus."""
    if _is_conference_address(uri, account):
        return True
    user, host = split_uri(uri)
    for session in SessionManager().sessions:
        if session.remote_focus and session.contact_uri is not None and split_uri(session.contact_uri.uri) == (user, host):
            return True
    return False


def session_can_expand(item):
    """Whether a chat window tile may be expanded (the list collapsed onto it): when connected, and a
    conference also when it is not but files were exchanged in it (its files column is shown)."""
    blink_session = getattr(item, 'blink_session', None)
    if blink_session is None:
        return False
    if str(blink_session.state or '').startswith('connected'):
        return True
    return conference_has_files(item)


def conference_has_files(item):
    """Whether a conference tile has files exchanged in the conference."""
    blink_session = getattr(item, 'blink_session', None)
    files_model = getattr(item, 'files_model', None)
    return blink_session is not None and blink_session.is_conference and files_model is not None and files_model.rowCount() > 0


VU_FLOOR_DBOV = 60     # -dBov shown as an empty VU meter; 0 dBov fills it
VU_STEPS = 12          # the steps of a VU meter


def dbov_vu(level):
    """An RFC 6465 level (-dBov, 0 loudest, 127 silence) as the part of a VU meter that is lit, 0 to 1."""
    return max(0.0, 1.0 - min(level, VU_FLOOR_DBOV) / VU_FLOOR_DBOV)


def mixer_vu(level):
    """A conference bridge level (AudioMixer.get_signal_level, 0-127) as the part of a VU meter that is lit."""
    return dbov_vu(signal_level_to_dbov(level))


def speaker_vu_pixmap(icon, levels, size, ratio):
    """The audio icon of a participant with its VU meter at its right: a bar per channel, lit from the bottom."""
    bar, gap = 3, 1
    width = size + len(levels) * (bar + gap) + 1
    pixmap = QPixmap(QSize(width, size) * ratio)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.drawPixmap(0, 0, QIcon(Resources.get(icon)).pixmap(QSize(size, size), ratio))
    height = size - 4
    for index, level in enumerate(levels):
        rect = QRectF(size + 1 + index * (bar + gap), 2, bar, height)
        painter.fillRect(rect, QColor(128, 128, 128, 60))
        lit = rect.adjusted(0, height * (1 - level), 0, 0)
        if lit.height() > 0:
            color = QColor(220, 60, 40) if level > 0.95 else QColor(230, 180, 30) if level > 0.8 else QColor(60, 180, 75)
            painter.fillRect(lit, color)
    painter.end()
    return pixmap


@implementer(IObserver)
class ConferenceParticipant(object):

    def __init__(self, contact, contact_uri, uri=None):
        self.contact = contact
        self.contact_uri = contact_uri
        # Keyed by the entity the conference server reports (sip: stripped), not by
        # whatever URI the matching addressbook contact happens to store
        self.uri = uri or contact_uri.uri

        self.active_media = set()
        self.display_name = None
        self.blink_session = None   # the room's session: ours has the room's WebRTC media too (ConferenceParticipantItem)
        self.on_hold = False
        self.is_composing = False    # TODO: set this from the chat stream -Saul
        self.request_status = None
        self.radios = []             # radio_ptt.RadioEndpoint of each endpoint of it that can key a radio
        # the device of the account it is (blink.conference_devices): an account in the room from
        # several devices is a participant per device
        self.key = self.uri          # what ServerConference.participants has it under
        self.device_label = None     # its user agent ("Blink 7.2.6 (Linux)"), what tells it from the others
        self.endpoint_ids = set()    # the participant_ids of its endpoints, to know it again on the next update
        self.instance_ids = set()    # its device id (+sip.instance)
        self.webrtc = False          # it is in the room's video room (SylkServer has a WebRTC leg for it)
        self.webrtc_display_name = None
        self.direct_ids = []         # the participant_ids of its own SIP legs (its MSRP chat)
        self.this_device = False     # it is us, this Blink
        self.multi_device = False    # its account is in the room from more than one device
        self.audio_ssrcs = set()     # the SSRCs of its audio, as the focus receives it (conference-info <src-id>)
        self.audio_levels = None     # its VU meter (a fraction lit, per channel), from the focus' RFC 6465 levels; None: none
        self.conference_info = None  # what it was last updated from: its conference-info <user>, or the conference_devices.Device of it

        notification_center = NotificationCenter()
        notification_center.add_observer(ObserverWeakrefProxy(self), sender=contact)

    def __repr__(self):
        return '%s(%r, %r)' % (self.__class__.__name__, self.contact, self.contact_uri)

    @property
    def pending_request(self):
        return self.request_status is not None

    def _get_is_composing(self):
        return self.__dict__['is_composing']

    def _set_is_composing(self, value):
        old_value = self.__dict__.get('is_composing', False)
        self.__dict__['is_composing'] = value
        if old_value != value:
            NotificationCenter().post_notification('ConferenceParticipantDidChange', sender=self)

    is_composing = property(_get_is_composing, _set_is_composing)
    del _get_is_composing, _set_is_composing

    def _get_request_status(self):
        return self.__dict__['request_status']

    def _set_request_status(self, value):
        old_value = self.__dict__.get('request_status', None)
        self.__dict__['request_status'] = value
        if old_value != value:
            NotificationCenter().post_notification('ConferenceParticipantDidChange', sender=self)

    request_status = property(_get_request_status, _set_request_status)
    del _get_request_status, _set_request_status

    def webrtc_publishers(self, videoroom):
        """Its publishers in the room's video room (we are in it too), its extra videos left out."""
        if videoroom is None or not self.webrtc:
            return []
        uri = self.uri.lower()
        publishers = [publisher for publisher in getattr(videoroom, 'participants', {}).values()
                      if publisher.uri.lower() == uri and not publisher.parent and publisher.type == 'webrtc']
        if len(publishers) > 1 and self.webrtc_display_name:
            publishers = [publisher for publisher in publishers if publisher.display_name == self.webrtc_display_name] or publishers
        return publishers

    @property
    def radio_state(self):
        """The state of its radio (the most active of them), None when it has none."""
        return radio_ptt.combined_state(self.radios)

    def update(self, data, multi_device=None, this_device=None):
        """From its conference-info <user>, or the conference_devices.Device of it that it is."""
        old_values = dict(active_media=self.active_media.copy(), display_name=self.display_name, on_hold=self.on_hold,
                          radio_key=[radio.key for radio in self.radios], device_label=self.device_label, webrtc=self.webrtc,
                          multi_device=self.multi_device, this_device=self.this_device)
        self.conference_info = data
        self.display_name = data.display_text.value if data.display_text else None
        self.device_label = getattr(data, 'label', None)
        self.endpoint_ids = set(getattr(data, 'ids', ()))
        self.instance_ids = set(getattr(data, 'instance_ids', ()))
        self.webrtc = bool(getattr(data, 'webrtc', False))
        self.webrtc_display_name = getattr(data, 'webrtc_display_name', None)
        self.direct_ids = list(getattr(data, 'direct_ids', ()))
        if multi_device is not None:
            self.multi_device = multi_device
        if this_device is not None:
            self.this_device = this_device
        self.active_media.clear()
        self.audio_ssrcs = set()
        for media in chain(*data):
            if media.media_type.value == 'message':
                self.active_media.add('chat')
            else:
                self.active_media.add(media.media_type.value)
            if media.media_type.value == 'audio' and getattr(media, 'src_id', None) is not None:
                try:
                    self.audio_ssrcs.add(int(str(media.src_id.value)) & 0xffffffff)
                except (TypeError, ValueError):
                    pass
        audio_endpoints = [endpt for endpt in data if any(media.media_type == 'audio' for media in endpt)]
        self.on_hold = all(endpt.status == 'on-hold' for endpt in audio_endpoints) if audio_endpoints else False
        old_radios = {radio.entity: radio for radio in self.radios}
        self.radios = radio_ptt.radio_endpoints(data)
        for radio in self.radios:
            old = old_radios.get(radio.entity)
            if old is None or old.state != radio.state:
                ActivityLog().info(f'[conference] Radio PTT of {self.uri} ({radio.entity}): {old.state if old is not None else "new"} -> {radio.state}'
                                   + (f' by {radio.by}' if radio.by else '') + (f' reason={radio.reason}' if radio.reason else '')
                                   + (f' ({radio.timeout - (radio.elapsed or 0)}s left)' if radio.state == 'transmitting' and radio.timeout is not None else ''))
        for attr, value in old_values.items():
            if attr == 'radio_key':
                if value != [radio.key for radio in self.radios]:
                    NotificationCenter().post_notification('ConferenceParticipantDidChange', sender=self)
                    break
                continue
            if value != getattr(self, attr):
                NotificationCenter().post_notification('ConferenceParticipantDidChange', sender=self)
                break

    def set_audio_levels(self, levels):
        """Its VU meter: a fraction lit per channel (one or two), None for none. Quantized: a change of a step
        repaints its row."""
        if levels is not None:
            levels = tuple(round(level * VU_STEPS) / VU_STEPS for level in levels)
        if levels != self.audio_levels:
            self.audio_levels = levels
            NotificationCenter().post_notification('ConferenceParticipantDidChange', sender=self)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkContactDidChange(self, notification):
        notification.center.post_notification('ConferenceParticipantDidChange', sender=self)


@implementer(IObserver)
class ServerConference(object):

    sip_prefix_re = re.compile('^sips?:')

    def __init__(self, session):
        self.session = session
        self.sip_session = None

        self.participants = {}
        self.pending_additions = set()
        self.pending_removals = set()
        self.bridge_ssrcs = set()       # the SSRCs of the room's audio bridge: the WebRTC participants' audio, mixed

        self.shared_files = []

        # the participants' VU meters, from the RFC 6465 audio levels the focus sends in our audio
        self._levels_timer = QTimer()
        self._levels_timer.setInterval(self.levels_interval)
        self._levels_timer.timeout.connect(self._update_audio_levels)
        self._levels_log_state = None   # what was last logged about the RFC 6465 levels: logged on each change

        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=session)

    levels_interval = 100       # ms between VU meter updates
    levels_max_age = 1000       # ms: levels older than this (the focus stopped sending them) are silence

    def _update_audio_levels(self):
        """Each participant's VU meter: the level the focus gives (RFC 6465) for the SSRC of its audio
        (conference-info <src-id>); ours, which the focus does not mix back to us, from what we send."""
        session = self.session
        stream = session.streams.get('audio') if session is not None else None
        if stream is None or not getattr(stream, 'receives_csrc_levels', False):
            if stream is not None and stream.state == 'ESTABLISHED':
                if not hasattr(stream, 'receives_csrc_levels'):
                    self._log_levels('sdk', 'python3-sipsimple has no RFC 6465 audio level support')
                else:
                    self._log_levels('not-negotiated', 'the focus did not negotiate RFC 6465 audio levels (csrc-audio-level extmap) for our audio: no VU meters')
            for participant in self.participants.values():
                participant.set_audio_levels(None)
            return
        sources, age = stream.csrc_levels
        fresh = age is not None and age <= self.levels_max_age
        level_id, lr_id = getattr(stream, '_rx_csrc_level_ext', (0, 0))
        negotiated = f'csrc-audio-level extmap {level_id}' + (f', csrc-audio-level-lr extmap {lr_id}' if lr_id else ', no left/right levels')
        if age is None:
            self._log_levels('negotiated', f'RFC 6465 audio levels negotiated ({negotiated}), none received yet')
        elif not fresh:
            self._log_levels('stale', f'RFC 6465 audio levels stopped: the last came {age} ms ago')
        else:
            mapped = {ssrc for participant in self.participants.values() for ssrc in participant.audio_ssrcs} | self.bridge_ssrcs
            csrcs = [csrc for csrc, level, left, right in sources]
            unknown = [csrc for csrc in csrcs if csrc not in mapped]
            missing = sum(1 for participant in self.participants.values() if not participant.audio_ssrcs and 'audio' in participant.active_media
                          and not (participant.webrtc and self.bridge_ssrcs))
            self._log_levels(('receiving', len(csrcs), len(unknown), missing),
                             f'RFC 6465 audio levels received ({negotiated}): {len(csrcs)} source(s) {csrcs}'
                             + (f', {len(unknown)} not in conference-info <src-id> {unknown}' if unknown else ', all matched to participants')
                             + (f', {missing} audio participant(s) without <src-id>' if missing else ''))
        levels = {csrc: (level, left, right) for csrc, level, left, right in sources} if fresh else {}
        stereo = bool(getattr(stream, 'stereo_active', False))
        our_ssrc = stream.ssrc
        for participant in self.participants.values():
            ssrcs = participant.audio_ssrcs
            if not ssrcs and participant.webrtc and not participant.this_device:
                # in the video room: its audio reaches the room through the bridge, mixed with the other WebRTC ones'
                ssrcs = self.bridge_ssrcs
            if not ssrcs:
                participant.set_audio_levels(None)
                continue
            if our_ssrc is not None and our_ssrc in ssrcs:
                (tx_left, tx_right), _ = stream.signal_level_channels
                if stream.muted or stream.on_hold:
                    tx_left = tx_right = 0
                participant.set_audio_levels((mixer_vu(tx_left), mixer_vu(tx_right)) if stereo else (mixer_vu(max(tx_left, tx_right)),))
                continue
            found = [levels[ssrc] for ssrc in ssrcs if ssrc in levels]
            if not found:
                participant.set_audio_levels((0.0, 0.0) if stereo else (0.0,))
                continue
            level, left, right = min(found)     # the loudest of its audio streams
            participant.set_audio_levels((dbov_vu(left), dbov_vu(right)) if stereo else (dbov_vu(level),))

    def _log_levels(self, state, text):
        """Log what is known about the focus' RFC 6465 audio levels, once per change."""
        if state == self._levels_log_state:
            return
        self._levels_log_state = state
        party, info = self._describe()
        ActivityLog().info(f'[conference] {party}: {text} ({info})')

    def participant_for(self, uri, prefer=()):
        """A participant of the account uri (sip: stripped): one in prefer if any, else the first of its devices; None for none."""
        uri = self.sip_prefix_re.sub('', str(uri)).split(';', 1)[0]
        candidates = [participant for participant in self.participants.values() if participant.uri == uri]
        return next((participant for participant in candidates if participant in prefer), candidates[0] if candidates else None)

    def add_participant(self, contact, contact_uri):
        if self.participant_for(contact_uri.uri) is not None:
            return
        participant = ConferenceParticipant(contact, contact_uri)
        participant.request_status = 'Joining'
        self.session.sip_session.conference.add_participant(participant.uri)
        self.participants[participant.key] = participant
        self.pending_additions.add(participant)
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionWillAddParticipant', sender=self.session, data=NotificationData(participant=participant))

    def remove_participant(self, participant):
        if participant not in self.participants.values():
            return
        if participant in self.pending_removals:
            return
        if participant.multi_device:
            # one device of an account in the room from several (maybe ours): end just its legs, never by
            # the address alone, which ends them all (us too, when it is our account)
            from blink.webrtc import active_videoroom
            videoroom = active_videoroom(self.session.contact_uri.uri) if self.session.contact_uri is not None else None
            publishers = participant.webrtc_publishers(videoroom)
            if participant.webrtc and len(publishers) != 1:
                publishers = []     # not one we can tell for sure
            if not publishers and not participant.direct_ids:
                ActivityLog().warning(f'[conference] Cannot remove one device of {participant.uri} ({participant.device_label}): '
                                      + ('its WebRTC session is not told apart from the others' if participant.webrtc else 'the room tells no participant_id for it'))
                return
            participant.request_status = 'Leaving'
            for publisher in publishers:
                ActivityLog().info(f'[conference] Remove the WebRTC session of {participant.uri} ({participant.device_label}, publisher {publisher.id})')
                videoroom.remove_participants([publisher.id])
            for participant_id in participant.direct_ids:
                ActivityLog().info(f'[conference] Remove the SIP leg of {participant.uri} ({participant.device_label}, participant_id {participant_id})')
                self.session.sip_session.conference.remove_participant(f'sip:{participant.uri};participant_id={participant_id}')
        else:
            participant.request_status = 'Leaving'
            self.session.sip_session.conference.remove_participant(participant.uri)
        self.pending_removals.add(participant)
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkSessionWillRemoveParticipant', sender=self.session, data=NotificationData(participant=participant))

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _describe(self):
        sip_session = self.sip_session
        identity = getattr(sip_session, 'remote_identity', None)
        uri = getattr(identity, 'uri', None)
        if uri is not None:
            user, host = uri.user, uri.host
            user = user.decode(errors='replace') if isinstance(user, bytes) else user
            host = host.decode(errors='replace') if isinstance(host, bytes) else host
            party = f'{user}@{host}'
        else:
            party = str(getattr(self.session, 'uri', '?'))
        call_id = getattr(getattr(sip_session, '_invitation', None), 'call_id', None)
        call_id = call_id.decode(errors='replace') if isinstance(call_id, bytes) else call_id
        account = getattr(getattr(sip_session, 'account', None), 'id', '?')
        return party, f'account {account}' + (f', Call-ID {call_id}' if call_id else '')

    def _NH_BlinkSessionDidConnect(self, notification):
        self.sip_session = notification.sender.sip_session
        notification.center.add_observer(self, sender=self.sip_session)
        self._got_conference_info = False
        if self.sip_session.remote_focus:
            self.session.was_focus = True
            party, info = self._describe()
            ActivityLog().info(f'[conference] {party} is a conference focus (isfocus in its Contact), subscribing to its conference-info ({info})')
            if self.session.contact_uri is not None:
                remember_focus(self.session.contact_uri.uri, self.session.account)
            self._levels_log_state = None
            self._levels_timer.start()

    def _NH_BlinkSessionDidEnd(self, notification):
        self._levels_timer.stop()
        if self.sip_session is not None:
            notification.center.remove_observer(self, sender=self.sip_session)
        self.sip_session = None
        self.participants.clear()

    def _NH_BlinkSessionWasDeleted(self, notification):
        self._levels_timer.stop()
        notification.center.remove_observer(self, sender=notification.sender)
        self.session = None

    def _NH_SIPSessionGotConferenceInfo(self, notification):
        try:
            self._handle_conference_info(notification)
        except Exception:
            party, info = self._describe()
            ActivityLog().exception(f'[conference] Cannot apply the conference-info of {party} ({info})')

    def _handle_conference_info(self, notification):
        from blink.contacts import URIUtils
        conference_info = notification.data.conference_info
        users = dict((self.sip_prefix_re.sub('', str(user.entity)), user) for user in notification.data.conference_info.users)
        # the room's audio bridge (sylk-janus-audio-bridge: the WebRTC side of the room) is plumbing, not a participant;
        # the SSRC of its audio (<src-id>) is the video room's mix: the level of the WebRTC participants (RFC 6465)
        self.bridge_ssrcs = set()
        for uri, user in users.items():
            if re.search(r';app=[^;]*bridge', uri):
                for media in chain(*user):
                    if media.media_type is not None and media.media_type.value == 'audio' and getattr(media, 'src_id', None) is not None:
                        try:
                            self.bridge_ssrcs.add(int(str(media.src_id.value)) & 0xffffffff)
                        except (TypeError, ValueError):
                            pass
        users = {uri: user for uri, user in users.items() if not re.search(r';app=[^;]*bridge', uri)}

        # a participant per device of each account (blink.conference_devices), known again on each update by
        # its endpoints' participant_ids, whatever the order they come in or the legs that came or went
        own_uri = str(self.session.account.id).lower() if self.session is not None and self.session.account is not None else None
        own_instance = normalize_id(SIPSimpleSettings().instance_id)
        current = {}    # key -> (uri, device, multi_device, this_device)
        claimed = set()
        for uri, user in users.items():
            user_devices = conference_devices.devices(user)
            for device in user_devices:
                this_device = uri.lower() == own_uri and (own_instance in device.instance_ids if own_instance and any(d.instance_ids for d in user_devices) else len(user_devices) == 1)
                known = [participant for participant in self.participants.values()
                         if participant.uri == uri and participant not in claimed and participant.endpoint_ids & device.ids]
                if not known:
                    # one invited (pending, no endpoints yet) or a device the last update told no ids for
                    known = [participant for participant in self.participants.values()
                             if participant.uri == uri and participant not in claimed and not participant.endpoint_ids]
                if known:
                    participant = known[0]
                    claimed.add(participant)
                    key = participant.key
                else:
                    # the account's address for its first device, as before; with the device id for the others
                    key = uri if uri not in current and uri not in self.participants else f'{uri}#{sorted(device.ids)[0] if device.ids else len(current)}'
                    while key in current or key in self.participants:
                        key += "'"
                current[key] = (uri, device, len(user_devices) > 1, this_device)

        removed_participants = [participant for participant in self.participants.values() if participant.key not in current and participant not in self.pending_additions]
        confirmed_participants = [participant for participant in self.participants.values() if participant in self.pending_additions and participant.key in current]
        updated_participants = [participant for participant in self.participants.values() if participant.key in current and participant not in confirmed_participants]
        added_keys = [key for key in current if key not in self.participants]
        added_users = {current[key][0] for key in added_keys if not any(p.uri == current[key][0] for p in self.participants.values())}

        for participant in removed_participants:
            self.participants.pop(participant.key)
            if participant in self.pending_removals:
                self.pending_removals.remove(participant)
            else:
                notification.center.post_notification('BlinkSessionWillRemoveParticipant', sender=self.session, data=NotificationData(participant=participant))
            notification.center.post_notification('BlinkSessionDidRemoveParticipant', sender=self.session, data=NotificationData(participant=participant))
            participant.request_status = None
        removed_uris = {participant.uri for participant in removed_participants} - set(users)

        for participant in confirmed_participants:
            participant.request_status = None
            uri, device, multi_device, this_device = current[participant.key]
            participant.update(device, multi_device, this_device)
            self.pending_additions.remove(participant)
            notification.center.post_notification('BlinkSessionDidAddParticipant', sender=self.session, data=NotificationData(participant=participant))

        for participant in updated_participants:
            uri, device, multi_device, this_device = current[participant.key]
            participant.update(device, multi_device, this_device)

        party, info = self._describe()
        if not getattr(self, '_got_conference_info', False) or added_keys or removed_participants:
            self._got_conference_info = True
            device_count = len(current)
            ActivityLog().info(f'[conference] Conference-info of {party}: version {conference_info.version}, state {conference_info.state}, '
                               f'{len(users)} participants ({", ".join(sorted(users)) or "none"})'
                               + (f', {device_count} devices' if device_count != len(users) else '')
                               + (f', joined {", ".join(sorted(added_users))}' if added_users else '')
                               + (f', left {", ".join(sorted(removed_uris))}' if removed_uris else '')
                               + f' ({info})')
            for key in added_keys:
                uri, device, multi_device, this_device = current[key]
                if multi_device:
                    ActivityLog().info(f'[conference] {uri} is in {party} from another device: {device.label or "?"}'
                                       + (' (this one)' if this_device else '') + f', endpoints {", ".join(str(endpoint.entity) for endpoint in device) or "none"}')

        for key in added_keys:
            uri, device, multi_device, this_device = current[key]
            contact, contact_uri = URIUtils.find_contact(uri)
            participant = ConferenceParticipant(contact, contact_uri, uri=uri)
            participant.key = key
            participant.blink_session = self.session
            participant.update(device, multi_device, this_device)
            self.participants[key] = participant
            notification.center.post_notification('BlinkSessionWillAddParticipant', sender=self.session, data=NotificationData(participant=participant))
            notification.center.post_notification('BlinkSessionDidAddParticipant', sender=self.session, data=NotificationData(participant=participant))

        data = notification.data
        if data.conference_info.conference_description.resources is not None and data.conference_info.conference_description.resources.files is not None:
            files = [file for file in data.conference_info.conference_description.resources.files]
            for file in [file for file in files if (file.hash, file.name) not in self.shared_files]:
                self.shared_files.append((file.hash, file.name))
                sender = SIPURI.parse(file.sender)
                file.contact, contact_uri = URIUtils.find_contact(sender)
                # the same id every time the room tells of it (the files list, history and the folder agree),
                # kept where a pull of it saves it: file_transfers/<account>/<room>/<id>/
                from blink.file_transfer import transfer_filename, transfer_folder
                from blink.history import msrp_room_file_id, session_conversation_key
                room = session_conversation_key(self.session)
                file_id = msrp_room_file_id(room, file.hash)
                shared_file = File(file.name,
                                   file.size,
                                   file.contact,
                                   file.hash,
                                   file_id,
                                   protocol='msrp')
                shared_file.name = shared_file.original_name = os.path.join(transfer_folder(ApplicationData.get('file_transfers'), str(self.session.account.id), room, file_id), transfer_filename(file.name))
                shared_file.account = self.session.account
                from blink.history import bare_address
                shared_file.sender_uri = bare_address(file.sender) or self.sip_prefix_re.sub('', str(file.sender))     # user@host, whatever form the room writes it in

                notification.center.post_notification('BlinkSessionDidShareFile', sender=self.session, data=NotificationData(file=shared_file, direction='incoming', conference=True))

    def _NH_SIPConferenceDidNotAddParticipant(self, notification):
        participant = self.participant_for(notification.data.participant, prefer=self.pending_additions)
        if participant is None:
            return
        if participant not in self.pending_additions:
            return
        participant.request_status = None
        del self.participants[participant.key]
        self.pending_additions.remove(participant)
        notification.center.post_notification('BlinkSessionDidNotAddParticipant', sender=self.session, data=NotificationData(participant=participant, reason=notification.data.reason))

    def _NH_SIPConferenceDidNotRemoveParticipant(self, notification):
        participant = self.participant_for(notification.data.participant, prefer=self.pending_removals)
        if participant is None:
            return
        if participant not in self.pending_removals:
            return
        participant.request_status = None
        self.pending_removals.remove(participant)
        notification.center.post_notification('BlinkSessionDidNotRemoveParticipant', sender=self.session, data=NotificationData(participant=participant, reason=notification.data.reason))

    def _NH_SIPConferenceGotAddParticipantProgress(self, notification):
        participant = self.participant_for(notification.data.participant, prefer=self.pending_additions)
        if participant is None:
            return
        if participant not in self.pending_additions:
            return
        participant.request_status = notification.data.reason

    def _NH_SIPConferenceGotRemoveParticipantProgress(self, notification):
        participant = self.participant_for(notification.data.participant, prefer=self.pending_removals)
        if participant is None:
            return
        if participant not in self.pending_removals:
            return
        participant.request_status = notification.data.reason


def _file_call_recording(recording, session=None):
    """Store a finished call recording as an audio message of its conversation, and tell the
    windows showing that conversation (the MSRP sessions window draws its bubble at once)."""
    from blink.history import MessageHistory
    path = recording['path']
    if not os.path.isfile(path) or os.path.getsize(path) <= 44:    # nothing past the WAV header
        ActivityLog().info(f"[call] Recording of the call with {recording['key']} is empty, not kept")
        try:
            os.remove(path)
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass
        return
    MessageHistory().add_call_recording(**recording)
    NotificationCenter().post_notification('BlinkSessionDidSaveCallRecording', sender=session, data=NotificationData(**recording))


# Audio sessions
#

# positions for sessions in a client conference.
class Top(metaclass=MarkerType):    pass
class Middle(metaclass=MarkerType): pass
class Bottom(metaclass=MarkerType): pass


ui_class, base_class = load_ui_type('audio_session.ui')


def audio_tile_colors():
    """Colours of an audio call tile: the left band for each state, the body, and the borders.
    The text inside the tile is drawn with the theme's text colour, so the body follows the theme."""
    colors = Container()
    if is_dark_theme():
        palette = QApplication.palette()
        colors.body = ColorUtils.mix(palette.color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.WindowText), 0.08)
        colors.band_selected = QColor('#2f6fa8')
        colors.band_conference = QColor('#2f8a3a')
        colors.band_normal = QColor('#606060')
        colors.border = QColor('#555555')
        colors.border_selected = QColor('#8a8a8a')
        colors.outer_selected = QColor('#4a90e0')
        colors.outer_conference = QColor('#3fae4a')
        colors.outer_drop = QColor('#e8508a')
        colors.dragged_body = colors.body
        colors.dragged_border = QColor('#808080')
    else:
        colors.body = QColor('#ffffff')
        colors.band_selected = QColor('#75c0ff')
        colors.band_conference = QColor('#95ff95')
        colors.band_normal = QColor('#d0d0d0')
        colors.border = QColor('#b0b0b0')
        colors.border_selected = QColor('#606060')
        colors.outer_selected = QColor('#3075c0')
        colors.outer_conference = QColor('#309030')
        colors.outer_drop = QColor('#dc3169')
        colors.dragged_body = QColor('#f8f8f8')
        colors.dragged_border = QColor('#808080')
    return colors


def _tile_background(band, body):
    background = QLinearGradient(0, 0, 10, 0)
    background.setColorAt(0.00, band)
    background.setColorAt(0.99, band)
    background.setColorAt(1.00, body)
    return QBrush(background)


def stereo_pixmap(color, size=18, ratio=1.0):
    """The stereo symbol (a stereo call, blink/stereo.py): two interlocked rings, as on a stereo radio."""
    ratio = ratio or 1.0
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(color)
    pen.setWidthF(1.6 * size / 18)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    radius = 4.6 * size / 18
    for dx in (-3.0, 3.0):
        painter.drawEllipse(QPointF(size / 2 + dx * size / 18, size / 2), radius, radius)
    painter.end()
    return pixmap


class AudioSessionWidget(base_class, ui_class):
    def __init__(self, session, parent=None):
        super(AudioSessionWidget, self).__init__(parent)
        with Resources.directory:
            self.setupUi(self)
        # add a left margin for the colored band
        self.address_layout.setContentsMargins(8, -1, -1, -1)
        self.stream_layout.setContentsMargins(8, -1, -1, -1)
        self.bottom_layout.setContentsMargins(8, -1, -1, -1)
        font = self.latency_label.font()
        font.setPointSizeF(self.status_label.fontInfo().pointSizeF() - 1)
        self.latency_label.setFont(font)
        self.packet_loss_label.setFont(font)
        self.duration_label.setMinimumWidth(self.duration_label.fontMetrics().size(Qt.TextFlag.TextSingleLine, '0:00:00').width() + 1)  # prevent the status from shifting left/right when duration changes
        self.info_button.type = LeftSegment
        self.mute_button.type = MiddleSegment
        self.hold_button.type = MiddleSegment
        self.record_button.type = MiddleSegment
        self.hangup_button.type = RightSegment
        self.session = session
        self.selected = False
        self.drop_indicator = False
        self.position_in_conference = None
        self.mute_button.hidden.connect(self._SH_MuteButtonHidden)
        self.mute_button.shown.connect(self._SH_MuteButtonShown)
        self.mute_button.hide()
        self.mute_button.setEnabled(False)
        self.hold_button.setEnabled(False)
        self.record_button.setEnabled(False)
        self.info_button.setEnabled(True)
        self.address_label.setText(session.name)
        self.stream_info_label.session_type = session.type
        self.stream_info_label.codec_info = session.codec_info
        self.duration_label.value = session.duration
        self.duration_label.setVisible(session.media_connected)  # hidden until the call is connected
        self.latency_label.value = session.latency
        self.packet_loss_label.value = session.packet_loss
        self.status_label.value = session.status
        self.tls_label.setVisible(bool(session.tls))
        self.srtp_label.setVisible(bool(session.srtp))

        self.srtp_label.hovered = False
        self.srtp_label.installEventFilter(self)

        # a stereo call (blink/stereo.py): two interlocked rings, as on a stereo radio, left of the lock
        self.stereo_label = QLabel(self)
        self.stereo_label.setFixedSize(25, 25)
        self.stereo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.stereo_label.setToolTip(translate('sessions', 'Stereo call (Opus stereo, no echo cancellation)'))
        self.stream_layout.insertWidget(self.stream_layout.indexOf(self.srtp_label), self.stereo_label)
        self.stereo_label.setVisible(bool(session.stereo))

        self._ui_label_palettes = {label: QPalette(label.palette()) for label in (self.latency_label, self.packet_loss_label)}
        self.apply_theme(initial=True)
        follow_theme(self)

    _theme_pixmaps = {}  # is_dark_theme() -> the lock pixmaps for that theme, shared by all tiles

    @property
    def pixmaps(self):
        dark = is_dark_theme()
        try:
            return self._theme_pixmaps[dark]
        except KeyError:
            pass

        def blended_pixmap(pixmap, color):
            blended_pixmap = QPixmap(pixmap)
            painter = QPainter(blended_pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
            painter.fillRect(blended_pixmap.rect(), color)
            painter.end()
            return blended_pixmap

        pixmaps = Container()
        for name in ('blue', 'grey', 'green', 'orange'):
            setattr(pixmaps, name + '_lock', lock_pixmap(name))
        # hovered: a lighter lock on a light tile, a darker one on a dark tile
        color = QColor(0, 0, 0, 72) if dark else QColor(255, 255, 255, 64)
        for name in ('blue', 'grey', 'green', 'orange'):
            setattr(pixmaps, 'light_%s_lock' % name, blended_pixmap(getattr(pixmaps, name + '_lock'), color))
        self._theme_pixmaps[dark] = pixmaps
        return pixmaps

    def _stereo_pixmap(self):
        """The stereo symbol in the tile's text color."""
        return stereo_pixmap(self.palette().color(QPalette.ColorRole.WindowText), 18, self.devicePixelRatioF())

    def apply_theme(self, initial=False):
        self.tls_label.setPixmap(self.pixmaps.blue_lock)
        self.stereo_label.setPixmap(self._stereo_pixmap())
        if initial:
            self.srtp_label.setPixmap(self.pixmaps.orange_lock if self.srtp_label.isEnabled() else self.pixmaps.grey_lock)
        else:
            self.update_rtp_encryption_icon()
        # the latency and packet loss warnings are dark red in the .ui file, too dark on a dark tile
        for label, ui_palette in self._ui_label_palettes.items():
            palette = QPalette(ui_palette)
            if is_dark_theme():
                for color_group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text):
                        palette.setColor(color_group, role, readable_text_color(ui_palette.color(color_group, role)))
                for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text):
                    palette.setColor(QPalette.ColorGroup.Disabled, role, secondary_text_color(QApplication.palette(), QPalette.ColorGroup.Disabled))
            label.setPalette(palette)
        self.update()

    def _get_selected(self):
        return self.__dict__['selected']

    def _set_selected(self, value):
        if self.__dict__.get('selected', None) == value:
            return
        self.__dict__['selected'] = value
        self.update()

    selected = property(_get_selected, _set_selected)
    del _get_selected, _set_selected

    def _get_drop_indicator(self):
        return self.__dict__['drop_indicator']

    def _set_drop_indicator(self, value):
        if self.__dict__.get('drop_indicator', None) == value:
            return
        self.__dict__['drop_indicator'] = value
        self.update()

    drop_indicator = property(_get_drop_indicator, _set_drop_indicator)
    del _get_drop_indicator, _set_drop_indicator

    def _get_position_in_conference(self):
        return self.__dict__['position_in_conference']

    def _set_position_in_conference(self, value):
        if self.__dict__.get('position_in_conference', Null) == value:
            return
        self.__dict__['position_in_conference'] = value
        self.update()

    position_in_conference = property(_get_position_in_conference, _set_position_in_conference)
    del _get_position_in_conference, _set_position_in_conference

    def _SH_MuteButtonHidden(self):
        self.hold_button.type = MiddleSegment

    def _SH_MuteButtonShown(self):
        self.hold_button.type = MiddleSegment

    def _EH_RTPEncryptionLabelClicked(self):
        session = self.session
        stream_info = session.blink_session.info.streams.audio
        if session.audio_stream is not None and not session.audio_stream._done and stream_info.encryption == 'ZRTP':
            rect = QRect(0, 0, 230, 320)
            rect.moveTopRight(self.srtp_label.mapToGlobal(self.srtp_label.rect().bottomRight()))
            rect.translate(0, 3)
            screen_area = QApplication.screenAt(self.srtp_label.pos()).geometry()
            if rect.bottom() > screen_area.bottom():
                rect.moveBottom(self.srtp_label.mapToGlobal(self.srtp_label.rect().topRight()).y() - 3)
            if rect.left() < screen_area.left():
                rect.moveLeft(screen_area.left() + 3)
            session.zrtp_widget.hide()
            session.zrtp_widget.peer_name = stream_info.zrtp_peer_name
            session.zrtp_widget.peer_verified = stream_info.zrtp_verified
            session.zrtp_widget.sas = stream_info.zrtp_sas
            session.zrtp_widget.setGeometry(rect)
            session.zrtp_widget.show()
            session.zrtp_widget.peer_name_value.setFocus(Qt.FocusReason.OtherFocusReason)

    def update_rtp_encryption_icon(self):
        stream = self.session.audio_stream
        stream_info = self.session.blink_session.info.streams.audio
        if self.srtp_label.isEnabled() and stream_info.encryption == 'ZRTP':
            if self.srtp_label.hovered and stream is not None and not stream._done:
                self.srtp_label.setPixmap(self.pixmaps.light_green_lock if stream_info.zrtp_verified else self.pixmaps.light_orange_lock)
            else:
                self.srtp_label.setPixmap(self.pixmaps.green_lock if stream_info.zrtp_verified else self.pixmaps.orange_lock)
        else:
            self.srtp_label.setPixmap(self.pixmaps.grey_lock)

    def eventFilter(self, watched, event):
        event_type = event.type()
        if watched is self.srtp_label:
            if event_type == QEvent.Type.Enter:
                watched.hovered = True
                self.update_rtp_encryption_icon()
            elif event_type == QEvent.Type.Leave:
                watched.hovered = False
                self.update_rtp_encryption_icon()
            elif event_type == QEvent.Type.EnabledChange and not watched.isEnabled():
                watched.setPixmap(self.pixmaps.grey_lock)
            elif event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick) and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier and watched.isEnabled():
                self._EH_RTPEncryptionLabelClicked()
                event.accept()
                return True
        return False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = self.rect()
        colors = audio_tile_colors()

        # draw inner rect and border
        #
        if self.selected:
            painter.setBrush(_tile_background(colors.band_selected, colors.body))
            painter.setPen(QPen(QBrush(colors.border_selected if self.position_in_conference is None else colors.border), 2.0))
        elif self.position_in_conference is not None:
            painter.setBrush(_tile_background(colors.band_conference, colors.body))
            painter.setPen(QPen(QBrush(colors.border), 2.0))
        else:
            painter.setBrush(_tile_background(colors.band_normal, colors.body))
            painter.setPen(QPen(QBrush(colors.border), 2.0))
        painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 3, 3)

        # for conferences extend the left marker over the whole conference
        #
        if self.position_in_conference is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            left_rect = rect.adjusted(0, 0, 10-rect.width(), 0)
            if self.position_in_conference is Top:
                painter.drawRect(left_rect.adjusted(2, 5, 0, 5))
            elif self.position_in_conference is Middle:
                painter.drawRect(left_rect.adjusted(2, -5, 0, 5))
            elif self.position_in_conference is Bottom:
                painter.drawRect(left_rect.adjusted(2, -5, 0, -5))

        # draw outer border
        #
        if self.selected or self.drop_indicator:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.drop_indicator:
                painter.setPen(QPen(QBrush(colors.outer_drop), 2.0))
            elif self.selected:
                painter.setPen(QPen(QBrush(colors.outer_selected), 2.0))

            if self.position_in_conference is Top:
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, 5), 3, 3)
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, 5), 3, 3)
            elif self.position_in_conference is Middle:
                painter.drawRoundedRect(rect.adjusted(2, -5, -2, 5), 3, 3)
                painter.drawRoundedRect(rect.adjusted(1, -5, -1, 5), 3, 3)
            elif self.position_in_conference is Bottom:
                painter.drawRoundedRect(rect.adjusted(2, -5, -2, -2), 3, 3)
                painter.drawRoundedRect(rect.adjusted(1, -5, -1, -1), 3, 3)
            else:
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 3, 3)
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 3, 3)
        elif self.position_in_conference is not None:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QBrush(colors.outer_conference), 2.0))
            if self.position_in_conference is Top:
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, 5), 3, 3)
            elif self.position_in_conference is Middle:
                painter.drawRoundedRect(rect.adjusted(2, -5, -2, 5), 3, 3)
            elif self.position_in_conference is Bottom:
                painter.drawRoundedRect(rect.adjusted(2, -5, -2, -2), 3, 3)
            else:
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 3, 3)

        painter.end()
        super(AudioSessionWidget, self).paintEvent(event)


ui_class, base_class = load_ui_type('audio_session_drag.ui')


class DraggedAudioSessionWidget(base_class, ui_class):
    def __init__(self, session_widget, parent=None):
        super(DraggedAudioSessionWidget, self).__init__(parent)
        with Resources.directory:
            self.setupUi(self)

        self.selected = session_widget.selected
        self.in_conference = session_widget.position_in_conference is not None

        self.address_label.setText(session_widget.address_label.text())
        if self.in_conference:
            self.note_label.setText(translate('sessions', 'Drop outside the conference to detach'))
        else:
            self.note_label.setText(translate('sessions', '<p><b>Drop</b>:&nbsp;Conference&nbsp; <b>Alt+Drop</b>:&nbsp;Transfer</p>'))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colors = audio_tile_colors()
        if self.in_conference:
            painter.setBrush(_tile_background(colors.band_conference, colors.dragged_body))
            painter.setPen(QPen(QBrush(colors.outer_conference), 2.0))
        elif self.selected:
            painter.setBrush(_tile_background(colors.band_selected, colors.dragged_body))
            painter.setPen(QPen(QBrush(colors.outer_selected), 2.0))
        else:
            painter.setBrush(_tile_background(colors.band_normal, colors.dragged_body))
            painter.setPen(QPen(QBrush(colors.dragged_border), 2.0))
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 3, 3)
        painter.end()
        super(DraggedAudioSessionWidget, self).paintEvent(event)


del ui_class, base_class


@implementer(IObserver)
class AudioSessionItem(object):

    @property
    def name(self):
        return self.blink_session.conference_title or self.blink_session.contact.name

    def __init__(self, session):
        assert session.items.audio is None
        self.uri = session.uri
        self.blink_session = session
        self.blink_session.items.audio = self

        self.status_context = None
        self.__saved_status = None  # to store skipped status messages during a context change

        self.widget = Null
        self.status = None
        self.type = 'Audio'
        self.codec_info = ''
        self.stereo = False
        self.tls = False
        self.srtp = False
        self.latency = 0
        self.packet_loss = 0
        self.pending_removal = False
        self.media_connected = session.state == 'connected/*' and 'audio' in session.streams
        if not self.media_connected:
            self.status = Status(translate('sessions', 'Initializing...'))  # never leave the status empty before the call connects
            self.type = self._setup_type()

        self.zrtp_widget = ZRTPWidget()
        self.zrtp_widget.setWindowFlags(Qt.WindowType.Popup)
        self.zrtp_widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.zrtp_widget.nameChanged.connect(self._SH_ZRTPWidgetNameChanged)
        self.zrtp_widget.statusChanged.connect(self._SH_ZRTPWidgetStatusChanged)

        self.__deleted__ = False

        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.blink_session)
        notification_center.add_observer(self, name='MediaStreamWillEnd')

    def __unicode__(self):
        if self.status is not None:
            return translate('sessions', '{0.type} call with {0.name} ({0.status})').format(self)
        elif self.codec_info:
            return translate('sessions', '{0.type} call with {0.name} using {0.codec_info} ({0.duration!s})').format(self)
        else:
            return translate('sessions', '{0.type} call with {0.name}').format(self)

    @property
    def audio_stream(self):
        return self.blink_session.streams.get('audio')

    def _get_active(self):
        return self.blink_session.active

    def _set_active(self, value):
        self.blink_session.active = bool(value)

    active = property(_get_active, _set_active)
    del _get_active, _set_active

    def _get_client_conference(self):
        return self.blink_session.client_conference

    def _set_client_conference(self, value):
        self.blink_session.client_conference = value

    client_conference = property(_get_client_conference, _set_client_conference)
    del _get_client_conference, _set_client_conference

    def _get_latency(self):
        return self.__dict__['latency']

    def _set_latency(self, value):
        if self.__dict__.get('latency', None) == value:
            return
        self.__dict__['latency'] = value
        self.widget.latency_label.value = value

    latency = property(_get_latency, _set_latency)
    del _get_latency, _set_latency

    def _get_packet_loss(self):
        return self.__dict__['packet_loss']

    def _set_packet_loss(self, value):
        if self.__dict__.get('packet_loss', None) == value:
            return
        self.__dict__['packet_loss'] = value
        self.widget.packet_loss_label.value = value

    packet_loss = property(_get_packet_loss, _set_packet_loss)
    del _get_packet_loss, _set_packet_loss

    def _get_status(self):
        return self.__dict__['status']

    def _set_status(self, value):
        old_status = self.__dict__.get('status', Null)
        new_status = value
        if old_status == new_status:
            return
        if old_status is not None and old_status is not Null:
            context = None if new_status is None else new_status.context
            if self.status_context == old_status.context != context:
                self.__saved_status = value       # preserve the status that is skipped because of context mismatch
                return
            elif old_status.context != context and context is not None:
                self.__saved_status = old_status  # preserve the status that was there prior to switching the context
        self.__dict__['status'] = value
        self.widget.status_label.value = value

    status = property(_get_status, _set_status)
    del _get_status, _set_status

    def _get_type(self):
        return self.__dict__['type']

    def _set_type(self, value):
        if self.__dict__.get('type', Null) == value:
            return
        self.__dict__['type'] = value
        self.widget.stream_info_label.session_type = value

    type = property(_get_type, _set_type)
    del _get_type, _set_type

    def _get_codec_info(self):
        return self.__dict__['codec_info']

    def _set_codec_info(self, value):
        if self.__dict__.get('codec_info', None) == value:
            return
        self.__dict__['codec_info'] = value
        self.widget.stream_info_label.codec_info = value

    codec_info = property(_get_codec_info, _set_codec_info)
    del _get_codec_info, _set_codec_info

    def _get_media_connected(self):
        return self.__dict__['media_connected']

    def _set_media_connected(self, value):
        value = bool(value)
        if self.__dict__.get('media_connected', None) == value:
            return
        self.__dict__['media_connected'] = value
        self.widget.duration_label.setVisible(value)

    media_connected = property(_get_media_connected, _set_media_connected)
    del _get_media_connected, _set_media_connected

    def _get_srtp(self):
        return self.__dict__['srtp']

    def _set_srtp(self, value):
        if self.__dict__.get('srtp', None) == value:
            return
        self.__dict__['srtp'] = value
        self.widget.srtp_label.setVisible(bool(value))

    srtp = property(_get_srtp, _set_srtp)
    del _get_srtp, _set_srtp

    def _get_stereo(self):
        return self.__dict__['stereo']

    def _set_stereo(self, value):
        if self.__dict__.get('stereo', None) == value:
            return
        self.__dict__['stereo'] = value
        self.widget.stereo_label.setVisible(bool(value))

    stereo = property(_get_stereo, _set_stereo)
    del _get_stereo, _set_stereo

    def _get_tls(self):
        return self.__dict__['tls']

    def _set_tls(self, value):
        if self.__dict__.get('tls', None) == value:
            return
        self.__dict__['tls'] = value
        self.widget.tls_label.setVisible(bool(value))

    tls = property(_get_tls, _set_tls)
    del _get_tls, _set_tls

    def _get_widget(self):
        return self.__dict__['widget']

    def _set_widget(self, widget):
        old_widget = self.__dict__.get('widget', Null)
        self.__dict__['widget'] = widget
        if old_widget is not Null:
            old_widget.mute_button.clicked.disconnect(self._SH_MuteButtonClicked)
            old_widget.hold_button.clicked.disconnect(self._SH_HoldButtonClicked)
            old_widget.record_button.clicked.disconnect(self._SH_RecordButtonClicked)
            old_widget.info_button.clicked.disconnect(self._SH_InfoButtonClicked)
            old_widget.hangup_button.clicked.disconnect(self._SH_HangupButtonClicked)
            widget.mute_button.setEnabled(old_widget.mute_button.isEnabled())
            widget.mute_button.setChecked(old_widget.mute_button.isChecked())
            widget.hold_button.setEnabled(old_widget.hold_button.isEnabled())
            widget.hold_button.setChecked(old_widget.hold_button.isChecked())
            widget.record_button.setEnabled(old_widget.record_button.isEnabled())
            widget.record_button.setChecked(old_widget.record_button.isChecked())
            widget.hangup_button.setEnabled(old_widget.hangup_button.isEnabled())
        self._update_chat_button()
        widget.mute_button.clicked.connect(self._SH_MuteButtonClicked)
        widget.hold_button.clicked.connect(self._SH_HoldButtonClicked)
        widget.info_button.clicked.connect(self._SH_InfoButtonClicked)
        widget.record_button.clicked.connect(self._SH_RecordButtonClicked)
        widget.hangup_button.clicked.connect(self._SH_HangupButtonClicked)

    widget = property(_get_widget, _set_widget)
    del _get_widget, _set_widget

    @property
    def duration(self):
        return self.blink_session.info.duration

    def end(self):
        if self.audio_stream in self.blink_session.streams.proposed and self.blink_session.state == 'connected/sent_proposal':
            self.blink_session.sip_session.cancel_proposal()
        # review this -Dan
        # elif len(self.blink_session.streams) > 1 and self.blink_session.state == 'connected':
        #    self.blink_session.remove_stream(self.audio_stream)
        elif 'chat' in self.blink_session.streams and self.blink_session.state == 'connected':
            self.blink_session.remove_streams([stream for stream in self.blink_session.streams if stream.type != 'chat'])
        else:
            self.blink_session.end()

    def delete(self):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=self.blink_session)
        notification_center.remove_observer(self, name='MediaStreamWillEnd')
        self.blink_session.items.audio = None
        self.blink_session = None
        self.zrtp_widget = None
        self.widget = Null

    def send_dtmf(self, digit):
        self.blink_session.send_dtmf(digit)

    def _cleanup(self):
        if self.__deleted__:
            return
        self.__deleted__ = True
        self.widget.mute_button.setEnabled(False)
        self.widget.hold_button.setEnabled(False)
        self.widget.record_button.setEnabled(False)
        self.widget.hangup_button.setEnabled(False)

    def _reset_status(self, expected_status):
        if self.status == expected_status:
            self.status = self.__saved_status
        self.__saved_status = None

    def _update_chat_button(self):
        """The Conference chat button of the audio drawer, above the participants: a conference connected with chat."""
        main_window = getattr(QApplication.instance(), 'main_window', None)
        if main_window is not None and hasattr(main_window, '_update_audio_participants'):
            main_window._update_audio_participants()      # its Conference chat window button, above the participants

    def _SH_HangupButtonClicked(self):
        self.end()

    def _SH_HoldButtonClicked(self, checked):
        if checked:
            self.blink_session.hold()
        else:
            self.blink_session.unhold()

    def _SH_InfoButtonClicked(self, checked):
        blink = QApplication.instance()
        blink.main_window.session_list.toggle_session_info(self)

    def _SH_MuteButtonClicked(self, checked):
        if self.audio_stream is not None:
            self.audio_stream.muted = checked

    def _SH_RecordButtonClicked(self, checked):
        if checked:
            self.blink_session.start_recording()
        else:
            self.blink_session.stop_recording()

    def _SH_ZRTPWidgetNameChanged(self):
        stream = self.blink_session.streams.get('audio', Null)
        stream.encryption.zrtp.peer_name = self.zrtp_widget.peer_name

    def _SH_ZRTPWidgetStatusChanged(self):
        stream = self.blink_session.streams.get('audio', Null)
        stream.encryption.zrtp.verified = self.zrtp_widget.peer_verified

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _connected_type(self):
        audio_info = self.blink_session.info.streams.audio
        return translate('sessions', 'HD Audio') if audio_info.sample_rate and audio_info.sample_rate >= 16000 else translate('sessions', 'Audio')

    def _setup_type(self):
        """What the tile says the call is while it is set up: the media asked for."""
        return translate('sessions', 'Audio and video...') if 'video' in self.blink_session.streams else translate('sessions', 'Audio...')

    def _NH_BlinkSessionConnectionProgress(self, notification):
        stage = notification.data.stage
        if not self.media_connected:
            self.type = self._setup_type()      # a redial reuses the tile, maybe with other media
        if stage == 'initializing':
            self.status = Status(translate('sessions', 'Initializing...'))
        elif stage in ('dns_lookup', 'connecting/dns_lookup'):
            self.status = Status(translate('sessions', 'Looking up destination...'))
        elif stage == 'connecting':
            if self.blink_session.direction == 'outgoing' and self.blink_session.routes:
                self.tls = self.blink_session.transport == 'tls'
                uri = self.blink_session.routes[0].uri
                destination = '%s:%s' % (self.blink_session.transport, uri.host.decode())
                self.status = Status(translate('sessions', 'Trying %s') % destination)
            else:
                self.status = Status(translate('sessions', 'Connecting...'))
        elif stage == 'ringing':
            self.status = Status(translate('sessions', 'Ringing...'))
        elif stage == 'early_media':
            self.status = Status(translate('sessions', 'Early media...'))
        elif stage == 'starting':
            self.status = Status(translate('sessions', 'Starting media...'))
        elif self.media_connected:
            self.status = None
        # unknown stage before connecting: keep the previous status so the label is never blank

    def _NH_BlinkSessionInfoUpdated(self, notification):
        if 'media' in notification.data.elements:
            audio_info = self.blink_session.info.streams.audio
            if self.media_connected:
                self.type = self._connected_type()
            self.codec_info = audio_info.codec
            self.stereo = audio_info.stereo
            if audio_info.encryption is not None:
                self.widget.srtp_label.setToolTip(translate('sessions', 'Media is encrypted using %s (%s)') % (audio_info.encryption, audio_info.encryption_cipher))
            else:
                self.widget.srtp_label.setToolTip(translate('sessions', 'Media is not encrypted'))
            self.widget.update_rtp_encryption_icon()
            self.srtp = audio_info.encryption is not None
        if 'statistics' in notification.data.elements:
            self.widget.duration_label.value = self.blink_session.info.duration
            # TODO: compute packet loss and latency statistics -Saul

    def _NH_BlinkSessionDidChangeHoldState(self, notification):
        self.widget.hold_button.setChecked(notification.data.local_hold)
        if self.blink_session.state == 'connected':
            if notification.data.local_hold:
                self.status = Status(translate('sessions', 'On hold'), color='#000090')
            elif notification.data.remote_hold:
                self.status = Status(translate('sessions', 'Hold by remote'), color='#000090')
            else:
                self.status = None

    def _NH_BlinkSessionDidChangeRecordingState(self, notification):
        self.widget.record_button.setChecked(notification.data.recording)

    def _NH_BlinkSessionDidConnect(self, notification):
        session = notification.sender
        self.tls = session.transport == 'tls'
        self._update_chat_button()
        if self.widget is not Null:
            self.widget.address_label.setText(self.name)    # 'Room ...' once the remote turns out to be a focus
        if 'audio' in session.streams:
            self.media_connected = True
            self.type = self._connected_type()
            self.widget.mute_button.setEnabled(True)
            self.widget.hold_button.setEnabled(True)
            self.widget.record_button.setEnabled(True)
            self.widget.hangup_button.setEnabled(True)
            self.status = Status('Connected')
            settings = SIPSimpleSettings()
            if settings.sip.auto_record:
                self.blink_session.start_recording()
            call_later(3, self._reset_status, self.status)  # reset status 3 seconds later if it hasn't changed until then
        else:
            self.status = Status(translate('sessions', 'Audio refused'), color='#900000')
            self._cleanup()

    def _NH_BlinkSessionDidAddStream(self, notification):
        self._update_chat_button()
        if notification.data.stream.type == 'audio':
            self.media_connected = True
            self.type = self._connected_type()
            self.widget.mute_button.setEnabled(True)
            self.widget.hold_button.setEnabled(True)
            self.widget.record_button.setEnabled(True)
            self.widget.hangup_button.setEnabled(True)
            self.status = Status('Connected')
            call_later(3, self._reset_status, self.status)  # reset status 3 seconds later if it hasn't changed until then

    def _NH_BlinkSessionDidNotAddStream(self, notification):
        if notification.data.stream.type == 'audio':
            self.status = Status(translate('sessions', 'Audio refused'), color='#900000')  # where can we get the reason from? (rejected, cancelled, failed, ...) -Dan
            self._cleanup()

    def _NH_BlinkSessionWillRemoveStream(self, notification):
        if notification.data.stream.type == 'audio':
            self.status = Status('Ending...')
            self.widget.mute_button.setEnabled(False)
            self.widget.hold_button.setEnabled(False)
            self.widget.record_button.setEnabled(False)
            self.widget.hangup_button.setEnabled(False)

    def _NH_BlinkSessionDidRemoveStream(self, notification):
        self._update_chat_button()
        if notification.data.stream.type == 'audio':
            self.status = Status('Audio removed') if self.blink_session.streams else Status('Call ended')
            self._cleanup()

    def _NH_BlinkSessionWillEnd(self, notification):
        self.status = Status('Ending...')
        self._update_chat_button()
        self.widget.mute_button.setEnabled(False)
        self.widget.hold_button.setEnabled(False)
        self.widget.record_button.setEnabled(False)
        self.widget.hangup_button.setEnabled(False)

    def _NH_BlinkSessionDidEnd(self, notification):
        if not self.__deleted__:  # may have been removed by BlinkSessionDidRemoveStream less than 5 seconds before the session ended.
            if notification.data.error:
                self.status = Status(notification.data.reason, color='#900000')
            else:
                self.status = Status(notification.data.reason)
            self._cleanup()

    def _NH_BlinkSessionTransferNewOutgoing(self, notification):
        self.status_context = 'transfer'
        self.status = Status(translate('sessions', 'Transfer: Trying'), context='transfer')

    def _NH_BlinkSessionTransferDidEnd(self, notification):
        if self.blink_session.transfer_direction == 'outgoing':
            self.status = Status(translate('sessions', 'Transfer: Succeeded'), context='transfer')

    def _NH_BlinkSessionTransferDidFail(self, notification):
        if self.blink_session.transfer_direction == 'outgoing':
            # TODO: maybe translate? -Tijmen
            reason_map = {403: 'Forbidden', 404: 'Not Found', 408: 'Timeout', 480: 'Unavailable', 486: 'Busy',
                          487: 'Cancelled', 488: 'Not Acceptable', 600: 'Busy', 603: 'Declined'}
            reason = reason_map.get(notification.data.code, translate('sessions', 'Failed'))
            self.status = Status(translate('sessions', "Transfer: {}").format(reason), context='transfer')
            call_later(3, self._reset_status, self.status)
            self.status_context = None

    def _NH_BlinkSessionTransferGotProgress(self, notification):
        if notification.data.code < 200:  # final answers are handled in DidEnd and DiDFail
            self.status = Status(translate('sessions', "Transfer: {}").format(notification.data.reason), context='transfer')

    def _NH_MediaStreamWillEnd(self, notification):
        stream = notification.sender
        if stream.type == 'audio' and stream.blink_session.items.audio is self:
            self.zrtp_widget.hide()


class AudioSessionDelegate(QStyledItemDelegate):
    size_hint = QSize(220, 76)

    def __init__(self, parent=None):
        super(AudioSessionDelegate, self).__init__(parent)

    def createEditor(self, parent, options, index):
        session = index.data(Qt.ItemDataRole.UserRole)
        session.widget = AudioSessionWidget(session, parent)
        session.widget.hold_button.clicked.connect(self._SH_HoldButtonClicked)
        return session.widget

    def updateEditorGeometry(self, editor, option, index):
        # the row of the session showing the info panel is taller: the session widget keeps the top
        rect = QRect(option.rect)
        rect.setHeight(self.size_hint.height())
        editor.setGeometry(rect)

    def paint(self, painter, option, index):
        session = index.data(Qt.ItemDataRole.UserRole)
        size = QSize(option.rect.width(), self.size_hint.height())
        if session.widget.size() != size:
            # For some reason updateEditorGeometry only receives the peak value
            # of the size that the widget ever had, so it will never shrink it.
            session.widget.resize(size)
        session_list = self.parent()
        if session is getattr(session_list, 'info_session', None) or session is getattr(session_list, 'video_session', None):
            session_list.place_info_panel()

    def sizeHint(self, option, index):
        # under the tile: the call's video (when docked from the video window), then its info
        session_list = self.parent()
        session = index.data(Qt.ItemDataRole.UserRole)
        extra = 0
        if session is not None and session is getattr(session_list, 'video_session', None):
            extra += session_list.video_panel_height
        if session is not None and session is getattr(session_list, 'info_session', None):
            extra += session_list.info_panel_height
        if extra:
            return QSize(self.size_hint.width(), self.size_hint.height() + extra)
        return self.size_hint

    def _SH_HoldButtonClicked(self, checked):
        session_widget = self.sender().parent()
        session = session_widget.session
        if session.client_conference is None and not session.active and not checked:
            session_list = self.parent()
            model = session_list.model()
            selection_model = session_list.selectionModel()
            selection_model.select(model.index(model.sessions.index(session)), selection_model.SelectionFlag.ClearAndSelect)


@implementer(IObserver)
class AudioSessionModel(QAbstractListModel):

    sessionAboutToBeAdded = pyqtSignal(AudioSessionItem)
    sessionAboutToBeRemoved = pyqtSignal(AudioSessionItem)
    sessionAdded = pyqtSignal(AudioSessionItem)
    sessionRemoved = pyqtSignal(AudioSessionItem)
    structureChanged = pyqtSignal()

    # The MIME types we accept in drop operations, in the order they should be handled
    accepted_mime_types = ['application/x-blink-session-list', 'application/x-blink-contact-list', 'application/x-blink-contact-uri-list']

    def __init__(self, parent=None):
        super(AudioSessionModel, self).__init__(parent)
        self.sessions = []
        self.session_list = parent.session_list

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkSessionNewIncoming')
        notification_center.add_observer(self, name='BlinkSessionWillReinitialize')
        notification_center.add_observer(self, name='BlinkSessionDidReinitializeForIncoming')
        notification_center.add_observer(self, name='BlinkSessionWillConnect')
        notification_center.add_observer(self, name='BlinkSessionDidConnect')
        notification_center.add_observer(self, name='BlinkSessionWillAddStream')
        notification_center.add_observer(self, name='BlinkSessionDidNotAddStream')
        notification_center.add_observer(self, name='BlinkSessionDidRemoveStream')
        notification_center.add_observer(self, name='BlinkSessionDidEnd')
        notification_center.add_observer(self, name='BlinkSessionDidChangeClientConference')

    @property
    def active_sessions(self):
        return [session for session in self.sessions if not session.pending_removal]

    def flags(self, index):
        if index.isValid():
            return QAbstractListModel.flags(self, index) | Qt.ItemFlag.ItemIsDropEnabled | Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsEditable
        else:
            return QAbstractListModel.flags(self, index)

    def rowCount(self, parent=QModelIndex()):
        return len(self.sessions)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.sessions[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        elif role == Qt.ItemDataRole.DisplayRole:
            return str(item)
        return None

    def supportedDropActions(self):
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction | Qt.DropAction.LinkAction

    def mimeTypes(self):
        return ['application/x-blink-session-list']

    def mimeData(self, indexes):
        mime_data = QMimeData()
        sessions = [self.sessions[index.row()] for index in indexes if index.isValid()]
        if sessions:
            # TODO: pass a session id which can then be fetched from the SessionManager -Saul
            mime_data.setData('application/x-blink-session-list', QByteArray())
        return mime_data

    def dropMimeData(self, mime_data, action, row, column, parent_index):
        # this is here just to keep the default Qt DnD API happy
        # the custom handler is in handleDroppedData
        return False

    def handleDroppedData(self, mime_data, action, index):
        if action == Qt.DropAction.IgnoreAction:
            return True

        for mime_type in self.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                name = mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', '')
                handler = getattr(self, '_DH_%s' % name)
                return handler(mime_data, action, index)
        else:
            return False

    def _DH_ApplicationXBlinkSessionList(self, mime_data, action, index):
        session_list = self.session_list
        selection_model = session_list.selectionModel()
        source = session_list.dragged_session
        target = self.sessions[index.row()] if index.isValid() else None

        if action == Qt.DropAction.LinkAction:  # call transfer
            source.blink_session.transfer(target.blink_session.contact_uri, replaced_session=target.blink_session)
        elif source.client_conference is None:  # the dragged session is not in a conference yet
            if target.client_conference is not None:
                source_row = self.sessions.index(source)
                target_row = self.sessions.index(target.client_conference.sessions[-1].items.audio) + 1
                if self.beginMoveRows(QModelIndex(), source_row, source_row, QModelIndex(), target_row):
                    insert_point = target_row if source_row >= target_row else target_row-1
                    self.sessions.remove(source)
                    self.sessions.insert(insert_point, source)
                    self.endMoveRows()
                source.client_conference = target.client_conference
                session_list.scrollTo(self.index(self.sessions.index(source)), session_list.ScrollHint.EnsureVisible)  # is this even needed? -Dan
            else:
                target_row = self.sessions.index(target)
                if self.beginMoveRows(QModelIndex(), target_row, target_row, QModelIndex(), 0):
                    self.sessions.remove(target)
                    self.sessions.insert(0, target)
                    self.endMoveRows()
                source_row = self.sessions.index(source)
                if self.beginMoveRows(QModelIndex(), source_row, source_row, QModelIndex(), 1):
                    self.sessions.remove(source)
                    self.sessions.insert(1, source)
                    self.endMoveRows()
                conference = ClientConference()
                target.client_conference = conference  # must add them to the conference in the same order they are in the list (target is first, source is last)
                source.client_conference = conference
                session_list.scrollToTop()
            for session in source.client_conference.sessions:
                session.items.audio.widget.selected = source.widget.selected or target.widget.selected
                session.active = source.active or target.active
            if source.active:
                source.client_conference.unhold()
            self.structureChanged.emit()
        else:  # the dragged session is in a conference
            dragged = source
            sibling = next(session.items.audio for session in dragged.client_conference.sessions if session.items.audio is not dragged)
            if selection_model.isSelected(self.index(self.sessions.index(dragged))):
                selection_model.select(self.index(self.sessions.index(sibling)), selection_model.SelectionFlag.ClearAndSelect)
            if len(dragged.client_conference.sessions) == 2:
                dragged.client_conference = None
                sibling.client_conference = None
                # # maybe only move past the last conference to minimize movement. see how this feels during usage. (or sort them alphabetically with conferences at the top) -Dan
                # for position, session in enumerate(self.sessions):
                #    if session not in (dragged, sibling) and session.client_conference is None:
                #        move_point = position
                #        break
                # else:
                #    move_point = len(self.sessions)
                move_point = len(self.sessions)
                dragged_row = self.sessions.index(dragged)
                if self.beginMoveRows(QModelIndex(), dragged_row, dragged_row, QModelIndex(), move_point):
                    self.sessions.remove(dragged)
                    self.sessions.insert(move_point-1, dragged)
                    self.endMoveRows()
                move_point -= 1
                sibling_row = self.sessions.index(sibling)
                if self.beginMoveRows(QModelIndex(), sibling_row, sibling_row, QModelIndex(), move_point):
                    self.sessions.remove(sibling)
                    self.sessions.insert(move_point-1, sibling)
                    self.endMoveRows()
                session_list.scrollToBottom()
            else:
                dragged.client_conference = None
                move_point = len(self.sessions)
                dragged_row = self.sessions.index(dragged)
                if self.beginMoveRows(QModelIndex(), dragged_row, dragged_row, QModelIndex(), move_point):
                    self.sessions.remove(dragged)
                    self.sessions.append(dragged)
                    self.endMoveRows()
                session_list.scrollTo(self.index(self.sessions.index(sibling)), session_list.PositionAtCenter)
            dragged.widget.selected = False
            dragged.active = False
            self.structureChanged.emit()
        return True

    def _DH_ApplicationXBlinkContactList(self, mime_data, action, index):
        if not index.isValid():
            return
        try:
            contacts = pickle.loads(str(mime_data.data('application/x-blink-contact-list')))
        except Exception:
            return False
        session = self.sessions[index.row()]
        session_manager = SessionManager()
        for contact in contacts:
            session_manager.create_session(contact, contact.uri, [StreamDescription('audio')], sibling=session.blink_session)
        return True

    def _DH_ApplicationXBlinkContactUriList(self, mime_data, action, index):
        if not index.isValid():
            return
        try:
            contact, contact_uris = pickle.loads(str(mime_data.data('application/x-blink-contact-uri-list')))
        except Exception:
            return False
        session = self.sessions[index.row()]
        session_manager = SessionManager()
        for contact_uri in contact_uris:
            session_manager.create_session(contact, contact_uri.uri, [StreamDescription('audio')], sibling=session.blink_session)
        return True

    def _add_session(self, session):
        position = len(self.sessions)
        self.beginInsertRows(QModelIndex(), position, position)
        self.sessions.append(session)
        self.endInsertRows()
        self.session_list.openPersistentEditor(self.index(position))

    def _remove_session(self, session):
        position = self.sessions.index(session)
        self.beginRemoveRows(QModelIndex(), position, position)
        del self.sessions[position]
        self.endRemoveRows()

    def addSession(self, session):
        if session in self.sessions:
            return
        self.sessionAboutToBeAdded.emit(session)
        self._add_session(session)
        # not the right place to do this. the list should do it (else the model needs a back-reference to the list), however in addSessionAndConference we can't avoid doing it -Dan
        selection_model = self.session_list.selectionModel()
        selection_model.select(self.index(self.rowCount()-1), selection_model.SelectionFlag.ClearAndSelect)
        self.sessionAdded.emit(session)
        self.structureChanged.emit()

    def addSessionAndConference(self, session, sibling):
        if session in self.sessions:
            return
        if sibling not in self.sessions:
            raise ValueError('sibling %r not in sessions list' % sibling)
        self.sessionAboutToBeAdded.emit(session)
        session_list = self.session_list
        if sibling.client_conference is not None:
            position = self.sessions.index(sibling.client_conference.sessions[-1].items.audio) + 1
            self.beginInsertRows(QModelIndex(), position, position)
            self.sessions.insert(position, session)
            self.endInsertRows()
            session_list.openPersistentEditor(self.index(position))
            session.client_conference = sibling.client_conference
            session_list.scrollTo(self.index(position), session_list.EnsureVisible)  # or PositionAtBottom (is this even needed? -Dan)
        else:
            sibling_row = self.sessions.index(sibling)
            if self.beginMoveRows(QModelIndex(), sibling_row, sibling_row, QModelIndex(), 0):
                self.sessions.remove(sibling)
                self.sessions.insert(0, sibling)
                self.endMoveRows()
            self.beginInsertRows(QModelIndex(), 1, 1)
            self.sessions.insert(1, session)
            self.endInsertRows()
            session_list.openPersistentEditor(self.index(1))
            conference = ClientConference()
            sibling.client_conference = conference  # must add them to the conference in the same order they are in the list (sibling first, new session last)
            session.client_conference = conference
            if sibling.active:
                conference.unhold()
            session_list.scrollToTop()
        session.widget.selected = sibling.widget.selected
        session.active = sibling.active
        self.sessionAdded.emit(session)
        self.structureChanged.emit()

    def removeSession(self, session):
        if session not in self.sessions:
            return
        self.sessionAboutToBeRemoved.emit(session)
        session_list = self.session_list
        selection_mode = session_list.selectionMode()
        session_list.setSelectionMode(session_list.SelectionMode.NoSelection)
        if session.client_conference is not None:
            sibling = next(s.items.audio for s in session.client_conference.sessions if s.items.audio is not session)
            session_index = self.index(self.sessions.index(session))
            sibling_index = self.index(self.sessions.index(sibling))
            selection_model = session_list.selectionModel()
            if selection_model.isSelected(session_index):
                selection_model.select(sibling_index, selection_model.SelectionFlag.ClearAndSelect)
        self._remove_session(session)
        session_list.setSelectionMode(selection_mode)
        if session.client_conference is not None:
            if len(session.client_conference.sessions) == 2:
                first, last = session.client_conference.sessions
                first.client_conference = None
                last.client_conference = None
            else:
                session.client_conference = None

        session.delete()

        self.sessionRemoved.emit(session)
        self.structureChanged.emit()

    def conferenceSessions(self, sessions):
        session_list = self.session_list
        selected = any(session.widget.selected for session in sessions)
        active = any(session.active for session in sessions)
        conference = ClientConference()
        for position, session in enumerate(sessions):
            session_row = self.sessions.index(session)
            if self.beginMoveRows(QModelIndex(), session_row, session_row, QModelIndex(), position):
                self.sessions.remove(session)
                self.sessions.insert(position, session)
                self.endMoveRows()
            session.client_conference = conference
            session.widget.selected = selected
            session.active = active
        if active:
            conference.unhold()
        session_list.scrollToTop()
        self.structureChanged.emit()

    def breakConference(self, conference):  # replace this by an endConference (or terminate/hangupConference) functionality -Dan
        sessions = [blink_session.items.audio for blink_session in conference.sessions]
        session_list = self.session_list
        selection_model = session_list.selectionModel()
        selection = selection_model.selection()
        selected_session = selection[0].topLeft().data(Qt.ItemDataRole.UserRole) if selection else None
        move_point = len(self.sessions)
        for index, session in enumerate(reversed(sessions)):
            session_row = self.sessions.index(session)
            if self.beginMoveRows(QModelIndex(), session_row, session_row, QModelIndex(), move_point-index):
                self.sessions.remove(session)
                self.sessions.insert(move_point-index-1, session)
                self.endMoveRows()
            session.client_conference = None
            session.widget.selected = session is selected_session
            session.active = session is selected_session
        session_list.scrollToBottom()
        self.structureChanged.emit()

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkSessionNewIncoming(self, notification):
        session = notification.sender
        if 'audio' in session.streams:
            session_item = AudioSessionItem(session)
            self.addSession(session_item)

    def _NH_BlinkSessionDidReinitializeForIncoming(self, notification):
        session = notification.sender
        if 'audio' in session.streams:
            session_item = AudioSessionItem(session)
            self.addSession(session_item)

    def _NH_BlinkSessionWillConnect(self, notification):
        session = notification.sender
        if 'audio' in session.streams:
            session_item = AudioSessionItem(session)
            if notification.data.sibling is not None:
                self.addSessionAndConference(session_item, notification.data.sibling.items.audio)
            else:
                self.addSession(session_item)

    def _NH_BlinkSessionDidConnect(self, notification):
        session = notification.sender
        session_item = session.items.audio
        if session_item is not None and 'audio' not in session.streams:
            session_item.pending_removal = True
            call_later(5, self.removeSession, session_item)
            self.structureChanged.emit()

    def _NH_BlinkSessionWillAddStream(self, notification):
        if notification.data.stream.type == 'audio':
            if notification.sender.items.audio is not None:
                self.removeSession(notification.sender.items.audio)
            session_item = AudioSessionItem(notification.sender)
            self.addSession(session_item)

    def _NH_BlinkSessionDidNotAddStream(self, notification):
        if notification.data.stream.type == 'audio' and notification.sender.items.audio:
            session_item = notification.sender.items.audio
            session_item.pending_removal = True
            call_later(5, self.removeSession, session_item)
            self.structureChanged.emit()

    def _NH_BlinkSessionDidRemoveStream(self, notification):
        if notification.data.stream.type == 'audio' and notification.sender.items.audio:
            session_item = notification.sender.items.audio
            session_item.pending_removal = True
            call_later(5, self.removeSession, session_item)
            self.structureChanged.emit()

    def _NH_BlinkSessionDidEnd(self, notification):
        session_item = notification.sender.items.audio
        if session_item is not None and not session_item.pending_removal:
            session_item.pending_removal = True
            call_later(5, self.removeSession, session_item)
            self.structureChanged.emit()

    def _NH_BlinkSessionWillReinitialize(self, notification):
        session_item = notification.sender.items.audio
        if session_item is not None:
            self.removeSession(session_item)

    def _NH_BlinkSessionDidChangeClientConference(self, notification):  # would this better be handled by the audio session item itself? (apparently not) -Dan
        session = notification.sender.items.audio

        if not notification.data.new_conference:
            session.widget.position_in_conference = None
            session.widget.mute_button.hide()
        if session.widget.mute_button.isChecked():
            session.widget.mute_button.click()

        for conference in (conference for conference in (notification.data.old_conference, notification.data.new_conference) if conference):
            session_count = len(conference.sessions)
            if session_count == 1:
                blink_session = conference.sessions[0]
                session = blink_session.items.audio
                session.widget.position_in_conference = None
                session.widget.mute_button.hide()
            elif session_count > 1:
                for blink_session in conference.sessions:
                    session = blink_session.items.audio
                    session.widget.position_in_conference = Top if blink_session is conference.sessions[0] else Bottom if blink_session is conference.sessions[-1] else Middle
                    session.widget.mute_button.show()


@implementer(IObserver)
class AudioSessionListView(QListView):

    def __init__(self, parent=None):
        super(AudioSessionListView, self).__init__(parent)
        self.setItemDelegate(AudioSessionDelegate(self))
        self.setDropIndicatorShown(False)
        self.context_menu = QMenu(self)
        self.actions = ContextMenuActions()
        self.actions.send_messages = QAction(translate('audio_session', "Send Messages"), self, triggered=self._AH_SendSMS)
        self.actions.send_files = QAction(translate('audio_session', "Send File(s)..."), self, triggered=self._AH_SendFiles)
        self.actions.add_audio = QAction(translate('audio_session', "Add audio"), self, triggered=self._AH_AddAudio)
        self.actions.remove_audio = QAction(translate('audio_session', "Remove audio"), self, triggered=self._AH_RemoveAudio)
        self.actions.add_video = QAction(translate('audio_session', "Add video"), self, triggered=self._AH_AddVideo)
        self.actions.show_video = QAction(translate('audio_session', "Show video"), self, triggered=self._AH_ShowVideo)
        self.actions.remove_video = QAction(translate('audio_session', "Remove video"), self, triggered=self._AH_RemoveVideo)
        self.actions.share_my_screen = QAction(translate('audio_session', "Share my screen"), self, triggered=self._AH_ShareMyScreen)
        self.actions.request_screen = QAction(translate('audio_session', "Request screen"), self, triggered=self._AH_RequestScreen)
        self.actions.end_screen_sharing = QAction(translate('audio_session', "End screen sharing"), self, triggered=self._AH_EndScreenSharing)
        self.actions.add_chat = QAction(translate('audio_session', "Add MSRP chat"), self, triggered=self._AH_AddChat)
        self.actions.remove_chat = QAction(translate('audio_session', "Remove MSRP chat"), self, triggered=self._AH_RemoveChat)
        self.actions.session_info = QAction(translate('audio_session', "Show session info"), self, triggered=self._AH_ShowSessionInfo)
        self.info_panel = None    # created on first use, then moved under the session it shows
        self.info_session = None  # the AudioSessionItem whose info is shown (only one at a time)
        self.video_panel = None   # the video of a call whose video window is hidden for the message pane
        self.video_session = None # the AudioSessionItem it belongs to (only one at a time)
        self._video_undock = None
        self._video_panel_width = None
        self._menu_item = None    # the session the context menu was built for
        self.dragged_session = None
        self.ignore_selection_changes = False
        self._pressed_position = None
        self._pressed_index = None
        self._hangup_shortcuts = []
        self._hangup_shortcuts.append(QShortcut('Ctrl+Esc', self, member=self._SH_HangupShortcutActivated, context=Qt.ShortcutContext.ApplicationShortcut))
        self._hangup_shortcuts.append(QShortcut('Ctrl+Delete', self, member=self._SH_HangupShortcutActivated, context=Qt.ShortcutContext.ApplicationShortcut))
        self._hangup_shortcuts.append(QShortcut('Ctrl+Backspace', self, member=self._SH_HangupShortcutActivated, context=Qt.ShortcutContext.ApplicationShortcut))
        self._hold_shortcut = QShortcut('Ctrl+Space', self, member=self._SH_HoldShortcutActivated, context=Qt.ShortcutContext.ApplicationShortcut)
        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkActiveSessionDidChange')

    def _update_control_menu(self, item):
        menu = self.context_menu
        menu.hide()
        self._menu_item = item
        blink_session = item.blink_session
        state = blink_session.state
        if state == 'connected':
            stream_types = blink_session.streams.types
            if 'audio' not in stream_types:
                menu.addAction(self.actions.add_audio)
            if stream_types != {'audio'} and not stream_types.intersection({'screen-sharing', 'video'}):
                menu.addAction(self.actions.remove_audio)
            if 'video' not in stream_types:
                menu.addAction(self.actions.add_video)
            else:
                if QApplication.instance().video_window_manager.window_for(blink_session) is not None:
                    menu.addAction(self.actions.show_video)
                if stream_types != {'video'}:
                    menu.addAction(self.actions.remove_video)
            if 'chat' not in stream_types:
                menu.addAction(self.actions.send_messages)
                menu.addAction(self.actions.add_chat)
            elif stream_types != {'chat'}:
                menu.addAction(self.actions.remove_chat)
            if 'screen-sharing' not in stream_types:
                if vnc_screen_sharing_offered():
                    menu.addAction(self.actions.request_screen)
                    menu.addAction(self.actions.share_my_screen)
                self.actions.request_screen.setEnabled(can_view_screens())
                self.actions.share_my_screen.setEnabled(can_share_my_screen())
            elif stream_types != {'screen-sharing'}:
                menu.addAction(self.actions.end_screen_sharing)
            menu.addAction(self.actions.send_files)
            menu.addSeparator()
        if item is self.info_session:
            self.actions.session_info.setText(translate('audio_session', "Hide session info"))
        else:
            self.actions.session_info.setText(translate('audio_session', "Show session info"))
        menu.addAction(self.actions.session_info)

    # session info panel
    #
    @property
    def info_panel_height(self):
        return self.info_panel.sizeHint().height() if self.info_panel is not None else 0

    def toggle_session_info(self, session):
        if session is self.info_session:
            self.hide_session_info()
        else:
            self.show_session_info(session)

    def show_session_info(self, session):
        model = self.model()
        if session not in model.sessions:
            return
        if self.info_panel is None:
            self.info_panel = SessionInfoPanel(self.viewport())
            self.info_panel.hide()
        previous = self.info_session
        if previous is session:
            return
        self.info_session = session
        self.info_panel.blink_session = session.blink_session
        delegate = self.itemDelegate()
        if previous is not None and previous in model.sessions:
            delegate.sizeHintChanged.emit(model.index(model.sessions.index(previous)))
        index = model.index(model.sessions.index(session))
        delegate.sizeHintChanged.emit(index)
        self.info_panel.show()
        self.info_panel.raise_()
        self.place_info_panel()
        QTimer.singleShot(0, lambda: self._ensure_info_visible(session))

    def hide_session_info(self):
        session = self.info_session
        if session is None:
            return
        self.info_session = None
        self.info_panel.close_panel()
        model = self.model()
        if session in model.sessions:
            self.itemDelegate().sizeHintChanged.emit(model.index(model.sessions.index(session)))

    # docked video
    #
    @property
    def video_panel_height(self):
        if self.video_panel is None:
            return 0
        return self.video_panel.height_for_width(self.viewport().width())

    def show_video(self, session, remote, local, undock, preview=False):
        """Show a call's video under its tile (the video window is hidden); undock is called to
        give it back to the window. Another call's docked video goes back to its window first."""
        model = self.model()
        if session is None or session not in model.sessions:
            return
        previous = self.video_session
        if previous is not None and previous is not session and self._video_undock is not None:
            self._video_undock()
        if self.video_panel is None:
            from blink.videowindow import DockedVideoPanel
            self.video_panel = DockedVideoPanel(self.viewport())
            self.video_panel.undockRequested.connect(self._SH_VideoUndockRequested)
            self.video_panel.video_view.firstFrame.connect(self._SH_VideoPanelFirstFrame)
            self.video_panel.hide()
        self.video_session = session
        self._video_undock = undock
        if preview:
            self.video_panel.show_preview(local)     # the call is being set up: just our camera
        else:
            self.video_panel.set_producers(remote, local)
        self.itemDelegate().sizeHintChanged.emit(model.index(model.sessions.index(session)))
        self.video_panel.show()
        self.video_panel.raise_()
        if self.info_panel is not None:
            self.info_panel.raise_()
        self.place_info_panel()
        QTimer.singleShot(0, lambda: self._ensure_video_visible(session))

    def hide_video(self, session=None):
        if self.video_session is None or (session is not None and session is not self.video_session):
            return
        session = self.video_session
        self.video_session = None
        self._video_undock = None
        self.video_panel.release()
        self.video_panel.hide()
        model = self.model()
        if session in model.sessions:
            self.itemDelegate().sizeHintChanged.emit(model.index(model.sessions.index(session)))

    def release_remote_video(self):
        """Let go of the remote picture (it takes one renderer only) so the video window can take it."""
        if self.video_panel is not None:
            self.video_panel.release_remote()

    def video_camera_changed(self, producer):
        if self.video_panel is not None and self.video_session is not None:
            self.video_panel.set_camera(producer)

    def _SH_VideoPanelFirstFrame(self, width, height):
        # the picture's real shape is known now: the row takes its height
        model = self.model()
        if self.video_session is not None and self.video_session in model.sessions:
            self.itemDelegate().sizeHintChanged.emit(model.index(model.sessions.index(self.video_session)))

    def _SH_VideoUndockRequested(self):
        if self._video_undock is not None:
            self._video_undock()

    def _ensure_video_visible(self, session):
        if session is not self.video_session:
            return
        model = self.model()
        self.scrollTo(model.index(model.sessions.index(session)), self.ScrollHint.EnsureVisible)
        self.place_info_panel()

    def resizeEvent(self, event):
        super(AudioSessionListView, self).resizeEvent(event)
        # the docked video keeps the picture's shape: a new width is a new row height
        if self.video_session is not None and self.viewport().width() != self._video_panel_width:
            self._video_panel_width = self.viewport().width()
            model = self.model()
            if self.video_session in model.sessions:
                self.itemDelegate().sizeHintChanged.emit(model.index(model.sessions.index(self.video_session)))

    def place_info_panel(self):
        """Put the docked video and the info panel under their tiles: tile, video, info."""
        model = self.model()
        tile = AudioSessionDelegate.size_hint.height()
        video_height = 0
        if self.video_panel is not None and self.video_session is not None and self.video_session in model.sessions:
            rect = self.visualRect(model.index(model.sessions.index(self.video_session)))
            if rect.isValid():
                video_height = self.video_panel_height
                geometry = QRect(rect.left(), rect.top() + tile, rect.width(), video_height)
                if self.video_panel.geometry() != geometry:
                    self.video_panel.setGeometry(geometry)
        panel = self.info_panel
        session = self.info_session
        if panel is None or session is None:
            return
        try:
            row = model.sessions.index(session)
        except ValueError:
            return
        rect = self.visualRect(model.index(row))
        if not rect.isValid():
            return
        top = rect.top() + tile + (video_height if session is self.video_session else 0)
        geometry = QRect(rect.left(), top, rect.width(), max(rect.bottom() - top + 1, 0))
        if panel.geometry() != geometry:
            panel.setGeometry(geometry)

    def _ensure_info_visible(self, session):
        if session is not self.info_session:
            return
        model = self.model()
        self.scrollTo(model.index(model.sessions.index(session)), self.ScrollHint.EnsureVisible)
        self.place_info_panel()

    def _SH_ModelSessionAboutToBeRemoved(self, session):
        if session is self.info_session:
            self.hide_session_info()
        if session is self.video_session:
            self.hide_video()
        if session is self._menu_item:
            self._menu_item = None

    def setModel(self, model):
        old_model = self.model()
        if isinstance(old_model, AudioSessionModel):
            old_model.sessionAboutToBeRemoved.disconnect(self._SH_ModelSessionAboutToBeRemoved)
        super(AudioSessionListView, self).setModel(model)
        if isinstance(model, AudioSessionModel):
            model.sessionAboutToBeRemoved.connect(self._SH_ModelSessionAboutToBeRemoved)

    def updateGeometries(self):
        super(AudioSessionListView, self).updateGeometries()
        self.place_info_panel()

    def scrollContentsBy(self, dx, dy):
        super(AudioSessionListView, self).scrollContentsBy(dx, dy)
        self.place_info_panel()

    def contextMenuEvent(self, event):
        menu = self.context_menu
        index = self.indexAt(event.pos())
        if index.isValid():
            item = index.data(Qt.ItemDataRole.UserRole)
            blink_session = item.blink_session
            state = blink_session.state
            if state == 'connected/received_proposal':
                return
            menu.clear()
            self._update_control_menu(item)
        menu.exec(self.mapToGlobal(event.pos()))

    def hideEvent(self, event):
        self.context_menu.hide()

    def keyPressEvent(self, event):
        char = event.text().upper()
        if char and char in string.digits + string.ascii_uppercase + '#*':
            digit_map  = {'2': 'ABC', '3': 'DEF', '4': 'GHI', '5': 'JKL', '6': 'MNO', '7': 'PQRS', '8': 'TUV', '9': 'WXYZ'}
            letter_map = {letter: digit for digit, letter_group in digit_map.items() for letter in letter_group}
            for session in (s for s in self.model().sessions if s.active):
                session.send_dtmf(letter_map.get(char, char))
        elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            selection_model = self.selectionModel()
            current_index = selection_model.currentIndex()
            if current_index.isValid():
                step = 1 if event.key() == Qt.Key.Key_Down else -1
                conference = current_index.data(Qt.ItemDataRole.UserRole).client_conference
                new_index = current_index.sibling(current_index.row()+step, current_index.column())
                while conference is not None and new_index.isValid() and new_index.data(Qt.ItemDataRole.UserRole).client_conference is conference:
                    new_index = new_index.sibling(new_index.row()+step, new_index.column())
                if new_index.isValid():
                    selection_model.select(new_index, selection_model.SelectionFlag.ClearAndSelect)
        else:
            super(AudioSessionListView, self).keyPressEvent(event)

    def mousePressEvent(self, event):
        self._pressed_position = event.pos()
        self._pressed_index = self.indexAt(self._pressed_position)
        super(AudioSessionListView, self).mousePressEvent(event)
        selection_model = self.selectionModel()
        selected_indexes = selection_model.selectedIndexes()
        if selected_indexes:
            selection_model.setCurrentIndex(selected_indexes[0], selection_model.SelectionFlag.Select)
        else:
            selection_model.setCurrentIndex(self.model().index(-1), selection_model.SelectionFlag.Select)

    def mouseReleaseEvent(self, event):
        self._pressed_position = None
        self._pressed_index = None
        super(AudioSessionListView, self).mouseReleaseEvent(event)

    def selectionCommand(self, index, event=None):
        selection_model = self.selectionModel()
        if self.selectionMode() == self.SelectionMode.NoSelection:
            return selection_model.SelectionFlag.NoUpdate
        elif not index.isValid() or event is None:
            return selection_model.SelectionFlag.NoUpdate
        elif event.type() == QEvent.Type.MouseButtonPress and not selection_model.selection():
            return selection_model.SelectionFlag.ClearAndSelect
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove):
            return selection_model.SelectionFlag.NoUpdate
        elif event.type() == QEvent.Type.MouseButtonRelease:
            return selection_model.SelectionFlag.ClearAndSelect
        else:
            return super(AudioSessionListView, self).selectionCommand(index, event)

    def selectionChanged(self, selected, deselected):
        super(AudioSessionListView, self).selectionChanged(selected, deselected)
        selected_indexes = selected.indexes()
        deselected_indexes = deselected.indexes()
        for session in (index.data(Qt.ItemDataRole.UserRole) for index in deselected_indexes):
            if session.client_conference is not None:
                for sibling in session.client_conference.sessions:
                    sibling.items.audio.widget.selected = False
            else:
                session.widget.selected = False
        for session in (index.data(Qt.ItemDataRole.UserRole) for index in selected_indexes):
            if session.client_conference is not None:
                for sibling in session.client_conference.sessions:
                    sibling.items.audio.widget.selected = True
            else:
                session.widget.selected = True
        if selected_indexes:
            self.setCurrentIndex(selected_indexes[0])
        else:
            self.setCurrentIndex(self.model().index(-1))
        self.context_menu.hide()
        # print "-- audio selection changed %s -> %s (ignore=%s)" % ([x.row() for x in deselected.indexes()], [x.row() for x in selected.indexes()], self.ignore_selection_changes)
        if self.ignore_selection_changes:
            return
        notification_center = NotificationCenter()
        selected_blink_session = selected[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if selected else None
        deselected_blink_session = deselected[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if deselected else None
        notification_data = NotificationData(selected_session=selected_blink_session, deselected_session=deselected_blink_session)
        notification_center.post_notification('BlinkSessionListSelectionChanged', sender=self, data=notification_data)
        if selected_blink_session is not None:
            self._update_control_menu(selected[0].topLeft().data(Qt.ItemDataRole.UserRole))

    def startDrag(self, supported_actions):
        if self._pressed_index is not None and self._pressed_index.isValid():
            self.dragged_session = self._pressed_index.data(Qt.ItemDataRole.UserRole)
            rect = self.visualRect(self._pressed_index)
            rect.setHeight(AudioSessionDelegate.size_hint.height())  # leave out the info panel
            rect.adjust(1, 1, -1, -1)
            pixmap = QPixmap(rect.size())
            pixmap.fill(Qt.GlobalColor.transparent)
            widget = DraggedAudioSessionWidget(self.dragged_session.widget, None)
            widget.setFixedSize(rect.size())
            widget.render(pixmap)
            drag = QDrag(self)
            drag.setPixmap(pixmap)
            drag.setMimeData(self.model().mimeData([self._pressed_index]))
            drag.setHotSpot(self._pressed_position - rect.topLeft())
            drag.exec(supported_actions, Qt.DropAction.CopyAction)
            self.dragged_session = None
            self._pressed_position = None
            self._pressed_index = None

    def dragEnterEvent(self, event):
        event_source = event.source()
        accepted_mime_types = set(self.model().accepted_mime_types)
        provided_mime_types = set(event.mimeData().formats())
        acceptable_mime_types = accepted_mime_types & provided_mime_types
        if not acceptable_mime_types:
            event.ignore()
        elif event_source is not self and 'application/x-blink-session-list' in provided_mime_types:
            event.ignore()  # we don't handle drops for blink sessions from other sources
        else:
            event.accept()

    def dragLeaveEvent(self, event):
        super(AudioSessionListView, self).dragLeaveEvent(event)
        for session in self.model().sessions:
            session.widget.drop_indicator = False

    def dragMoveEvent(self, event):
        super(AudioSessionListView, self).dragMoveEvent(event)

        model = self.model()
        mime_data = event.mimeData()

        for session in model.sessions:
            session.widget.drop_indicator = False

        for mime_type in model.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                index = self.indexAt(event.position().toPoint())
                rect = self.visualRect(index)
                session = index.data(Qt.ItemDataRole.UserRole)
                name = mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', '')
                handler = getattr(self, '_DH_%s' % name)
                handler(event, index, rect, session)
                break
        else:
            event.ignore()

    def dropEvent(self, event):
        model = self.model()
        if event.source() is self:
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                event.setDropAction(Qt.DropAction.LinkAction)
            else:
                event.setDropAction(Qt.DropAction.MoveAction)
        for session in self.model().sessions:
            session.widget.drop_indicator = False
        if model.handleDroppedData(event.mimeData(), event.dropAction(), self.indexAt(event.position().toPoint())):
            event.accept()
        super(AudioSessionListView, self).dropEvent(event)

    def _DH_ApplicationXBlinkSessionList(self, event, index, rect, session):
        dragged_session = self.dragged_session
        if not index.isValid():
            model = self.model()
            rect = self.viewport().rect()
            rect.setTop(self.visualRect(model.index(len(model.sessions)-1)).bottom())
            if dragged_session.client_conference is not None:
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept(rect)
            else:
                event.ignore(rect)
        elif event.modifiers() & Qt.KeyboardModifier.AltModifier and dragged_session.client_conference is None:
            if dragged_session is session or session.client_conference is not None or session.blink_session.state != 'connected':
                event.ignore(rect)
            elif dragged_session.blink_session.transfer_state in ('active', 'completed') or session.blink_session.transfer_state in ('active', 'completed'):
                event.ignore(rect)
            else:
                session.widget.drop_indicator = True
                event.setDropAction(Qt.DropAction.LinkAction)  # it might not be LinkAction if other keyboard modifiers are active
                event.accept(rect)
        else:
            conference = dragged_session.client_conference or Null
            if dragged_session is session or session.blink_session in conference.sessions:
                event.ignore(rect)
            else:
                if dragged_session.client_conference is None:
                    if session.client_conference is not None:
                        for sibling in session.client_conference.sessions:
                            sibling.items.audio.widget.drop_indicator = True
                    else:
                        session.widget.drop_indicator = True
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept(rect)

    def _DH_ApplicationXBlinkContactList(self, event, index, rect, session):
        model = self.model()
        if not index.isValid():
            rect = self.viewport().rect()
            rect.setTop(self.visualRect(model.index(len(model.sessions)-1)).bottom())
            event.ignore(rect)
        else:
            event.accept(rect)
            if session.client_conference is not None:
                for sibling in session.client_conference.sessions:
                    sibling.items.audio.widget.drop_indicator = True
            else:
                session.widget.drop_indicator = True

    def _DH_ApplicationXBlinkContactUriList(self, event, index, rect, session):
        model = self.model()
        if not index.isValid():
            rect = self.viewport().rect()
            rect.setTop(self.visualRect(model.index(len(model.sessions)-1)).bottom())
            event.ignore(rect)
        else:
            event.accept(rect)
            if session.client_conference is not None:
                for sibling in session.client_conference.sessions:
                    sibling.items.audio.widget.drop_indicator = True
            else:
                session.widget.drop_indicator = True

    def _AH_AddVideo(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            if 'audio' in session.blink_session.streams:
                session.blink_session.add_stream(StreamDescription('video'))
            else:
                session.blink_session.add_streams([StreamDescription('video'), StreamDescription('audio')])

    def _AH_ShowVideo(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            QApplication.instance().video_window_manager.show_window(session.blink_session)

    def _AH_RemoveVideo(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.remove_stream(session.blink_session.streams.get('video'))

    def _AH_AddAudio(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.add_stream(StreamDescription('audio'))

    def _AH_RemoveAudio(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.remove_stream(session.blink_session.streams.get('audio'))

    def _AH_AddChat(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.add_stream(StreamDescription('chat'))

    def _AH_RemoveChat(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.remove_stream(session.blink_session.streams.get('chat'))

    def _AH_ShareMyScreen(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            if 'audio' in session.blink_session.streams:
                session.blink_session.add_stream(StreamDescription('screen-sharing', mode='server'))
            else:
                session.blink_session.add_streams([StreamDescription('screen-sharing', mode='server'), StreamDescription('audio')])

    def _AH_RequestScreen(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            if 'audio' in session.blink_session.streams:
                session.blink_session.add_stream(StreamDescription('screen-sharing', mode='viewer'))
            else:
                session.blink_session.add_streams([StreamDescription('screen-sharing', mode='viewer'), StreamDescription('audio')])

    def _AH_EndScreenSharing(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            session.blink_session.remove_stream(session.blink_session.streams.get('screen-sharing'))

    def _AH_SendSMS(self):
        """Messages to the party of this call: its conversation in the message pane."""
        blink = QApplication.instance()
        selected_indexes = self.selectionModel().selectedIndexes() if hasattr(self, 'selectionModel') else []
        session = selected_indexes[0].data(Qt.ItemDataRole.UserRole) if selected_indexes else None
        blink_session = getattr(session, 'blink_session', None)
        if blink_session is not None and blink_session.contact is not None:
            blink.main_window.show_conversation_in_pane(blink_session.contact, blink_session.contact_uri)
        else:
            blink.main_window.set_message_pane_visible(True)

    def _AH_ShowSessionInfo(self):
        session = self._menu_item
        if session is None:
            selected_indexes = self.selectionModel().selectedIndexes()
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole) if selected_indexes else None
        if session is not None:
            self.toggle_session_info(session)

    def _AH_SendFiles(self, uri=None):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            contact = session.blink_session.contact
            session_manager = SessionManager()
            for filename in QFileDialog.getOpenFileNames(self, translate('audio_session', 'Select File(s)'), session_manager.send_file_directory, 'Any file (*.*)')[0]:
                session_manager.send_file(contact, contact.uri, filename)

    def _SH_HangupShortcutActivated(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            if session.client_conference is None:
                session.widget.hangup_button.click()

    def _SH_HoldShortcutActivated(self):
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            session = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
            if session.client_conference is None:
                session.widget.hold_button.click()

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkActiveSessionDidChange(self, notification):
        self.ignore_selection_changes = True
        selection_model = self.selectionModel()
        if notification.data.active_session is None:
            selection = selection_model.selection()
            # check the code in this if branch if it's needed -Dan
            # selected_blink_session = selection[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if selection else None
            # if notification.data.previous_active_session is selected_blink_session:
            #    print "-- audio session list updating selection to None None"
            #    selection_model.clearSelection()
        else:
            model = self.model()
            position = model.sessions.index(notification.data.active_session.items.audio)
            # print "-- audio session list updating selection to", position, notification.data.active_session
            selection_model.select(model.index(position), selection_model.SelectionFlag.ClearAndSelect)
        self.ignore_selection_changes = False


# Chat sessions
#

class ChatSessionIconLabel(QLabel):
    icon = QtDynamicProperty('icon', type=QIcon)
    selectedCompositionColor = QtDynamicProperty('selectedCompositionColor', type=QColor)

    def __init__(self, parent=None):
        super(ChatSessionIconLabel, self).__init__(parent)
        self.pixmaps = Container()
        self.icon = None
        self.icon_size = 12
        self.selectedCompositionColor = Qt.GlobalColor.transparent

    def event(self, event):
        if event.type() == QEvent.Type.DynamicPropertyChange and event.propertyName() in ('icon', 'selectedCompositionColor') and self.icon is not None:
            self.pixmaps.standard = self.icon.pixmap(QSize(self.icon_size, self.icon_size), screen_ratio())     # sharp on a scaled screen
            self.pixmaps.selected = QPixmap(self.pixmaps.standard)
            painter = QPainter(self.pixmaps.selected)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
            painter.fillRect(self.pixmaps.selected.rect(), self.selectedCompositionColor)
            painter.end()
        return super(ChatSessionIconLabel, self).event(event)

    def paintEvent(self, event):
        if self.icon is None or self.icon.isNull():
            return
        session_widget = self.parent().parent()
        style = self.style()
        painter = QPainter(self)
        margin = self.margin()
        rect = self.contentsRect().adjusted(margin, margin, -margin, -margin)
        if not self.isEnabled():
            option = QStyleOption()
            option.initFrom(self)
            pixmap = style.generatedIconPixmap(QIcon.Mode.Disabled, self.pixmaps.standard, option)
        elif session_widget.display_mode is session_widget.SelectedDisplayMode:
            pixmap = self.pixmaps.selected
        else:
            pixmap = self.pixmaps.standard
        align = style.visualAlignment(self.layoutDirection(), self.alignment())
        style.drawItemPixmap(painter, rect, align, pixmap)


def build_list_item_palettes(widget):
    """The standard, alternate and selected palettes of a list item widget, for the current theme.

    What the item's .ui file set is kept (with its resolve mask) and the rest is taken from the
    application palette each time, so a theme change rebuilds them. Under a dark theme the light
    blue AlternateBase the .ui files fix is replaced by the theme's. Dark, which secondary lines
    (the address or last message, the time) are drawn in, becomes a readable grey in either theme:
    the palette's own is near black in a dark theme and too faint in a light one. We set Window
    ourselves because only the Oxygen theme honors the BackgroundRole."""
    if not hasattr(widget, '_ui_palette'):
        widget._ui_palette = QPalette(widget.palette())
    application_palette = QApplication.palette()
    base = widget._ui_palette.resolve(application_palette)
    if is_dark_theme():
        base.setColor(QPalette.ColorRole.AlternateBase, application_palette.color(QPalette.ColorRole.AlternateBase))
    for color_group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        base.setColor(color_group, QPalette.ColorRole.Dark, secondary_text_color(application_palette, color_group))
    palettes = Container()
    palettes.standard = QPalette(base)
    palettes.alternate = QPalette(base)
    palettes.selected = QPalette(base)
    palettes.standard.setColor(QPalette.ColorRole.Window, base.color(QPalette.ColorRole.Base))
    palettes.alternate.setColor(QPalette.ColorRole.Window, base.color(QPalette.ColorRole.AlternateBase))
    palettes.selected.setColor(QPalette.ColorRole.Window, base.color(QPalette.ColorRole.Highlight))
    widget.palettes = palettes


class ListItemThemeMixin(object):
    def apply_theme(self):
        build_list_item_palettes(self)
        mode = self.__dict__.get('display_mode', None)
        if mode is not None:
            self.__dict__['display_mode'] = None      # re-applied even though the mode is the same
            self.display_mode = mode


ui_class, base_class = load_ui_type('chat_session.ui')


class ChatSessionWidget(ListItemThemeMixin, base_class, ui_class):
    class StandardDisplayMode(metaclass=MarkerType):  pass
    class AlternateDisplayMode(metaclass=MarkerType): pass
    class SelectedDisplayMode(metaclass=MarkerType):  pass

    def __init__(self, parent=None):
        super(ChatSessionWidget, self).__init__(parent)
        with Resources.directory:
            self.setupUi(self)
        self.unread_label.setFont(badge_font(self.font()))
        # the time of the last message, right of the name (as the contact list's conversations)
        self.time_label = QLabel(self)
        self.time_label.setObjectName('time_label')
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.time_label.setForegroundRole(QPalette.ColorRole.Dark)
        time_font = self.time_label.font()
        if time_font.pointSizeF() > 0:
            time_font.setPointSizeF(max(time_font.pointSizeF() - 1, 6))
        self.time_label.setFont(time_font)
        self.time_label.hide()
        self.name_layout.insertWidget(self.name_layout.indexOf(self.name_label) + 1, self.time_label)
        sharpen_ui_pixmaps(self, 'chat_session.ui')
        build_list_item_palettes(self)
        follow_theme(self)
        self.setBackgroundRole(QPalette.ColorRole.Window)
        self.display_mode = self.StandardDisplayMode
        self.hold_icon.installEventFilter(self)
        self.composing_icon.installEventFilter(self)
        self.audio_icon.installEventFilter(self)
        self.chat_icon.installEventFilter(self)
        self.video_icon.installEventFilter(self)
        self.screen_sharing_icon.installEventFilter(self)
        # a stereo call (blink/stereo.py): the stereo symbol before the audio icon, as in the audio tile
        self.stereo_icon = QLabel(self)
        self.stereo_icon.setObjectName('stereo_icon')
        self.stereo_icon.setToolTip(translate('sessions', 'Stereo audio (Opus stereo, no echo cancellation)'))
        self.stereo_icon.hide()
        self.stereo_icon.installEventFilter(self)
        self.stream_icons_layout.insertWidget(self.stream_icons_layout.indexOf(self.audio_icon), self.stereo_icon)
        self._stereo_color = None
        self.widget_layout.invalidate()
        self.widget_layout.activate()
        # self.setAttribute(103) # Qt.WidgetAttribute.WA_DontShowOnScreen == 103 and is missing from pyqt, but is present in qt and pyside -Dan
        # self.show()

    def _get_display_mode(self):
        return self.__dict__['display_mode']

    def _set_display_mode(self, value):
        if value not in (self.StandardDisplayMode, self.AlternateDisplayMode, self.SelectedDisplayMode):
            raise ValueError("invalid display_mode: %r" % value)
        old_mode = self.__dict__.get('display_mode', None)
        new_mode = self.__dict__['display_mode'] = value
        if new_mode == old_mode:
            return
        if new_mode is self.StandardDisplayMode:
            self.setPalette(self.palettes.standard)
            self.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.info_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.time_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.AlternateDisplayMode:
            self.setPalette(self.palettes.alternate)
            self.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.info_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.time_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.SelectedDisplayMode:
            self.setPalette(self.palettes.selected)
            self.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.name_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.info_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.time_label.setForegroundRole(QPalette.ColorRole.HighlightedText)

    display_mode = property(_get_display_mode, _set_display_mode)
    del _get_display_mode, _set_display_mode

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.ShowToParent, QEvent.Type.HideToParent):
            self.widget_layout.invalidate()
            self.widget_layout.activate()
        return False

    def paintEvent(self, event):
        super(ChatSessionWidget, self).paintEvent(event)
        if self.display_mode is self.SelectedDisplayMode and self.state_label.state is not None:
            rect = self.state_label.geometry()
            rect.setWidth(self.width() - rect.x())
            gradient = QLinearGradient(0, 0, 1, 0)
            gradient.setCoordinateMode(QLinearGradient.CoordinateMode.ObjectBoundingMode)
            gradient.setColorAt(0.0, Qt.GlobalColor.transparent)
            gradient.setColorAt(1.0, Qt.GlobalColor.white)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.fillRect(rect, QBrush(gradient))
            painter.end()

    def update_content(self, session):
        self.name_label.setText(session.name)
        self.info_label.setText(session.info)
        time_text = getattr(session, 'time_text', '')
        self.time_label.setText(time_text)
        self.time_label.setVisible(bool(time_text))
        self.icon_label.setPixmap(session.pixmap)
        self.state_label.state = session.state
        self.hold_icon.setVisible(session.blink_session.on_hold)
        self.composing_icon.setVisible(session.remote_composing)
        self.chat_icon.setVisible('chat' in session.blink_session.streams)
        # a room whose video room is up has its audio and video there, over WebRTC
        contact_uri = getattr(session.blink_session, 'contact_uri', None)
        from blink.webrtc import active_videoroom
        webrtc = contact_uri is not None and active_videoroom(contact_uri.uri) is not None
        self.audio_icon.setVisible(webrtc or 'audio' in session.blink_session.streams)
        stereo = not webrtc and 'audio' in session.blink_session.streams and bool(getattr(session.blink_session.info.streams.audio, 'stereo', False))
        if stereo:
            color = self.palette().color(self.foregroundRole())
            if color != self._stereo_color:
                self._stereo_color = color
                self.stereo_icon.setPixmap(stereo_pixmap(color, 12, screen_ratio()))
        self.stereo_icon.setVisible(stereo)
        self.video_icon.setVisible(webrtc or 'video' in session.blink_session.streams)
        self.screen_sharing_icon.setVisible('screen-sharing' in session.blink_session.streams)
        self.unread_label.setVisible(bool(session.blink_session.contact.unread_messages))
        self.unread_label.setText(str(session.blink_session.contact.unread_messages))
        background_color = StateColor('#00ff00').stroke
        self.unread_label.setStyleSheet(f'color: #ffffff; padding: 4px; font-weight: bold; background-color: {background_color.name()}; border-radius: 4px;')

del ui_class, base_class


@implementer(IObserver)
class ChatSessionItem(object):

    size_hint = FontScaledSize(200, 36, lines=2, padding=4)

    theme_order = 20    # after the contacts dropped their avatars and the widget rebuilt its palettes

    def apply_theme(self):
        self.widget.update_content(self)

    def __init__(self, blink_session, timestamp=None):
        self.timestamp = timestamp or ISOTimestamp.now().replace(tzinfo=tzlocal())
        self.blink_session = blink_session
        self.blink_session.items.chat = self
        self.remote_composing = False
        self.remote_composing_timer = QTimer()
        self.remote_composing_timer.timeout.connect(self._SH_RemoteComposingTimerTimeout)
        self.participants_model = ConferenceParticipantModel(blink_session)
        self.files_model = FileListModel(blink_session)
        # the tile can be expanded once a conference has files (session_can_expand): draw its arrow
        self.files_model.itemAdded.connect(self._SH_FilesChanged)
        self.files_model.itemRemoved.connect(self._SH_FilesChanged)
        self.widget = ChatSessionWidget(None)
        self.widget.update_content(self)
        follow_theme(self)
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=blink_session)
        notification_center.add_observer(self, name='BlinkUnreadMessagesChanged')

    def __repr__(self):
        return '%s(%r)' % (self.__class__.__name__, self.blink_session)

    def _SH_FilesChanged(self, item):
        if self.blink_session.is_conference:
            NotificationCenter().post_notification('ChatSessionItemDidChange', sender=self)

    @property
    def conference_room(self):
        return self.blink_session.conference_room

    @property
    def name(self):
        return self.blink_session.conference_title or self.blink_session.contact.name

    @property
    def last_message(self):
        """The newest message of the transcript (not a status line), or None."""
        chat_widget = getattr(self, 'chat_widget', None)
        model = getattr(chat_widget, 'model', None)
        for item in reversed(getattr(model, 'all_items', None) or []):
            if not item.note:
                return item
        return None

    @property
    def time_text(self):
        """When the last message was: its time today, else its day."""
        item = self.last_message
        if item is None:
            return ''
        from datetime import datetime as _datetime
        when = item.timestamp.astimezone()
        now = _datetime.now().astimezone()
        if when.date() == now.date():
            return when.strftime('%H:%M')
        if when.year == now.year:
            return f'{when.day} {when.strftime("%b")}'
        return f'{when.day} {when.strftime("%b")} {when.year}'

    @property
    def info(self):
        # a connected conference (the remote party is a focus) with participants: how many
        if self.blink_session.remote_focus:
            conference = self.blink_session.server_conference
            count = len([participant for participant in conference.participants.values() if participant not in conference.pending_additions])
            if count:
                return translate('sessions', '1 participant') if count == 1 else translate('sessions', '%d participants') % count
        # else the last message, with who wrote it in a conference
        item = self.last_message
        if item is not None:
            from blink.messagepane.format import plain_summary
            text = plain_summary(item)
            if item.outgoing:
                text = translate('sessions', 'You: %s') % text
            elif self.blink_session.is_conference:
                chat_widget = getattr(self, 'chat_widget', None)
                avatars = getattr(chat_widget, 'avatars', None)
                name = avatars.name(item) if avatars is not None else (item.display_name or '')
                if name:
                    text = f'{name}: {text}'
            return text
        # a Bonjour conversation is the neighbour's instance id, not today's transport address
        return self.blink_session.remote_instance_id or self.blink_session.contact.note or self.blink_session.contact_uri.uri

    @property
    def state(self):
        return self.blink_session.contact.state

    @property
    def icon(self):
        return self.blink_session.contact.icon

    @property
    def pixmap(self):
        return self.blink_session.contact.pixmap

    @property
    def chat_stream(self):
        return self.blink_session.streams.get('chat')

    @property
    def messages_stream(self):
        return self.blink_session.fake_streams.get('messages')

    @property
    def audio_stream(self):
        return self.blink_session.streams.get('audio')

    @property
    def video_stream(self):
        return self.blink_session.streams.get('video')

    def _get_remote_composing(self):
        return self.__dict__['remote_composing']

    def _set_remote_composing(self, value):
        old_value = self.__dict__.get('remote_composing', False)
        self.__dict__['remote_composing'] = value
        if value != old_value and self.widget is not None:
            self.widget.composing_icon.setVisible(value)
            notification_center = NotificationCenter()
            notification_center.post_notification('ChatSessionItemDidChange', sender=self)

    remote_composing = property(_get_remote_composing, _set_remote_composing)
    del _get_remote_composing, _set_remote_composing

    def end(self, delete=False):
        self.blink_session.end(delete=delete)

    def delete(self):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=self.blink_session)
        self.participants_model = None
        self.blink_session.items.chat = None
        self.blink_session = None
        self.widget = None

    def update_composing_indication(self, data):
        if data.state == 'active':
            self.remote_composing = True
            refresh_rate = data.refresh if data.refresh else 120
            self.remote_composing_timer.start(refresh_rate*1000)
        elif data.state == 'idle':
            self.remote_composing = False
            self.remote_composing_timer.stop()
        self.widget.update_content(self)

    def _SH_RemoteComposingTimerTimeout(self):
        self.remote_composing_timer.stop()
        self.remote_composing = False
        self.widget.update_content(self)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkSessionContactDidChange(self, notification):
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidReinitializeForIncoming(self, notification):
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_ChatSessionUnreadMessagesCountChanged(self, notification):
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkUnreadMessagesChanged(self, notification):
        if self.widget:
            self.widget.update_content(self)
            notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidReinitializeForOutgoing(self, notification):
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionWillConnect(self, notification):
        self.widget.chat_icon.setEnabled(False)
        self.widget.audio_icon.setEnabled(False)
        self.widget.video_icon.setEnabled(False)
        self.widget.screen_sharing_icon.setEnabled(False)
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidConnect(self, notification):
        self.widget.chat_icon.setEnabled(True)
        self.widget.audio_icon.setEnabled(True)
        self.widget.video_icon.setEnabled(True)
        self.widget.screen_sharing_icon.setEnabled(True)
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionWillAddStream(self, notification):
        if notification.data.stream.type == 'messages':
            return
        icon_label = getattr(self.widget, "%s_icon" % notification.data.stream.type.replace('-', '_'))
        icon_label.setEnabled(False)
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidAddStream(self, notification):
        icon_label = getattr(self.widget, "%s_icon" % notification.data.stream.type.replace('-', '_'))
        icon_label.setEnabled(True)
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidNotAddStream(self, notification):
        if notification.data.stream.type == 'messages':
            return
        icon_label = getattr(self.widget, "%s_icon" % notification.data.stream.type.replace('-', '_'))
        icon_label.setEnabled(True)
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidRemoveStream(self, notification):
        if notification.data.stream.type == 'chat':
            self.remote_composing = False
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidEnd(self, notification):
        self.remote_composing = False
        self.widget.update_content(self)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidChangeHoldState(self, notification):
        self.widget.hold_icon.setVisible(self.blink_session.on_hold)
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionInfoUpdated(self, notification):
        # the stereo symbol: the audio is stereo once its stream is (AudioStreamInfo.stereo)
        if 'media' in notification.data.elements:
            stereo = bool(getattr(self.blink_session.info.streams.audio, 'stereo', False))
            if stereo != self.widget.stereo_icon.isVisibleTo(self.widget):
                self.widget.update_content(self)
                notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    def _NH_BlinkSessionDidAddParticipant(self, notification):
        self.widget.update_content(self)    # the participants count on the second line
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)

    _NH_BlinkSessionDidRemoveParticipant = _NH_BlinkSessionDidAddParticipant

    def _NH_BlinkSessionDidChangeRecordingState(self, notification):
        notification.center.post_notification('ChatSessionItemDidChange', sender=self)


class ChatSessionDelegate(QStyledItemDelegate, ColorHelperMixin):
    def __init__(self, parent=None):
        super(ChatSessionDelegate, self).__init__(parent)

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            arrow_rect = option.rect.adjusted(int(option.rect.width()-14), int(option.rect.height()/2), 0, 0)   # bottom half of the rightmost 14 pixels
            cross_rect = option.rect.adjusted(int(option.rect.width()-14), 0, 0, int(-option.rect.height()/2))  # top half of the rightmost 14 pixels
            if arrow_rect.contains(event.pos()):
                if not session_can_expand(index.data(Qt.ItemDataRole.UserRole)):
                    return True     # nothing to expand to before it is connected
                session_list = self.parent()
                session_list.animation.setDirection(QPropertyAnimation.Direction.Backward)
                session_list.animation.start()
                return True
            elif cross_rect.contains(event.pos()):
                session = index.data(Qt.ItemDataRole.UserRole)
                blink_session = session.blink_session
                party = blink_session.contact_uri.uri if blink_session.contact_uri is not None else '?'
                from blink.webrtc import active_videoroom
                video_room = active_videoroom(blink_session.contact_uri.uri) if blink_session.contact_uri is not None else None
                state = str(blink_session.state or '')
                in_room = blink_session.is_conference and state.startswith(('connecting', 'connected'))
                if in_room or video_room is not None:
                    # a room we are in: the x hangs up (its video room too) and the tile stays; once
                    # disconnected, the x closes it
                    ActivityLog().info(f'[chat window] Hang up {party} from its tile (state {state or "new"}' + (', and its video room' if video_room is not None else '') + ')')
                    if video_room is not None:
                        video_room.leave()
                    if in_room:
                        session.end()
                    return True
                ActivityLog().info(f'[chat window] Close the tile of {party} (state {state or "new"})')
                session.end(delete=True)
                return True
        return super(ChatSessionDelegate, self).editorEvent(event, model, option, index)

    def paint(self, painter, option, index):
        session = index.data(Qt.ItemDataRole.UserRole)
        if option.state & QStyle.StateFlag.State_Selected:
            session.widget.display_mode = session.widget.SelectedDisplayMode
        elif index.row() % 2 == 0:
            session.widget.display_mode = session.widget.StandardDisplayMode
        else:
            session.widget.display_mode = session.widget.AlternateDisplayMode
        session.widget.setFixedSize(option.rect.size())

        painter.save()
        painter.drawPixmap(option.rect, render_widget(session.widget, option.rect.size(), painter.device().devicePixelRatioF()))
        if option.state & QStyle.StateFlag.State_MouseOver:
            self.drawSessionIndicators(session, option, painter, session.widget)
        if 0 and (option.state & QStyle.StateFlag.State_MouseOver):
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if option.state & QStyle.StateFlag.State_Selected:
                painter.fillRect(option.rect, QColor(240, 244, 255, 40))
            else:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                painter.fillRect(option.rect, QColor(240, 244, 255, 230))
        painter.restore()

    def drawSessionIndicators(self, session, option, painter, widget):
        pen_thickness = 1.6

        if widget.state_label.state is not None:
            foreground_color = option.palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText)
            background_color = widget.state_label.state_colors[widget.state_label.state]
            base_contrast_color = self.calc_light_color(background_color)
            gradient = QLinearGradient(0, 0, 1, 0)
            gradient.setCoordinateMode(QLinearGradient.CoordinateMode.ObjectBoundingMode)
            gradient.setColorAt(0.0, self.color_with_alpha(base_contrast_color, 0.3*255))
            gradient.setColorAt(1.0, self.color_with_alpha(base_contrast_color, 0.8*255))
            contrast_color = QBrush(gradient)
        else:
            # foreground_color = option.palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText)
            # background_color = option.palette.color(QPalette.ColorRole.Window)
            foreground_color = widget.palette().color(QPalette.ColorGroup.Normal, widget.foregroundRole())
            background_color = widget.palette().color(widget.backgroundRole())
            contrast_color = self.calc_light_color(background_color)
        line_color = self.deco_color(background_color, foreground_color)

        pen = QPen(line_color, pen_thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        contrast_pen = QPen(contrast_color, pen_thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        # draw the expansion indicator at the bottom (works best with a state_label of width 14), for a connected session
        if session_can_expand(session):
            arrow_rect = QRect(0, 0, 14, 14)
            arrow_rect.moveBottomRight(widget.state_label.geometry().bottomRight())
            arrow_rect.translate(option.rect.topLeft())

            arrow = QPolygonF([QPointF(-3, -1.5), QPointF(0.5, 2.5), QPointF(4, -1.5)])
            arrow.translate(1, 1)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            painter.translate(arrow_rect.center())
            painter.translate(0, +1)
            painter.setPen(contrast_pen)
            painter.drawPolyline(arrow)
            painter.translate(0, -1)
            painter.setPen(pen)
            painter.drawPolyline(arrow)
            painter.restore()

        # draw the close indicator at the top (works best with a state_label of width 14)
        cross_rect = QRect(0, 0, 14, 14)
        cross_rect.moveTopRight(widget.state_label.geometry().topRight())
        cross_rect.translate(option.rect.topLeft())

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.translate(cross_rect.center())
        painter.translate(+1.5, +1)
        painter.translate(0, +1)
        painter.setPen(contrast_pen)
        painter.drawLine(-3, 3, 3, -3)
        painter.drawLine(-3, 3, 3, -3)
        painter.translate(0, -1)
        painter.setPen(pen)
        painter.drawLine(-3, -3, 3, 3)
        painter.drawLine(-3, 3, 3, -3)
        painter.restore()

    def sizeHint(self, option, index):
        return index.data(Qt.ItemDataRole.SizeHintRole)


@implementer(IObserver)
class ChatSessionModel(QAbstractListModel):

    sessionAboutToBeAdded = pyqtSignal(ChatSessionItem)
    sessionAboutToBeRemoved = pyqtSignal(ChatSessionItem)
    sessionAdded = pyqtSignal(ChatSessionItem)
    sessionRemoved = pyqtSignal(ChatSessionItem)

    # The MIME types we accept in drop operations, in the order they should be handled
    accepted_mime_types = ['application/x-blink-contact-list', 'text/uri-list']

    def __init__(self, parent=None):
        super(ChatSessionModel, self).__init__(parent)
        self.sessions = []

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkSessionNewIncoming')
        notification_center.add_observer(self, name='BlinkSessionNewOutgoing')
        notification_center.add_observer(self, name='BlinkSessionWasDeleted')
        notification_center.add_observer(self, name='ChatSessionItemDidChange')
        notification_center.add_observer(self, name='BlinkSessionDidReinitializeForIncoming')
        notification_center.add_observer(self, name='BlinkSessionDidReinitializeForOutgoing')
        notification_center.add_observer(self, name='BlinkSessionShouldPromote')

    def flags(self, index):
        if index.isValid():
            return QAbstractListModel.flags(self, index) | Qt.ItemFlag.ItemIsDropEnabled
        else:
            return QAbstractListModel.flags(self, index) | Qt.ItemFlag.ItemIsDropEnabled

    def rowCount(self, parent=QModelIndex()):
        return len(self.sessions)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.sessions[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        elif role == Qt.ItemDataRole.SizeHintRole:
            return item.size_hint
        elif role == Qt.ItemDataRole.DisplayRole:
            return str(item)
        return None

    def supportedDropActions(self):
        return Qt.DropAction.CopyAction  # | Qt.DropAction.MoveAction

    def dropMimeData(self, mime_data, action, row, column, parent_index):
        # this is here just to keep the default Qt DnD API happy
        # the custom handler is in handleDroppedData
        return False

    def handleDroppedData(self, mime_data, action, index):
        if action == Qt.DropAction.IgnoreAction:
            return True

        for mime_type in self.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                name = mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', '')
                handler = getattr(self, '_DH_%s' % name)
                return handler(mime_data, action, index)
        else:
            return False

    def _DH_ApplicationXBlinkContactList(self, mime_data, action, index):
        return True

    def _DH_TextUriList(self, mime_data, action, index):
        return False

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkSessionNewIncoming(self, notification):
        self.addSession(ChatSessionItem(notification.sender))

    def _NH_BlinkSessionNewOutgoing(self, notification):
        self.addSession(ChatSessionItem(notification.sender))

    def _NH_BlinkSessionWasDeleted(self, notification):
        self.removeSession(notification.sender.items.chat)

    def _NH_ChatSessionItemDidChange(self, notification):
        index = self.index(self.sessions.index(notification.sender))
        self.dataChanged.emit(index, index)

    def _NH_BlinkSessionDidReinitializeForIncoming(self, notification):
        self.moveToTop(notification.sender.items.chat)

    _NH_BlinkSessionDidReinitializeForOutgoing = _NH_BlinkSessionDidReinitializeForIncoming
    _NH_BlinkSessionShouldPromote = _NH_BlinkSessionDidReinitializeForIncoming

    def moveToTop(self, session):
        """A tile used again (reconnected) goes to the top, with the newest; the selection follows it.
        Tiles leave the list only when closed (the x on the tile)."""
        if session is None or session not in self.sessions:
            return
        session.timestamp = ISOTimestamp.now().replace(tzinfo=tzlocal())
        position = self.sessions.index(session)
        if position == 0:
            return
        self.beginMoveRows(QModelIndex(), position, position, QModelIndex(), 0)
        del self.sessions[position]
        self.sessions.insert(0, session)
        self.endMoveRows()

    def _find_insertion_point(self, session):
        for position, item in enumerate(self.sessions):
            if session.timestamp > item.timestamp:
                break
        else:
            position = len(self.sessions)
        return position

    def _add_session(self, session):
        position = self._find_insertion_point(session)
        self.beginInsertRows(QModelIndex(), position, position)
        self.sessions.insert(position, session)
        self.endInsertRows()
        message_log.info(f'Initialize {session.blink_session.direction} session from {session.blink_session.account.id} to {session.blink_session.contact_uri.uri}')

    def _pop_session(self, session):
        position = self.sessions.index(session)
        self.beginRemoveRows(QModelIndex(), position, position)
        del self.sessions[position]
        self.endRemoveRows()
        return session

    def addSession(self, session):
        if session in self.sessions:
            return
        self.sessionAboutToBeAdded.emit(session)
        self._add_session(session)
        self.sessionAdded.emit(session)

    def removeSession(self, session):
        if session not in self.sessions:
            return
        self.sessionAboutToBeRemoved.emit(session)
        self._pop_session(session).delete()
        self.sessionRemoved.emit(session)


@implementer(IObserver)
class ChatSessionListView(QListView):

    def __init__(self, chat_window):
        super(ChatSessionListView, self).__init__(chat_window.session_panel)
        self.chat_window = chat_window
        self.setItemDelegate(ChatSessionDelegate(self))
        self.setMouseTracking(True)
        self.setAlternatingRowColors(True)
        self.setAutoFillBackground(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)  # default
        self.setDragEnabled(False) # default
        # self.setDropIndicatorShown(True)
        self.setDragDropMode(QListView.DragDropMode.DropOnly)
        self.setSelectionMode(QListView.SelectionMode.SingleSelection)  # default

        self.setStyleSheet("""QListView { border: 1px inset palette(dark); border-radius: 3px; }""")
        self.animation = QPropertyAnimation(self, b'geometry')
        self.animation.setDuration(250)
        #self.animation.setEasingCurve(QEasingCurve.Type.Linear)
        self.animation.finished.connect(self._SH_AnimationFinished)
        self.context_menu = QMenu(self)
        self.actions = ContextMenuActions()
        self.drop_indicator_index = QModelIndex()
        self.ignore_selection_changes = False
        self.doubleClicked.connect(self._SH_DoubleClicked)  # activated is emitted on single click
        chat_window.session_panel.installEventFilter(self)

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkActiveSessionDidChange')

    def selectionChanged(self, selected, deselected):
        super(ChatSessionListView, self).selectionChanged(selected, deselected)
        selection_model = self.selectionModel()
        selection = selection_model.selection()
        if selection_model.currentIndex() not in selection:
            index = selection.indexes()[0] if not selection.isEmpty() else self.model().index(-1)
            selection_model.setCurrentIndex(index, selection_model.SelectionFlag.Select)
        self.context_menu.hide()
        if self.ignore_selection_changes:
            return
        notification_center = NotificationCenter()
        selected_blink_session = selected[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if selected else None
        deselected_blink_session = deselected[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if deselected else None
        notification_data = NotificationData(selected_session=selected_blink_session, deselected_session=deselected_blink_session)
        notification_center.post_notification('BlinkSessionListSelectionChanged', sender=self, data=notification_data)

    def selectionCommand(self, index, event=None):
        # in case we implement DnD later, we might consider selecting the item on mouse press if there is nothing else selected (except maybe if mouse press was on the buttons area?)
        # this would allow the dragged item to be selected before DnD starts, in case it is needed for the session to be active when dragged -Dan
        selection_model = self.selectionModel()
        if self.selectionMode() == self.SelectionMode.NoSelection:
            return selection_model.SelectionFlag.NoUpdate
        elif not index.isValid() or event is None:
            return selection_model.SelectionFlag.NoUpdate
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove):
            return selection_model.SelectionFlag.NoUpdate
        elif event.type() == QEvent.Type.MouseButtonRelease:
            index_rect = self.visualRect(index)
            cross_rect = index_rect.adjusted(int(index_rect.width()-14), 0, 0, int(-index_rect.height()/2))  # the top half of the rightmost 14 pixels
            if cross_rect.contains(event.pos()):
                return selection_model.SelectionFlag.NoUpdate
            else:
                return selection_model.SelectionFlag.ClearAndSelect
        else:
            return super(ChatSessionListView, self).selectionCommand(index, event)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            new_size = event.size()
            geometry = self.animation.endValue() if self.animation else None
            if geometry is not None:
                old_size = geometry.size()
                geometry.setSize(new_size)
                self.animation.setEndValue(geometry)
                geometry = self.animation.startValue()
                geometry.setWidth(geometry.width() + new_size.width() - old_size.width())
                self.animation.setStartValue(geometry)
            self.resize(new_size)
        return False

    def contextMenuEvent(self, event):
        pass

    def hideEvent(self, event):
        self.context_menu.hide()

    def keyPressEvent(self, event):
        selected = self.selectionModel().selectedIndexes()
        if event.key() == Qt.Key.Key_Escape and selected and session_can_expand(selected[0].data(Qt.ItemDataRole.UserRole)):
            self.animation.setDirection(QPropertyAnimation.Backward)
            self.animation.start()
        else:
            super(ChatSessionListView, self).keyPressEvent(event)

    def paintEvent(self, event):
        super(ChatSessionListView, self).paintEvent(event)
        if self.drop_indicator_index.isValid():
            rect = self.visualRect(self.drop_indicator_index)
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QBrush(QColor('#dc3169')), 2.0))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 3, 3)
            painter.end()

    def dragEnterEvent(self, event):
        model = self.model()
        accepted_mime_types = set(model.accepted_mime_types)
        provided_mime_types = set(event.mimeData().formats())
        acceptable_mime_types = accepted_mime_types & provided_mime_types
        if not acceptable_mime_types:
            event.ignore()
        else:
            event.accept()

    def dragLeaveEvent(self, event):
        super(ChatSessionListView, self).dragLeaveEvent(event)
        self.viewport().update(self.visualRect(self.drop_indicator_index))
        self.drop_indicator_index = QModelIndex()

    def dragMoveEvent(self, event):
        super(ChatSessionListView, self).dragMoveEvent(event)

        model = self.model()
        mime_data = event.mimeData()

        for mime_type in model.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                self.viewport().update(self.visualRect(self.drop_indicator_index))
                self.drop_indicator_index = QModelIndex()
                index = self.indexAt(event.position().toPoint())
                rect = self.visualRect(index)
                item = index.data(Qt.ItemDataRole.UserRole)
                name = mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', '')
                handler = getattr(self, '_DH_%s' % name)
                handler(event, index, rect, item)
                self.viewport().update(self.visualRect(self.drop_indicator_index))
                break
        else:
            event.ignore()

    def dropEvent(self, event):
        model = self.model()
        if model.handleDroppedData(event.mimeData(), event.dropAction(), self.indexAt(event.position().toPoint())):
            event.accept()
        super(ChatSessionListView, self).dropEvent(event)
        self.viewport().update(self.visualRect(self.drop_indicator_index))
        self.drop_indicator_index = QModelIndex()

    def _DH_ApplicationXBlinkContactList(self, event, index, rect, item):
        event.accept(rect)

    def _DH_TextUriList(self, event, index, rect, item):
        model = self.model()
        if not index.isValid():
            rect = self.viewport().rect()
            rect.setTop(self.visualRect(model.index(len(model.sessions)-1)).bottom())
        event.accept(rect)
        self.drop_indicator_index = index

    def _SH_AnimationFinished(self):
        if self.animation.direction() == QPropertyAnimation.Direction.Forward:
            try:
                self.scrollTo(self.selectedIndexes()[0], self.ScrollHint.EnsureVisible)
            except IndexError:
                pass
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            current_tab = self.chat_window.tab_widget.currentWidget()
            current_tab.chat_input.setFocus(Qt.FocusReason.OtherFocusReason)
            self.hide()


    def _SH_DoubleClicked(self, index):
        if not session_can_expand(index.data(Qt.ItemDataRole.UserRole)):
            return
        self.animation.setDirection(QPropertyAnimation.Direction.Backward)
        self.animation.start()

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkActiveSessionDidChange(self, notification):
        self.ignore_selection_changes = True
        selection_model = self.selectionModel()
        if notification.data.active_session is None:
            selection = selection_model.selection()
            # check the code in this if branch if it's needed -Dan (if not also remove previous_active_session maybe)
            # selected_blink_session = selection[0].topLeft().data(Qt.ItemDataRole.UserRole).blink_session if selection else None
            # if notification.data.previous_active_session is selected_blink_session:
            #    print "-- chat session list updating selection to None None"
            #    selection_model.clearSelection()
        else:
            model = self.model()
            position = model.sessions.index(notification.data.active_session.items.chat)
            # print "-- chat session list updating selection to", position, notification.data.active_session
            selection_model.select(model.index(position), selection_model.SelectionFlag.ClearAndSelect)
        self.ignore_selection_changes = False


# Screen sharing
#

def screen_sharing_stream_supported(stream):
    """An incoming screen sharing stream either asks to see my screen (I am the
    server, passive handler) or offers the remote screen (I am the viewer)."""
    if stream.handler.type == 'passive':
        supported = can_share_my_screen()
    else:
        supported = can_view_screens()
    if not supported:
        ActivityLog().info('[screen sharing] Declined a request to %s: VNC screen sharing is obsolete' % ('share my screen' if stream.handler.type == 'passive' else 'view a remote screen'))
    return supported


class VNCServerProcess(QProcess):
    __running__ = set()

    ready = pyqtSignal()

    def __init__(self, parent=None):
        super(VNCServerProcess, self).__init__(parent)
        self.server_host = 'localhost'
        self.server_port = None
        self.started.connect(self._SH_Started)
        self.errorOccurred.connect(self._SH_Error)
        self.finished.connect(self._SH_Finished)
        self.readyReadStandardOutput.connect(self._SH_ReadyReadStandardOutput)
        self.readyReadStandardError.connect(self._SH_ReadyReadStandardError)

    @property
    def command(self):
        if sys.platform == 'win32':
            return '"%s"' % os.path.abspath(os.path.join(Resources.directory, '..', 'blinkvnc.exe'))
        else:
            return 'x11vnc -quiet -localhost -once -noshared -nopw -noncache -repeat'

    def start(self):
        super(VNCServerProcess, self).start(self.command)

    def _SH_Started(self):
        if self.server_port is not None:
            self.ready.emit()
        self.__running__.add(self)

    def _SH_Error(self, error):
        self.server_port = None

    def _SH_Finished(self, exit_code, exit_status):
        self.server_port = None
        self.__running__.remove(self)

    def _SH_ReadyReadStandardOutput(self):
        server_output = bytes(self.readAllStandardOutput()).decode(errors='replace')
        if self.server_port is None:
            match = re.search(r'^PORT\s*=\s*(?P<port>\d+)\s*$', server_output, re.IGNORECASE | re.MULTILINE)
            if match:
                self.server_port = int(match.group('port'))
                if self.state() == QProcess.ProcessState.Running:
                    self.ready.emit()

    def _SH_ReadyReadStandardError(self):
        self.readAllStandardError()


class ExternalVNCServerHandler(ExternalVNCServerHandler):
    address = property(lambda self: None if self.vnc_process.server_port is None else (self.vnc_process.server_host, self.vnc_process.server_port))

    def __init__(self):
        super(ExternalVNCServerHandler, self).__init__()
        self.vnc_process = None

    @run_in_gui_thread
    def _NH_MediaStreamDidStart(self, notification):
        self.vnc_process = VNCServerProcess()
        self.vnc_process.ready.connect(self._SH_VNCProcessReady)
        self.vnc_process.errorOccurred.connect(self._SH_VNCProcessError)
        self.vnc_process.start()

    def _NH_MediaStreamWillEnd(self, notification):
        super(ExternalVNCServerHandler, self)._NH_MediaStreamWillEnd(notification)
        if self.vnc_process is not None:
            self.vnc_process.kill()

    @run_in_twisted_thread
    def _SH_VNCProcessReady(self):
        self.vnc_starter_thread = spawn(self._start_vnc_connection)

    @run_in_twisted_thread
    def _SH_VNCProcessError(self, error):
        NotificationCenter().post_notification('ScreenSharingHandlerDidFail', sender=self, data=NotificationData(context='starting', failure=None, reason='failed to start VNC server'))


class EmbeddedVNCViewerHandler(ExternalVNCViewerHandler):
    def __init__(self):
        super(EmbeddedVNCViewerHandler, self).__init__()
        self.window = None

    @run_in_gui_thread
    def _start_vnc_viewer(self):
        # the RFB extension is no longer built; only reached when one is present (can_view_screens())
        from blink.screensharing import ScreensharingWindow, VNCClient, ServerDefault
        settings = BlinkSettings()
        notification_center = NotificationCenter()
        host, port = self.address
        vncclient = VNCClient(host, port, settings=ServerDefault)
        notification_center.add_observer(self, sender=vncclient)
        self.window = ScreensharingWindow(vncclient)
        self.window.show()
        if settings.screen_sharing.scale:
            self.window.scale_action.trigger()
        if settings.screen_sharing.open_viewonly:
            self.window.viewonly_action.trigger()
        if settings.screen_sharing.open_fullscreen:
            self.window.fullscreen_action.trigger()
        self.window.vncclient.start()

    @run_in_gui_thread
    def _stop_vnc_viewer(self):
        if self.window is not None:
            self.window.vncclient.stop()
            self.window.hide()

    @run_in_gui_thread
    def _NH_VNCClientDidEnd(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        self.window = None

    def _NH_MediaStreamDidStart(self, notification):
        super(EmbeddedVNCViewerHandler, self)._NH_MediaStreamDidStart(notification)
        self._start_vnc_viewer()

    def _NH_MediaStreamWillEnd(self, notification):
        super(EmbeddedVNCViewerHandler, self)._NH_MediaStreamWillEnd(notification)
        self._stop_vnc_viewer()


ScreenSharingStream.ServerHandler = ExternalVNCServerHandler
ScreenSharingStream.ViewerHandler = EmbeddedVNCViewerHandler


# File transfers
#

class RandomID(metaclass=MarkerType): pass


class FileSizeFormatter(object):
    boundaries = [(             1024, '%d bytes',               1),
                  (          10*1024, '%.2f KB',           1024.0),  (        1024*1024, '%.1f KB',           1024.0),
                  (     10*1024*1024, '%.2f MB',      1024*1024.0),  (   1024*1024*1024, '%.1f MB',      1024*1024.0),
                  (10*1024*1024*1024, '%.2f GB', 1024*1024*1024.0),  (float('infinity'), '%.1f GB', 1024*1024*1024.0)]

    @classmethod
    def format(cls, size):
        for boundary, format, divisor in cls.boundaries:
            if size < boundary:
                return format % (size/divisor,)
        else:
            return "%d bytes" % size


@implementer(IObserver)

class _UploadBody(object):
    """The body of an upload, read from the file by requests as it sends it (in the
    file-transfer thread, never all of it in memory): reports the progress
    (BlinkFileTransferProgress, at most once per percent) and stops the POST when the
    transfer is cancelled."""
    def __init__(self, fd, size, transfer):
        self.fd, self.size, self.transfer = fd, size, transfer
        self.position = 0
        self.reported = -1

    def __len__(self):
        return self.size

    def read(self, size=-1):
        if getattr(self.transfer, '_upload_cancelled', False):
            raise IOError('upload cancelled')
        wanted = self.size - self.position if size is None or size < 0 else min(size, self.size - self.position)
        chunk = self.fd.read(wanted) if wanted > 0 else b''
        self.position += len(chunk)
        total = self.size
        percent = int(self.position * 100 / total) if total else 100
        if percent != self.reported:
            self.reported = percent
            NotificationCenter().post_notification('BlinkFileTransferProgress', sender=self.transfer,
                                                   data=NotificationData(stage='uploading', bytes=self.position, total_bytes=total))
        return chunk


@implementer(IObserver)
class BlinkFileTransfer(BlinkSessionBase):

    def __init__(self):
        self.id = None
        self.direction = None
        self.state = None

        self.account = None
        self.contact = None
        self.contact_uri = None
        self.sip_session = None
        self.stream = None
        self.remote_instance_id = None

        self.file_selector = None
        self.handler = None
        self.transfer_type = 'push'
        self.conference_file = True

        # used for outgoing transfers
        self._uri = None
        self._stat = None

        # Open file after download
        self.must_open = False

        # 'http': uploaded to the account's file transfer service, which sends it on (blink.file_transfer)
        # 'msrp': sent to the other party directly (Bonjour, or no service on the account)
        self.route = 'msrp'
        self.upload_base = None

    def __establish__(self):
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferWasCreated', sender=self)

    def __getstate__(self):
        # duplicate the selector, we cannot serialize the fd
        file_selector = FileSelector(name=self.file_selector.name, type=self.file_selector.type, size=self.file_selector.size, hash=self.file_selector.hash)
        state = dict(id=self.id, direction=self.direction, state=self.state, file_selector=file_selector)
        return self.account.id, self.contact.name, self.contact_uri.uri, state

    def __setstate__(self, state):
        from blink.contacts import URIUtils
        account_id, contact_name, contact_uri, state = state
        self.__init__()
        self.__dict__.update(state)
        account_manager = AccountManager()
        try:
            self.account = account_manager.get_account(account_id)
        except KeyError:
            self.account = account_manager.default_account
        self.contact, self.contact_uri = URIUtils.find_contact(contact_uri, display_name=contact_name)
        self.remote_instance_id = BlinkSession._instance_id(self.contact, self.contact_uri)
        if self.direction == 'outgoing':
            self._uri = self._normalize_uri(contact_uri)

    @property
    def filename(self):
        return self.file_selector.name if self.file_selector is not None else None

    @property
    def hash(self):
        return self.file_selector.hash if self.file_selector is not None else None

    def init_incoming(self, contact, contact_uri, session, stream):
        assert self.state is None
        self.direction = 'incoming'

        self.id = stream.transfer_id

        self.account = session.account
        self.contact = contact
        self.contact_uri = contact_uri
        self.remote_instance_id = BlinkSession._instance_id(contact, contact_uri)
        self.sip_session = session
        self.stream = stream

        self.file_selector = stream.file_selector
        self.handler = stream.handler
        try:
            directory = self._transfer_folder()      # where a file over HTTP would be (blink.messagepane.files finds it)
            makedirs(directory)
            self.handler.save_directory = directory
        except (AttributeError, OSError) as e:
            ActivityLog().warning(f'[transfer] Cannot use the file transfer folder for {self.id}, saving in the default folder: {e}')

        self.state = 'connecting'
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferNewIncoming', sender=self)
        self.sip_session.accept([self.stream])

    def _transfer_folder(self):
        """Where a file of this transfer is kept, sent or received, as a file over HTTP is:
        file_transfers/<account>/<peer>/<transfer id>/ (a conference: the room is the peer)."""
        from blink.file_transfer import transfer_folder
        from blink.history import session_conversation_key
        return transfer_folder(ApplicationData.get('file_transfers'), str(self.account.id), session_conversation_key(self), self.id)

    def _own_copy(self, filename):
        """The file is sent from a copy of its own, in the message's folder (file_transfers/<account>/
        <peer>/<transfer id>/), as a received one is kept: the message never refers to the user's
        file, or to the file of a message it was forwarded from, so either can be deleted or changed
        without touching it, and deleting the message deletes only its copy. The encrypted .asc is
        made next to the copy."""
        from blink.file_transfer import transfer_filename
        directory = self._transfer_folder()
        target = os.path.join(directory, transfer_filename(os.path.basename(filename)))
        if os.path.realpath(filename) == os.path.realpath(target):
            return filename         # a retry: already the copy
        try:
            makedirs(directory)
            shutil.copy2(filename, target)
        except (IOError, OSError) as e:
            ActivityLog().error(f'[transfer] Cannot copy {filename} to {directory}, sending the original: {e}')
            return filename
        ActivityLog().info(f'[transfer] Sending a copy of {filename}: {target}')
        return target

    def init_outgoing(self, account, contact, contact_uri, filename, transfer_id=RandomID, route=None):
        assert self.state is None
        self.direction = 'outgoing'

        self.id = transfer_id if transfer_id is not RandomID else str(uuid.uuid4())

        self.account = account
        self.contact = contact
        self.contact_uri = contact_uri
        self.remote_instance_id = BlinkSession._instance_id(contact, contact_uri)

        self._uri = self._normalize_uri(contact_uri.uri)

        filename = self._own_copy(filename)
        self._source = filename     # the plain file: after encryption the selector is an in-memory .asc
        self.file_selector = FileSelector.for_file(filename)
        self._stat = os.fstat(self.file_selector.fd.fileno())

        # Over HTTP when the account has a file transfer service, as Sylk Mobile and Blink for macOS
        # send files (mobile does not take MSRP); MSRP for Bonjour and accounts with no service.
        # The MSRP chat window asks for MSRP explicitly; a conference (MSRP switch, focus) takes
        # files over MSRP only, from wherever they are sent.
        if route != 'msrp' and is_conference_uri(contact_uri.uri, account):
            route = 'msrp'
            ActivityLog().info(f'[transfer] {self._uri} is a conference: MSRP only')
        if isinstance(account, Account) and route != 'msrp':
            from blink.messages import MessageManager
            self.upload_base = MessageManager().file_transfer_base_url(account)
        if self.upload_base:
            self.route = 'http'
        ActivityLog().info(f'[transfer] Sending {os.path.basename(filename)} to {self._uri} over {self.route.upper()}' + (' (asked for by the chat window)' if route == 'msrp' else ''))

        self.state = 'initialized'
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferNewOutgoing', self)

        self._encrypt(filename)

    def _encrypt(self, filename):
        """Start encrypting the file when it goes over HTTP and the other party has a key (state
        'encrypting'; PGPFileDidEncrypt connects). PGP is for files sent over HTTP only, as for
        messages; MSRP files go as they are. True if it was started."""
        if self.route != 'http' or self._stat.st_size >= MAX_ENCRYPT_BYTES:
            return False
        account = self.account
        stream = StreamDescription('messages')
        message_stream = stream.create_stream()
        message_stream.blink_session = self
        if account.sms.enable_pgp and account.sms.private_key is not None and os.path.exists(account.sms.private_key.normalized):
            message_stream.enable_pgp()
        if not message_stream.can_encrypt:
            return False
        notification_center = NotificationCenter()
        self.state = 'encrypting'
        notification_center.post_notification('BlinkFileTransferProgress', sender=self, data=NotificationData(stage='encrypting', bytes=None, total_bytes=None))
        notification_center.add_observer(self, name='PGPFileDidEncrypt')
        message_stream.encrypt_file(filename, self)
        return True

    def init_outgoing_pull(self, account, contact, contact_uri, filename, hash, transfer_id=RandomID, conference_file=True, must_open=False):
        assert self.state is None
        self.transfer_type = 'pull'
        self.direction = 'outgoing'
        self.must_open = must_open

        self.conference_file = conference_file

        self.id = transfer_id if transfer_id is not RandomID else str(uuid.uuid4())

        self.account = account
        self.contact = contact
        self.contact_uri = contact_uri
        self.remote_instance_id = BlinkSession._instance_id(contact, contact_uri)
        self._hash = hash
        self._uri = self._normalize_uri(contact_uri.uri)

        self.file_selector = FileSelector(name=os.path.basename(filename), hash=hash)

        self.state = 'initialized'
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferNewOutgoing', self)

    def connect(self):
        assert self.direction == 'outgoing' and self.state in ('initialized', 'ended', 'encrypting', 'encrypted')

        if self.state == 'encrypting':
            return

        notification_center = NotificationCenter()

        if self.state == 'ended':
            # Reinitialize to retry
            source = getattr(self, '_source', None) or self.filename
            file_selector = FileSelector.for_file(source)
            stat = os.fstat(file_selector.fd.fileno())
            if self._stat is not None and stat.st_mtime == self._stat.st_mtime:
                file_selector.hash = self.file_selector.hash
            if self.transfer_type == 'pull':
                file_selector.hash = self._hash

            self.file_selector = file_selector
            self._stat = stat
            self.state = 'initialized'
            notification_center.post_notification('BlinkFileTransferWillRetry', self)
            # the selector is the plain file again: encrypt it again (connects when done)
            if self.transfer_type == 'push' and self._encrypt(source):
                return

        if self.route == 'http' and self.transfer_type == 'push':
            self._upload()
            return

        settings = SIPSimpleSettings()
        if isinstance(self.account, Account):
            if self.account.sip.outbound_proxy is not None:
                uri = SIPURI(host=self.account.sip.outbound_proxy.host, port=self.account.sip.outbound_proxy.port, parameters={'transport': self.account.sip.outbound_proxy.transport})
            elif self.account.sip.always_use_my_proxy:
                uri = SIPURI(host=self.account.id.domain)
            else:
                uri = self._uri
        else:
            uri = self._uri

        lookup = DNSLookup()
        notification_center.add_observer(self, sender=lookup)
        lookup.lookup_sip_proxy(uri, settings.sip.transport_list, tls_name=self.account.sip.tls_name or uri.host)

        self.state = 'connecting/dns_lookup'

    # HTTP upload

    def _upload(self):
        """Start the upload; one that cannot start (an exception before the POST) ends the transfer
        as failed, so its bubble shows ⚠ and can be retried, and its message is failed-local
        instead of left pending until the next run."""
        try:
            self._start_upload()
        except Exception as e:
            ActivityLog().exception(f'[transfer] Upload of {self.file_selector.name if self.file_selector else self.id} could not start: {e!r}')
            self._terminate(failure_reason=str(e) or e.__class__.__name__)

    def _start_upload(self):
        """POST the file to <base>/<sender>/<receiver>/<transfer id>/<name>: the POST is the send.

        SylkServer stores the file and emits the application/sylk-file-transfer message itself,
        to the other party and back to our other devices, so nothing is sent over SIP here.
        """
        from blink.file_transfer import upload_url
        receiver = '%s@%s' % (self._uri.user.decode() if isinstance(self._uri.user, bytes) else self._uri.user, self._uri.host.decode() if isinstance(self._uri.host, bytes) else self._uri.host)
        # the name travels in a URL and becomes a path on the other side: spaces and colons out, as mobile does
        name = re.sub(r'[\s:]', '_', os.path.basename(self.file_selector.name)).lstrip('./') or f'file-{self.id}'
        url = upload_url(self.upload_base, self.account.id, receiver, self.id, name)
        token = self.account.sms.history_synchronization_token
        content_type = self.file_selector.type or 'application/octet-stream'
        self.state = 'connecting'
        fd = self.file_selector.fd
        # after PGP encryption fd is an in-memory BytesIO (no fileno), so measure by seeking
        size = fd.seek(0, os.SEEK_END)
        fd.seek(0)
        encrypted = name.endswith('.asc')
        ActivityLog().info(f"[transfer] Uploading {name} ({size} bytes{', PGP encrypted' if encrypted else ''}) for {receiver} to {url}")
        if not token:
            ActivityLog().warning(f'[transfer] Uploading {name} without an API token: the server will refuse it')
        self.state = 'connected'
        self._upload_cancelled = False
        NotificationCenter().post_notification('BlinkFileTransferProgress', sender=self, data=NotificationData(stage='uploading', bytes=0, total_bytes=size))
        self._post_file(url, _UploadBody(fd, size, self), content_type, token, size, name)

    @run_in_thread('file-transfer')
    def _post_file(self, url, body, content_type, token, size, name):
        headers = {'Content-Type': content_type, 'Content-Length': str(size)}
        if token:
            headers['Authorization'] = f'Apikey {token}'
            from blink.account_storage import device_headers
            headers.update(device_headers())
        try:
            response = requests.post(url, data=body, headers=headers, timeout=(15, 600))
        except (requests.RequestException, OSError, ValueError) as e:
            self._upload_finished(None, 'cancelled' if self._upload_cancelled else str(e), size, name)
        else:
            self._upload_finished(response.status_code, response.reason, size, name)

    @run_in_thread('file-transfer')
    def _cancel_upload_on_server(self):
        """Tell the server to drop the part it has (as mobile does: <base>/cancel/<transfer id>)."""
        url = '%s/cancel/%s' % (str(self.upload_base).rstrip('/'), self.id)
        try:
            response = requests.get(url, timeout=(10, 20))
        except requests.RequestException as e:
            ActivityLog().info(f'[transfer] Cannot tell the server the upload {self.id} is cancelled: {e}')
        else:
            ActivityLog().info(f'[transfer] Upload {self.id} cancelled on the server: {(response.text or "").strip() or response.status_code}')

    @run_in_gui_thread
    def _upload_finished(self, status, detail, size, name):
        if self.state in ('ending', 'ended'):
            ActivityLog().info(f'[transfer] Upload of {name} finished after it was cancelled ({status or detail})')
            return
        if status is not None and 200 <= status < 300:
            ActivityLog().info(f'[transfer] Uploaded {name} (HTTP {status})')
            NotificationCenter().post_notification('BlinkFileTransferProgress', sender=self, data=NotificationData(bytes=size, total_bytes=size))
            self._terminate()
            return
        reason = f'HTTP {status}' if status is not None else detail
        ActivityLog().warning(f'[transfer] Upload of {name} failed: {reason}' + (f' {detail}' if status is not None and detail else ''))
        if status == 401:
            # the token this account holds is not the one the server has: ask for another, as history sync does
            from blink.messages import MessageManager
            MessageManager()._request_history_synchronization_token(self.account, 'file upload refused (401)')
        self._terminate(failure_reason=reason)

    def end(self):
        assert self.state is not None
        if self.state in ('ending', 'ended'):
            return
        uploading = getattr(self, 'route', None) == 'http' and self.state in ('connecting', 'connected')
        self.state = 'ending'
        if self.sip_session is not None:
            self.sip_session.end()
        else:
            assert self.direction == 'outgoing'
            if uploading:
                self._upload_cancelled = True       # the body stops being read: the POST is aborted
                self._cancel_upload_on_server()
            self._terminate(failure_reason='Cancelled')

    def _get_state(self):
        return self.__dict__['state']

    def _set_state(self, value):
        if value is not None and not isinstance(value, SessionState):
            value = SessionState(value)
        old_state = self.__dict__.get('state', None)
        new_state = self.__dict__['state'] = value
        if new_state != old_state:
            NotificationCenter().post_notification('BlinkFileTransferDidChangeState', sender=self, data=NotificationData(old_state=old_state, new_state=new_state))

    state = property(_get_state, _set_state)
    del _get_state, _set_state

    def _get_sip_session(self):
        return self.__dict__['sip_session']

    def _set_sip_session(self, value):
        old_session = self.__dict__.get('sip_session', None)
        new_session = self.__dict__['sip_session'] = value
        if new_session != old_session:
            notification_center = NotificationCenter()
            if old_session is not None:
                notification_center.remove_observer(self, sender=old_session)
            if new_session is not None:
                notification_center.add_observer(self, sender=new_session)

    sip_session = property(_get_sip_session, _set_sip_session)
    del _get_sip_session, _set_sip_session

    def _get_stream(self):
        return self.__dict__['stream']

    def _set_stream(self, value):
        old_stream = self.__dict__.get('stream', None)
        new_stream = self.__dict__['stream'] = value
        if new_stream != old_stream:
            notification_center = NotificationCenter()
            if old_stream is not None:
                notification_center.remove_observer(self, sender=old_stream)
            if new_stream is not None:
                notification_center.add_observer(self, sender=new_stream)

    stream = property(_get_stream, _set_stream)
    del _get_stream, _set_stream

    def _get_handler(self):
        return self.__dict__['handler']

    def _set_handler(self, value):
        old_handler = self.__dict__.get('handler', None)
        new_handler = self.__dict__['handler'] = value
        if new_handler != old_handler:
            notification_center = NotificationCenter()
            if old_handler is not None:
                notification_center.remove_observer(self, sender=old_handler)
            if new_handler is not None:
                notification_center.add_observer(self, sender=new_handler)

    handler = property(_get_handler, _set_handler)
    del _get_handler, _set_handler

    def _normalize_uri(self, uri):
        if '@' not in uri:
            uri += '@' + self.account.id.domain
        if not uri.startswith(('sip:', 'sips:')):
            uri = 'sip:' + uri
        return SIPURI.parse(str(uri).translate(translation_table))

    def _terminate(self, failure_reason=None):
        self.state = 'ending'    # if the state is not ending already, simulate it
        self.sip_session = None
        self.stream = None
        self.handler = None

        if failure_reason is not None:
            end_reason = failure_reason
        else:
            end_reason = translate('sessions', 'Completed (%s)') % FileSizeFormatter.format(self.file_selector.size)
        state = SessionState('ended')
        state.reason = end_reason
        state.error = failure_reason is not None

        self.state = state
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferDidEnd', sender=self, data=NotificationData(id=self.id, filename=self.file_selector.name, reason=state.reason, error=state.error, must_open=self.must_open))

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_DNSLookupDidSucceed(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        if self.state in ('ending', 'ended'):
            return
        self.state = 'connecting'
        routes = notification.data.result
        if not routes:
            self._terminate(failure_reason=translate('sessions', 'Domain not found in DNS'))
            self.routes = None
            return
        self.routes = routes
        self.sip_session = Session(self.account)
        self.stream = MediaStreamRegistry.FileTransferStream(self.file_selector, 'sendonly', transfer_id=self.id)

        if self.transfer_type == 'pull':
            self.stream = MediaStreamRegistry.FileTransferStream(self.file_selector, 'recvonly', transfer_id=self.id)
        self.handler = self.stream.handler

        if self.transfer_type == 'pull':
            directory = self._transfer_folder()      # a conference's file too, under the room
            makedirs(directory)
            self.handler.save_directory = directory

        self.sip_session.connect(ToHeader(self._uri), routes, [self.stream])

    def _NH_DNSLookupDidFail(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        if self.state in ('ending', 'ended'):
            return
        self._terminate(failure_reason=translate('sessions', 'DNS Lookup failed'))

    def _NH_SIPSessionNewOutgoing(self, notification):
        self.state = 'initializing'

    def _NH_SIPSessionGotProvisionalResponse(self, notification):
        if notification.data.code == 180:
            self.state = 'connecting/ringing'

    def _NH_SIPSessionWillStart(self, notification):
        self.state = 'connecting/starting'

    def _NH_SIPSessionDidStart(self, notification):
        self.state = 'connected'

    def _NH_PGPFileDidEncrypt(self, notification):
        if notification.sender is not self:
            return

        notification.center.remove_observer(self, name='PGPFileDidEncrypt')

        if notification.data.contents is None:
            self._terminate(failure_reason='Encryption failed')
            return
        encrypted_file = io.BytesIO(notification.data.contents)     # armored in blink.pgp_files, not here (pgpy's armor holds the GUI for seconds)
        self.file_selector.fd = encrypted_file
        self.file_selector.name = notification.data.filename
        encrypted_file.seek(0, os.SEEK_END)
        self.file_selector.size = encrypted_file.tell()
        encrypted_file.seek(0)

        self.state = 'encrypted'
        self.connect()

    def _NH_MediaStreamDidInitialize(self, notification):
        notification.center.post_notification('BlinkFileTransferDidInitialize', sender=self)

    def _NH_MediaStreamDidNotInitialize(self, notification):
        self._terminate(failure_reason=notification.data.reason)

    def _NH_FileTransferHandlerHashProgress(self, notification):
        progress = int(notification.data.processed * 100 / notification.data.total)
        notification.center.post_notification('BlinkFileTransferHashProgress', sender=self, data=NotificationData(progress=progress))

    def _NH_FileTransferHandlerProgress(self, notification):
        notification.center.post_notification('BlinkFileTransferProgress', sender=self, data=NotificationData(bytes=notification.data.transferred_bytes, total_bytes=notification.data.total_bytes))

    def _NH_FileTransferHandlerDidEnd(self, notification):
        if self.direction == 'incoming':
            call_later(3, self.sip_session.end)
        else:
            self.sip_session.end()
        if notification.data.error:
            failure_reason = notification.data.reason or 'Failed'
        else:
            failure_reason = None

        if self.direction == 'outgoing' and self.transfer_type == 'push':
            self._terminate(failure_reason=failure_reason)
            return

        # no PGP over MSRP: the transport is TLS, there is no end to end encryption of files
        self._terminate(failure_reason=failure_reason)


class TransferStateLabel(QLabel, ColorHelperMixin):
    class ProgressDisplayMode(metaclass=MarkerType): pass
    class InactiveDisplayMode(metaclass=MarkerType): pass

    def __init__(self, parent=None):
        super(TransferStateLabel, self).__init__(parent)
        self.display_mode = self.InactiveDisplayMode
        self.show_cancel_button = False
        self.show_retry_button = False
        self.progress = 0

    def _get_display_mode(self):
        return self.__dict__['display_mode']

    def _set_display_mode(self, value):
        if value not in (self.ProgressDisplayMode, self.InactiveDisplayMode):
            raise ValueError("invalid display_mode: %r" % value)
        old_value = self.__dict__.get('display_mode', self.InactiveDisplayMode)
        new_value = self.__dict__['display_mode'] = value
        if new_value != old_value:
            self.update()

    display_mode = property(_get_display_mode, _set_display_mode)
    del _get_display_mode, _set_display_mode

    def _get_show_cancel_button(self):
        return self.__dict__['show_cancel_button']

    def _set_show_cancel_button(self, value):
        old_value = self.__dict__.get('show_cancel_button', False)
        new_value = self.__dict__['show_cancel_button'] = bool(value)
        if new_value != old_value:
            self.update()

    show_cancel_button = property(_get_show_cancel_button, _set_show_cancel_button)
    del _get_show_cancel_button, _set_show_cancel_button

    def _get_show_retry_button(self):
        return self.__dict__['show_retry_button']

    def _set_show_retry_button(self, value):
        old_value = self.__dict__.get('show_retry_button', False)
        new_value = self.__dict__['show_retry_button'] = bool(value)
        if new_value != old_value:
            self.update()

    show_retry_button = property(_get_show_retry_button, _set_show_retry_button)
    del _get_show_retry_button, _set_show_retry_button

    def _get_progress(self):
        return self.__dict__['progress']

    def _set_progress(self, value):
        self.__dict__['progress'] = value
        self.update()

    progress = property(_get_progress, _set_progress)
    del _get_progress, _set_progress

    def paintEvent(self, event):
        margin = self.margin()
        contents_rect = QRectF(self.contentsRect().adjusted(margin, margin, -margin, -margin))
        size = min(contents_rect.width(), contents_rect.height())
        rect = QRectF(0, 0, size, size)
        rect.moveCenter(contents_rect.center())
        palette = self.palette()
        if self.display_mode is self.ProgressDisplayMode:
            is_selected = self.foregroundRole() == QPalette.ColorRole.HighlightedText
            inner_pen_color = self.color_with_alpha(palette.color(self.foregroundRole()), 70)
            outer_pen_color = palette.color(QPalette.ColorRole.HighlightedText if is_selected else QPalette.ColorRole.Highlight)
            inner_pen_width = 1.4 * size/20
            outer_pen_width = 2.3 * size/20
            inner_rect_adjust = outer_pen_width - inner_pen_width / 2
            outer_rect_adjust = outer_pen_width / 2
            inner_rect = rect.adjusted(inner_rect_adjust, inner_rect_adjust, -inner_rect_adjust, -inner_rect_adjust)
            outer_rect = rect.adjusted(outer_rect_adjust, outer_rect_adjust, -outer_rect_adjust, -outer_rect_adjust)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(inner_pen_color, inner_pen_width, style=Qt.PenStyle.SolidLine, cap=Qt.PenCapStyle.FlatCap, join=Qt.PenJoinStyle.RoundJoin))
            painter.drawEllipse(inner_rect)
            painter.setPen(QPen(outer_pen_color, outer_pen_width, style=Qt.PenStyle.SolidLine, cap=Qt.PenCapStyle.FlatCap, join=Qt.PenJoinStyle.RoundJoin))
            painter.drawArc(outer_rect, 90 * 16, int(-self.progress * 3.6 * 16))
            if self.show_cancel_button:
                foreground_color = palette.color(self.foregroundRole())
                background_color = palette.color(self.backgroundRole())
                cross_pen_color = self.strong_deco_color(background_color, foreground_color)
                cross_pen_width = 2.0 * size/20
                cross_rect = QRectF(0, 0, 6.0*size/20, 6.0*size/20)
                cross_rect.moveCenter(QPointF(0, 0))
                painter.save()
                painter.translate(rect.center())
                painter.setPen(QPen(cross_pen_color, cross_pen_width, style=Qt.PenStyle.SolidLine, cap=Qt.PenCapStyle.RoundCap, join=Qt.PenJoinStyle.RoundJoin))
                painter.drawLine(cross_rect.topLeft(), cross_rect.bottomRight())
                painter.drawLine(cross_rect.topRight(), cross_rect.bottomLeft())
                painter.restore()
            painter.end()
        elif self.show_retry_button:
            foreground_color = palette.color(self.foregroundRole())
            background_color = palette.color(self.backgroundRole())
            retry_pen_color = self.strong_deco_color(background_color, foreground_color)
            retry_pen_width = 1.8 * size/20
            retry_margin = 1.8 * size/20
            retry_rect_adjust = retry_pen_width / 2 + retry_margin
            retry_rect = rect.adjusted(retry_rect_adjust, retry_rect_adjust, -retry_rect_adjust, -retry_rect_adjust)
            path = QPainterPath()
            path.moveTo(retry_rect.width(), retry_rect.height()/2)
            path.arcMoveTo(retry_rect, -30)
            path.arcTo(retry_rect, -30, -300)
            arrow_size = path.currentPosition().y() - retry_rect.top() + min(retry_pen_width, retry_margin) / 2
            polygon = QPolygonF([QPointF(-arrow_size, 0), QPointF(0, 0), QPointF(0, -arrow_size)])
            polygon.translate(path.currentPosition())
            path.addPolygon(polygon)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(retry_pen_color, retry_pen_width, style=Qt.PenStyle.SolidLine, cap=Qt.PenCapStyle.RoundCap, join=Qt.PenJoinStyle.MiterJoin))
            painter.drawPath(path)
            painter.end()

    @cache_result(background_color_key)
    def strong_deco_color(self, background, color):
        return ColorUtils.mix(background, color, 0.55 + 0.8*self._contrast)

    def minimumSizeHint(self):
        margin = self.margin()
        return QSize(16+2*margin, 16+2*margin)

    def sizeHint(self):
        margin = self.margin()
        return QSize(20+2*margin, 20+2*margin)


ui_class, base_class = load_ui_type('filetransfer_item.ui')


class FileTransferItemWidget(ListItemThemeMixin, base_class, ui_class):
    class StandardDisplayMode(metaclass=MarkerType):  pass
    class AlternateDisplayMode(metaclass=MarkerType): pass
    class SelectedDisplayMode(metaclass=MarkerType):  pass

    def __init__(self, parent=None):
        super(FileTransferItemWidget, self).__init__(parent)
        with Resources.directory:
            self.setupUi(self)
        build_list_item_palettes(self)
        follow_theme(self)

        self.pixmaps = Container()
        self.pixmaps.incoming_transfer = QPixmap(Resources.get('icons/folder-downloads.png'))
        self.pixmaps.outgoing_transfer = QPixmap(Resources.get('icons/folder-uploads.png'))
        self.pixmaps.failed_transfer = QPixmap(Resources.get('icons/file-broken.png'))

        self.display_mode = self.StandardDisplayMode

        self.widget_layout.invalidate()
        self.widget_layout.activate()

    def _get_display_mode(self):
        return self.__dict__['display_mode']

    def _set_display_mode(self, value):
        if value not in (self.StandardDisplayMode, self.AlternateDisplayMode, self.SelectedDisplayMode):
            raise ValueError("invalid display_mode: %r" % value)
        old_mode = self.__dict__.get('display_mode', None)
        new_mode = self.__dict__['display_mode'] = value
        if new_mode == old_mode:
            return
        if new_mode is self.StandardDisplayMode:
            self.setPalette(self.palettes.standard)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.WindowText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.status_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.AlternateDisplayMode:
            self.setPalette(self.palettes.alternate)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.WindowText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.status_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.SelectedDisplayMode:
            self.setPalette(self.palettes.selected)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.name_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.status_label.setForegroundRole(QPalette.ColorRole.HighlightedText)

    display_mode = property(_get_display_mode, _set_display_mode)
    del _get_display_mode, _set_display_mode

    def update_content(self, item, initial=False):
        if initial:
            if item.direction == 'outgoing' and item.transfer.transfer_type != 'pull':
                self.name_label.setText('To: ' + item.name)
                self.icon_label.setPixmap(self.pixmaps.outgoing_transfer)
            else:
                self.name_label.setText('From: ' + item.name)
                self.icon_label.setPixmap(self.pixmaps.incoming_transfer)
        self.filename_label.setText(os.path.basename(item.filename))
        self.status_label.setText(item.status)
        if item.ended:
            self.state_indicator.display_mode = self.state_indicator.InactiveDisplayMode
            self.state_indicator.show_retry_button = False
            if item.failed:
                if item.direction == 'outgoing':
                    self.state_indicator.show_retry_button = True
                self.icon_label.setPixmap(self.pixmaps.failed_transfer)
        else:
            self.state_indicator.display_mode = self.state_indicator.ProgressDisplayMode
            self.state_indicator.progress = item.progress or 0

del ui_class, base_class


@implementer(IObserver)
class FileTransferItem(object):

    def __init__(self, transfer):
        self.transfer = transfer

        self.status = None
        self.progress = None
        self.bytes = 0
        self.total_bytes = 0

        self.widget = FileTransferItemWidget()
        self.widget.update_content(self, initial=True)

        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=transfer)

    def __getstate__(self):
        state = self.__dict__.copy()
        del state['widget']
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.widget = FileTransferItemWidget()
        self.widget.update_content(self, initial=True)

    def __repr__(self):
        return '%s(%r)' % (self.__class__.__name__, self.transfer)

    @property
    def id(self):
        return self.transfer.id

    def __eq__(self, other):
        if isinstance(other, (FileTransferItem, FileListItem)):
            return self.id == other.id
        return self.id == other

    __hash__ = object.__hash__

    def retry(self):
        assert self.direction == 'outgoing' and self.ended and self.failed
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.transfer)
        self.transfer.connect()

    def end(self):
        self.transfer.end()

    @property
    def direction(self):
        return self.transfer.direction

    @property
    def filename(self):
        return self.transfer.filename or ''

    @property
    def name(self):
        return self.transfer.contact.name or self.transfer.contact_uri.uri

    @property
    def ended(self):
        return self.transfer.state == 'ended'

    @property
    def failed(self):
        return self.transfer.state == 'ended' and self.transfer.state.error

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkFileTransferDidChangeState(self, notification):
        state = notification.data.new_state
        if state == 'connecting/dns_lookup':
            self.status = translate('sessions', 'Looking up destination...')
        elif state == 'connecting':
            self.status = translate('sessions', 'Connecting...')
        elif state == 'connecting/ringing':
            self.status = translate('sessions', 'Ringing...')
        elif state == 'connecting/starting':
            self.status = translate('sessions', 'Starting...')
        elif state == 'connected':
            self.status = translate('sessions', 'Connected')
        elif state == 'ending':
            self.status = translate('sessions', 'Ending...')
        elif state == 'decrypting':
            self.status = translate('sessions', 'Decrypting...')
        elif state == 'encrypting':
            self.status = translate('sessions', 'Encrypting...')
        elif state == 'encrypted':
            self.status = translate('sessions', 'Encrypted...')
        else:
            self.status = None
        self.progress = None
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)

    def _NH_BlinkFileTransferDidInitialize(self, notification):
        self.progress = None
        self.status = translate('sessions', 'Connecting...')
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)

    def _NH_BlinkFileTransferHashProgress(self, notification):
        progress = notification.data.progress
        if self.progress is None or progress > self.progress:
            self.progress = progress
            self.status = translate('sessions', 'Computing hash (%s%%)') % notification.data.progress
            self.widget.update_content(self)
            notification.center.post_notification('FileTransferItemDidChange', sender=self)

    def _NH_BlinkFileTransferProgress(self, notification):
        self.bytes = notification.data.bytes
        self.total_bytes = notification.data.total_bytes
        progress = int(self.bytes * 100 / self.total_bytes)
        status = translate('sessions', 'Transferring: %s/%s (%s%%)') % (FileSizeFormatter.format(self.bytes), FileSizeFormatter.format(self.total_bytes), progress)
        if self.progress is None or progress > self.progress or status != self.status:
            self.progress = progress
            self.status = status
            self.widget.update_content(self)
            notification.center.post_notification('FileTransferItemDidChange', sender=self)

    def _NH_BlinkFileTransferWillRetry(self, notification):
        self.status = None
        self.progress = None
        self.bytes = 0
        self.total_bytes = 0
        self.widget.update_content(self, initial=True)

    def _NH_BlinkFileTransferDidEnd(self, notification):
        self.status = notification.data.reason
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)
        notification.center.remove_observer(self, sender=self.transfer)

    def _NH_BlinkFileTransferDidDecrypt(self, notification):
        self.status = notification.data.reason
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)
        if notification.data.must_open:
            QDesktopServices.openUrl(QUrl.fromLocalFile(notification.data.filename))

    def _NH_BlinkFileTransferDidNotDecrypt(self, notification):
        self.status = notification.data.reason
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)

    def _NH_BlinkFileTransferDidEncrypt(self, notification):
        self.status = notification.data.reason
        self.widget.update_content(self)
        notification.center.post_notification('FileTransferItemDidChange', sender=self)
        notification.center.remove_observer(self, sender=self.transfer)


class FileTransferDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super(FileTransferDelegate, self).__init__(parent)

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            item = index.data(Qt.ItemDataRole.UserRole)
            if item.ended and not item.failed:
                QDesktopServices.openUrl(QUrl.fromLocalFile(item.filename))
                return True
            elif item.direction == 'outgoing' and not item.ended:
                item = index.data(Qt.ItemDataRole.UserRole)
                indicator = item.widget.state_indicator
                margin = indicator.margin()
                indicator_rect = indicator.contentsRect().adjusted(margin, margin, -margin, -margin)
                size = min(indicator_rect.width(), indicator_rect.height())
                rect = QRect(0, 0, size, size)
                rect.moveCenter(indicator.geometry().center())
                rect.translate(option.rect.topLeft())
                if not rect.contains(event.pos()):
                    QDesktopServices.openUrl(QUrl.fromLocalFile(item.filename))
                    return True
        elif event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            item = index.data(Qt.ItemDataRole.UserRole)
            indicator = item.widget.state_indicator
            margin = indicator.margin()
            indicator_rect = indicator.contentsRect().adjusted(margin, margin, -margin, -margin)
            size = min(indicator_rect.width(), indicator_rect.height())
            rect = QRect(0, 0, size, size)
            rect.moveCenter(indicator.geometry().center())
            rect.translate(option.rect.topLeft())
            if rect.contains(event.pos()):
                if indicator.display_mode is indicator.InactiveDisplayMode and indicator.show_retry_button:
                    item.retry()
                    return True
                elif indicator.display_mode is indicator.ProgressDisplayMode and indicator.show_cancel_button:
                    item.end()
                    return True
        return super(FileTransferDelegate, self).editorEvent(event, model, option, index)

    def paint(self, painter, option, index):
        item = index.data(Qt.ItemDataRole.UserRole)
        if option.state & QStyle.StateFlag.State_Selected:
            item.widget.display_mode = item.widget.SelectedDisplayMode
        elif index.row() % 2 == 0:
            item.widget.display_mode = item.widget.StandardDisplayMode
        else:
            item.widget.display_mode = item.widget.AlternateDisplayMode

        if not item.ended and (option.state & QStyle.StateFlag.State_MouseOver):
            item.widget.state_indicator.show_cancel_button = True
        else:
            item.widget.state_indicator.show_cancel_button = False

        item.widget.setFixedSize(option.rect.size())
        painter.drawPixmap(option.rect, render_widget(item.widget, option.rect.size(), painter.device().devicePixelRatioF()))

    def sizeHint(self, option, index):
        return index.data(Qt.ItemDataRole.SizeHintRole)


class TransferHistory(object):
    max_items = 100

    def __init__(self):
        self._transaction_level = 0
        self._pending_items = []

    @contextlib.contextmanager
    def transaction(self):
        self.begin_transaction()
        try:
            yield
        finally:
            self.commit_transaction()

    def begin_transaction(self):
        self._transaction_level += 1

    def commit_transaction(self):
        self._transaction_level -= 1
        if self._transaction_level == 0:
            self.save(self._pending_items)

    def load(self):
        try:
            items = pickle.load(open(ApplicationData.get('transfer_history')))
        except Exception:
            items = []
        return items

    def save(self, items):
        if self._transaction_level == 0:
            @run_in_thread('file-io')
            def save(items):
                with open(ApplicationData.get('transfer_history'), 'wb+') as f:
                    pickle.dump(items, f)
            save(items[:self.max_items])
            self._pending_items = []
        else:
            self._pending_items = items


@implementer(IObserver)
class FileTransferModel(QAbstractListModel):

    itemAboutToBeAdded = pyqtSignal(FileTransferItem)
    itemAboutToBeRemoved = pyqtSignal(FileTransferItem)
    itemAdded = pyqtSignal(FileTransferItem)
    itemRemoved = pyqtSignal(FileTransferItem)

    def __init__(self, parent=None):
        super(FileTransferModel, self).__init__(parent)
        self.items = []
        self.history = TransferHistory()
        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkFileTransferNewIncoming')
        notification_center.add_observer(self, name='BlinkFileTransferNewOutgoing')
        notification_center.add_observer(self, name='BlinkFileTransferDidEnd')
        notification_center.add_observer(self, name='FileTransferItemDidChange')
        notification_center.add_observer(self, name='SIPApplicationDidStart')

    @property
    def ended_items(self):
        return [item for item in self.items if item.ended]

    def clear_ended(self):
        with self.history.transaction():
            for item in self.ended_items:
                self.removeItem(item)

    def rowCount(self, parent=QModelIndex()):
        return len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        elif role == Qt.ItemDataRole.SizeHintRole:
            return item.widget.sizeHint()
        elif role == Qt.ItemDataRole.DisplayRole:
            return str(item)
        return None

    def addItem(self, item):
        if item in self.items:
            return
        self.itemAboutToBeAdded.emit(item)
        self.beginInsertRows(QModelIndex(), 0, 0)
        self.items.insert(0, item)
        self.endInsertRows()
        self.itemAdded.emit(item)

    def removeItem(self, item):
        if item not in self.items:
            return
        self.itemAboutToBeRemoved.emit(item)
        position = self.items.index(item)
        self.beginRemoveRows(QModelIndex(), position, position)
        del self.items[position]
        self.endRemoveRows()
        self.itemRemoved.emit(item)
        self.history.save(self.ended_items)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkFileTransferNewIncoming(self, notification):
        transfer = notification.sender
        with self.history.transaction():
            for item in (item for item in self.items if item.failed and item.direction == 'incoming'):
                if item.transfer.contact == transfer.contact and item.transfer.hash == transfer.hash:
                    self.removeItem(item)
                    break
            self.addItem(FileTransferItem(transfer))

    def _NH_BlinkFileTransferNewOutgoing(self, notification):
        from blink.messagepane.uploads import is_http_upload
        if is_http_upload(notification.sender):
            return          # sent over HTTP: the message pane shows it (MSRP transfers only here)
        self.addItem(FileTransferItem(notification.sender))

    def _NH_BlinkFileTransferDidEnd(self, notification):
        self.history.save(self.ended_items)

    def _NH_FileTransferItemDidChange(self, notification):
        index = self.index(self.items.index(notification.sender))
        self.dataChanged.emit(index, index)

    def _NH_SIPApplicationDidStart(self, notification):
        self.beginResetModel()
        self.items = self.history.load()
        self.endResetModel()


ui_class, base_class = load_ui_type('filelist_item.ui')


# Chat file list

class FileListItemWidget(ListItemThemeMixin, base_class, ui_class):
    class StandardDisplayMode(metaclass=MarkerType):  pass
    class AlternateDisplayMode(metaclass=MarkerType): pass
    class SelectedDisplayMode(metaclass=MarkerType):  pass

    def __init__(self, parent=None):
        super(FileListItemWidget, self).__init__(parent)
        with Resources.directory:
            self.setupUi(self)
        build_list_item_palettes(self)
        follow_theme(self)

        self.pixmaps = Container()
        self.pixmaps.encrypted_transfer = sharp_pixmap(Resources.get('icons/lock-green-18.svg'))

        self.display_mode = self.StandardDisplayMode

        self.widget_layout.invalidate()
        self.widget_layout.activate()

    def _get_display_mode(self):
        return self.__dict__['display_mode']

    def _set_display_mode(self, value):
        if value not in (self.StandardDisplayMode, self.AlternateDisplayMode, self.SelectedDisplayMode):
            raise ValueError("invalid display_mode: %r" % value)
        old_mode = self.__dict__.get('display_mode', None)
        new_mode = self.__dict__['display_mode'] = value
        if new_mode == old_mode:
            return
        if new_mode is self.StandardDisplayMode:
            self.setPalette(self.palettes.standard)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.WindowText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.status_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.filesize_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.AlternateDisplayMode:
            self.setPalette(self.palettes.alternate)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.WindowText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.WindowText)
            self.name_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.status_label.setForegroundRole(QPalette.ColorRole.Dark)
            self.filesize_label.setForegroundRole(QPalette.ColorRole.Dark)
        elif new_mode is self.SelectedDisplayMode:
            self.setPalette(self.palettes.selected)
            self.state_indicator.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.filename_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.name_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.status_label.setForegroundRole(QPalette.ColorRole.HighlightedText)
            self.filesize_label.setForegroundRole(QPalette.ColorRole.HighlightedText)

    display_mode = property(_get_display_mode, _set_display_mode)
    del _get_display_mode, _set_display_mode

    def update_content(self, item, initial=False):
        if initial:
            if item.direction == 'outgoing':
                self.name_label.setText('To: ' + item.name)
            else:
                self.name_label.setText('From: ' + item.name)
        icon = QFileIconProvider().icon(QFileInfo(item.decrypted_filename))

        self.icon_label.setPixmap(icon.pixmap(64))
        self.filename_label.setText(os.path.basename(item.decrypted_filename))
        self.filesize_label.setText('%s' % FileSizeFormatter.format(item.size))
        if item.encrypted:
            self.state_indicator.setPixmap(self.pixmaps.encrypted_transfer)
        
        if item.downloading:
            self.status_label.setText(item.status)
        elif item.download_error:
            self.status_label.setText(item.download_error)
        else:
            if item.until is not None and not item.in_conference:
                if item.expired:
                    self.status_label.setText(translate('chat_window', "Expired: %s" % item.until.strftime('%d %b %Y %H:%M')))
                    self.setToolTip(translate('chat_window', "Item still available in cache or local"))
                    self.status_label.setStyleSheet('color: red')
                else:
                    self.status_label.setText(translate('chat_window', "Expiry: %s" % item.until.strftime('%d %b %Y %H:%M')))
            else:
                self.status_label.setVisible(False)


del ui_class, base_class


@implementer(IObserver)
class FileListItem(object):

    def __init__(self, file, direction="incoming", id=None, conference_file=False):
        self.file = file
        self._direction = direction
        self._id = id
        self.in_conference = conference_file
        self.downloading = False
        self.download_error = None

        self.status = None
        self.progress = None
        self.bytes = 0
        self.total_bytes = 0

        self.widget = FileListItemWidget()
        self.widget.update_content(self, initial=True)

        notification_center = NotificationCenter()
        notification_center.add_observer(ObserverWeakrefProxy(self), name='BlinkHTTPTransferProgress')
        notification_center.add_observer(ObserverWeakrefProxy(self), name='BlinkHTTPTransferFailed')
        notification_center.add_observer(ObserverWeakrefProxy(self), name='BlinkHTTPTransferCompleted')
        
    def __getstate__(self):
        state = self.__dict__.copy()
        del state['widget']
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.widget = FileListItemWidget()
        self.widget.update_content(self, initial=True)

    def __repr__(self):
        return '%s(%r)' % (self.__class__.__name__, self.file)

    def __eq__(self, other):
        try:
            return self.id == other.id
        except AttributeError:
            return self.id == other

    @property
    def direction(self):
        return self._direction

    @property
    def filename(self):
        return self.file.name or ''

    @property
    def name(self):
        return self.file.contact.name or self.file.contact_uri.uri

    @property
    def size(self):
        return self.file.size

    @property
    def hash(self):
        return self.file.hash

    @property
    def encrypted(self):
        return self.file.encrypted

    @property
    def until(self):
        return self.file.until or ''

    @property
    def expired(self):
        return self.until != '' and self.until < datetime.now(timezone.utc)

    @property
    def decrypted_filename(self):
        return self.file.decrypted_filename

    @property
    def already_exists(self):
        return self.file.already_exists

    @property
    def id(self):
        try:
            return self.file.id
        except AttributeError:
            return self.id

    @property
    def account(self):
        return self.file.account

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkHTTPTransferProgress(self, notification):
        if notification.sender != self.file:
            return

        self.bytes = notification.data.bytes
        self.total_bytes = notification.data.total_bytes
        progress = int(self.bytes * 100 / self.total_bytes)
        status = translate('sessions', 'Transferring: %s/%s (%s%%)') % (FileSizeFormatter.format(self.bytes), FileSizeFormatter.format(self.total_bytes), progress)
        if progress == 100:
            self.downloading = False
            self.download_error = None
        else:
            self.downloading = True

        if self.progress is None or progress > self.progress or status != self.status:
            self.progress = progress
            self.status = status
            self.widget.update_content(self)
            notification.center.post_notification('HTTPFileTransferItemDidChange', data=NotificationData(file=self))

    def _NH_BlinkHTTPTransferFailed(self, notification):
        if notification.sender != self.file:
            return

        self.status = None
        self.progress = None
        self.downloading = False
        self.download_error = notification.data.reason
        self.widget.update_content(self)
        notification.center.post_notification('HTTPFileTransferItemDidChange', data=NotificationData(file=self))

    def _NH_BlinkHTTPTransferCompleted(self, notification):
        if notification.sender != self.file:
            return

        self.status = None
        self.progress = None
        self.bytes = 0
        self.downloading = False
        self.download_error = None
        self.widget.update_content(self)
        notification.center.post_notification('HTTPFileTransferItemDidChange', data=NotificationData(file=self))
            

@implementer(IObserver)
class FileListModel(QAbstractListModel):

    # FileListItem (shared files) or FileTransferItem (transfers in progress)
    itemAboutToBeAdded = pyqtSignal(object)
    itemAboutToBeRemoved = pyqtSignal(object)
    itemAdded = pyqtSignal(object)
    itemRemoved = pyqtSignal(object)

    def __init__(self, session, parent=None):
        super(FileListModel, self).__init__(parent)
        self.session = session
        self.items = []
        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='BlinkSessionDidShareFile')
        notification_center.add_observer(self, name='BlinkSessionShouldDownloadFile')
        notification_center.add_observer(self, name='BlinkGotMessageDelete')
        notification_center.add_observer(self, name='BlinkMessageWillDelete')
        notification_center.add_observer(self, name='BlinkConversationWillRemove')
        notification_center.add_observer(self, name='SIPApplicationDidStart')
        notification_center.add_observer(self, name='HTTPFileTransferItemDidChange')
        notification_center.add_observer(self, name='BlinkFileTransferNewOutgoing')
        notification_center.add_observer(self, name='FileTransferItemDidChange')

    @property
    def ended_items(self):
        return [item for item in self.items if item.ended]

    def clear_ended(self):
        with self.history.transaction():
            for item in self.ended_items:
                self.removeItem(item)

    def rowCount(self, parent=QModelIndex()):
        return len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        elif role == Qt.ItemDataRole.SizeHintRole:
            return item.widget.sizeHint()
        elif role == Qt.ItemDataRole.DisplayRole:
            return str(item)
        return None

    def addItem(self, item):
        if item in self.items:
            return
        self.itemAboutToBeAdded.emit(item)
        self.beginInsertRows(QModelIndex(), 0, 0)
        self.items.insert(0, item)
        self.endInsertRows()
        self.itemAdded.emit(item)

    def deleteItem(self, id):
        if id not in self.items:
            return
        item = [item for item in self.items if item.id == id][0]
        NotificationCenter().post_notification('BlinkSessionShouldDeleteFile', sender=self.session, data=NotificationData(item=item))

    def removeItem(self, id):
        if id not in self.items:
            return
        item = [item for item in self.items if item.id == id][0]
        self.itemAboutToBeRemoved.emit(item)
        position = self.items.index(item)
        self.beginRemoveRows(QModelIndex(), position, position)
        del self.items[position]
        self.endRemoveRows()
        self.itemRemoved.emit(item)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_HTTPFileTransferItemDidChange(self, notification):
        try:
            index = self.index(self.items.index(notification.data.file))
            self.dataChanged.emit(index, index)
        except ValueError:
            pass

    def _NH_BlinkMessageWillDelete(self, notification):
        blink_session = notification.sender
        session = blink_session.items.chat

        if session is None:
            return

        self.removeItem(notification.data.id)

    def _NH_BlinkGotMessageDelete(self, notification):
        blink_session = notification.sender
        session = blink_session.items.chat

        if session is None:
            return

        self.removeItem(notification.data)

    def _NH_BlinkSessionDidShareFile(self, notification):
        if self.session != notification.sender:
            return

        if self.session.is_conference:
            # a conference shares files over MSRP only (conference-info resources)
            if notification.data.file.protocol == 'msrp':
                file = notification.data.file
                for item in self.items:
                    if isinstance(item, FileTransferItem) and item.direction == 'outgoing' and not item.failed:
                        if (file.hash and getattr(item.transfer, 'hash', None) and str(file.hash).lower().endswith(str(item.transfer.hash).lower().rpartition(':')[2])) or os.path.basename(item.filename) == file.name:
                            return  # our own upload, already shown by its transfer tile
                self.addItem(FileListItem(file, direction=notification.data.direction, conference_file=True))
            return

        if any(item.id == notification.data.file.id for item in self.items):
            return
        self.addItem(FileListItem(notification.data.file, direction=notification.data.direction))

    def _NH_BlinkSessionShouldDownloadFile(self, notification):
        session = notification.sender
        id = notification.data.id
        if id in self.items:
            item = [item for item in self.items if item.id == id][0]
            if item.hash and item.file.protocol == 'msrp':
                SessionManager().get_file(session.contact, session.contact_uri, item.file.original_name, item.hash, item.id, account=item.account)
            else:
                SessionManager().get_file_from_url(session, item.file)

    def _NH_BlinkFileTransferNewIncoming(self, notification):
        transfer = notification.sender
        with self.history.transaction():
            for item in (item for item in self.items if item.failed and item.direction == 'incoming'):
                if item.transfer.contact == transfer.contact and item.transfer.hash == transfer.hash:
                    self.removeItem(item)
                    break
            self.addItem(FileTransferItem(transfer))

    def _NH_BlinkFileTransferNewOutgoing(self, notification):
        transfer = notification.sender
        if self.session is None or self.session.contact_uri is None or transfer.contact_uri is None:
            return
        if split_uri(transfer.contact_uri.uri) != split_uri(self.session.contact_uri.uri):
            return          # another conversation's transfer
        if transfer.route == 'http':
            return          # sent over HTTP: the message pane shows it (MSRP transfers only here)
        # a tile at once, showing the upload progress
        self.addItem(FileTransferItem(transfer))

    def _NH_FileTransferItemDidChange(self, notification):
        try:
            index = self.index(self.items.index(notification.sender))
        except ValueError:
            return
        self.dataChanged.emit(index, index)

    def _NH_BlinkConversationWillRemove(self, notification):
        blink_session = notification.sender
        session = blink_session.items.chat

        if session is None:
            return

        for item in self.items:
            self.removeItem(item.id)

    def _NH_SIPApplicationDidStart(self, notification):
        self.beginResetModel()
        self.items = self.history.load()
        self.endResetModel()


class FileListDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super(FileListDelegate, self).__init__(parent)

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            item = index.data(Qt.ItemDataRole.UserRole)
            if isinstance(item, FileTransferItem):
                return super(FileListDelegate, self).editorEvent(event, model, option, index)
            if item.already_exists:
                directory = SIPSimpleSettings().file_transfer.directory.normalized
                link = copy_transfer_file(QUrl.fromLocalFile(item.decrypted_filename), directory)
                QDesktopServices.openUrl(link)
                return True

            if item.expired:
                return True

            if item.hash and item.file.protocol == 'msrp':
                SessionManager().get_file(model.session.contact, model.session.contact_uri, item.filename, item.hash, item.id, account=item.account)
            else:
                SessionManager().get_file_from_url(model.session, item.file)
            return True
        return super(FileListDelegate, self).editorEvent(event, model, option, index)

    def paint(self, painter, option, index):
        item = index.data(Qt.ItemDataRole.UserRole)
        if option.state & QStyle.StateFlag.State_Selected:
            item.widget.display_mode = item.widget.SelectedDisplayMode
        elif index.row() % 2 == 0:
            item.widget.display_mode = item.widget.StandardDisplayMode
        else:
            item.widget.display_mode = item.widget.AlternateDisplayMode

        item.widget.setFixedSize(option.rect.size())
        painter.drawPixmap(option.rect, render_widget(item.widget, option.rect.size(), painter.device().devicePixelRatioF()))

    def sizeHint(self, option, index):
        return index.data(Qt.ItemDataRole.SizeHintRole)


class FileListView(QListView, ColorHelperMixin):
    def __init__(self, parent=None):
        super(FileListView, self).__init__(parent)
        self.setItemDelegate(FileListDelegate(self))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.context_menu = QMenu(self)
        self.actions = ContextMenuActions()
        self.actions.open_file = QAction(translate('filelist_view', "Open"), self, triggered=self._AH_OpenFile)
        self.actions.download_file = QAction(translate('filelist_view', "Download again"), self, triggered=self._AH_DownloadFile)
        self.actions.resume_download_file = QAction(translate('filelist_view', "Resume download"), self, triggered=self._AH_DownloadFile)
        self.actions.cancel_download_file = QAction(translate('filelist_view', "Cancel download"), self, triggered=self._AH_CancelDownloadFile)
        self.actions.open_downloads_folder = QAction(translate('filelist_view', "Open Transfers Folder"), self, triggered=self._AH_OpenTransfersFolder)
        self.actions.remove_file = QAction(translate('filelist_view', "Remove File"), self, triggered=self._AH_RemoveFile)
        self.paint_drop_indicator = False
        self.menu_item = None   # the row the context menu was opened on (a right click does not select it)

    def _context_item(self):
        if self.menu_item is not None:
            return self.menu_item
        indexes = self.selectedIndexes()
        return indexes[0].data(Qt.ItemDataRole.UserRole) if indexes else None

    def setModel(self, model):
        selection_model = self.selectionModel()
        if selection_model is not None:
            selection_model.deleteLater()
        super(FileListView, self).setModel(model)

    def contextMenuEvent(self, event):
        menu = self.context_menu
        menu.clear()
        index = self.indexAt(event.pos())
        self.menu_item = None
        if index.isValid():
            item = self.menu_item = index.data(Qt.ItemDataRole.UserRole)
            if isinstance(item, FileTransferItem):
                # a transfer in progress (or just done) from here: its own actions
                if item.ended and not item.failed and item.filename:
                    menu.addAction(translate('filelist_view', "Open"), lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(item.filename)))
                if not item.ended:
                    menu.addAction(translate('filelist_view', "Cancel"), item.end)
                elif item.failed and item.direction == 'outgoing':
                    menu.addAction(translate('filelist_view', "Retry"), item.retry)
                menu.addAction(self.actions.open_downloads_folder)
                if item.ended:
                    menu.addAction(translate('filelist_view', "Remove From List"), lambda: self.model().removeItem(item.id))
                menu.exec(self.mapToGlobal(event.pos()))
                return
            menu.addAction(self.actions.open_file)
            if not item.downloading:
                temporary_download_file = "%s.download" % item.filename
                if not os.path.exists(temporary_download_file):            
                    menu.addAction(self.actions.download_file)
                else:
                    menu.addAction(self.actions.resume_download_file)
            else:
                menu.addAction(self.actions.cancel_download_file)
            menu.addAction(self.actions.open_downloads_folder)
            if not item.in_conference:
                menu.addAction(self.actions.remove_file)
        menu.exec(self.mapToGlobal(event.pos()))

    def hideEvent(self, event):
        self.context_menu.hide()

    def paintEvent(self, event):
        super(FileListView, self).paintEvent(event)
        if self.paint_drop_indicator:
            rect = self.viewport().rect()  # or should this be self.contentsRect() ? -Dan
            # color = QColor('#b91959')
            # color = QColor('#00aaff')
            # color = QColor('#55aaff')
            # color = QColor('#00aa00')
            # color = QColor('#aa007f')
            # color = QColor('#dd44aa')
            color = QColor('#aa007f')
            pen_color = self.color_with_alpha(color, 120)
            brush_color = self.color_with_alpha(color, 10)
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(brush_color)
            painter.setPen(QPen(pen_color, 1.6))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 3, 3)
            painter.end()

    def dragEnterEvent(self, event):
        model = self.model()
        accepted_mime_types = set(model.accepted_mime_types)
        provided_mime_types = set(event.mimeData().formats())
        acceptable_mime_types = accepted_mime_types & provided_mime_types
        if not acceptable_mime_types:
            event.ignore()
        else:
            event.accept()

    def dragLeaveEvent(self, event):
        super(ConferenceParticipantListView, self).dragLeaveEvent(event)
        self.paint_drop_indicator = False
        self.viewport().update()

    def dragMoveEvent(self, event):
        super(ConferenceParticipantListView, self).dragMoveEvent(event)

        model = self.model()
        mime_data = event.mimeData()

        for mime_type in model.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                handler = getattr(self, '_DH_%s' % mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', ''))
                handler(event)
                self.viewport().update()
                break
        else:
            event.ignore()

    def dropEvent(self, event):
        model = self.model()
        if model.handleDroppedData(event.mimeData(), event.dropAction(), self.indexAt(event.pos())):
            event.accept()
        super(ConferenceParticipantListView, self).dropEvent(event)
        self.paint_drop_indicator = False
        self.viewport().update()

    def _DH_ApplicationXBlinkContactList(self, event):
        event.accept(self.viewport().rect())
        self.paint_drop_indicator = True

    def _DH_ApplicationXBlinkContactUriList(self, event):
        event.accept(self.viewport().rect())
        self.paint_drop_indicator = True

    def _DH_TextUriList(self, event):
        event.ignore(self.viewport().rect())
        # event.accept(self.viewport().rect())
        # self.paint_drop_indicator = True

    def _AH_OpenFile(self, must_open=True):
        item = self._context_item()
        if item is None or isinstance(item, FileTransferItem):
            return
        model = self.model()
        if item.already_exists:
            QDesktopServices.openUrl(QUrl.fromLocalFile(item.decrypted_filename))
            return True

        if item.downloading:
            message_log.info('Download still in progress')
            return

        if item.hash and item.file.protocol == 'msrp':
            if os.path.exists(item.decrypted_filename):
                QDesktopServices.openUrl(QUrl.fromLocalFile(item.decrypted_filename))
            else:
                SessionManager().get_file(model.session.contact, model.session.contact_uri, item.filename, item.hash, item.id, account=item.account)
        else:
            if item.expired:
                return True

            if not os.path.exists(item.filename):
                SessionManager().get_file_from_url(model.session, item.file, must_open=True)
            else:
                if item.encrypted and not os.path.exists(item.decrypted_filename):
                    stream = StreamDescription('messages')
                    message_stream = stream.create_stream()
                    message_stream.blink_session = model.session
                    if model.session.account.sms.enable_pgp and model.session.account.sms.private_key is not None and os.path.exists(model.session.account.sms.private_key.normalized):
                        message_stream.enable_pgp()

                    message_stream.decrypt_file(item.filename, model.session, id=item.file.id, must_open=True)
        return True

    def _AH_CancelDownloadFile(self):
        item = self._context_item()
        if item is None or isinstance(item, FileTransferItem):
            return
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkHTTPTransferMustStop', sender=item.file)

    def _AH_DownloadFile(self):
        item = self._context_item()
        if item is None or isinstance(item, FileTransferItem):
            return
        model = self.model()
        if item.downloading:
            return

        if item.expired:
            return True

        if 'downloads/%s' % item.id in item.filename or os.path.abspath(item.filename).startswith(os.path.abspath(ApplicationData.get('file_transfers')) + os.sep):
            folder = os.path.dirname(item.filename)
            temporary_download_file = "%s.download" % item.filename
            if not os.path.exists(temporary_download_file):
                try:
                    shutil.rmtree(folder)
                except FileNotFoundError:
                    pass
                else:
                    message_log.info(f'File transfer {item.id} removed from {folder}')

        if item.hash and item.file.protocol == 'msrp':
            SessionManager().get_file(model.session.contact, model.session.contact_uri, item.filename, item.hash, item.id, account=item.account)
        else:
            SessionManager().get_file_from_url(model.session, item.file, force=True)

    def _AH_RemoveFile(self):
        item = self._context_item()
        if item is None or isinstance(item, FileTransferItem):
            return
        model = self.model()
        self.model().deleteItem(item)

    def _AH_OpenTransfersFolder(self):
        item = self._context_item()
        if item is None:
            return
        if isinstance(item, FileTransferItem):
            # a transfer from this window: the folder its file is (or will be) in
            directory = os.path.dirname(item.filename) if item.filename else ''
            if not directory or not os.path.isdir(directory):
                directory = BlinkSettings().transfers_directory.normalized
            QDesktopServices.openUrl(QUrl.fromLocalFile(directory))
            return
        if item.hash and item.file.protocol == 'msrp':
            settings = BlinkSettings()
            QDesktopServices.openUrl(QUrl.fromLocalFile(settings.transfers_directory.normalized))
            return

        directory = os.path.dirname(item.filename)
        QDesktopServices.openUrl(QUrl.fromLocalFile(directory))


# Conference participants
#

class ConferenceParticipantWidget(ChatSessionWidget):
    """A participant row: its media as icons at the right, centred on both lines, in the order
    audio (or the radio, a taller picture, in its place), chat, video, screen sharing."""
    radio_height = 26     # the radio picture spans both lines of the row: it is tall and narrow
    media_icon_size = 18

    media_icons = (('audio', 'icons/speaker.svg'), ('chat', 'icons/chat.svg'), ('video', 'icons/camera.svg'), ('screen-sharing', 'icons/screen.svg'))

    def __init__(self, parent=None):
        super(ConferenceParticipantWidget, self).__init__(parent)
        self.stream_icons.hide()        # replaced by the larger icons below
        # no presence indicator for a participant; its place stays, the remove cross is drawn in it
        policy = self.state_label.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.state_label.setSizePolicy(policy)
        self.state_label.hide()
        position = self.widget_layout.indexOf(self.unread_label)
        self.radio_label = QLabel(self)
        self.radio_label.setObjectName('radio_label')
        self.radio_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.radio_label.setContentsMargins(2, 0, 2, 0)
        self.radio_label.hide()
        self.widget_layout.insertWidget(position, self.radio_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.media_labels = {}
        size = QSize(self.media_icon_size, self.media_icon_size)
        for offset, (media, icon) in enumerate(self.media_icons, 1):
            label = QLabel(self)
            label.setObjectName(f'{media}_media_label')
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setContentsMargins(2, 0, 2, 0)
            label.setPixmap(QIcon(Resources.get(icon)).pixmap(size, screen_ratio()))
            label.hide()
            self.widget_layout.insertWidget(position + offset, label, 0, Qt.AlignmentFlag.AlignVCenter)
            self.media_labels[media] = label

    def update_content(self, participant):
        audio_levels = participant.audio_levels
        if audio_levels != getattr(self, '_audio_levels', None):
            self._audio_levels = audio_levels
            icon = dict(self.media_icons)['audio']
            size = QSize(self.media_icon_size, self.media_icon_size)
            if audio_levels is None:
                self.media_labels['audio'].setPixmap(QIcon(Resources.get(icon)).pixmap(size, screen_ratio()))
            else:
                self.media_labels['audio'].setPixmap(speaker_vu_pixmap(icon, audio_levels, self.media_icon_size, screen_ratio()))
        self.unread_label.hide()    # a chat session badge, nothing to count for a participant
        self.setDisabled(participant.pending_request)
        self.name_label.setText(participant.name)
        self.info_label.setText(participant.info)
        self.icon_label.setPixmap(participant.pixmap)
        self.hold_icon.setVisible(participant.on_hold)
        self.composing_icon.setVisible(participant.is_composing)
        radio_state = participant.radio_state
        for media, label in self.media_labels.items():
            label.setVisible(media in participant.active_media and not (media == 'audio' and radio_state is not None))   # a radio shows its picture instead of audio
        if radio_state is not None:
            tx = radio_state == 'transmitting' and radio_ptt.pulse.on
            self.radio_label.setPixmap(radio_ptt.radio_pixmap(self.radio_height, tx, screen_ratio()))
            self.radio_label.setToolTip(radio_state_text(participant.participant))
        self.radio_label.setVisible(radio_state is not None)


def radio_state_text(participant):
    """What a participant's radio is doing, in words."""
    state = participant.radio_state
    radio = next((radio for radio in participant.radios if radio.state == state), None)
    if radio is None:
        return ''
    if state == 'transmitting':
        text = translate('sessions', 'Radio on air')
        if radio.by:
            text += ' ' + (translate('sessions', 'by %s') % (translate('sessions', 'hand') if radio.by == 'local' else radio.by))
        return text
    if state == 'keying':
        return translate('sessions', 'Radio keying')
    if state == 'error':
        return translate('sessions', 'Radio failed to key') + (f' ({radio.reason})' if radio.reason else '')
    return translate('sessions', 'Radio idle')


@implementer(IObserver)
class ConferenceParticipantItem(object):

    size_hint = FontScaledSize(200, 36, lines=2, padding=4)   # the same as a chat session, or the icons get squeezed

    def __init__(self, participant):
        self.participant = participant
        self.widget = ConferenceParticipantWidget(None)
        self.widget.update_content(self)
        notification_center = NotificationCenter()
        notification_center.add_observer(ObserverWeakrefProxy(self), sender=participant)

    def __repr__(self):
        return '%s(%r)' % (self.__class__.__name__, self.participant)

    @property
    def pending_request(self):
        return self.participant.pending_request

    @property
    def name(self):
        if self.participant.contact.type == 'dummy':
            return self.participant.display_name or self.participant.contact.name
        else:
            return self.participant.contact.name

    @property
    def info(self):
        if self.participant.request_status:
            return self.participant.request_status
        if self.participant.multi_device:
            # an account in the room from several devices: which one this is
            label = self.participant.device_label or self.participant.uri
            return translate('sessions', '%s (this device)') % label if self.participant.this_device else label
        return self.participant.contact.note or self.participant.uri

    @property
    def state(self):
        return self.participant.contact.state

    @property
    def on_hold(self):
        return self.participant.on_hold

    @property
    def is_composing(self):
        return self.participant.is_composing

    @property
    def active_media(self):
        media = set(self.participant.active_media)
        session = self.participant.blink_session
        if session is not None and session.account is not None and session.contact_uri is not None:
            from blink.webrtc import active_videoroom
            videoroom = active_videoroom(session.contact_uri.uri)
            ours = self.participant.this_device or (not self.participant.multi_device and self.participant.uri.replace('sip:', '', 1).lower() == str(session.account.id).lower())
            if ours:
                if videoroom is not None:
                    media |= {'audio', 'video'}     # our audio and video are in the room's video room, over WebRTC
            elif self.participant.webrtc:
                # in the room's video room: conference-info tells only the chat of its WebRTC leg, the
                # video room (when we are in it too) whether it sends video
                media.add('audio')
                if any(publisher.video is not False for publisher in self.participant.webrtc_publishers(videoroom)):
                    media.add('video')
        return media

    @property
    def radio_state(self):
        return self.participant.radio_state

    @property
    def audio_levels(self):
        return self.participant.audio_levels

    @property
    def icon(self):
        return self.participant.contact.icon

    @property
    def pixmap(self):
        return self.participant.contact.pixmap

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_ConferenceParticipantDidChange(self, notification):
        self.widget.update_content(self)
        notification.center.post_notification('ConferenceParticipantItemDidChange', sender=self)


class ConferenceParticipantDelegate(QStyledItemDelegate, ColorHelperMixin):
    def __init__(self, parent=None):
        super(ConferenceParticipantDelegate, self).__init__(parent)

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            cross_rect = option.rect.adjusted(int(option.rect.width()) - 14, 0, 0, int(-option.rect.height() / 2))  # top half of the rightmost 14 pixels
            if cross_rect.contains(event.pos()):
                item = index.data(Qt.ItemDataRole.UserRole)
                if self.can_remove(item, model.session):
                    self.remove_participant(self.parent(), item, model.session)
                return True     # no remove button for myself, nor while a request is pending
        return super(ConferenceParticipantDelegate, self).editorEvent(event, model, option, index)

    @classmethod
    def can_remove(cls, item, blink_session):
        return blink_session is not None and getattr(blink_session, 'server_conference', None) is not None and not cls.is_myself(item, blink_session) and item.widget.isEnabled()

    @staticmethod
    def remove_participant(parent, item, blink_session):
        """Kick a participant out of the conference, once confirmed."""
        title = translate('sessions', 'Remove participant')
        who = f'{item.name} ({item.participant.device_label})' if item.participant.multi_device and item.participant.device_label else item.name
        message = translate('sessions', 'Would you like to kick %s out of the conference?') % who
        if QMessageBox.question(parent, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            ActivityLog().info(f'[conference] Remove {item.participant.uri}' + (f' ({item.participant.device_label})' if item.participant.multi_device else '') + f' from {blink_session.uri}')
            blink_session.server_conference.remove_participant(item.participant)

    @staticmethod
    def is_myself(item, blink_session):
        if item.participant.multi_device:
            return item.participant.this_device     # our other devices can be kicked, this one not
        account = getattr(blink_session, 'account', None)
        if account is None or getattr(account, 'id', None) is None:
            return False
        uri = re.sub('^sips?:', '', str(item.participant.uri)).split(';')[0].lower()
        return uri == str(account.id).lower()

    def paint(self, painter, option, index):
        participant = index.data(Qt.ItemDataRole.UserRole)
        if option.state & QStyle.StateFlag.State_Selected:
            participant.widget.display_mode = participant.widget.SelectedDisplayMode
        elif index.row() % 2 == 0:
            participant.widget.display_mode = participant.widget.StandardDisplayMode
        else:
            participant.widget.display_mode = participant.widget.AlternateDisplayMode
        participant.widget.setFixedSize(option.rect.size())

        painter.save()
        painter.drawPixmap(option.rect, render_widget(participant.widget, option.rect.size(), painter.device().devicePixelRatioF()))
        if (option.state & QStyle.StateFlag.State_MouseOver) and participant.widget.isEnabled() and not self.is_myself(participant, getattr(index.model(), 'session', None)):
            self.drawRemoveIndicator(participant, option, painter, participant.widget)
        if 0 and (option.state & QStyle.StateFlag.State_MouseOver):
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if option.state & QStyle.StateFlag.State_Selected:
                painter.fillRect(option.rect, QColor(240, 244, 255, 40))
            else:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                painter.fillRect(option.rect, QColor(240, 244, 255, 230))
        painter.restore()

    def drawRemoveIndicator(self, participant, option, painter, widget):
        pen_thickness = 1.6

        if widget.state_label.state is not None:
            foreground_color = option.palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText)
            background_color = widget.state_label.state_colors[widget.state_label.state]
            base_contrast_color = self.calc_light_color(background_color)
            gradient = QLinearGradient(0, 0, 1, 0)
            gradient.setCoordinateMode(QLinearGradient.CoordinateMode.ObjectBoundingMode)
            gradient.setColorAt(0.0, self.color_with_alpha(base_contrast_color, 0.3 * 255))
            gradient.setColorAt(1.0, self.color_with_alpha(base_contrast_color, 0.8 * 255))
            contrast_color = QBrush(gradient)
        else:
            foreground_color = widget.palette().color(QPalette.ColorGroup.Normal, widget.foregroundRole())
            background_color = widget.palette().color(widget.backgroundRole())
            contrast_color = self.calc_light_color(background_color)
        line_color = self.deco_color(background_color, foreground_color)

        pen = QPen(line_color, pen_thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        contrast_pen = QPen(contrast_color, pen_thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        # draw the remove indicator at the top (works best with a state_label of width 14)
        cross_rect = QRect(0, 0, 14, 14)
        cross_rect.moveTopRight(widget.state_label.geometry().topRight())
        cross_rect.translate(option.rect.topLeft())

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.translate(cross_rect.center())
        painter.translate(+1.5, +1)
        painter.translate(0, +1)
        painter.setPen(contrast_pen)
        painter.drawLine(-3, -3, 3, 3)
        painter.drawLine(-3, 3, 3, -3)
        painter.translate(0, -1)
        painter.setPen(pen)
        painter.drawLine(-3, -3, 3, 3)
        painter.drawLine(-3, 3, 3, -3)
        painter.restore()

    def sizeHint(self, option, index):
        return index.data(Qt.ItemDataRole.SizeHintRole)


@implementer(IObserver)
class ConferenceParticipantModel(QAbstractListModel):

    participantAboutToBeAdded = pyqtSignal(ConferenceParticipantItem)
    participantAboutToBeRemoved = pyqtSignal(ConferenceParticipantItem)
    participantAdded = pyqtSignal(ConferenceParticipantItem)
    participantRemoved = pyqtSignal(ConferenceParticipantItem)

    # The MIME types we accept in drop operations, in the order they should be handled
    accepted_mime_types = ['application/x-blink-contact-list', 'application/x-blink-contact-uri-list', 'text/uri-list']

    def __init__(self, session, parent=None):
        super(ConferenceParticipantModel, self).__init__(parent)
        self.session = session
        self.participants = []

        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=session)

    def flags(self, index):
        if index.isValid():
            return QAbstractListModel.flags(self, index) | Qt.ItemFlag.ItemIsDropEnabled
        else:
            return QAbstractListModel.flags(self, index) | Qt.ItemFlag.ItemIsDropEnabled

    def rowCount(self, parent=QModelIndex()):
        return len(self.participants)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.participants[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        elif role == Qt.ItemDataRole.SizeHintRole:
            return item.size_hint
        elif role == Qt.ItemDataRole.DisplayRole:
            return str(item)
        return None

    def supportedDropActions(self):
        return Qt.DropAction.CopyAction  # | Qt.DropAction.MoveAction

    def dropMimeData(self, mime_data, action, row, column, parent_index):
        # this is here just to keep the default Qt DnD API happy
        # the custom handler is in handleDroppedData
        return False

    def handleDroppedData(self, mime_data, action, index):
        if action == Qt.DropAction.IgnoreAction:
            return True

        for mime_type in self.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                name = mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', '')
                handler = getattr(self, '_DH_%s' % name)
                return handler(mime_data, action, index)
        else:
            return False

    def _DH_ApplicationXBlinkContactList(self, mime_data, action, index):
        try:
            contacts = pickle.loads(bytes(mime_data.data('application/x-blink-contact-list')))
        except Exception as e:
            ActivityLog().warning(f'[conference] Cannot read the contacts dropped on the participants: {e!r}')
            return False
        for contact in contacts:
            if contact.uri is not None:
                self._invite(contact, contact.uri)
        return True

    def _DH_ApplicationXBlinkContactUriList(self, mime_data, action, index):
        try:
            contact, contact_uris = pickle.loads(bytes(mime_data.data('application/x-blink-contact-uri-list')))
        except Exception as e:
            ActivityLog().warning(f'[conference] Cannot read the addresses dropped on the participants: {e!r}')
            return False
        for contact_uri in contact_uris:
            self._invite(contact, contact_uri)
        return True

    def _invite(self, contact, contact_uri):
        """Invite someone dropped on the participants: the room calls them. Through its video room
        (WebRTC: the invitee gets the video conference, and the status comes back) while we are in it,
        else through the MSRP session to the room (a REFER to the focus)."""
        from blink.webrtc import active_videoroom
        session = self.session
        if session is None:
            return
        uri = re.sub('^sips?:', '', str(contact_uri.uri))
        video_room = active_videoroom(session.contact_uri.uri) if session.contact_uri is not None else None
        if video_room is not None and video_room.state not in ('terminated', 'ended'):
            ActivityLog().info(f'[conference] Inviting {uri} to {video_room.room} (through the video room)')
            video_room.invite([uri])
            return
        conference = getattr(session, 'server_conference', None)
        if conference is not None and str(session.state or '').startswith('connected'):
            ActivityLog().info(f'[conference] Inviting {uri} to {session.uri} (REFER to the focus)')
            conference.add_participant(contact, contact_uri)
            return
        ActivityLog().warning(f'[conference] Cannot invite {uri} to {session.uri}: not in the room')

    def _DH_TextUriList(self, mime_data, action, index):
        return False

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkSessionDidEnd(self, notification):
        self.clear()

    def _NH_BlinkSessionWasDeleted(self, notification):
        notification.center.remove_observer(self, sender=self.session)
        self.session = None

    def _NH_BlinkSessionWillAddParticipant(self, notification):
        self.addParticipant(ConferenceParticipantItem(notification.data.participant))

    def _NH_BlinkSessionDidNotAddParticipant(self, notification):
        self.removeParticipant(notification.data.participant.participant_item)

    def _NH_BlinkSessionDidRemoveParticipant(self, notification):
        self.removeParticipant(notification.data.participant.participant_item)

    def _NH_ConferenceParticipantItemDidChange(self, notification):
        index = self.index(self.participants.index(notification.sender))
        self.dataChanged.emit(index, index)

    def _find_insertion_point(self, participant):
        for position, item in enumerate(self.participants):
            if item.name > participant.name:
                break
        else:
            position = len(self.participants)
        return position

    def _add_participant(self, participant):
        position = self._find_insertion_point(participant)
        self.beginInsertRows(QModelIndex(), position, position)
        self.participants.insert(position, participant)
        self.endInsertRows()

    def _pop_participant(self, participant):
        position = self.participants.index(participant)
        self.beginRemoveRows(QModelIndex(), position, position)
        del self.participants[position]
        self.endRemoveRows()
        return participant

    def addParticipant(self, participant):
        if participant in self.participants:
            return
        participant.participant.participant_item = participant  # add a back reference to this item so we can find it later without iterating all participants
        self.participantAboutToBeAdded.emit(participant)
        self._add_participant(participant)
        self.participantAdded.emit(participant)
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=participant)

    def removeParticipant(self, participant):
        if participant not in self.participants:
            return
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=participant)
        del participant.participant.participant_item
        self.participantAboutToBeRemoved.emit(participant)
        self._pop_participant(participant)
        self.participantRemoved.emit(participant)

    def clear(self):
        notification_center = NotificationCenter()
        self.beginResetModel()
        for participant in self.participants:
            del participant.participant.participant_item
            notification_center.remove_observer(self, sender=participant)
        self.participants = []
        self.endResetModel()


def conference_info_element(participant):
    """The conference-info of a participant, as an lxml element: its <user>, with only the endpoints of its
    device when its account is in the room from several devices (each one a participant of its own)."""
    from copy import deepcopy
    from lxml import etree
    data = participant.conference_info
    if data is None:
        return ''
    user = getattr(data, 'user', data)
    element = deepcopy(user.element)
    if data is not user:
        entities = {str(endpoint.entity) for endpoint in data}
        for child in list(element):
            if etree.QName(child).localname == 'endpoint' and child.get('entity') not in entities:
                element.remove(child)
    for node in element.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None
    return element


def conference_info_xml(element):
    from lxml import etree
    return etree.tostring(element, pretty_print=True, encoding='unicode').rstrip() if element is not None else ''


class ConferenceInfoTree(QTreeWidget):
    """A conference-info element as a tree of properties: each element a row named after it, its text
    or what identifies it (its entity, its media type) as the value, its attributes and children under it."""

    names = {'display-text': 'Name', 'src-id': 'SSRC', 'call-id': 'Call-ID', 'from-tag': 'From tag', 'to-tag': 'To tag',
             'sip': 'SIP dialog', 'call-info': 'Call info', 'user-agent': 'User agent', 'entity': 'Address', 'uri': 'URI', 'id': 'ID'}

    def __init__(self, element, parent=None):
        super(ConferenceInfoTree, self).__init__(parent)
        self.setColumnCount(2)
        self.setHeaderLabels([translate('sessions', 'Property'), translate('sessions', 'Value')])
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        if element is not None:
            self._add(self.invisibleRootItem(), element)
        self.expandAll()
        self.resizeColumnToContents(0)
        self.setColumnWidth(0, self.columnWidth(0) + 20)

    @classmethod
    def _name(cls, tag):
        from lxml import etree
        name = etree.QName(tag).localname
        return cls.names.get(name) or name.replace('-', ' ').replace('_', ' ').capitalize()

    @staticmethod
    def _text(element):
        return (element.text or '').strip()

    def _summary(self, element, children):
        """What a row with rows under it shows as its value: its text, else what identifies it."""
        from lxml import etree
        text = self._text(element)
        if text:
            return text
        by_name = {etree.QName(child).localname: self._text(child) for child in children}
        if etree.QName(element).localname == 'media':
            return ' · '.join(value for value in (by_name.get('type'), by_name.get('status')) if value)
        for key in ('entity', 'id'):
            if element.get(key):
                return element.get(key)
        return by_name.get('display-text', '')

    def _add(self, parent, element):
        from lxml import etree
        children = [child for child in element if isinstance(child.tag, str)]     # no comments
        attributes = [(etree.QName(key).localname, value) for key, value in element.attrib.items()]
        row = QTreeWidgetItem(parent, [self._name(element.tag), ''])
        if not children and not attributes:
            row.setText(1, self._text(element))
            return row
        font = row.font(0)
        font.setBold(True)
        row.setFont(0, font)
        row.setText(1, self._summary(element, children))
        for key, value in attributes:
            if key == 'state' and value == 'full':
                continue    # a detail of the protocol, not of the participant
            if value == row.text(1):
                continue    # already the row's value
            QTreeWidgetItem(row, [self._name(key), value])
        for child in children:
            self._add(row, child)
        return row

    @staticmethod
    def _section(item, depth=0):
        lines = ['    ' * depth + (f'{item.text(0)}: {item.text(1)}' if item.text(1) else item.text(0))]
        for index in range(item.childCount()):
            lines.extend(ConferenceInfoTree._section(item.child(index), depth + 1))
        return lines

    @staticmethod
    def _copy(text):
        QApplication.clipboard().setText(text)

    def contextMenuEvent(self, event):
        item = self.itemAt(self.viewport().mapFromGlobal(event.globalPos()))
        if item is None:
            return
        if item not in self.selectedItems():
            self.setCurrentItem(item)
        menu = QMenu(self)
        value = menu.addAction(translate('sessions', 'Copy value'), lambda: self._copy(item.text(1)))
        value.setEnabled(bool(item.text(1)))
        menu.addAction(translate('sessions', 'Copy property and value'), lambda: self._copy(f'{item.text(0)}: {item.text(1)}'))
        if item.childCount():
            menu.addAction(translate('sessions', 'Copy %s with everything under it') % item.text(0), lambda: self._copy('\n'.join(self._section(item))))
        selected = self.selectedItems()
        if len(selected) > 1:
            menu.addAction(translate('sessions', 'Copy the %d selected rows') % len(selected), lambda: self._copy('\n'.join(f'{row.text(0)}: {row.text(1)}' for row in selected)))
        menu.exec(event.globalPos())

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy):
            # one row: its value (what one usually wants to paste); several: a line each
            rows = self.selectedItems()
            if len(rows) == 1:
                self._copy(rows[0].text(1) or rows[0].text(0))
            elif rows:
                self._copy('\n'.join(f'{item.text(0)}: {item.text(1)}' for item in rows))
            return
        super(ConferenceInfoTree, self).keyPressEvent(event)

    def mouseDoubleClickEvent(self, event):
        item = self.itemAt(event.pos())
        if item is not None and self.columnAt(event.pos().x()) == 1 and item.text(1):
            self._copy(item.text(1))      # a value double clicked: copied
            QToolTip.showText(event.globalPosition().toPoint(), translate('sessions', 'Copied'), self, QRect(), 1000)
            return
        super(ConferenceInfoTree, self).mouseDoubleClickEvent(event)


class XMLHighlighter(QSyntaxHighlighter):
    """Tags, attribute names and attribute values of an XML document, each in its own color."""

    def __init__(self, document):
        super(XMLHighlighter, self).__init__(document)
        dark = is_dark_theme()

        def text_format(color, bold=False):
            char_format = QTextCharFormat()
            char_format.setForeground(QColor(color))
            if bold:
                char_format.setFontWeight(QFont.Weight.Bold)
            return char_format
        self.rules = [(re.compile(r'</?[\w:.-]+|/?>'), text_format('#7aa2f7' if dark else '#1f4fa8', True)),
                      (re.compile(r'\s([\w:.-]+)(?==)'), text_format('#e0af68' if dark else '#8a5a00')),
                      (re.compile(r'"[^"]*"'), text_format('#9ece6a' if dark else '#2e7d32'))]

    def highlightBlock(self, text):
        for pattern, char_format in self.rules:
            for match in pattern.finditer(text):
                start, end = match.span(1) if pattern.groups else match.span()
                self.setFormat(start, end - start, char_format)


class VUMeterBar(QWidget):
    """A horizontal VU meter: a level (0 to 1, the part lit) in VU_STEPS segments, green, then yellow, then red."""

    def __init__(self, parent=None):
        super(VUMeterBar, self).__init__(parent)
        self.level = 0.0
        self.setMinimumSize(160, 12)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_level(self, level):
        if level != self.level:
            self.level = level
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        gap = 2
        width = (self.width() - gap * (VU_STEPS - 1)) / VU_STEPS
        lit = round(self.level * VU_STEPS)
        for step in range(VU_STEPS):
            rect = QRectF(step * (width + gap), 0, width, self.height())
            fraction = (step + 1) / VU_STEPS
            if step < lit:
                color = QColor(220, 60, 40) if fraction > 0.95 else QColor(230, 180, 30) if fraction > 0.8 else QColor(60, 180, 75)
            else:
                color = QColor(128, 128, 128, 60)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 2, 2)
        painter.end()


class ParticipantAudioLevels(QWidget):
    """A participant's live VU meter: a bar per channel (one, or left and right) with its level in dBov,
    from the focus' RFC 6465 levels (our own: from our microphone)."""

    interval = 100   # ms

    def __init__(self, participant, parent=None):
        super(ParticipantAudioLevels, self).__init__(parent)
        self.participant = participant
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(4)
        self.rows = []
        self.none_label = QLabel(translate('sessions', 'No audio levels: the focus sends none for it (no RFC 6465 levels, or no <src-id> for its audio)'), self)
        self.none_label.setWordWrap(True)
        self.none_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.grid.addWidget(self.none_label, 0, 0, 1, 3)
        self.timer = QTimer(self)
        self.timer.setInterval(self.interval)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def _make_rows(self, count):
        for name, bar, value in self.rows:
            for widget in (name, bar, value):
                self.grid.removeWidget(widget)
                widget.deleteLater()
        self.rows = []
        names = [translate('sessions', 'Left'), translate('sessions', 'Right')] if count == 2 else [translate('sessions', 'Level')]
        metrics = self.fontMetrics()
        for index, text in enumerate(names[:count]):
            name = QLabel(text, self)
            bar = VUMeterBar(self)
            value = QLabel(self)
            value.setMinimumWidth(metrics.horizontalAdvance('-60 dBov') + 4)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.grid.addWidget(name, index + 1, 0)
            self.grid.addWidget(bar, index + 1, 1)
            self.grid.addWidget(value, index + 1, 2)
            self.rows.append((name, bar, value))

    def refresh(self):
        levels = self.participant.audio_levels
        self.none_label.setVisible(levels is None)
        if levels is None:
            if self.rows:
                self._make_rows(0)
            return
        if len(self.rows) != len(levels):
            self._make_rows(len(levels))
        for (name, bar, value), level in zip(self.rows, levels):
            bar.set_level(level)
            dbov = round((1.0 - level) * VU_FLOOR_DBOV)
            value.setText(translate('sessions', 'silent') if level <= 0 else f'-{dbov} dBov' if dbov else '0 dBov')


class ConferenceParticipantInfoDialog(QDialog):
    """What the conference server tells of a participant: a summary, then its conference-info payload.
    A window of its own, not modal: one per participant, several open at a time."""

    open_windows = {}   # the participant -> its window

    @classmethod
    def show_for(cls, item):
        window = cls.open_windows.get(item.participant)
        if window is None:
            window = cls.open_windows[item.participant] = cls(item)
        window.show()
        window.raise_()
        window.activateWindow()
        return window

    def __init__(self, item, parent=None):
        super(ConferenceParticipantInfoDialog, self).__init__(parent)
        participant = item.participant
        self.participant = participant
        self.setWindowFlags(Qt.WindowType.Window)     # a regular window: minimize, maximize, in the task bar
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setModal(False)
        self.setWindowTitle(translate('sessions', 'Participant info: %s') % (item.name or participant.uri))
        self.destroyed.connect(lambda *args, participant=participant: ConferenceParticipantInfoDialog.open_windows.pop(participant, None))
        layout = QVBoxLayout(self)
        rows = [(translate('sessions', 'Name'), item.name),
                (translate('sessions', 'Address'), participant.uri)]
        if participant.device_label:
            rows.append((translate('sessions', 'Device'), participant.device_label + (' ' + translate('sessions', '(this device)') if participant.this_device else '')))
        rows.append((translate('sessions', 'Media'), ', '.join(sorted(item.active_media)) or translate('sessions', 'none')))
        if participant.on_hold:
            rows.append((translate('sessions', 'State'), translate('sessions', 'on hold')))
        if participant.webrtc:
            rows.append((translate('sessions', 'Video room'), translate('sessions', 'yes (WebRTC)')))
        summary = QLabel(self)
        summary.setTextFormat(Qt.TextFormat.RichText)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary.setText('<table cellspacing="2">' + ''.join(f'<tr><td align="right"><b>{escape_html(label)}:</b>&nbsp;</td><td>{escape_html(str(value))}</td></tr>' for label, value in rows) + '</table>')
        layout.addWidget(summary)
        # its audio, live: what the focus tells of its level (with the SSRCs it sends them for)
        audio_title = QLabel(self)
        ssrcs = ', '.join(str(ssrc) for ssrc in sorted(participant.audio_ssrcs))
        audio_title.setText('<b>%s</b>' % escape_html(translate('sessions', 'Audio level')) + (f' <span style="color: gray">(SSRC {escape_html(ssrcs)})</span>' if ssrcs else ''))
        audio_title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(audio_title)
        self.audio_levels = ParticipantAudioLevels(participant, self)
        layout.addWidget(self.audio_levels)
        try:
            element = conference_info_element(participant)
            xml = conference_info_xml(element)
        except Exception as e:
            element, xml = None, f'{e!r}'
        # the properties to read, the payload as it came (pretty printed) behind them
        self.tabs = QTabWidget(self)
        self.tree = ConferenceInfoTree(element, self.tabs)
        self.tabs.addTab(self.tree, translate('sessions', 'Properties'))
        self.text = QPlainTextEdit(self.tabs)
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.highlighter = XMLHighlighter(self.text.document())
        self.text.setPlainText(xml)
        self.tabs.addTab(self.text, translate('sessions', 'XML'))
        layout.addWidget(self.tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        copy_button = buttons.addButton(translate('sessions', 'Copy'), QDialogButtonBox.ButtonRole.ActionRole)
        copy_button.setToolTip(translate('sessions', 'Copy the conference-info XML'))
        copy_button.clicked.connect(lambda: QApplication.clipboard().setText(self.text.toPlainText()))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        rows_count = sum(1 for _ in self._tree_items())
        width = min(self.tree.columnWidth(0) + max((self.tree.fontMetrics().horizontalAdvance(item.text(1)) for item in self._tree_items()), default=0) + 60, 900)
        height = min(self.tree.fontMetrics().lineSpacing() * 1.4 * (rows_count + 2), 600)
        self.resize(max(width, 460), int(height) + summary.sizeHint().height() + 110)

    def _tree_items(self):
        iterator = QTreeWidgetItemIterator(self.tree)
        while iterator.value() is not None:
            yield iterator.value()
            iterator += 1


class ConferenceParticipantListView(QListView, ColorHelperMixin):
    def __init__(self, parent=None):
        super(ConferenceParticipantListView, self).__init__(parent)
        self.setItemDelegate(ConferenceParticipantDelegate(self))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.context_menu = QMenu(self)
        self.actions = ContextMenuActions()
        self.paint_drop_indicator = False

    def setModel(self, model):
        selection_model = self.selectionModel()
        if selection_model is not None:
            selection_model.deleteLater()
        super(ConferenceParticipantListView, self).setModel(model)

    def contextMenuEvent(self, event):
        index = self.indexAt(event.pos())
        model = self.model()
        if not index.isValid() or model is None:
            return
        item = index.data(Qt.ItemDataRole.UserRole)
        session = getattr(model, 'session', None)
        menu = self.context_menu
        menu.clear()
        remove = menu.addAction(translate('sessions', 'Remove from conference'), lambda: ConferenceParticipantDelegate.remove_participant(self, item, session))
        remove.setEnabled(ConferenceParticipantDelegate.can_remove(item, session))
        menu.addSeparator()
        info = menu.addAction(translate('sessions', 'Info'), lambda: ConferenceParticipantInfoDialog.show_for(item))
        info.setEnabled(item.participant.conference_info is not None)
        menu.exec(event.globalPos())

    def hideEvent(self, event):
        self.context_menu.hide()

    def paintEvent(self, event):
        super(ConferenceParticipantListView, self).paintEvent(event)
        if self.paint_drop_indicator:
            rect = self.viewport().rect()  # or should this be self.contentsRect() ? -Dan
            # color = QColor('#b91959')
            # color = QColor('#00aaff')
            # color = QColor('#55aaff')
            # color = QColor('#00aa00')
            # color = QColor('#aa007f')
            # color = QColor('#dd44aa')
            color = QColor('#aa007f')
            pen_color = self.color_with_alpha(color, 120)
            brush_color = self.color_with_alpha(color, 10)
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(brush_color)
            painter.setPen(QPen(pen_color, 1.6))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 3, 3)
            painter.end()

    def dragEnterEvent(self, event):
        model = self.model()
        accepted_mime_types = set(model.accepted_mime_types)
        provided_mime_types = set(event.mimeData().formats())
        acceptable_mime_types = accepted_mime_types & provided_mime_types
        if not acceptable_mime_types:
            event.ignore()
        else:
            event.accept()

    def dragLeaveEvent(self, event):
        super(ConferenceParticipantListView, self).dragLeaveEvent(event)
        self.paint_drop_indicator = False
        self.viewport().update()

    def dragMoveEvent(self, event):
        super(ConferenceParticipantListView, self).dragMoveEvent(event)

        model = self.model()
        mime_data = event.mimeData()

        for mime_type in model.accepted_mime_types:
            if mime_data.hasFormat(mime_type):
                handler = getattr(self, '_DH_%s' % mime_type.replace('/', ' ').replace('-', ' ').title().replace(' ', ''))
                handler(event)
                self.viewport().update()
                break
        else:
            event.ignore()

    def dropEvent(self, event):
        model = self.model()
        if model.handleDroppedData(event.mimeData(), event.dropAction(), self.indexAt(event.position().toPoint())):
            event.accept()
        super(ConferenceParticipantListView, self).dropEvent(event)
        self.paint_drop_indicator = False
        self.viewport().update()

    def _DH_ApplicationXBlinkContactList(self, event):
        event.accept(self.viewport().rect())
        self.paint_drop_indicator = True

    def _DH_ApplicationXBlinkContactUriList(self, event):
        event.accept(self.viewport().rect())
        self.paint_drop_indicator = True

    def _DH_TextUriList(self, event):
        event.ignore(self.viewport().rect())
        # event.accept(self.viewport().rect())
        # self.paint_drop_indicator = True


# Session management
#

class DialogSlots(object):
    def __init__(self, iterable):
        self.all = set(iterable)
        self.used = set()

    def reserve(self):
        try:
            slot = min(self.all - self.used)
        except ValueError:
            return None
        else:
            self.used.add(slot)
            return slot

    def release(self, slot):
        if slot is not None:
            self.used.remove(slot)


class IncomingDialogBase(QDialog):
    _slots = DialogSlots(list(range(1, 100)))

    slot = None

    def _init_theme(self):
        # the .ui files draw a light panel (#f8f8f8 frame, #444444/#7f7f7f labels); keep them to derive the dark look
        self._ui_frame_style_sheet = self.frame.styleSheet()
        self._ui_label_palettes = {label: QPalette(label.palette()) for label in self.findChildren(QLabel) if label.testAttribute(Qt.WidgetAttribute.WA_SetPalette)}
        self.apply_theme()
        follow_theme(self)

    def apply_theme(self):
        dark = is_dark_theme()
        style_sheet = self._ui_frame_style_sheet
        if dark:
            palette = QApplication.palette()
            background = ColorUtils.mix(palette.color(QPalette.ColorRole.Window), palette.color(QPalette.ColorRole.WindowText), 0.06)
            style_sheet = style_sheet.replace('#f8f8f8', background.name()).replace('#545454', '#7a7a7a')
        self.frame.setStyleSheet(style_sheet)
        for label, ui_palette in self._ui_label_palettes.items():
            palette = QPalette(ui_palette)
            if dark:
                application_palette = QApplication.palette()
                for color_group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
                    color = secondary_text_color(application_palette, color_group)
                    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text):
                        palette.setColor(color_group, role, color)
            label.setPalette(palette)

    def showEvent(self, event):
        if not event.spontaneous():
            self.slot = slot = self._slots.reserve()

            blink = QApplication.instance()
            # on the screen the main window is on (the last one it was on while hidden), where the user works
            screen = blink.main_window.screen() or blink.primaryScreen()
            screen_geometry = screen.geometry()
            available_geometry = screen.availableGeometry()
            window_frame_size = blink.main_window.frameSize() - blink.main_window.size()

            width = limit(self.sizeHint().width(), min=self.minimumSize().width(), max=min(self.maximumSize().width(), available_geometry.width() - window_frame_size.width()))
            height = limit(self.sizeHint().height(), min=self.minimumSize().height(), max=min(self.maximumSize().height(), available_geometry.height() - window_frame_size.height()))
            total_width = width + window_frame_size.width()
            total_height = height + window_frame_size.height()

            x = int(limit(screen_geometry.center().x() - total_width / 2, min=available_geometry.left(), max=available_geometry.right() - total_width))
            if slot is None:
                y = -1
            elif slot % 2 == 0:
                y = int(screen_geometry.center().y() + (slot-1) * total_height / 2)
            else:
                y = int(screen_geometry.center().y() - slot * total_height / 2)

            if not available_geometry.top() <= y <= available_geometry.bottom() - total_height:
                # no free slot left on that screen: stack in its middle rather than let the window manager pick a screen
                y = int(limit(screen_geometry.center().y() - total_height / 2, min=available_geometry.top(), max=available_geometry.bottom() - total_height))
            self.setGeometry(x, y, width, height)

    def hideEvent(self, event):
        if not event.spontaneous():
            self._slots.release(self.slot)
            self.slot = None


ui_class, base_class = load_ui_type('incoming_dialog.ui')


class IncomingDialog(IncomingDialogBase, ui_class):
    def __init__(self, parent=None):
        super(IncomingDialog, self).__init__(parent)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        with Resources.directory:
            self.setupUi(self)
        self._init_theme()
        default_font_size = self.uri_label.fontInfo().pointSizeF()
        name_font_size = limit(default_font_size + 3, max=14)
        note_font_size = limit(default_font_size - 1, max=9)
        font = self.username_label.font()
        font.setPointSizeF(name_font_size)
        self.username_label.setFont(font)
        font = self.note_label.font()
        font.setPointSizeF(note_font_size)
        self.note_label.setFont(font)
        self.reject_mode = 'ignore'
        self.slot = None
        for stream in self.streams:
            stream.toggled.connect(self._update_accept_button)
            stream.hidden.connect(self._update_streams_layout)
            stream.shown.connect(self._update_streams_layout)
        self.busy_button.released.connect(self._set_busy_mode)
        self.reject_button.released.connect(self._set_reject_mode)
        self.screensharing_stream.hidden.connect(self.screensharing_label.hide)
        self.screensharing_stream.shown.connect(self.screensharing_label.show)
        self.auto_answer_label.setText(translate('incoming_dialog', 'Auto-answer is inactive'))
        self.auto_answer_label.hide()
        self.auto_answer_interval = None
        self._auto_answer_timer = None
        self.passed_time = 0
        self.auto_answer_confirmed = False

    def show(self, activate=True):
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        super(IncomingDialog, self).show()

    def show_stereo(self, answered_in_stereo):
        """The caller offers stereo (Opus stereo=1): the stereo symbol next to the audio button, in the accent color
        when the call is answered in stereo, greyed out when in mono (blink/stereo.py)."""
        label = QLabel(self)
        label.setFixedSize(32, 32)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        role = QPalette.ColorRole.Highlight if answered_in_stereo else QPalette.ColorRole.PlaceholderText
        label.setPixmap(stereo_pixmap(self.palette().color(role), 26, self.devicePixelRatioF()))
        if answered_in_stereo:
            label.setToolTip(translate('incoming_dialog', 'Stereo call: answered in stereo (Opus stereo, no echo cancellation: use a headset)'))
        else:
            label.setToolTip(translate('incoming_dialog', 'The caller offers stereo, answered in mono (Enable Stereo Mode is off, or another call is in progress)'))
        self.stream_icon_layout.insertWidget(self.stream_icon_layout.indexOf(self.audio_stream), label)
        self.stereo_label = label

    @property
    def streams(self):
        return self.audio_stream, self.chat_stream, self.screensharing_stream, self.video_stream

    @property
    def accepted_streams(self):
        return [stream for stream in self.streams if stream.in_use and stream.accepted]

    def _set_busy_mode(self):
        self.reject_mode = 'busy'

    def _set_reject_mode(self):
        self.reject_mode = 'reject'

    def _update_accept_button(self):
        was_enabled = self.accept_button.isEnabled()
        self.accept_button.setEnabled(len(self.accepted_streams) > 0)
        if self.accept_button.isEnabled() != was_enabled:
            self.accept_button.setFocus()

    def setAutoAnswer(self, interval):
        self.auto_answer_interval = interval
        self._auto_answer_timer = QTimer()
        self._auto_answer_timer.setInterval(1000)
        self._auto_answer_timer.timeout.connect(self._update_auto_answer)
        self._auto_answer_timer.start()
        self.auto_answer_label.setText(translate('incoming_dialog', 'Auto answer in %d seconds') % interval)
        self.auto_answer_label.show()

    def _update_auto_answer(self):
        self.passed_time = self.passed_time + 1
        remaining_time = self.auto_answer_interval - self.passed_time
        self.auto_answer_label.setText(translate('incoming_dialog', 'Auto answer in %d seconds') % remaining_time) 
        if remaining_time == 0:
            self._auto_answer_timer.stop()
            self.hide()

    def _update_streams_layout(self):
        invitation = getattr(self, 'invitation', None)
        if invitation:
            # a conference invitation: what it is, whatever the media (refusing one still works by its icon)
            multiple = len([stream for stream in self.streams if stream.in_use]) > 1
            for stream in (self.audio_stream, self.chat_stream, self.screensharing_stream, self.video_stream):
                stream.active = multiple
            self.note_label.setText(invitation)
            self._update_accept_button()
            return
        if len([stream for stream in self.streams if stream.in_use]) > 1:
            self.audio_stream.active = True
            self.chat_stream.active = True
            self.screensharing_stream.active = True
            self.video_stream.active = True
            self.note_label.setText(translate('incoming_dialog', 'To refuse a media type click its icon'))
        else:
            self.audio_stream.active = False
            self.chat_stream.active = False
            self.screensharing_stream.active = False
            self.video_stream.active = False
            if self.audio_stream.in_use:
                self.note_label.setText(translate('incoming_dialog', 'Audio call'))
            elif self.chat_stream.in_use:
                self.note_label.setText(translate('incoming_dialog', 'Chat session'))
            elif self.video_stream.in_use:
                self.note_label.setText(translate('incoming_dialog', 'Video call'))
            elif self.screensharing_stream.in_use:
                self.note_label.setText(translate('incoming_dialog', 'Screen sharing request'))
            else:
                self.note_label.setText('')
        self._update_accept_button()


del ui_class, base_class


def _conference_inviter(session):
    """(contact, address) of who invited us, for an INVITE from a conference focus that carries
    Referred-By (RFC 3892, SylkServer's focus sets it from the REFER), or None."""
    from blink.contacts import URIUtils
    from blink.conference import is_conference_uri
    referred_by = getattr(getattr(session, 'transfer_info', None), 'referred_by', None)
    if not referred_by:
        return None
    if not (getattr(session, 'remote_focus', False) or is_conference_uri(str(session.remote_identity.uri), getattr(session, 'account', None))):
        return None
    text = referred_by.decode() if isinstance(referred_by, bytes) else str(referred_by)
    match = re.search(r'<([^>]+)>', text)
    uri = (match.group(1) if match else text.split(';', 1)[0]).strip()
    uri = re.sub(r'^sips?:', '', uri).split(';', 1)[0]
    if '@' not in uri:
        return None
    contact, contact_uri = URIUtils.find_contact(uri)
    return contact, uri


class IncomingRequest(QObject):
    finished = pyqtSignal(object)
    accepted = pyqtSignal(object)
    rejected = pyqtSignal(object, str)

    def __init__(self, dialog, session, contact, contact_uri, proposal=False, audio_stream=None, video_stream=None, chat_stream=None, screensharing_stream=None):
        super(IncomingRequest, self).__init__()
        self.dialog = dialog
        self.session = session
        self.contact = contact
        self.contact_uri = contact_uri
        self.proposal = proposal
        self.audio_stream = audio_stream
        self.video_stream = video_stream
        self.chat_stream = chat_stream
        self.screensharing_stream = screensharing_stream
        self._auto_answer_timer = None

        if proposal:
            self.dialog.setWindowTitle(translate('incoming_dialog', 'Incoming Session Update'))
            self.dialog.busy_button.hide()
        else:
            self.dialog.setWindowTitle(translate('incoming_dialog', 'Incoming Session Request'))
        address = '%s@%s' % (session.remote_identity.uri.user, session.remote_identity.uri.host)
        self.dialog.uri_label.setText(address)
        self.dialog.username_label.setText(contact.name or session.remote_identity.display_name or address)
        if audio_stream is not None and getattr(audio_stream, 'offered_stereo', False):
            # the SDK is already in stereo when the call will be answered in stereo (StereoCalls.incoming)
            self.dialog.show_stereo(bool(getattr(SIPSimpleSettings().audio, 'stereo', False)))
        # a conference focus calling because someone invited us (REFER): shown as that person
        # inviting us to the room, from the Referred-By the focus copies into its INVITE
        inviter = None if proposal else _conference_inviter(session)
        if inviter is not None:
            inviter_contact, inviter_address = inviter
            room = address.partition('@')[0]
            self.dialog.setWindowTitle(translate('incoming_dialog', 'Conference Invitation'))
            self.dialog.uri_label.setText(inviter_address)
            self.dialog.username_label.setText(inviter_contact.name if inviter_contact.type != 'dummy' else inviter_address)
            self.dialog.invitation = translate('incoming_dialog', 'invites you to conference %s') % room
            self.dialog.setToolTip(translate('incoming_dialog', 'Conference %s, invited by %s') % (address, inviter_address))
        settings = SIPSimpleSettings()

        auto_answer_interval = 0

        if settings.sip.auto_answer and settings.sip.auto_answer_interval and session.account.sip.auto_answer:
            if session.account is BonjourAccount():
                auto_answer_interval = settings.sip.auto_answer_interval
            else:
                if hasattr(contact.settings, 'auto_answer'):
                    if contact.settings.auto_answer:
                        auto_answer_interval = settings.sip.auto_answer_interval

        if auto_answer_interval > 0:
            self.dialog.setAutoAnswer(auto_answer_interval)
            self._auto_answer_timer = QTimer()
            self._auto_answer_timer.setInterval(auto_answer_interval * 1000)
            self._auto_answer_timer.setSingleShot(True)
            self._auto_answer_timer.timeout.connect(self._auto_answer)
            self._auto_answer_timer.start()

        # local no-answer guard: if the CANCEL / session failure never reaches us the panel would otherwise ring forever
        self._timeout_timer = QTimer()
        self._timeout_timer.setInterval(self.timeout * 1000)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._timed_out)
        if self._auto_answer_timer is None:
            self._timeout_timer.start()

        from blink.contacts import contact_avatar_pixmap
        if inviter is not None:
            self.dialog.user_icon.setPixmap(contact_avatar_pixmap(inviter[0], 48, display_name=inviter[1]))
        else:
            self.dialog.user_icon.setPixmap(contact_avatar_pixmap(contact, 48, display_name=session.remote_identity.display_name))
        self.dialog.audio_stream.setVisible(self.audio_stream is not None)
        self.dialog.video_stream.setVisible(self.video_stream is not None)
        self.dialog.chat_stream.setVisible(self.chat_stream is not None)
        self.dialog.screensharing_stream.setVisible(self.screensharing_stream is not None)
        if inviter is not None:
            self.dialog._update_streams_layout()     # the note says the invitation
        if self.screensharing_stream is not None:
            if self.screensharing_stream.handler.type == 'active':
                self.dialog.screensharing_label.setText(translate('incoming_dialog', 'is offering screen sharing'))
            else:
                self.dialog.screensharing_label.setText(translate('incoming_dialog', 'is asking to share your screen'))
                # self.dialog.screensharing_stream.accepted = bool(proposal)


        self.dialog.finished.connect(self._SH_DialogFinished)

    def __eq__(self, other):
        return self is other

    def __ne__(self, other):
        return self is not other

    def __lt__(self, other):
        return self.priority < other.priority

    def __le__(self, other):
        return self.priority <= other.priority

    def __gt__(self, other):
        return self.priority > other.priority

    def __ge__(self, other):
        return self.priority >= other.priority

    @property
    def accepted_streams(self):
        streams = []
        if self.audio_accepted:
            streams.append(self.audio_stream)
        if self.video_accepted:
            streams.append(self.video_stream)
        if self.chat_accepted:
            streams.append(self.chat_stream)
        if self.screensharing_accepted:
            streams.append(self.screensharing_stream)
        return streams

    @property
    def audio_accepted(self):
        return self.dialog.audio_stream.in_use and self.dialog.audio_stream.accepted

    @property
    def video_accepted(self):
        return self.dialog.video_stream.in_use and self.dialog.video_stream.accepted

    @property
    def chat_accepted(self):
        return self.dialog.chat_stream.in_use and self.dialog.chat_stream.accepted

    @property
    def screensharing_accepted(self):
        return self.dialog.screensharing_stream.in_use and self.dialog.screensharing_stream.accepted

    @property
    def priority(self):
        if self.audio_stream:
            return 0
        elif self.video_stream:
            return 1
        elif self.screensharing_stream:
            return 2
        elif self.chat_stream:
            return 3
        else:
            return sys.maxsize

    @property
    def stream_types(self):
        return {stream.type for stream in (self.audio_stream, self.video_stream, self.screensharing_stream, self.chat_stream) if stream is not None}

    timeout = 60    # seconds an unanswered request (call or proposal) may ring before it's refused locally

    def _auto_answer(self):
        self._SH_DialogFinished(QDialog.DialogCode.Accepted)

    def _timed_out(self):
        if self not in SessionManager().incoming_requests:
            return    # already removed (remote cancel, answered, ...): the dialog was hidden then
        self.dialog.reject_mode = 'timeout'
        self.dialog.reject()    # finished(Rejected) -> _SH_DialogFinished

    def _SH_DialogFinished(self, result):
        if self._auto_answer_timer and self._auto_answer_timer.isActive():
            self._auto_answer_timer.stop()
        if self._timeout_timer.isActive():
            self._timeout_timer.stop()

        self.finished.emit(self)
        if result == QDialog.DialogCode.Accepted:
            self.accepted.emit(self)
        elif result == QDialog.DialogCode.Rejected:
            self.rejected.emit(self, self.dialog.reject_mode)


ui_class, base_class = load_ui_type('incoming_filetransfer_dialog.ui')


class IncomingFileTransferDialog(IncomingDialogBase, ui_class):
    def __init__(self, parent=None):
        super(IncomingFileTransferDialog, self).__init__(parent)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        with Resources.directory:
            self.setupUi(self)
        self._init_theme()
        default_font_size = self.uri_label.fontInfo().pointSizeF()
        name_font_size = limit(default_font_size + 3, max=14)
        font = self.username_label.font()
        font.setPointSizeF(name_font_size)
        self.username_label.setFont(font)
        self.slot = None
        self.reject_mode = 'ignore'
        self.reject_button.released.connect(self._set_reject_mode)

    def show(self, activate=True):
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        super(IncomingFileTransferDialog, self).show()

    def _set_reject_mode(self):
        self.reject_mode = 'reject'


del ui_class, base_class


class IncomingFileTransferRequest(QObject):
    finished = pyqtSignal(object)
    accepted = pyqtSignal(object)
    rejected = pyqtSignal(object, str)

    priority = 4
    stream_types = {'file-transfer'}

    def __init__(self, dialog, contact, contact_uri, session, stream):
        super(IncomingFileTransferRequest, self).__init__()
        self.dialog = dialog
        self.contact = contact
        self.contact_uri = contact_uri
        self.session = session
        self.stream = stream

        self.dialog.uri_label.setText(contact_uri.uri)
        self.dialog.username_label.setText(contact.name)
        from blink.contacts import contact_avatar_pixmap
        self.dialog.user_icon.setPixmap(contact_avatar_pixmap(contact, 48, display_name=session.remote_identity.display_name))
        filename = os.path.basename(self.stream.file_selector.name)
        size = self.stream.file_selector.size
        if size:
            self.dialog.file_label.setText(translate('incoming_filetransfer_dialog', 'File: %s (%s)') % (filename, FileSizeFormatter.format(size)))
        else:
            self.dialog.file_label.setText(translate('incoming_filetransfer_dialog', 'File: %s') % filename)

        self.dialog.finished.connect(self._SH_DialogFinished)

    def __eq__(self, other):
        return self is other

    def __ne__(self, other):
        return self is not other

    def __lt__(self, other):
        return self.priority < other.priority

    def __le__(self, other):
        return self.priority <= other.priority

    def __gt__(self, other):
        return self.priority > other.priority

    def __ge__(self, other):
        return self.priority >= other.priority

    def _SH_DialogFinished(self, result):
        self.finished.emit(self)
        if result == QDialog.DialogCode.Accepted:
            self.accepted.emit(self)
        elif result == QDialog.DialogCode.Rejected:
            self.rejected.emit(self, self.dialog.reject_mode)


ui_class, base_class = load_ui_type('incoming_calltransfer_dialog.ui')


class IncomingCallTransferDialog(IncomingDialogBase, ui_class):
    def __init__(self, parent=None):
        super(IncomingCallTransferDialog, self).__init__(parent)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        with Resources.directory:
            self.setupUi(self)
        self._init_theme()
        default_font_size = self.uri_label.fontInfo().pointSizeF()
        name_font_size = limit(default_font_size + 3, max=14)
        font = self.username_label.font()
        font.setPointSizeF(name_font_size)
        self.username_label.setFont(font)
        self.slot = None
        self.reject_mode = 'reject'

    def show(self, activate=True):
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        super(IncomingCallTransferDialog, self).show()

del ui_class, base_class


class IncomingCallTransferRequest(QObject):
    finished = pyqtSignal(object)
    accepted = pyqtSignal(object)
    rejected = pyqtSignal(object, str)

    priority = 0
    stream_types = {'audio'}

    def __init__(self, dialog, contact, contact_uri, blink_session):
        super(IncomingCallTransferRequest, self).__init__()
        self.dialog = dialog
        self.contact = contact
        self.contact_uri = contact_uri
        self.session = blink_session.sip_session

        self.dialog.uri_label.setText(contact_uri.uri)
        self.dialog.username_label.setText(contact.name)
        from blink.contacts import contact_avatar_pixmap
        self.dialog.user_icon.setPixmap(contact_avatar_pixmap(contact, 48))
        self.dialog.transfer_label.setText(translate('incoming_calltransfer_dialog', 'transfer requested by {}').format(blink_session.contact.name or blink_session.contact_uri.uri))

        self.dialog.finished.connect(self._SH_DialogFinished)

    def __eq__(self, other):
        return self is other

    def __ne__(self, other):
        return self is not other

    def __lt__(self, other):
        return self.priority < other.priority

    def __le__(self, other):
        return self.priority <= other.priority

    def __gt__(self, other):
        return self.priority > other.priority

    def __ge__(self, other):
        return self.priority >= other.priority

    def _SH_DialogFinished(self, result):
        self.finished.emit(self)
        if result == QDialog.DialogCode.Accepted:
            self.accepted.emit(self)
        elif result == QDialog.DialogCode.Rejected:
            self.rejected.emit(self, self.dialog.reject_mode)


ui_class, base_class = load_ui_type('conference_dialog.ui')


from PyQt6.QtWidgets import QListWidget as _QListWidget


class ConferenceInviteList(_QListWidget):
    """The people to invite: contacts (or one address of a contact) dropped from the contact list."""

    inviteesDropped = pyqtSignal(object)      # [(key, name)]

    mime_types = ('application/x-blink-contact-list', 'application/x-blink-contact-uri-list', 'text/uri-list')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setDragDropMode(_QListWidget.DragDropMode.DropOnly)

    def _accepts(self, mime_data):
        return any(mime_data.hasFormat(mime_type) for mime_type in self.mime_types)

    def dragEnterEvent(self, event):
        if self._accepts(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._accepts(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        invitees = self.decode(event.mimeData())
        if invitees:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.inviteesDropped.emit(invitees)
        else:
            event.ignore()

    @staticmethod
    def _key(uri):
        uri = getattr(uri, 'uri', uri)
        return re.sub('^sips?:', '', str(uri or '')).strip()

    @classmethod
    def decode(cls, mime_data):
        invitees = []
        try:
            if mime_data.hasFormat('application/x-blink-contact-uri-list'):
                contact, contact_uris = pickle.loads(bytes(mime_data.data('application/x-blink-contact-uri-list')))
                name = getattr(contact, 'name', '') or ''
                invitees.extend((cls._key(contact_uri.uri), name) for contact_uri in contact_uris)
            elif mime_data.hasFormat('application/x-blink-contact-list'):
                for contact in pickle.loads(bytes(mime_data.data('application/x-blink-contact-list'))):
                    if getattr(contact, 'type', None) == 'bonjour':
                        continue
                    invitees.append((cls._key(contact.uri), getattr(contact, 'name', '') or ''))
            elif mime_data.hasUrls():
                invitees.extend((cls._key(url.toString()), '') for url in mime_data.urls() if url.scheme() in ('sip', 'sips'))
        except Exception as e:
            ActivityLog().warning(f'[conference] Cannot read the dropped contacts: {e}')
            return []
        return [(key, name if name != key else '') for key, name in invitees if key]

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count() == 0:
            painter = QPainter(self.viewport())
            painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
            painter.drawText(self.viewport().rect().adjusted(8, 8, -8, -8), Qt.AlignmentFlag.AlignCenter.value | Qt.TextFlag.TextWordWrap.value,
                             translate('conference_dialog', 'Drop contacts here or click Add...'))
            painter.end()


class ConferenceDialog(base_class, ui_class):
    """Join Conference: a room (any name, or a full user@domain conference address; a new
    random number is in the field when the dialog opens), audio and/or chat, and, as on macOS, the people to
    invite: chosen with the Forward selector or dragged from the contact list, invited
    (REFER to the conference) once the session to the room is connected.

    podcast: Join Podcast, the same dialog without the invitations and the profiles: the room's audio in stereo over
    WebRTC (never SIP), its chat over MSRP, Video the one choice, Do Not Disturb while on air (blink.podcast)."""

    def __init__(self, parent=None, podcast=False):
        super(ConferenceDialog, self).__init__(parent)
        self.podcast = podcast
        self._key = 'podcast_dialog' if podcast else 'conference_dialog'     # its geometry kept apart: it is shorter
        self._webrtc_room = False       # the room in the field can be joined over WebRTC (a podcast needs it)
        with Resources.directory:
            self.setupUi(self)
        from PyQt6.QtWidgets import QHBoxLayout, QListWidget, QPushButton, QVBoxLayout, QWidget
        from blink.messagepane.forward import ConversationRowDelegate
        self.room_button.lineEdit().setPlaceholderText(translate('conference_dialog', 'Room or user@domain'))
        from blink.webrtc import recent_rooms
        self.room_button.addItems(recent_rooms()[:self.room_button.maxCount()])     # the rooms joined before
        self._audio_text = self.audio_button.text()
        self._requirements_text = None
        # rooms of other domains: their SylkServer is looked up as the room is typed or pasted,
        # and Join waits for the answer (host: 'pending', a RoomTarget, or None for none found)
        self._room_targets = {}
        self._multiple_feeds = False    # the room's gateway takes more than one video of ours (multiple-video-feeds)
        self._features_url = None       # the gateway that is about
        self._checked_keys = None       # the checked video lines while the dialog is open (kept when the list is rebuilt)
        self._applying_profile = False
        self._lookup_timer = QTimer(self)
        self._lookup_timer.setSingleShot(True)
        self._lookup_timer.setInterval(400)
        self._lookup_timer.timeout.connect(self._lookup_room)
        # the media: audio and video; the room's chat is always joined, there is nothing to choose
        from PyQt6.QtWidgets import QCheckBox
        self.video_button = QCheckBox(translate('conference_dialog', 'Video'), self)
        self.video_button.setChecked(False)
        # Chat first, always on (checked, not changeable), then Audio and Video
        self.media_layout.removeWidget(self.chat_button)
        self.media_layout.insertWidget(0, self.chat_button)
        self.media_layout.insertWidget(self.media_layout.indexOf(self.audio_button) + 1, self.video_button)
        self.chat_button.setChecked(True)
        self.chat_button.setEnabled(False)
        self.chat_button.setToolTip(translate('conference_dialog', 'The room\'s chat is always joined'))
        # the people to invite, where the spacer was
        spacer = self.grid_layout.itemAtPosition(2, 0)     # uic does not keep spacers as attributes
        if spacer is not None and spacer.spacerItem() is not None:
            self.grid_layout.removeItem(spacer)
        self.invite_label = QLabel(translate('conference_dialog', 'Invite:'), self)
        self.invite_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self.grid_layout.addWidget(self.invite_label, 3, 0)
        invite_layout = QVBoxLayout()
        invite_layout.setSpacing(4)
        self.invite_list = ConferenceInviteList(self)
        self.invite_list.inviteesDropped.connect(self._add_invitees)
        self.invite_list.setMinimumHeight(70)
        self.invite_list.setAlternatingRowColors(True)
        self.invite_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.invite_list.setItemDelegate(ConversationRowDelegate(self.invite_list))
        invite_layout.addWidget(self.invite_list, 1)
        invite_buttons = QHBoxLayout()
        self.invite_add_button = QPushButton(translate('conference_dialog', 'Add...'), self)
        self.invite_add_button.setAutoDefault(False)
        self.invite_remove_button = QPushButton(translate('conference_dialog', 'Remove'), self)
        self.invite_remove_button.setAutoDefault(False)
        self.invite_remove_button.setEnabled(False)
        invite_buttons.addWidget(self.invite_add_button)
        invite_buttons.addWidget(self.invite_remove_button)
        invite_buttons.addStretch(1)
        invite_layout.addLayout(invite_buttons)
        self.grid_layout.addLayout(invite_layout, 3, 1)
        self.grid_layout.setRowStretch(3, 1)
        self.grid_layout.setRowStretch(2, 2)       # the videos get twice the height the people to invite get
        # with Video: the videos we publish, one per line, checked to be published: the cameras of this
        # computer (the first checked one is our camera, the others extra videos) and the network cameras
        # added before (blink.webrtc.extravideo); rows: 2 these, 3 invite, 5 the buttons, 6 the requirements
        self.grid_layout.removeItem(self.button_box_layout)
        self.grid_layout.addLayout(self.button_box_layout, 5, 0, 1, 2)
        # profiles: the room, its media and videos, and the people to invite, saved under a name, next to Join
        from PyQt6.QtWidgets import QComboBox
        self.profile_combo = QComboBox(self)
        self.profile_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.profile_combo.setMinimumContentsLength(12)
        self.profile_combo.setToolTip(translate('conference_dialog', 'A saved composition: the room, audio and video, the videos published and the people invited'))
        self.profile_combo.activated.connect(self._SH_ProfileActivated)
        self.profile_save_button = QPushButton(translate('conference_dialog', 'Save...'), self)
        self.profile_save_button.setAutoDefault(False)
        self.profile_save_button.setToolTip(translate('conference_dialog', 'Save what is here as a profile (a new one, or the one chosen, changed)'))
        self.profile_save_button.clicked.connect(self._SH_ProfileSaveClicked)
        self.profile_delete_button = QPushButton(translate('conference_dialog', 'Delete'), self)
        self.profile_delete_button.setAutoDefault(False)
        self.profile_delete_button.clicked.connect(self._SH_ProfileDeleteClicked)
        self.profile_label = QLabel(translate('conference_dialog', 'Profile:'), self)
        for position, widget in enumerate((self.profile_label, self.profile_combo, self.profile_save_button, self.profile_delete_button)):
            self.button_box_layout.insertWidget(position, widget)
        self.video_sources_label = QLabel(translate('conference_dialog', 'Publish:'), self)
        self.video_sources_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self.grid_layout.addWidget(self.video_sources_label, 2, 0)
        self.video_sources_widget = QWidget(self)
        sources_layout = QVBoxLayout(self.video_sources_widget)
        sources_layout.setContentsMargins(0, 0, 0, 0)
        sources_layout.setSpacing(4)
        self.video_sources = QListWidget(self.video_sources_widget)
        self.video_sources.setToolTip(translate('conference_dialog', 'The checked videos are published to the conference: the first camera is yours, '
                                                                     'the others appear under your name. Double click a network camera to rename it'))
        sources_layout.addWidget(self.video_sources)
        source_buttons = QHBoxLayout()
        self.video_source_add_button = QPushButton(translate('conference_dialog', 'Add network camera...'), self.video_sources_widget)
        self.video_source_add_button.setAutoDefault(False)
        self.video_source_add_button.setToolTip(translate('conference_dialog', 'An RTSP camera: found on your network (ONVIF, Bonjour) or by its address, tested or not'))
        self.video_source_remove_button = QPushButton(translate('conference_dialog', 'Forget'), self.video_sources_widget)
        self.video_source_remove_button.setAutoDefault(False)
        self.video_source_remove_button.setEnabled(False)
        source_buttons.addWidget(self.video_source_add_button)
        source_buttons.addWidget(self.video_source_remove_button)
        source_buttons.addStretch(1)
        sources_layout.addLayout(source_buttons)
        # Follow me (blink.webrtc.tracker.FollowMe, the one setting): the cameras we bring with PTZ keep us in the picture
        from PyQt6.QtWidgets import QComboBox
        from blink.webrtc.tracker import FOLLOW_CHOICES, follow_choice, set_follow_choice
        follow_row = QHBoxLayout()
        follow_label = QLabel(translate('conference_dialog', 'Follow me:'), self.video_sources_widget)
        self.follow_me_combo = QComboBox(self.video_sources_widget)
        for choice, label in FOLLOW_CHOICES:
            self.follow_me_combo.addItem(translate('conference_dialog', label), choice)
        self.follow_me_combo.setCurrentIndex(max(0, self.follow_me_combo.findData(follow_choice())))
        tip = translate('conference_dialog', 'Your cameras with pan and tilt (PTZ), the one you send and those you add, turn to keep you in the picture: '
                                             'off, or how quickly. What the conference shows and its audio are not changed. D in the conference turns it on or off')
        follow_label.setToolTip(tip)
        self.follow_me_combo.setToolTip(tip)
        self.follow_me_combo.currentIndexChanged.connect(lambda index: set_follow_choice(self.follow_me_combo.itemData(index)))
        follow_row.addWidget(follow_label)
        follow_row.addWidget(self.follow_me_combo)
        follow_row.addStretch(1)
        sources_layout.addLayout(follow_row)
        self.grid_layout.addWidget(self.video_sources_widget, 2, 1)
        self.video_sources_label.hide()
        self.video_sources_widget.hide()
        self.video_source_add_button.clicked.connect(self._SH_VideoSourceAddClicked)
        self.video_source_remove_button.clicked.connect(self._SH_VideoSourceRemoveClicked)
        self.video_sources.itemChanged.connect(self._SH_VideoSourceChanged)
        self.video_sources.currentItemChanged.connect(lambda item, previous: self.video_source_remove_button.setEnabled(item is not None and (item.data(Qt.ItemDataRole.UserRole) or {}).get('kind') == 'rtsp'))
        self.video_button.toggled.connect(self._update_video_sources)
        self.video_sources.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.video_sources.customContextMenuRequested.connect(self._SH_VideoSourceMenu)
        # under the buttons: what conferencing needs
        self.requirements_label = QLabel(translate('conference_dialog', 'Conferencing requires a server running MSRP switch RFC 7701. '
                                                   'You can deploy a free server from <a href="https://sylkserver.com">sylkserver.com</a>'), self)
        self.requirements_label.setWordWrap(True)
        self.requirements_label.setTextFormat(Qt.TextFormat.RichText)
        self.requirements_label.setOpenExternalLinks(True)
        self.requirements_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        font = self.requirements_label.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.9)
        self.requirements_label.setFont(font)
        self.requirements_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self._requirements_text = self.requirements_label.text()
        self.grid_layout.addWidget(self.requirements_label, 6, 0, 1, 2)
        self.invite_add_button.clicked.connect(self._SH_InviteAddButtonClicked)
        self.invite_remove_button.clicked.connect(self._SH_InviteRemoveButtonClicked)
        self.invite_list.itemSelectionChanged.connect(lambda: self.invite_remove_button.setEnabled(bool(self.invite_list.selectedItems())))
        self._inviters = set()
        # room for everything: the .ui minimum (330x150) was for the room and media rows only
        self.setMinimumSize(self.minimumSizeHint().expandedTo(QSize(400, 360)))

        self.audio_button.clicked.connect(self._SH_MediaButtonClicked)
        self.chat_button.clicked.connect(self._SH_MediaButtonClicked)
        self.room_button.editTextChanged.connect(self._SH_RoomButtonEditTextChanged)
        self.accepted.connect(self.join_conference)
        if self.podcast:
            self._podcast_dialog()
        geometry = ui_settings().value(f'{self._key}/geometry')
        if geometry:
            self.restoreGeometry(geometry)

    def _headset_pixmap(self, size):
        """A headset drawn in the text colour: the headband, the two ear cups and the microphone boom (no head)."""
        from PyQt6.QtCore import QRectF
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap(round(size * ratio), round(size * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self.palette().color(QPalette.ColorRole.WindowText)
        unit = size / 24.0
        pen = QPen(color, 2 * unit)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(QRectF(4 * unit, 3 * unit, 16 * unit, 16 * unit), 0, 180 * 16)        # the headband
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(2.5 * unit, 10 * unit, 5 * unit, 8 * unit), 1.5 * unit, 1.5 * unit)    # the ear cups
        painter.drawRoundedRect(QRectF(16.5 * unit, 10 * unit, 5 * unit, 8 * unit), 1.5 * unit, 1.5 * unit)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        boom = QPainterPath()
        boom.moveTo(5 * unit, 18 * unit)
        boom.quadTo(5 * unit, 22 * unit, 11 * unit, 22 * unit)        # the microphone boom
        painter.drawPath(boom)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(11 * unit, 20.5 * unit, 3 * unit, 3 * unit))
        painter.end()
        return pixmap

    def _podcast_dialog(self):
        """Join Podcast: titled so, its invitations and profiles hidden, the media line "Stereo audio [ ] Enable video"
        (the chat always goes along: not shown), Do Not Disturb and the headset note under it."""
        from PyQt6.QtWidgets import QCheckBox, QVBoxLayout
        self.setWindowTitle(translate('conference_dialog', 'Join Podcast'))
        for widget in (self.invite_label, self.invite_list, self.invite_add_button, self.invite_remove_button,
                       self.profile_label, self.profile_combo, self.profile_save_button, self.profile_delete_button,
                       self.chat_button, self.audio_button):
            widget.hide()
        self.grid_layout.setRowStretch(3, 0)
        self.stereo_label = QLabel(translate('conference_dialog', 'Stereo audio'), self)
        self.stereo_label.setToolTip(translate('conference_dialog', 'In stereo over WebRTC (Opus 128 kbit/s, no echo cancellation: use a headset)'))
        self.video_button.setText(translate('conference_dialog', 'Enable video'))
        # "Media:" in bold, Stereo audio under it, Enable video on the next line
        media_label = QLabel(translate('conference_dialog', 'Media:'), self)
        font = media_label.font()
        font.setBold(True)
        media_label.setFont(font)
        media_box = QVBoxLayout()
        media_box.setSpacing(4)
        self.media_layout.removeWidget(self.video_button)
        for widget in (media_label, self.stereo_label, self.video_button):
            media_box.addWidget(widget)
        self.media_layout.insertLayout(0, media_box)
        on_air = QVBoxLayout()
        on_air.setSpacing(4)
        self.dnd_button = QCheckBox(translate('conference_dialog', 'Do Not Disturb while on air'), self)
        self.dnd_button.setToolTip(translate('conference_dialog', 'Incoming calls are refused from when the podcast starts until it ends'))
        self.dnd_button.setChecked(str(ui_settings().value('podcast_dialog/do_not_disturb', True)).lower() in ('true', '1'))
        on_air.addWidget(self.dnd_button)
        from PyQt6.QtWidgets import QHBoxLayout
        note_row = QHBoxLayout()
        note_row.setSpacing(6)
        note = QLabel(translate('conference_dialog', 'Always wear a headset: echo cancellation is not active'), self)
        note.setWordWrap(True)
        font = note.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 1.15)
        note.setFont(font)
        headset = QLabel(self)
        headset.setPixmap(self._headset_pixmap(note.fontMetrics().height() + 6))
        headset.setAlignment(Qt.AlignmentFlag.AlignTop)
        note_row.addWidget(headset)
        note_row.addWidget(note, 1)
        on_air.addLayout(note_row)
        self.grid_layout.addLayout(on_air, 4, 1)
        self.setMinimumSize(self.minimumSizeHint().expandedTo(QSize(400, 160)))

    @staticmethod
    def random_room():
        return random.choice('123456789') + ''.join(random.choice('0123456789') for x in range(6))

    @staticmethod
    def conference_uri(room, account):
        """The conference address for what was typed: a full address as is, a bare room at the account's
        Conference server, a room link (https://host/conference/room, as the Sylk web app shares them) as room@host."""
        from blink.webrtc import parse_room
        if re.match(r'^https?://', room.strip(), re.IGNORECASE):
            parsed = parse_room(room)
            room = '%s@%s' % parsed if parsed is not None and parsed[0] and parsed[1] else ''
        room = re.sub('^sips?:', '', room.strip(), flags=re.IGNORECASE)
        if not room:
            return None
        if '@' not in room:
            if account is not BonjourAccount():
                room = '%s@%s' % (room, account.server.conference_server or 'conference.%s' % account.id.domain)
            else:
                room = '%s@%s' % (room, 'conference.sip2sip.info')
        try:
            SIPURI.parse('sip:%s' % room)
        except SIPCoreError:
            return None
        return room

    def _update_accept_button(self):
        media = any(button.isChecked() for button in (self.audio_button, self.chat_button))
        account = AccountManager().default_account
        room = self._foreign_room()
        looking_up = room is not None and self._room_targets.get(room[1], 'pending') == 'pending'
        webrtc = self._webrtc_room or not self.podcast      # a podcast: only a room that has WebRTC
        self.accept_button.setEnabled(media and webrtc and account is not None and not looking_up and self.conference_uri(self.room_button.currentText(), account) is not None)

    def _SH_MediaButtonClicked(self, checked):
        self._update_accept_button()

    def _uncheck_network_cameras(self):
        """Another room: the network cameras are not sent there unless chosen again."""
        if not self._checked_keys or not any(key.startswith('rtsp:') for key in self._checked_keys):
            return
        self._checked_keys = {key for key in self._checked_keys if not key.startswith('rtsp:')}
        self.video_sources.blockSignals(True)
        for item in self._video_source_items():
            if item.data(Qt.ItemDataRole.UserRole)['kind'] == 'rtsp':
                item.setCheckState(Qt.CheckState.Unchecked)
        self.video_sources.blockSignals(False)

    def _SH_RoomButtonEditTextChanged(self, text):
        if not self._applying_profile:
            self._uncheck_network_cameras()
        self._lookup_timer.start()      # once the typing pauses
        self._update_media_labels()
        self._update_accept_button()

    def _foreign_room(self):
        """(room, host) of the room in the field when its host is not the account's own conference server, else None."""
        from blink.webrtc import local_room_host
        account = AccountManager().default_account
        uri = self.conference_uri(self.room_button.currentText(), account) if account is not None else None
        if uri is None:
            return None
        user, _, host = uri.partition('@')
        return None if local_room_host(host, account) else (user, host)

    def _lookup_room(self):
        from blink.webrtc import resolve_room
        room = self._foreign_room()
        if room is None or room[1] in self._room_targets:
            return
        user, host = room
        self._room_targets[host] = 'pending'
        self._update_media_labels()
        self._update_accept_button()
        resolve_room(user, host, AccountManager().default_account, lambda target, host=host: self._room_resolved(host, target))

    def _room_resolved(self, host, target):
        self._room_targets[host] = target
        self._update_media_labels()
        self._update_accept_button()

    def _invitees(self):
        return [self.invite_list.item(number).data(Qt.ItemDataRole.UserRole) for number in range(self.invite_list.count())]

    def _SH_InviteAddButtonClicked(self):
        from blink.messagepane.forward import ForwardDialog
        chosen = self._invitees()
        dialog = ForwardDialog(0, parent=self, title=translate('conference_dialog', 'Invite to Conference'),
                               prompt=translate('conference_dialog', 'Invite to the conference:'),
                               action=translate('conference_dialog', 'Invite'), action_many=translate('conference_dialog', 'Invite %d'), selected=chosen)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.invite_list.clear()
        self._add_invitees([(key, dialog.names.get(key, '')) for key in dialog.keys])

    def _add_invitees(self, invitees):
        from PyQt6.QtWidgets import QListWidgetItem
        from blink.messagepane.forward import NameRole
        present = set(self._invitees())
        for key, name in invitees:
            if key in present:
                continue
            present.add(key)
            row = QListWidgetItem(f'{name}\n{key}' if name else key)
            row.setData(Qt.ItemDataRole.UserRole, key)
            row.setData(NameRole, name)
            self.invite_list.addItem(row)

    def _SH_InviteRemoveButtonClicked(self):
        for row in self.invite_list.selectedItems():
            self.invite_list.takeItem(self.invite_list.row(row))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.invite_list.hasFocus():
            self._SH_InviteRemoveButtonClicked()
            return
        super(ConferenceDialog, self).keyPressEvent(event)

    def closeEvent(self, event):
        ui_settings().setValue(f'{self._key}/geometry', self.saveGeometry())
        super(ConferenceDialog, self).closeEvent(event)

    def show(self):
        self._sources_shown = None      # Join Podcast: its height set again for Video unchecked
        geometry = ui_settings().value(f'{self._key}/geometry')
        if geometry:
            self.restoreGeometry(geometry)
        self.resize(self.size().expandedTo(self.minimumSize()))      # a geometry saved when the dialog was smaller

        # the room joined last on top, in the field; a new random one only when no conference was joined yet
        from blink.webrtc import recent_rooms
        self.room_button.blockSignals(True)
        self.room_button.clear()
        self.room_button.addItems(recent_rooms()[:self.room_button.maxCount()])
        self.room_button.blockSignals(False)
        if self.room_button.count():
            self.room_button.setCurrentIndex(0)
            self._SH_RoomButtonEditTextChanged(self.room_button.currentText())
        else:
            self.room_button.setCurrentIndex(-1)
            self.room_button.setEditText(self.random_room())
        self.invite_list.clear()
        self.audio_button.setChecked(True)
        self.video_button.setChecked(False)      # video is chosen each time
        self.chat_button.setChecked(True)
        self._features_url = None       # asked again: the server may have changed
        self._checked_keys = None       # the videos chosen afresh: the plugged in camera first
        self._fill_profiles()       # no profile chosen: the last room, as it was joined
        self._load_video_sources()
        self._update_media_labels()
        self._update_accept_button()
        self.raise_()
        super(ConferenceDialog, self).show()
        # the room is not focused (typing would replace the random one): Join takes the focus
        (self.accept_button if self.accept_button.isEnabled() else self.room_button if self.podcast else self.invite_list).setFocus()

    def _update_media_labels(self):
        self._webrtc_room = False
        self._update_media_text()
        if self.podcast and not self._webrtc_room:
            room = self._foreign_room()
            if room is None or self._room_targets.get(room[1], 'pending') != 'pending':
                account = AccountManager().default_account
                uri = self.conference_uri(self.room_button.currentText(), account) if account is not None else None
                text = self.requirements_label.text()
                self.requirements_label.setText((text + '<br>' if text else '') + translate('conference_dialog', '%s has no WebRTC room: a podcast cannot be joined there') % (uri or translate('conference_dialog', 'The room')))
        self._update_video_sources()

    def _update_media_text(self):
        """With a SylkServer domain audio and video go over WebRTC (blink.webrtc) and the MSRP
        switch is joined with chat only; elsewhere there is no video and audio is SIP, as it always was."""
        from blink.webrtc import ws_server
        account = AccountManager().default_account
        server = ws_server(account)
        self.audio_button.setText(self._audio_text)
        room = self._foreign_room()
        if room is not None:
            state = self._room_targets.get(room[1], 'pending')
            if state == 'pending':
                self.requirements_label.setText(translate('conference_dialog', 'Looking up the SylkServer of %s...') % room[1])
                return
            if state is None:
                self.video_button.hide()
                self.audio_button.setToolTip('')
                self.requirements_label.setText(translate('conference_dialog', 'No SylkServer found for %s: the room is joined over SIP') % room[1])
                return
            if state.remote:
                self._show_provided(state.sip_uri.partition('@')[2])
                return
        if server is None:
            self.video_button.hide()
            self.audio_button.setToolTip('')
            self.requirements_label.setText(self._requirements_text)
            return
        # the conference domain the SylkServer configuration names (conference.sipBridge), else its WebSocket server
        from blink.sylk_discovery import conference_server
        self._show_provided(conference_server(account) or QUrl(server).host())

    def _show_provided(self, domain):
        """The SylkServer that provides the room, and whether video can be done here."""
        provided = translate('conference_dialog', 'Conferencing provided by SylkServer at %s') % domain
        from blink.webrtc.videoroom import media_missing
        missing = media_missing()
        if missing:
            packages = ' '.join(sorted({package for what, package in missing}))
            self.video_button.hide()
            self.audio_button.setToolTip(translate('conference_dialog', 'Audio over SIP: video needs %s') % ', '.join(what for what, package in missing))
            if sys.platform == 'win32':
                self.requirements_label.setText(provided + '<br>' + translate('conference_dialog', 'Video conferences are not available, this Blink installation lacks: %s') % ', '.join(what for what, package in missing))
            else:
                self.requirements_label.setText(provided + '<br>' + translate('conference_dialog', 'Video conferences need software that is not installed. Install it with:<br><b>sudo apt install %s</b><br>then restart Blink.') % packages)
        else:
            self._webrtc_room = True
            self.video_button.show()
            self.audio_button.setToolTip(translate('conference_dialog', 'Audio alone: over SIP. With video and Audio unchecked, the microphone starts muted'))
            self.video_button.setToolTip(translate('conference_dialog', 'Audio and video in the video conference window (WebRTC), the chat over MSRP'))
            if self.podcast:
                self.video_button.setToolTip(translate('conference_dialog', 'The camera on when joining; without it the camera starts off, to be turned on in the room'))
            self.requirements_label.setText(provided)

    # Profiles

    PROFILES_KEY = 'conference_dialog/profiles'     # [{name, room, audio, video, invitees: [[key, name]], sources: [video line keys], follow_me: off/calm/normal/fast}]

    def _profiles(self):
        import json
        try:
            profiles = json.loads(ui_settings().value(self.PROFILES_KEY, '') or '[]')
        except (TypeError, ValueError):
            profiles = []
        return [profile for profile in profiles if isinstance(profile, dict) and profile.get('name')]

    def _store_profiles(self, profiles):
        import json
        ui_settings().setValue(self.PROFILES_KEY, json.dumps(sorted(profiles, key=lambda profile: profile['name'].lower())))

    def _fill_profiles(self, selected=None):
        self.profile_combo.clear()
        self.profile_combo.addItem(translate('conference_dialog', 'None'), None)
        for profile in self._profiles():
            self.profile_combo.addItem(profile['name'], profile['name'])
        index = self.profile_combo.findData(selected) if selected else 0
        self.profile_combo.setCurrentIndex(max(index, 0))
        self.profile_delete_button.setEnabled(self.profile_combo.currentData() is not None)

    def _SH_ProfileActivated(self, index):
        name = self.profile_combo.itemData(index)
        self.profile_delete_button.setEnabled(name is not None)
        profile = next((profile for profile in self._profiles() if profile['name'] == name), None)
        if profile is not None:
            self._apply_profile(profile)

    def _apply_profile(self, profile):
        if profile.get('room'):
            self._applying_profile = True       # its network cameras are chosen with its room
            try:
                self.room_button.setEditText(profile['room'])
            finally:
                self._applying_profile = False
        self.audio_button.setChecked(bool(profile.get('audio', True)))
        self.video_button.setChecked(bool(profile.get('video', True)))
        self.invite_list.clear()
        self._add_invitees([(key, name) for key, name in profile.get('invitees') or [] if key])
        if profile.get('sources') is not None:
            self._checked_keys = set(profile['sources'])        # what is not here any more is left out; a camera stays checked
        choice = profile.get('follow_me')       # off, calm, normal, fast; older profiles: track_speaker (on or off)
        if choice is None and profile.get('track_speaker') is not None:
            choice = 'normal' if profile['track_speaker'] else 'off'
        if choice is not None and self.follow_me_combo.findData(choice) >= 0:
            self.follow_me_combo.setCurrentIndex(self.follow_me_combo.findData(choice))
        self._load_video_sources()
        self._update_media_labels()
        self._update_accept_button()

    def _current_profile(self, name):
        from blink.messagepane.forward import NameRole
        invitees = [[item.data(Qt.ItemDataRole.UserRole), item.data(NameRole) or ''] for item in (self.invite_list.item(number) for number in range(self.invite_list.count()))]
        sources = self._checked_video_source_keys()
        return dict(name=name, room=self.room_button.currentText().strip(), audio=self.audio_button.isChecked(), video=self.video_button.isChecked(),
                    invitees=invitees, sources=sources, follow_me=self.follow_me_combo.currentData())

    def _SH_ProfileSaveClicked(self):
        from PyQt6.QtWidgets import QInputDialog
        current = self.profile_combo.currentData()
        name, ok = QInputDialog.getText(self, translate('conference_dialog', 'Save profile'),
                                        translate('conference_dialog', 'Profile name (the room, audio and video, the videos, Follow me and the invitees are saved):'),
                                        text=current or self.room_button.currentText().strip())
        name = name.strip()
        if not ok or not name:
            return
        profiles = self._profiles()
        if name != current and any(profile['name'] == name for profile in profiles):
            answer = QMessageBox.question(self, translate('conference_dialog', 'Save profile'), translate('conference_dialog', 'Replace the profile %s?') % name)
            if answer != QMessageBox.StandardButton.Yes:
                return
        profiles = [profile for profile in profiles if profile['name'] != name]
        profiles.append(self._current_profile(name))
        self._store_profiles(profiles)
        self._fill_profiles(name)

    def _SH_ProfileDeleteClicked(self):
        name = self.profile_combo.currentData()
        if name is None:
            return
        answer = QMessageBox.question(self, translate('conference_dialog', 'Delete profile'), translate('conference_dialog', 'Delete the profile %s?') % name)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._store_profiles([profile for profile in self._profiles() if profile['name'] != name])
        self._fill_profiles()

    # The videos to publish
    #
    # One line per video, checked to be published. When the room's gateway announces
    # multiple-video-feeds there are three groups: Local cameras, Screens and RTSP cameras; our
    # publisher sends the first checked camera, or the checked screen (shared once joined), and
    # everything else goes as extra feeds under us (blink.webrtc.extravideo). An older gateway takes
    # one video per participant: a single choice among the cameras and screens.

    VIDEO_SOURCES_KEY = 'conference_dialog/video_sources'      # the checked lines: ["camera:<device>", "screen:<device>", "rtsp:<url>"]

    @staticmethod
    def _video_source_key(data):
        return f'rtsp:{data["url"]}' if data['kind'] == 'rtsp' else f'{data["kind"]}:{data["name"]}'

    def _add_video_source_header(self, text):
        from PyQt6.QtWidgets import QListWidgetItem
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags | Qt.ItemFlag.ItemIsEnabled)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        item.setData(Qt.ItemDataRole.UserRole, None)
        if self.video_sources.count():
            # room above every group but the first: its title is not against the lines of the one before
            from PyQt6.QtGui import QFontMetrics
            item.setSizeHint(QSize(0, QFontMetrics(font).height() + 14))
            item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        self.video_sources.addItem(item)

    def _add_video_source_item(self, data, checked):
        from PyQt6.QtWidgets import QListWidgetItem
        from urllib.parse import urlsplit
        if data['kind'] == 'camera':
            text, tooltip = data['name'], translate('conference_dialog', 'A camera of this computer')
        elif data['kind'] == 'screen':
            text, tooltip = data['title'], translate('conference_dialog', 'Shared once the conference is joined')
        else:
            try:
                host = urlsplit(data['url']).hostname or data['url']
            except ValueError:
                host = data['url']
            text = data.get('label') or host
            tooltip = translate('conference_dialog', 'Network camera %s, sent at %s (right click to change)') % (data['url'], data.get('resolution') or '640x360')
        if data['kind'] == 'camera' and self._local_camera_has_ptz(data['name']):
            text += self.PTZ_SUFFIX
            tooltip += translate('conference_dialog', ', with pan, tilt or zoom (PTZ): Follow me can turn it')
        item = QListWidgetItem(('    ' if self._multiple_feeds else '') + text)
        item.setToolTip(tooltip)
        item.setData(Qt.ItemDataRole.UserRole, data)
        if data['kind'] == 'rtsp':
            self._probe_network_camera_ptz(data)
        flags = item.flags() | Qt.ItemFlag.ItemIsUserCheckable
        if data['kind'] == 'rtsp':
            flags |= Qt.ItemFlag.ItemIsEditable
            item.setText(text)      # edited as it is
        item.setFlags(flags)
        item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.video_sources.addItem(item)
        return item

    PTZ_SUFFIX = '  (PTZ supported)'

    def _local_camera_has_ptz(self, name):
        """A USB camera with pan, tilt or zoom controls (V4L2); asked once per camera while the dialog lives."""
        cache = self.__dict__.setdefault('_local_ptz', {})
        if name not in cache:
            try:
                from blink.webrtc.uvcptz import find
                cache[name] = find(name) is not None
            except Exception:
                cache[name] = False
        return cache[name]

    def _probe_network_camera_ptz(self, data):
        """A network camera answers over ONVIF whether it has PTZ, a moment later (blink.webrtc.ptz, which
        keeps the answer): its line says so then, if it is still there."""
        from blink.webrtc.ptz import probe

        def answered(ptz):
            from PyQt6 import sip
            if ptz is None or sip.isdeleted(self):
                return
            for item in self._video_source_items():
                other = item.data(Qt.ItemDataRole.UserRole)
                if other.get('kind') == 'rtsp' and other.get('url') == data['url'] and not item.text().endswith(self.PTZ_SUFFIX):
                    self.video_sources.blockSignals(True)
                    item.setText(item.text() + self.PTZ_SUFFIX)
                    item.setToolTip(item.toolTip() + translate('conference_dialog', ', with pan, tilt or zoom (PTZ): Follow me can turn it'))
                    self.video_sources.blockSignals(False)
        probe(data, answered)

    @staticmethod
    def _screens():
        """[(device, title)] of the SDK's screen devices, with the monitor each one is."""
        from PyQt6.QtGui import QGuiApplication
        from blink.screen_pointer import is_screen_device, screen_index
        try:
            devices = sorted((device for device in SIPApplication.engine.video_devices if is_screen_device(device)), key=screen_index)
        except Exception:
            return []
        monitors = QGuiApplication.screens()
        screens = []
        for device in devices:
            index = screen_index(device)
            if index < len(monitors):
                size = monitors[index].size()
                title = f'{device}: {monitors[index].name()}, {size.width()}x{size.height()}'
            else:
                title = device
            screens.append((device, title))
        return screens

    def _load_video_sources(self):
        """The cameras and screens the SDK has (as in the room's Camera menu) and, with multiple feeds, the network cameras that worked before."""
        import json
        from blink.camera_formats import is_external_camera, usable_cameras
        from blink.webrtc.extravideo import saved_sources
        try:
            cameras = usable_cameras(list(SIPApplication.engine.video_devices))
        except Exception:
            cameras = []
        if self._checked_keys is None:
            # as the dialog opens: a plugged in camera (else the one in use); no screen, no network camera (chosen again each time)
            current = str(SIPSimpleSettings().video.device or '')
            camera = next((device for device in cameras if is_external_camera(device)), None) or \
                     (current if current in cameras else cameras[0] if cameras else None)
            self._checked_keys = set()
            if camera is not None:
                self._checked_keys.add(f'camera:{camera}')
        def is_checked(data):
            return self._video_source_key(data) in self._checked_keys
        self.video_sources.blockSignals(True)
        self.video_sources.clear()
        if self._multiple_feeds:
            self._add_video_source_header(translate('conference_dialog', 'Local cameras'))
        for device in cameras:
            data = dict(kind='camera', name=device)
            self._add_video_source_item(data, is_checked(data))
        screens = self._screens()
        if screens and self._multiple_feeds:
            self._add_video_source_header(translate('conference_dialog', 'Screens'))
        for device, title in screens:
            data = dict(kind='screen', name=device, title=title)
            self._add_video_source_item(data, is_checked(data))
        if self._multiple_feeds:
            self._add_video_source_header(translate('conference_dialog', 'RTSP cameras'))
            for source in saved_sources():
                data = dict(kind='rtsp', url=source['url'], user=source.get('user') or '', password=source.get('password') or '', label=source.get('label') or '',
                            resolution=source.get('resolution') or '')
                self._add_video_source_item(data, is_checked(data))
        local = [item for item in self._video_source_items() if item.data(Qt.ItemDataRole.UserRole)['kind'] in ('camera', 'screen')]
        if not self._multiple_feeds:
            # one video per participant: the first checked one only
            items = [item for item in local if item.checkState() == Qt.CheckState.Checked]
            for item in items[1:]:
                item.setCheckState(Qt.CheckState.Unchecked)
        if local and not any(item.checkState() == Qt.CheckState.Checked for item in local):
            local[0].setCheckState(Qt.CheckState.Checked)       # with Video, a camera (or screen) of ours is always sent
        shown = {self._video_source_key(item.data(Qt.ItemDataRole.UserRole)) for item in self._video_source_items() if item.checkState() == Qt.CheckState.Checked}
        # with one video per participant only one line is checked, but what was chosen stays: the server's answer may come later, and allow more
        self._checked_keys = shown if self._multiple_feeds else (self._checked_keys | shown)
        self.video_sources.blockSignals(False)
        self.video_source_add_button.setVisible(self._multiple_feeds)
        self.video_source_remove_button.setVisible(self._multiple_feeds)
        self.video_source_remove_button.setEnabled(False)
        self.video_sources.setMinimumHeight(160 if self._multiple_feeds else 90)
        self.video_sources.setToolTip(translate('conference_dialog', 'The checked videos are published to the conference: your camera or screen, '
                                                                     'and the others under your name. Double click a network camera to rename it')
                                      if self._multiple_feeds else
                                      translate('conference_dialog', 'The video you publish to the conference: this server takes one video per participant'))

    def _video_source_items(self):
        """The video lines (no group headers)."""
        items = (self.video_sources.item(number) for number in range(self.video_sources.count()))
        return [item for item in items if item.data(Qt.ItemDataRole.UserRole) is not None]

    def _checked_video_source_keys(self):
        """The checked lines, and those chosen that are not listed now (the network cameras, while the room's
        server is not known to take more than one video): they stay chosen."""
        items = self._video_source_items()
        listed = {self._video_source_key(item.data(Qt.ItemDataRole.UserRole)) for item in items}
        keys = [self._video_source_key(item.data(Qt.ItemDataRole.UserRole)) for item in items if item.checkState() == Qt.CheckState.Checked]
        keys += sorted(key for key in (self._checked_keys or ()) if key not in listed and key not in keys)
        return keys

    def _save_checked_video_sources(self):
        import json
        keys = self._checked_video_source_keys()
        self._checked_keys = set(keys)
        ui_settings().setValue(self.VIDEO_SOURCES_KEY, json.dumps(keys))

    def _update_video_sources(self, *args):
        visible = self.video_button.isChecked() and not self.video_button.isHidden()
        self.video_sources_label.setVisible(visible)
        self.video_sources_widget.setVisible(visible)
        self.grid_layout.setRowStretch(2, 2 if visible else 0)     # without video, the people to invite take the height (an empty row with a stretch would keep it)
        if self.podcast and visible != getattr(self, '_sources_shown', None):
            # Join Podcast is short: the window grows for the videos to publish, and back when Video is unchecked
            self._sources_shown = visible
            self.video_sources.setMinimumHeight(120)
            self.grid_layout.activate()
            self.setMinimumSize(self.minimumSizeHint().expandedTo(QSize(400, 160)))
            height = max(self.height(), self.sizeHint().height()) if visible else self.minimumSize().height()
            self.resize(max(self.width(), self.minimumWidth()), height)
        if visible:
            self._update_gateway_features()

    def _room_ws_server(self):
        """The webrtcgateway the room in the field is joined at."""
        from blink.webrtc import ws_server
        room = self._foreign_room()
        if room is not None:
            target = self._room_targets.get(room[1])
            if target is None or target == 'pending':
                return None
            if target.remote:
                return target.ws_server
        return ws_server(AccountManager().default_account)

    def _update_gateway_features(self):
        """Whether the room's gateway takes more than one video of ours: as last seen, then asked."""
        from blink.webrtc.sylkrtc import known_features, probe_features
        url = self._room_ws_server()
        if url is None or url == self._features_url:
            return
        self._features_url = url
        self._set_multiple_feeds('multiple-video-feeds' in (known_features(url) or ()))
        probe_features(url, lambda features, url=url: url == self._features_url and self._set_multiple_feeds('multiple-video-feeds' in features))

    def _set_multiple_feeds(self, multiple):
        if multiple == self._multiple_feeds:
            return
        self._save_checked_video_sources()
        self._multiple_feeds = multiple
        self._load_video_sources()

    @staticmethod
    def _rtsp_host(data):
        from urllib.parse import urlsplit
        try:
            return urlsplit(data['url']).hostname or data['url']
        except ValueError:
            return data['url']

    def _SH_VideoSourceChanged(self, item):
        data = item.data(Qt.ItemDataRole.UserRole)
        if data is None:
            return
        self.video_sources.blockSignals(True)
        name = item.text().strip()
        if name.endswith(self.PTZ_SUFFIX.strip()):
            name = name[:-len(self.PTZ_SUFFIX.strip())].strip()     # what the line says, not part of the name
        if data['kind'] == 'rtsp' and name and name != data.get('label') and name != self._rtsp_host(data):
            from blink.webrtc.extravideo import remember_source
            data = dict(data, label=name)        # renamed
            item.setData(Qt.ItemDataRole.UserRole, data)
            remember_source(data)
        if item.checkState() == Qt.CheckState.Checked:
            # one video when the server takes one; with more, still one screen (it is our publisher's video)
            for other in self._video_source_items():
                if other is not item and other.checkState() == Qt.CheckState.Checked and (not self._multiple_feeds or data['kind'] == other.data(Qt.ItemDataRole.UserRole)['kind'] == 'screen'):
                    other.setCheckState(Qt.CheckState.Unchecked)
        elif data['kind'] in ('camera', 'screen'):
            # with Video, one camera (or screen) of ours stays checked: the last one cannot be unchecked
            if not any(other.checkState() == Qt.CheckState.Checked and other.data(Qt.ItemDataRole.UserRole)['kind'] in ('camera', 'screen') for other in self._video_source_items()):
                item.setCheckState(Qt.CheckState.Checked)
        self._checked_keys = set(self._checked_video_source_keys())
        self.video_sources.blockSignals(False)
        self._save_checked_video_sources()

    def _SH_VideoSourceMenu(self, position):
        """A network camera: the resolution it is sent at, renaming, forgetting."""
        from blink.webrtc.extravideo import DEFAULT_RESOLUTION, RESOLUTIONS, set_source_resolution
        item = self.video_sources.itemAt(position)
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if data is None or data['kind'] != 'rtsp':
            return
        menu = QMenu(self)
        sizes = menu.addMenu(translate('conference_dialog', 'Send at'))
        current = data.get('resolution') if data.get('resolution') in [name for name, width, height, bitrate in RESOLUTIONS] else DEFAULT_RESOLUTION
        for name, width, height, bitrate in RESOLUTIONS:
            action = sizes.addAction(f'{width}x{height}, about {bitrate} kbit/s')
            action.setCheckable(True)
            action.setChecked(name == current)
            action.triggered.connect(lambda checked, name=name: (set_source_resolution(data['url'], name), self._load_video_sources()))
        menu.addAction(translate('conference_dialog', 'Rename')).triggered.connect(lambda: self.video_sources.editItem(item))
        menu.addAction(translate('conference_dialog', 'Forget')).triggered.connect(lambda: (self.video_sources.setCurrentItem(item), self._SH_VideoSourceRemoveClicked()))
        menu.exec(self.video_sources.viewport().mapToGlobal(position))

    def _SH_VideoSourceAddClicked(self):
        from blink.webrtc.camerasetup import NetworkCameraDialog
        number = sum(1 for item in self._video_source_items() if item.data(Qt.ItemDataRole.UserRole)['kind'] == 'rtsp') + 1
        dialog = NetworkCameraDialog(f'Camera {number}', parent=self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        # cameras may have been renamed there, added cameras are checked: the list again, from what is saved
        self._save_checked_video_sources()
        if accepted:
            self._checked_keys.add(self._video_source_key(dict(dialog.source())))
        self._load_video_sources()

    def _SH_VideoSourceRemoveClicked(self):
        from blink.webrtc.extravideo import forget_source
        item = self.video_sources.currentItem()
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if data is None or data['kind'] != 'rtsp':
            return
        forget_source(data['url'])
        self.video_sources.takeItem(self.video_sources.row(item))
        self._save_checked_video_sources()

    def _chosen_video_sources(self):
        """(our camera: an SDK device or None for the camera off, the screen to share once joined or None,
        [(source, label)] our other videos), from the checked lines."""
        checked = [item.data(Qt.ItemDataRole.UserRole) for item in self._video_source_items() if item.checkState() == Qt.CheckState.Checked]
        screen = next((data['name'] for data in checked if data['kind'] == 'screen'), None)
        cameras = [data['name'] for data in checked if data['kind'] == 'camera']
        if not self._multiple_feeds:
            return (None if screen else (cameras[0] if cameras else None)), screen, []
        # with a screen, our publisher sends it and every camera is an extra feed; else the first camera is ours
        camera = None if screen or not cameras else cameras.pop(0)
        extras, gst_cameras = [], None
        for name in cameras:
            # another camera of this computer: GStreamer opens it (blink.webrtc.extravideo), found by its name
            if gst_cameras is None:
                try:
                    from blink.webrtc.extravideo import local_cameras
                    gst_cameras = local_cameras()
                except Exception:
                    gst_cameras = []
            device = next((device for gst_name, device in gst_cameras if gst_name == name), None) or \
                     next((device for gst_name, device in gst_cameras if gst_name in name or name in gst_name), None)
            if device is None:
                ActivityLog().warning(f'[conference] Camera {name} not found by GStreamer: not published')
                continue
            extras.append((dict(kind='camera', name=name, device=device), None))
        for data in checked:
            if data['kind'] == 'rtsp':
                extras.append((dict(kind='rtsp', url=data['url'], user=data['user'], password=data['password'], resolution=data.get('resolution') or None), data.get('label') or None))
        extras = [(source, label or f'Camera {number}') for number, (source, label) in enumerate(extras, 1)]
        return camera, screen, extras

    def join_conference(self):
        ui_settings().setValue(f'{self._key}/geometry', self.saveGeometry())
        account = AccountManager().default_account
        current_text = self.room_button.currentText().strip()
        conference_uri = self.conference_uri(current_text, account) if account is not None else None
        if conference_uri is None:
            return
        # what is chosen first: moving the room to the top of the list changes the field's text for a
        # moment, and a changed room unchecks the network cameras
        invitees = [] if self.podcast else self._invitees()
        audio, video = self.audio_button.isChecked() or self.podcast, self.video_button.isChecked() and not self.video_button.isHidden()
        sources = self._chosen_video_sources() if video else ((None, None, []) if self.podcast else None)     # a podcast without Video: the camera off
        if self.podcast:
            ui_settings().setValue('podcast_dialog/do_not_disturb', self.dnd_button.isChecked())
        if video:
            self._save_checked_video_sources()
        self._applying_profile = True       # the same room: nothing to uncheck
        try:
            index = self.room_button.findText(current_text)
            if index != -1:
                self.room_button.removeItem(index)      # to the top: most recent first
            if self.room_button.count() == self.room_button.maxCount():
                self.room_button.removeItem(self.room_button.count()-1)
            self.room_button.insertItem(0, current_text)
            self.room_button.setCurrentIndex(0)
        finally:
            self._applying_profile = False
        from blink.webrtc import local_room_host, remember_room, resolve_room
        remember_room(current_text)
        user, _, host = conference_uri.partition('@')
        if local_room_host(host, account):
            self._join_room(account, conference_uri, None, audio, video, invitees, sources)
        elif self._room_targets.get(host, 'pending') != 'pending':
            self._join_room(account, conference_uri, self._room_targets[host], audio, video, invitees, sources)     # looked up while it was typed
        else:
            # a room of another domain: where is its SylkServer (its configuration, looked up if not known yet)
            resolve_room(user, host, account, lambda target: self._join_room(account, conference_uri, target, audio, video, invitees, sources))

    def rejoin(self, podcast):
        """A podcast (blink.podcast.Podcast) again, as it was joined from this dialog."""
        account = podcast.account if getattr(podcast.account, 'enabled', False) else AccountManager().default_account
        if account is None:
            return
        self._join_room(account, podcast.conference_uri, podcast.target, True, podcast.video, [], podcast.sources, do_not_disturb=podcast.do_not_disturb)

    def _join_room(self, account, conference_uri, target, audio, video, invitees, sources=None, do_not_disturb=None):
        """sources: (our camera or None for the camera off, the screen to share or None, [(source, label)] our other videos), chosen with Video.
        A podcast (Join Podcast): WebRTC whatever the media, stereo; do_not_disturb: the dialog's when None."""
        from blink.contacts import URIUtils
        from blink.webrtc import conference_video_available, join_video_conference, media_available, raise_videoroom_window
        session_manager = SessionManager()
        if target is not None and target.remote:
            # another SylkServer: its video room and, for the same room, its MSRP switch at conference.<domain>
            sip_uri, video_uri, can_video = target.sip_uri, target.video_uri, media_available()
            ActivityLog().info(f'[conference] {conference_uri} is a room of the SylkServer of {target.domain} ({target.ws_server}): '
                               f'video room {video_uri}, MSRP switch {sip_uri}')
        else:
            target = None
            sip_uri, video_uri, can_video = conference_uri, conference_uri, conference_video_available(account)
        contact, contact_uri = URIUtils.find_contact(sip_uri, display_name='Conference')
        video_room = None
        if self.podcast and not can_video:
            ActivityLog().warning(f'[conference] Join Podcast: {video_uri} has no WebRTC room')
            QMessageBox.warning(self.parentWidget(), translate('conference_dialog', 'Join Podcast'),
                                translate('conference_dialog', '%s has no WebRTC room: a podcast cannot be joined there') % video_uri)
            return
        if (video or self.podcast) and can_video:
            # video: audio and video in the room over WebRTC, the MSRP switch with chat only (with audio
            # there too, the room would hear us twice and we would hear it twice); audio alone goes the
            # SIP way, to the room's bridge, as it always did
            ActivityLog().info(f'[conference] Join {video_uri} with audio and video over WebRTC' + ('' if audio else ' (microphone muted)') + f', chat over MSRP to {sip_uri}' +
                               (f', inviting {", ".join(invitees)}' if invitees else ''))
            camera, screen, extras = sources or (str(SIPSimpleSettings().video.device or ''), None, [])
            if camera and camera != str(SIPSimpleSettings().video.device or ''):
                from blink.screen_share import _select_device
                _select_device(camera)      # the camera checked first: ours, as the room's Camera menu chooses it
            if screen:
                ActivityLog().info(f'[conference] Sharing {screen} once joined')
            if extras:
                ActivityLog().info(f'[conference] Publishing also {", ".join(label for source, label in extras)}')
            if self.podcast:
                ActivityLog().info(f'[conference] Join podcast {video_uri}: stereo audio' + (' and video' if video else ' (the camera off)') + ' over WebRTC')
                from blink.podcast import select_mixer
                select_mixer()      # only once joining: the dialog alone (or Cancel) changes no device
            # without audio: the microphone starts muted; without a camera checked: the camera starts off (until the screen is shared); removes SIP audio to the room
            # a podcast without Video: no video window, the room in the audio call drawer (its window from there)
            show_window = not (self.podcast and not video)
            video_room = join_video_conference(account, video_uri, audio=audio, video=bool(camera), target=target, extra_sources=extras, screen=screen,
                                               stereo=self.podcast, show=show_window)
            if self.podcast:
                if video_room is None:
                    QMessageBox.warning(self.parentWidget(), translate('conference_dialog', 'Join Podcast'),
                                        translate('conference_dialog', 'The podcast room %s cannot be joined over WebRTC') % video_uri)
                    return
                from blink.podcast import Podcast, remember, started
                if do_not_disturb is None:
                    do_not_disturb = self.dnd_button.isChecked()
                remember(Podcast(account, conference_uri, target, video, sources, do_not_disturb))
                started(video_room, account, do_not_disturb)
            if video_room is not None:
                if self.follow_me_combo.currentData() != 'off':     # Follow me: started by the window once the cameras are there
                    ActivityLog().info(f'[conference] Follow me ({self.follow_me_combo.currentData()}) with the cameras that have PTZ')
            from blink.webrtc import room_chat_session
            existing = room_chat_session(video_room) if video_room is not None else None
            streams = [] if existing is not None else [StreamDescription('chat')]
        else:
            streams = []
            if audio:
                streams.append(StreamDescription('audio'))
            if self.chat_button.isChecked():
                streams.append(StreamDescription('chat'))
            ActivityLog().info(f'[conference] Join {sip_uri}' + (f', inviting {", ".join(invitees)}' if invitees else ''))
        session = session_manager.create_session(contact, contact_uri, streams, account=account) if streams else None
        if session is not None and video_room is not None:
            session.opened_for_videoroom = True     # the video room's chat: leaving the video room ends it too
        if session is None and video_room is not None:
            from blink.webrtc import room_chat_session
            session = room_chat_session(video_room)     # the room's MSRP session was there already: kept, without its audio
        if invitees and video_room is not None:
            # with video the room invites them (videoroom-invite, once joined): a WebRTC client gets the video
            # conference, a SIP one a call from the conference with audio and chat; each step is reported back
            # (invite-status). A REFER over the MSRP chat would only bring them to the chat and audio of the room.
            video_room.invite(invitees)
            invitees = []
        if video_room is not None and session is not None and not (self.podcast and not video):
            # the MSRP window comes up with the chat: the room's window goes back in front of it
            QTimer.singleShot(800, lambda: raise_videoroom_window(video_room))
        if invitees and session is not None:
            inviter = ConferenceInviter(session, account, invitees, self._inviters)
            self._inviters.add(inviter)


@implementer(IObserver)
class ConferenceInviter(object):
    """Invites the people chosen in Join Conference once the session to the room is connected."""

    def __init__(self, session, account, keys, owner):
        self.session = session
        self.account = account
        self.keys = keys
        self.owner = owner
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=session, name='BlinkSessionDidConnect')
        notification_center.add_observer(self, sender=session, name='BlinkSessionDidEnd')
        self.sip_session = None

    def _watch_refers(self, sip_session):
        """What the focus answers to each REFER, in the log (the invites themselves go on at the server)."""
        if sip_session is None:
            return
        self.sip_session = sip_session
        notification_center = NotificationCenter()
        for name in ('SIPConferenceGotAddParticipantProgress', 'SIPConferenceDidAddParticipant', 'SIPConferenceDidNotAddParticipant'):
            notification_center.add_observer(self, sender=sip_session, name=name)
        QTimer.singleShot(120000, self._unwatch_refers)

    def _unwatch_refers(self):
        if self.sip_session is None:
            return
        notification_center = NotificationCenter()
        for name in ('SIPConferenceGotAddParticipantProgress', 'SIPConferenceDidAddParticipant', 'SIPConferenceDidNotAddParticipant'):
            notification_center.discard_observer(self, sender=self.sip_session, name=name)
        self.sip_session = None
        self.owner.discard(self)

    def _NH_SIPConferenceGotAddParticipantProgress(self, notification):
        ActivityLog().info(f'[conference] Invite of {notification.data.participant} to {self.session.uri}: {notification.data.code} {notification.data.reason}')

    def _NH_SIPConferenceDidAddParticipant(self, notification):
        ActivityLog().info(f'[conference] Invite of {notification.data.participant} to {self.session.uri}: the conference is calling them')

    def _NH_SIPConferenceDidNotAddParticipant(self, notification):
        ActivityLog().warning(f'[conference] Invite of {notification.data.participant} to {self.session.uri} failed: {notification.data.code} {notification.data.reason}')

    def _done(self):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=self.session, name='BlinkSessionDidConnect')
        notification_center.remove_observer(self, sender=self.session, name='BlinkSessionDidEnd')
        if self.sip_session is None:
            self.owner.discard(self)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_BlinkSessionDidConnect(self, notification):
        from blink.contacts import URIUtils
        self._watch_refers(getattr(self.session, 'sip_session', None))
        self._done()
        domain = self.account.id.domain if self.account is not BonjourAccount() else None
        for key in self.keys:
            uri = re.sub('^sips?:', '', str(key))
            if '@' not in uri:
                if domain is None:
                    continue
                uri = '%s@%s' % (uri, domain)
            try:
                SIPURI.parse('sip:%s' % uri)
            except SIPCoreError:
                ActivityLog().warning(f'[conference] Cannot invite {uri}: invalid address')
                continue
            try:
                contact, contact_uri = URIUtils.find_contact(uri)
                self.session.server_conference.add_participant(contact, contact_uri)
            except Exception as e:
                ActivityLog().warning(f'[conference] Cannot invite {uri}: {e}')
                continue
            ActivityLog().info(f'[conference] Invited {uri} to {self.session.uri}')

    def _NH_BlinkSessionDidEnd(self, notification):
        self._done()
        self._unwatch_refers()
        self.owner.discard(self)


del ui_class, base_class


class RingtoneDescriptor(object):
    def __init__(self):
        self.values = weakobjectmap()

    def __get__(self, instance, owner):
        if instance is None:
            return self
        return self.values[instance]

    def __set__(self, obj, ringtone):
        old_ringtone = self.values.get(obj, Null)
        if ringtone is not Null and ringtone.type == old_ringtone.type:
            return
        old_ringtone.stop()
        old_ringtone.bridge.remove(old_ringtone)
        ringtone.bridge.add(ringtone)
        ringtone.start()
        self.values[obj] = ringtone

    def __delete__(self, obj):
        raise AttributeError("Attribute cannot be deleted")


class RequestList(list):
    def __getitem__(self, key):
        if isinstance(key, int):
            return super(RequestList, self).__getitem__(key)
        elif isinstance(key, tuple):
            session, item_type = key
            return [item for item in self if item.session is session and isinstance(item, item_type)]
        else:
            return [item for item in self if item.session is key]


@implementer(IObserver)
class SessionManager(object, metaclass=Singleton):

    class PrimaryRingtone(metaclass=MarkerType):   pass
    class SecondaryRingtone(metaclass=MarkerType): pass

    inbound_ringtone  = RingtoneDescriptor()
    outbound_ringtone = RingtoneDescriptor()
    hold_tone         = RingtoneDescriptor()

    def __init__(self):
        self.sessions = []
        self.file_transfers = []
        self.incoming_requests = RequestList()
        self.last_dialed_uri = None
        self.last_dialed_streams = ['audio']   # the media of the last call made, which Redial uses again
        self.last_dialed_account = None
        self.send_file_directory = Path('~').normalized
        self.active_session = None
        self.must_cancel_downloads = set()
        self.stopping = False                   # quitting: no more downloads

        self.inbound_ringtone = Null
        self.outbound_ringtone = Null
        self.hold_tone = Null

        self._hangup_tone_timer = QTimer()
        self._hangup_tone_timer.setInterval(1000)
        self._hangup_tone_timer.setSingleShot(True)

        self._filetransfer_tone_timer = QTimer()
        self._filetransfer_tone_timer.setInterval(1500)
        self._filetransfer_tone_timer.setSingleShot(True)

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='SIPSessionNewOutgoing')
        notification_center.add_observer(self, name='SIPSessionNewIncoming')
        notification_center.add_observer(self, name='SIPSessionDidFail')

        notification_center.add_observer(self, name='BlinkSessionWasCreated')
        notification_center.add_observer(self, name='BlinkFileTransferWasCreated')
        notification_center.add_observer(self, name='BlinkFileTransferWillRetry')
        notification_center.add_observer(self, name='BlinkHTTPTransferMustStop')
        notification_center.add_observer(self, name='BlinkSessionListSelectionChanged')
        notification_center.add_observer(self, name='SIPApplicationWillEnd')

    def _NH_SIPApplicationWillEnd(self, notification):
        # downloads still queued on the file-io thread are dropped and the one running stops:
        # its partial file stays (.download) and is resumed at the next start. Blink.run sets
        # this too, when the user interface closes: this handler runs in the GUI thread
        self.stopping = True

    def create_session(self, contact, contact_uri, streams, account=None, connect=True, sibling=None, remote_instance_id=None):
        if account is None:
            if contact.type == 'bonjour':
                account = BonjourAccount()
            else:
                account = AccountManager().default_account

        # the contact's Enable Stereo (shared over XCAP): an audio call without video made in stereo (blink/stereo.py)
        if connect and sibling is None and not any(stream.type == 'video' for stream in streams) and \
                any(stream.type == 'audio' and 'stereo' not in stream.attributes for stream in streams):
            from blink.stereo import StereoCalls, contact_wants_stereo
            if contact_wants_stereo(contact):
                ActivityLog().info(f'[audio] {getattr(contact_uri, "uri", contact_uri)}: Enable Stereo is on for this contact, calling in stereo')
                StereoCalls().start(contact, contact_uri, account=account, streams=streams)
                return None

        if any(stream.type == 'video' for stream in streams) and is_conference_uri(getattr(contact_uri, 'uri', contact_uri), account):
            from blink.webrtc import conference_video_available, join_video_conference, local_room_host, media_available, room_target
            user, host = split_uri(getattr(contact_uri, 'uri', contact_uri))
            # a room of another SylkServer whose configuration is known: joined at its server
            target = room_target(user, host, account) if not local_room_host(host, account) else None
            target = target if target is not None and target.remote else None
            if (target is not None and media_available()) or (target is None and conference_video_available(account)):
                # a room's video is WebRTC: joined through the webrtcgateway, in its own window
                video_uri = target.video_uri if target is not None else f'{user}@{host}'
                ActivityLog().info(f'[conference] {user}@{host} is a conference: joining with audio and video over WebRTC ({video_uri}), chat over MSRP')
                video_room = join_video_conference(account, video_uri, target=target)     # removes SIP audio to the room
                from blink.webrtc import room_chat_session
                session = room_chat_session(video_room) if video_room is not None else None
                if session is None:
                    session = self.create_session(contact, contact_uri, [StreamDescription('chat')], account=account, connect=connect)
                    if session is not None:
                        session.opened_for_videoroom = True     # the video room's chat: leaving it ends this too
                if video_room is not None:
                    from blink.webrtc import raise_videoroom_window
                    QTimer.singleShot(800, lambda: raise_videoroom_window(video_room))
                return session
            # no SIP video in conferences: audio (and whatever else was asked for) only
            streams = [stream for stream in streams if stream.type != 'video'] or [StreamDescription('audio')]
            ActivityLog().info(f'[conference] {getattr(contact_uri, "uri", contact_uri)} is a conference: no video, joining with {", ".join(stream.type for stream in streams)}')

        if any(stream.type == 'audio' for stream in streams) and is_conference_uri(getattr(contact_uri, 'uri', contact_uri), account):
            from blink.webrtc import active_videoroom, raise_videoroom_window
            video_room = active_videoroom(getattr(contact_uri, 'uri', contact_uri))
            if video_room is not None:
                # the room's audio is in its video conference window already: audio here too would loop
                streams = [stream for stream in streams if stream.type not in ('audio', 'video')] or [StreamDescription('chat')]
                ActivityLog().info(f'[conference] {getattr(contact_uri, "uri", contact_uri)} has its audio in the video conference window: joining with chat only')
                raise_videoroom_window(video_room)

        if any(stream.type == 'audio' for stream in streams) and not any(stream.type == 'chat' for stream in streams) and is_conference_uri(getattr(contact_uri, 'uri', contact_uri), account):
            # audio to a room always comes with its MSRP chat (the room's messages, push to talk)
            streams = list(streams) + [StreamDescription('chat')]
            ActivityLog().info(f'[conference] {getattr(contact_uri, "uri", contact_uri)} is a conference: joining with {", ".join(stream.type for stream in streams)}')

        try:
            session = next(session for session in self.sessions if session.reusable and session.contact.settings is contact.settings)
            reinitialize = True
        except StopIteration:
            session = BlinkSession()
            reinitialize = False

        session.init_outgoing(account, contact, contact_uri, streams, sibling=sibling, reinitialize=reinitialize, remote_instance_id=remote_instance_id)
        # Redial: the last call with audio, with the same media (audio and video stay audio and video); messages, chat
        # alone, file transfers and screen sharing are not calls and leave it as it was
        types = [stream.type for stream in streams]
        if 'audio' in types:
            self.last_dialed_uri = session.uri
            self.last_dialed_account = account
            self.last_dialed_streams = [stream_type for stream_type in types if stream_type in ('audio', 'video', 'chat')]
        if connect:
            session.connect()

        return session

    def send_file(self, contact, contact_uri, filename, transfer_id=RandomID, account=None, route=None):
        """route: 'msrp' to send over MSRP whatever the account offers (the MSRP chat window),
        None to pick HTTP when the account has a file transfer service, else MSRP."""
        if account is None:
            if contact.type == 'bonjour':
                account = BonjourAccount()
            else:
                account = AccountManager().default_account

        self.send_file_directory = os.path.dirname(filename)

        transfer = BlinkFileTransfer()
        transfer.init_outgoing(account, contact, contact_uri, filename, transfer_id, route=route)
        transfer.connect()
        return transfer

    def get_file(self, contact, contact_uri, filename, hash, transfer_id=RandomID, account=None, conference_file=True, must_open=False):
        if account is None:
            if contact.type == 'bonjour':
                account = BonjourAccount()
            else:
                account = AccountManager().default_account

        self.send_file_directory = os.path.dirname(filename)

        if os.path.exists(filename):
            message_log.info(f"File {transfer_id} already downloaded {filename}")
            return

        message_log.info(f"Geting file {transfer_id} to {filename}")

        transfer = BlinkFileTransfer()
        transfer.init_outgoing_pull(account, contact, contact_uri, filename, hash, transfer_id, conference_file, must_open=must_open)
        transfer.connect()
        return transfer

    def _NH_PGPFileDidDecrypt(self, notification):
        notification.center.post_notification('BlinkFileTransferDidDecrypt',
                                              sender=notification.sender,
                                              data=NotificationData(reason='File decrypted', filename=notification.data.filename, must_open=notification.data.must_open, id=notification.data.id))

    def _NH_BlinkFileTransferDidDecrypt(self, notification):
        if notification.data.must_open:
            QDesktopServices.openUrl(QUrl.fromLocalFile(notification.data.filename))

        data = notification.data
        data.error = None

        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkFileTransferDidEnd', sender=notification.sender, data=data)

    def _NH_BlinkHTTPTransferMustStop(self, notification):
        self.must_cancel_downloads.add(notification.sender.id)

    def _NH_BlinkHTTPFileTransferDidEnd(self, notification):
        file = notification.data.file
        must_open = notification.data.must_open
        session = notification.sender

        if file.name.endswith('.asc') and session.account is None:
            # its session was deleted during the download: the file stays encrypted, it is opened when shown
            ActivityLog().warning(f'[transfer] {os.path.basename(file.name)}: the conversation ended during the download, not decrypted now')
            NotificationCenter().post_notification('PGPFileDidNotDecrypt', sender=session, data=NotificationData(filename=file.name, error='the conversation ended during the download'))
        elif file.name.endswith('.asc'):
            stream = StreamDescription('messages')
            message_stream = stream.create_stream()
            message_stream.blink_session = session
            if session.account.sms.enable_pgp and session.account.sms.private_key is not None and os.path.exists(session.account.sms.private_key.normalized):
                message_stream.enable_pgp()
            message_stream.decrypt_file(file.name, session, must_open=must_open, id=file.id)
        else:
            data = notification.data
            data.error = None
            data.filename = file.name
            data.id = file.id
            notification_center = NotificationCenter()
            notification_center.post_notification('BlinkFileTransferDidEnd', sender=session, data=data)

    @run_in_thread('file-io')
    def get_file_from_url(self, session, file, must_open=False, force=False):
        """Download a file received over HTTP. A failure retrying cannot fix (any 4xx) is kept in
        the transfer's folder (.failure.json) and answered from there, across restarts, unless
        the user asks again (force)."""
        if self.stopping:
            return
        notification_center = NotificationCenter()
        # file.name is where the file is kept: file_transfers/<account>/<peer>/<id>/<name> (blink.configuration.datatypes.sylk_file_path)
        full_filepath = file.name if os.path.isabs(file.name) else os.path.join(ApplicationData.get(f'downloads/{file.id}'), file.name)
        directory = os.path.dirname(full_filepath)
        makedirs(directory)
        file.name = full_filepath
        tmp_path = "%s.download" % full_filepath
        failure_path = os.path.join(directory, '.failure.json')
        # removed here to free disk space: asked for again, so it is fetched and kept again
        from blink.file_transfer import REMOVED_MARKER
        unlink(os.path.join(directory, REMOVED_MARKER))

        if not os.path.exists(full_filepath) and os.path.exists(failure_path):
            if force:
                ActivityLog().info(f'[transfer] Retrying {os.path.basename(full_filepath)} after an earlier failure')
                unlink(failure_path)
            else:
                try:
                    with open(failure_path) as failure_file:
                        failure = json.load(failure_file)
                except (OSError, ValueError):
                    failure = {}
                notification_center.post_notification('BlinkHTTPTransferFailed', sender=file, data=NotificationData(reason=failure.get('reason') or 'failed before', kind=failure.get('kind')))
                return

        if os.path.exists(full_filepath):
            message_log.info(f"File {file.id} already downloaded {full_filepath}")
            notification_center.post_notification('BlinkHTTPFileTransferDidEnd', sender=session, data=NotificationData(file=file, must_open=must_open))
            return

        if os.path.exists(tmp_path):
            downloaded_size = os.path.getsize(tmp_path)
            message_log.info(f"Temporary file {file.id} of {downloaded_size} bytes saved at {tmp_path}")
            resume_header = {'Range': 'bytes=%d-' % downloaded_size}
        else:
            downloaded_size = 0
            resume_header = {}

        message_log.info(f"Downloading file {file.id} from {file.url} from {downloaded_size}")
        notification_center = NotificationCenter()

        from blink.file_transfer import FAILURE_GONE, FAILURE_TRANSIENT, classify_download_failure, normalized_url
        url = normalized_url(file.url)
        try:
            r = requests.get(url, timeout=10, stream=True, headers=resume_header)
            if r.status_code == 416 and resume_header:
                # the partial download is not a prefix of what the server has: start again
                r.close()
                os.unlink(tmp_path)
                resume_header = {}
                r = requests.get(url, timeout=10, stream=True)
            r.raise_for_status()
        except requests.RequestException as e:
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            reason, kind = classify_download_failure(status, 'Connection timeout' if isinstance(e, (requests.ConnectionError, requests.Timeout)) else e)
            ActivityLog().warning(f'[transfer] Cannot fetch {os.path.basename(full_filepath)}: {reason} ({kind})\n    url: {url}\n    transfer: {file.id}')
            notification_center.post_notification('BlinkHTTPTransferFailed', sender=file, data=NotificationData(reason=reason, kind=kind))
            if kind != FAILURE_TRANSIENT:
                try:
                    with open(failure_path, 'w') as failure_file:
                        json.dump({'reason': reason, 'kind': kind, 'url': url, 'time': str(ISOTimestamp.now())}, failure_file)
                except OSError:
                    pass
            if kind == FAILURE_GONE:
                self._file_transfer_gone(session, file, reason)
        else:
            file_size = int(r.headers.get('Content-Length', 0))
            #print(r.headers)
            message_log.info('Downloading %d bytes (%d)' % (file_size, file.size))
            current_bytes = downloaded_size
            with open(tmp_path, 'ab+' if resume_header else 'wb+') as output_file:
                chunk_size = 1024*1024
                for chunk in r.iter_content(chunk_size=chunk_size):
                    if file.id in self.must_cancel_downloads:
                        message_log.info(f'Download {file.id} stopped by user')
                        break
                    if self.stopping:
                        break

                    current_bytes = current_bytes + len(chunk)
                    notification_center.post_notification('BlinkHTTPTransferProgress', sender=file, data=NotificationData(bytes=current_bytes, total_bytes=file.size))
                    if chunk:
                        output_file.write(chunk)

                if file.id in self.must_cancel_downloads:
                    r.close()
                    self.must_cancel_downloads.discard(file.id)
                    notification_center.post_notification('BlinkHTTPTransferFailed', sender=file, data=NotificationData(reason='User cancelled'))
                    return
                if self.stopping:
                    r.close()
                    ActivityLog().info(f'[transfer] Download of {os.path.basename(full_filepath)} stopped at {current_bytes} bytes: Blink is quitting, it resumes at the next start')
                    return

            os.rename(tmp_path, full_filepath)
            ActivityLog().info(f'[transfer] Downloaded {os.path.basename(full_filepath)} ({current_bytes} bytes) to {directory}')

            message_log.info(f'File {file.id} downloaded {current_bytes} bytes saved to {file.name} size {os.path.getsize(full_filepath)}')
            notification_center.post_notification('BlinkHTTPTransferCompleted', sender=file)
            notification_center.post_notification('BlinkHTTPFileTransferDidEnd', sender=session, data=NotificationData(file=file, must_open=must_open))

    @run_in_gui_thread
    def _file_transfer_gone(self, session, file, reason):
        """The server says the file is not there and never will be: a message that only points at
        it is a reference to nothing, so it leaves the conversation, unless the file is on this disk."""
        decrypted = file.name[:-4] if file.name.endswith('.asc') else file.name
        if os.path.exists(file.name) or os.path.exists(decrypted):
            return
        account = getattr(session, 'account', None) or file.account
        remote_uri = getattr(getattr(session, 'contact_uri', None), 'uri', None)
        ActivityLog().info(f'[transfer] Removing the message of {os.path.basename(file.name)} ({file.id}): {reason}')
        notification_center = NotificationCenter()
        notification_center.post_notification('BlinkGotHistoryMessageDelete', sender=account,
                                               data=NotificationData(message_id=file.id, timestamp=None, remote_uri=remote_uri, source='file gone from the server'))
        notification_center.post_notification('BlinkGotMessageDelete', sender=session, data=file.id)
        folder = os.path.dirname(file.name)
        unlink(os.path.join(folder, '.failure.json'))
        try:
            os.rmdir(folder)        # the transfer's folder, if nothing else is in it
        except OSError:
            pass

    def update_ringtone(self):
        settings = SIPSimpleSettings()

        # Outgoing ringtone
        outgoing_sessions_or_proposals = [session for session in self.sessions if session.state == 'connecting/ringing' and session.direction == 'outgoing' or session.state == 'connected/sent_proposal']
        outgoing_file_transfers = [transfer for transfer in self.file_transfers if transfer.state == 'connecting/ringing' and transfer.direction == 'outgoing']
        if any(not session.on_hold for session in outgoing_sessions_or_proposals) or outgoing_file_transfers:
            outbound_ringtone = settings.sounds.outbound_ringtone
            if outbound_ringtone and not settings.audio.silent:
                if any('audio' in session.streams.proposed and not session.on_hold for session in outgoing_sessions_or_proposals):
                    ringtone_path = outbound_ringtone.path
                    ringtone_type = self.PrimaryRingtone
                else:
                    ringtone_path = Resources.get('sounds/beeping_ringtone.wav')
                    ringtone_type = self.SecondaryRingtone
                outbound_ringtone = WavePlayer(SIPApplication.voice_audio_mixer, ringtone_path, outbound_ringtone.volume, loop_count=0, pause_time=5)
                outbound_ringtone.bridge = SIPApplication.voice_audio_bridge
                outbound_ringtone.type = ringtone_type
            else:
                outbound_ringtone = Null
        else:
            outbound_ringtone = Null

        # Incoming ringtone
        if self.incoming_requests:
            try:
                request = next(req for req in self.incoming_requests if req.stream_types.intersection({'audio', 'video'}))
                ringtone_type = self.PrimaryRingtone
            except StopIteration:
                request = self.incoming_requests[0]
                ringtone_type = self.SecondaryRingtone

            if outbound_ringtone.type is self.PrimaryRingtone:
                ringtone_type = self.SecondaryRingtone
                initial_delay = 1  # have a small delay to avoid sounds overlapping
            elif self.active_session is not None and self.active_session.state == 'connected/*':
                ringtone_type = self.SecondaryRingtone
                initial_delay = 0
            else:
                initial_delay = 0

            sound_file = request.session.account.sounds.inbound_ringtone or settings.sounds.inbound_ringtone
            if sound_file and not settings.audio.silent:
                if ringtone_type is self.PrimaryRingtone:
                    ringtone_path = sound_file.path
                else:
                    ringtone_path = Resources.get('sounds/beeping_ringtone.wav')
                inbound_ringtone = WavePlayer(SIPApplication.alert_audio_mixer, ringtone_path, volume=sound_file.volume, loop_count=0, pause_time=3, initial_delay=initial_delay)
                inbound_ringtone.bridge = SIPApplication.alert_audio_bridge
                inbound_ringtone.type = ringtone_type
            else:
                inbound_ringtone = Null
        else:
            inbound_ringtone = Null

        # Hold tone
        connected_sessions = [session for session in self.sessions if session.state == 'connected/*']
        connected_on_hold_sessions = [session for session in connected_sessions if session.on_hold]
        if outbound_ringtone is Null and inbound_ringtone is Null and connected_sessions and not settings.audio.silent:
            if len(connected_sessions) == len(connected_on_hold_sessions):
                hold_tone = WavePlayer(SIPApplication.alert_audio_mixer, Resources.get('sounds/hold_tone.wav'), loop_count=0, volume=30, initial_delay=45, pause_time=45)
                hold_tone.bridge = SIPApplication.alert_audio_bridge
                hold_tone.type = None
            elif len(connected_on_hold_sessions) > 0:
                hold_tone = WavePlayer(SIPApplication.voice_audio_mixer, Resources.get('sounds/hold_tone.wav'), loop_count=0, volume=30, initial_delay=45, pause_time=45)
                hold_tone.bridge = SIPApplication.voice_audio_bridge
                hold_tone.type = None
            else:
                hold_tone = Null
        else:
            hold_tone = Null

        self.outbound_ringtone = outbound_ringtone
        self.inbound_ringtone = inbound_ringtone
        self.hold_tone = hold_tone

    def _process_remote_proposal(self, blink_session):
        sip_session = blink_session.sip_session
        proposed_streams = blink_session.streams.proposed

        screensharing_stream = proposed_streams.get('screen-sharing')
        if screensharing_stream is not None and not screen_sharing_stream_supported(screensharing_stream):
            screensharing_stream = None
        proposed_types = proposed_streams.types - ({'screen-sharing'} if screensharing_stream is None else set())

        if not proposed_types or proposed_types == {'file-transfer'}:
            sip_session.reject_proposal(488)
            return

        if proposed_types == {'chat'}:
            blink_session.accept_proposal([stream for stream in proposed_streams if stream.type == 'chat'])
            return

        sip_session.send_ring_indication()

        contact = blink_session.contact
        contact_uri = blink_session.contact_uri

        audio_stream = proposed_streams.get('audio')
        video_stream = proposed_streams.get('video')
        chat_stream = proposed_streams.get('chat')

        dialog = IncomingDialog()  # Build the dialog without a parent in order to be displayed on the current workspace on Linux.
        incoming_request = IncomingRequest(dialog, sip_session, contact, contact_uri, proposal=True, audio_stream=audio_stream, video_stream=video_stream, chat_stream=chat_stream, screensharing_stream=screensharing_stream)
        incoming_request.finished.connect(self._SH_IncomingRequestFinished)
        incoming_request.accepted.connect(self._SH_IncomingRequestAccepted)
        incoming_request.rejected.connect(self._SH_IncomingRequestRejected)

        bisect.insort_right(self.incoming_requests, incoming_request)
        incoming_request.dialog.show(activate=QApplication.activeWindow() is not None and self.incoming_requests.index(incoming_request) == 0)

    def _SH_IncomingRequestFinished(self, incoming_request):
        self.incoming_requests.remove(incoming_request)
        self.update_ringtone()

    def _SH_IncomingRequestAccepted(self, incoming_request):
        accepted_streams = incoming_request.accepted_streams
        if incoming_request.proposal:
            blink_session = next(session for session in self.sessions if session.sip_session is incoming_request.session)
            blink_session.accept_proposal(accepted_streams)
        else:
            try:
                blink_session = next(session for session in self.sessions if session.reusable and session.contact.settings is incoming_request.contact.settings)
                reinitialize = True
            except StopIteration:
                blink_session = BlinkSession()
                reinitialize = False
            blink_session.init_incoming(incoming_request.session, accepted_streams, incoming_request.contact, incoming_request.contact_uri, reinitialize=reinitialize)

    def _SH_IncomingRequestRejected(self, incoming_request, mode):
        try:
            if incoming_request.proposal:
                incoming_request.session.reject_proposal(488)
            elif mode == 'busy':
                incoming_request.session.reject(486)
            elif mode == 'reject':
                incoming_request.session.reject(603)
            elif mode == 'timeout':
                ActivityLog().info(f'[call] Incoming call from {incoming_request.session.remote_identity.uri} not answered in {incoming_request.timeout}s, refusing it')
                incoming_request.session.reject(480)
        except IllegalStateError:
            pass    # the session ended meanwhile

    def _SH_IncomingFileTransferRequestAccepted(self, incoming_request):
        transfer = BlinkFileTransfer()
        transfer.init_incoming(incoming_request.contact, incoming_request.contact_uri, incoming_request.session, incoming_request.stream)

    def _SH_IncomingFileTransferRequestRejected(self, incoming_request, mode):
        if mode == 'reject':
            incoming_request.session.reject(603)

    def _SH_IncomingCallTransferRequestAccepted(self, incoming_request):
        try:
            incoming_request.session.accept_transfer()
        except IllegalStateError:
            pass

    def _SH_IncomingCallTransferRequestRejected(self, incoming_request, mode):
        try:
            incoming_request.session.reject_transfer()
        except IllegalStateError:
            pass

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPSessionNewIncoming(self, notification):
        from blink.contacts import URIUtils

        session = notification.sender

        stream_map = defaultdict(list)
        for stream in notification.data.streams:
            stream_map[stream.type].append(stream)

        audio_streams = stream_map['audio']
        video_streams = stream_map['video']
        chat_streams = stream_map['chat']
        screensharing_streams = [stream for stream in stream_map['screen-sharing'] if screen_sharing_stream_supported(stream)]
        filetransfer_streams = [stream for stream in stream_map['file-transfer'] if stream.direction == 'recvonly']    # Only accept receiving files

        if not audio_streams and not video_streams and not chat_streams and not screensharing_streams and not filetransfer_streams:
            session.reject(488)
            return

        from blink.contacts import is_blocked_address
        if is_blocked_address(session.remote_identity.uri, getattr(session, 'account', None)):
            session.blink_blocked = True        # not filed in Calls, not in the call history
            ActivityLog().info(f'[call] Rejected the call from {session.remote_identity.uri}: blocked')
            session.reject(603)
            return

        if audio_streams or video_streams:
            from blink.podcast import on_air
            if on_air(getattr(session, 'account', None)):
                ActivityLog().info(f'[call] Rejected the call from {session.remote_identity.uri}: Do Not Disturb while on air (Join Podcast)')
                session.reject(486, 'Do Not Disturb')
                return

        contact, contact_uri = URIUtils.find_contact(session.remote_identity.uri, display_name=session.remote_identity.display_name, exact=False)

        if filetransfer_streams and not (audio_streams or video_streams or chat_streams or screensharing_streams):
            dialog = IncomingFileTransferDialog()  # Build the dialog without a parent in order to be displayed on the current workspace on Linux.
            incoming_request = IncomingFileTransferRequest(dialog, contact, contact_uri, session, filetransfer_streams[0])
            incoming_request.finished.connect(self._SH_IncomingRequestFinished)
            incoming_request.accepted.connect(self._SH_IncomingFileTransferRequestAccepted)
            incoming_request.rejected.connect(self._SH_IncomingFileTransferRequestRejected)
        else:
            audio_stream = audio_streams[0] if audio_streams else None
            video_stream = video_streams[0] if video_streams else None
            chat_stream = chat_streams[0] if chat_streams else None
            screensharing_stream = screensharing_streams[0] if screensharing_streams else None

            settings = SIPSimpleSettings()

            if chat_stream and not (audio_stream or video_stream or screensharing_stream) and contact.type != 'dummy' and settings.chat.auto_accept:
                try:
                    blink_session = next(session for session in self.sessions if session.reusable and session.contact.settings is contact.settings)
                    reinitialize = True
                except StopIteration:
                    blink_session = BlinkSession()
                    reinitialize = False
                blink_session.init_incoming(session, [chat_stream], contact, contact_uri, reinitialize=reinitialize)
                return

            if audio_stream is not None:
                # a stereo offer, with stereo calls enabled: the SDK in stereo while it rings (blink/stereo.py)
                from blink.stereo import StereoCalls
                StereoCalls().incoming(session, audio_stream)

            dialog = IncomingDialog()  # Build the dialog without a parent in order to be displayed on the current workspace on Linux.
            incoming_request = IncomingRequest(dialog, session, contact, contact_uri, proposal=False, audio_stream=audio_stream, video_stream=video_stream, chat_stream=chat_stream, screensharing_stream=screensharing_stream)
            incoming_request.finished.connect(self._SH_IncomingRequestFinished)
            incoming_request.accepted.connect(self._SH_IncomingRequestAccepted)
            incoming_request.rejected.connect(self._SH_IncomingRequestRejected)

        session.send_ring_indication()

        bisect.insort_right(self.incoming_requests, incoming_request)
        incoming_request.dialog.show(activate=QApplication.activeWindow() is not None and self.incoming_requests.index(incoming_request) == 0)
        self.update_ringtone()

    def _NH_SIPSessionNewOutgoing(self, notification):
        sip_session = notification.sender
        if sip_session.transfer_info is not None:
            from blink.contacts import URIUtils

            contact, contact_uri = URIUtils.find_contact(sip_session.remote_identity.uri)
            try:
                blink_session = next(session for session in self.sessions if session.reusable and session.contact.settings is contact.settings)
                reinitialize = True
            except StopIteration:
                blink_session = BlinkSession()
                reinitialize = False
            blink_session.init_transfer(sip_session, notification.data.streams, contact, contact_uri, reinitialize=reinitialize)

    def _NH_SIPSessionDidFail(self, notification):
        if notification.sender.direction == 'incoming':
            for incoming_request in self.incoming_requests[notification.sender]:
                incoming_request.dialog.hide()
                self.incoming_requests.remove(incoming_request)
            self.update_ringtone()

    def _NH_BlinkSessionWasCreated(self, notification):
        self.sessions.append(notification.sender)
        notification.center.add_observer(self, sender=notification.sender)

    def _NH_BlinkSessionDidChangeState(self, notification):
        new_state = notification.data.new_state
        if new_state == 'connected/received_proposal':
            self._process_remote_proposal(notification.sender)
        if new_state == 'connected':
            for request in self.incoming_requests[notification.sender.sip_session, IncomingRequest]:
                request.dialog.hide()
                self.incoming_requests.remove(request)
        elif new_state == 'ending':
            for request in self.incoming_requests[notification.sender.sip_session]:
                request.dialog.hide()
                self.incoming_requests.remove(request)
        if new_state in ('connecting/ringing', 'connecting/early_media', 'connected/*', 'ending'):
            self.update_ringtone()
        if new_state == 'ending':
            notification.sender._play_hangup_tone = (notification.data.old_state in ('connecting/*', 'connected/*') and notification.sender.streams.types.intersection({'audio', 'video'})
                                                     and not getattr(notification.sender, 'silent_media_end', False))

    def _NH_BlinkSessionDidChangeHoldState(self, notification):
        settings = SIPSimpleSettings()
        if notification.sender is self.active_session and notification.data.originator == 'remote' and notification.data.remote_hold and not notification.data.local_hold and not settings.audio.silent:
            player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get('sounds/hold_tone.wav'), loop_count=1, volume=30)
            SIPApplication.voice_audio_bridge.add(player)
            player.start()
        self.update_ringtone()

    def _NH_BlinkSessionDidRemoveStream(self, notification):
        settings = SIPSimpleSettings()
        if getattr(notification.sender, 'silent_media_end', False):
            return      # the audio moved to the video room: no hangup tone
        if notification.data.stream.type == 'audio' and not self._hangup_tone_timer.isActive() and not settings.audio.silent:  # removing video keeps the call going: no hangup tone
            self._hangup_tone_timer.start()
            player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get('sounds/hangup_tone.wav'), volume=30)
            SIPApplication.voice_audio_bridge.add(player)
            player.start()

    def _NH_BlinkSessionDidEnd(self, notification):
        settings = SIPSimpleSettings()
        if notification.sender._play_hangup_tone and not self._hangup_tone_timer.isActive() and not settings.audio.silent:
            self._hangup_tone_timer.start()
            player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get('sounds/hangup_tone.wav'), volume=30)
            SIPApplication.voice_audio_bridge.add(player)
            player.start()

    def _NH_BlinkSessionWasDeleted(self, notification):
        self.sessions.remove(notification.sender)
        notification.center.remove_observer(self, sender=notification.sender)

    def _NH_BlinkSessionTransferNewIncoming(self, notification):
        from blink.contacts import URIUtils

        contact, contact_uri = URIUtils.find_contact(notification.data.transfer_destination)

        dialog = IncomingCallTransferDialog()  # Build the dialog without a parent in order to be displayed on the current workspace on Linux.
        incoming_request = IncomingCallTransferRequest(dialog, contact, contact_uri, notification.sender)
        incoming_request.finished.connect(self._SH_IncomingRequestFinished)
        incoming_request.accepted.connect(self._SH_IncomingCallTransferRequestAccepted)
        incoming_request.rejected.connect(self._SH_IncomingCallTransferRequestRejected)

        bisect.insort_right(self.incoming_requests, incoming_request)
        incoming_request.dialog.show(activate=QApplication.activeWindow() is not None and self.incoming_requests.index(incoming_request) == 0)
        self.update_ringtone()

    def _NH_BlinkSessionTransferDidFail(self, notification):
        for request in self.incoming_requests[notification.sender.sip_session, IncomingCallTransferRequest]:
            request.dialog.hide()
            self.incoming_requests.remove(request)
        self.update_ringtone()

    def _NH_BlinkFileTransferWasCreated(self, notification):
        self.file_transfers.append(notification.sender)
        notification.center.add_observer(self, sender=notification.sender)

    def _NH_BlinkFileTransferWillRetry(self, notification):
        self.file_transfers.append(notification.sender)
        notification.center.add_observer(self, sender=notification.sender)

    def _NH_BlinkFileTransferDidChangeState(self, notification):
        new_state = notification.data.new_state
        if new_state in ('connecting/ringing', 'connected', 'ending'):
            self.update_ringtone()

    def _NH_BlinkFileTransferDidEnd(self, notification):
        settings = SIPSimpleSettings()
        try:
            self.file_transfers.remove(notification.sender)
        except ValueError:
            # this was an HTTP transfer
            pass
        else:
            notification.center.remove_observer(self, sender=notification.sender)
            if not notification.data.error and not self._filetransfer_tone_timer.isActive() and not settings.audio.silent:
                self._filetransfer_tone_timer.start()
                player = WavePlayer(SIPApplication.voice_audio_bridge.mixer, Resources.get('sounds/file_transfer.wav'), volume=30)
                SIPApplication.voice_audio_bridge.add(player)
                player.start()

    def _NH_BlinkSessionListSelectionChanged(self, notification):
        selected_session = notification.data.selected_session
        deselected_session = notification.data.deselected_session
        old_active_session = self.active_session

        if selected_session is self.active_session:  # both None or both the same session. nothing to do in either case.
            return
        elif selected_session is None and deselected_session is old_active_session is not None:
            self.active_session = None
            sessions = deselected_session.client_conference.sessions if deselected_session.client_conference is not None else [deselected_session]
            for session in sessions:
                session.active = False
            notification.center.post_notification('BlinkActiveSessionDidChange', sender=self, data=NotificationData(previous_active_session=old_active_session, active_session=None))
        elif selected_session is not None and selected_session.state in ('connecting/*', 'connected/*') and selected_session.streams.types.intersection({'audio', 'video'}):
            old_active_session = old_active_session or Null
            new_active_session = selected_session
            if old_active_session.client_conference is not None and old_active_session.client_conference is not new_active_session.client_conference:
                for session in old_active_session.client_conference.sessions:
                    session.active = False
            elif old_active_session.client_conference is None:
                old_active_session.active = False
            if new_active_session.client_conference is not None and new_active_session.client_conference is not old_active_session.client_conference:
                for session in new_active_session.client_conference.sessions:
                    session.active = True
            elif new_active_session.client_conference is None:
                new_active_session.active = True
            self.active_session = selected_session
            notification.center.post_notification('BlinkActiveSessionDidChange', sender=self, data=NotificationData(previous_active_session=old_active_session or None, active_session=selected_session))

