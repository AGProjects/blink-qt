
import os
import sys
import signal
import socket
import platform
import time

import warnings

from threading import Thread

# pgpy maps its symmetric algorithms to cryptography's at import, TripleDES included, and newer
# cryptography warns that TripleDES moved (CryptographyDeprecationWarning); nothing Blink can change,
# so it is not logged. Set before anything imports pgpy; other deprecation warnings still show.
warnings.filterwarnings('ignore', message=r'TripleDES has been moved', module=r'pgpy(\.|$)')

# QtWebEngine's embedded Chromium spams stderr with harmless errors on systems
# where it cannot export GPU buffers to a dma_buf (e.g. Raspberry Pi and other
# ARM/GBM setups): "gbm_wrapper.cc ... Failed to export buffer to dma_buf". The
# web views fall back to shared-memory buffers and render correctly, so we just
# disable Chromium's logging to keep the console clean. Any flags the user sets
# via QTWEBENGINE_CHROMIUM_FLAGS are preserved. This must run before QtWebEngine
# is imported/initialized below.
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = ("--disable-logging " + os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")).strip()

# On GNOME under Wayland Qt draws the window frame itself (GNOME offers no server-side
# decorations), in colours it takes from the platform theme when the window is made; a
# light/dark switch never reaches it, so the title bar and border stay in the wrong mode.
# Through XWayland GNOME draws the frame like any other window's and switches it with the
# system. Only when the user has not chosen a platform and XWayland is there to use.
WAYLAND_FRAME_WORKAROUND = (platform.system() == 'Linux' and 'QT_QPA_PLATFORM' not in os.environ
                            and os.environ.get('XDG_SESSION_TYPE') == 'wayland' and bool(os.environ.get('DISPLAY'))
                            and 'GNOME' in os.environ.get('XDG_CURRENT_DESKTOP', '').upper())
if WAYLAND_FRAME_WORKAROUND:
    os.environ['QT_QPA_PLATFORM'] = 'xcb'

from PyQt6.QtCore import Qt, QEvent, QLocale, QTimer, QTranslator, QLoggingCategory, QSocketNotifier
from PyQt6.QtWidgets import QApplication, QMessageBox, QProxyStyle
from PyQt6.QtGui import QIcon, QPalette

from application import log
from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.system import host, makedirs
from eventlib import api
from zope.interface import implementer

from sipsimple import __version__ as sdk_version
from sipsimple.application import SIPApplication
from sipsimple.account import Account, AccountManager, BonjourAccount
from sipsimple.addressbook import Contact, ContactURI, Group
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.configuration.backend.file import FileBackend
from sipsimple.payloads import XMLDocument
from sipsimple.storage import FileStorage
from sipsimple.threading import run_in_twisted_thread
from sipsimple.threading.green import run_in_green_thread

from blink.__info__ import __project__, __summary__, __webpage__, __version__, __date__, __author__, __email__, __license__, __copyright__

try:
    from blink import branding
except ImportError:
    branding = Null

from blink.chatwindow import ChatWindow
from blink.videowindow import VideoWindowManager
from blink.screen_share import ScreenShareManager
from blink.logswindow import LogsWindow
from blink.configuration.account import AccountExtension, BonjourAccountExtension
from blink import addressbook_origin
from blink.configuration.addressbook import ContactExtension, ContactURIExtension, GroupExtension
from blink.message_envelopes import this_device_id
from blink.configuration.settings import H264_LEVELS, BlinkSettings, SIPSimpleSettingsExtension
from blink.logging import ActivityLog, LogManager
from blink.mainwindow import MainWindow
from blink.presence import PresenceManager
from blink.registration_watch import RegistrationWatch
from blink.resources import ApplicationData, Resources
from blink.server_call_history import ServerCallHistory
from blink.sessions import SessionManager
from blink.update import UpdateManager
from blink.util import QSingleton, run_in_gui_thread


__all__ = ['Blink']

# Handle high resolution displays, can be removed for QT6:
if hasattr(Qt, 'AA_EnableHighDpiScaling'):
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
if hasattr(Qt, 'AA_UseHighDpiPixmaps'):
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

if hasattr(sys, 'frozen'):
    import httplib2
    httplib2.CA_CERTS = os.environ['SSL_CERT_FILE'] = Resources.get('tls/cacerts.pem')
    makedirs(ApplicationData.get('logs'))
    sys.stdout.file = ApplicationData.get('logs/output.log')

if platform.system() == 'Darwin':
    QApplication.setStyle('Fusion')
    os.environ["QMLSCENE_DEVICE"] = "softwarecontext"

web_logging = QLoggingCategory('qt.webengine')
web_logging.setFilterRules('*.info=false')


def conference_audio_levels_support():
    """Whether the SDK reads and sends RFC 6465 CSRC audio levels (the participants' VU meters in a conference), in
    its Python layer (sipsimple.streams.rtp.audio) and in its core (patches 65 and 66 built in)."""
    try:
        from sipsimple.streams.rtp.audio import AudioStream
    except ImportError:
        return 'not supported by this SDK'
    python_rx = hasattr(AudioStream, 'receives_csrc_levels')
    python_tx = hasattr(AudioStream, 'sends_csrc_levels')
    if not (python_rx or python_tx):
        return 'not supported by this SDK'
    from sipsimple.core import AudioTransport
    core_rx = hasattr(AudioTransport, 'get_rx_csrc_levels')
    core_tx = hasattr(AudioTransport, 'set_csrc_levels')
    parts = []
    parts.append('receiving from a conference focus %s' % ('supported' if python_rx and core_rx else 'not supported' + (' (the SDK core was not rebuilt with pjsip patch 66)' if python_rx else '')))
    parts.append('sending in local conferences %s' % ('supported' if python_tx and core_tx else 'not supported' + (' (the SDK core was not rebuilt with pjsip patch 65)' if python_tx else '')))
    return ', '.join(parts)

class IPAddressMonitor(object):
    """
    An object which monitors the IP address used for the default route of the
    host and posts a SystemIPAddressDidChange notification when a change is
    detected.
    """

    def __init__(self):
        self.greenlet = None

    @run_in_green_thread
    def start(self):
        notification_center = NotificationCenter()

        if self.greenlet is not None:
            return
        self.greenlet = api.getcurrent()

        current_address = host.default_ip
        while True:
            new_address = host.default_ip
            # make sure the address stabilized
            api.sleep(5)
            if new_address != host.default_ip:
                continue
            if new_address != current_address:
                notification_center.post_notification(name='SystemIPAddressDidChange', sender=self, data=NotificationData(old_ip_address=current_address, new_ip_address=new_address))
                current_address = new_address
            api.sleep(5)

    @run_in_twisted_thread
    def stop(self):
        if self.greenlet is not None:
            api.kill(self.greenlet, api.GreenletExit())
            self.greenlet = None


@implementer(IObserver)
class Blink(QApplication, metaclass=QSingleton):

    # Notifications logged to the Activity log
    __activity_notifications__ = ('SIPAccountManagerWillStart', 'SIPAccountDidActivate', 'SIPAccountDidDeactivate',
                                  'SIPAccountRegistrationDidSucceed', 'SIPAccountRegistrationDidFail', 'SIPAccountRegistrationDidEnd',
                                  'SIPAccountRegistrationGotAnswer',
                                  'TLSTransportHasChanged', 'SIPEngineTransportGotCertificateError', 'XCAPManagerDidDiscoverServerCapabilities', 'XCAPManagerClientError',
                                  'SystemIPAddressDidChange',
                                  'SIPSessionNewOutgoing', 'SIPSessionNewIncoming', 'SIPSessionDidStart', 'SIPSessionDidEnd', 'SIPSessionDidFail',
                                  'SIPSessionWillTryNextRoute')

    def _raise_main_window(self, token=None):
        """Another Blink was started on this data directory: this one to the front instead."""
        main_window = getattr(self, 'main_window', None)
        if main_window is None:
            return
        if token:       # the launcher's activation token: Wayland lets the window take the focus with it
            os.environ['XDG_ACTIVATION_TOKEN'] = token
        try:
            main_window._bring_to_front()
        finally:
            os.environ.pop('XDG_ACTIVATION_TOKEN', None)

    def __init__(self):
        super(Blink, self).__init__(sys.argv)
        from blink import instance_lock
        if not instance_lock.acquire():
            # another Blink uses this data directory: both would overwrite the configuration. It comes to the
            # front instead; the warning only when it does not answer
            pid = instance_lock.holder()
            if instance_lock.ask_to_raise():
                ActivityLog().info(f'Blink is already running' + (f' (process {pid})' if pid else '') + ', brought to the front')
                sys.exit(0)
            ActivityLog().error(f'Blink is already running' + (f' (process {pid})' if pid else '') + f' with data directory {ApplicationData.directory}, not starting a second instance')
            QMessageBox.critical(None, 'Blink', 'Blink is already running%s with data directory %s.\n\nTwo instances would overwrite each other\'s accounts and settings, so this one does not start.'
                                 % (f' (process {pid})' if pid else '', ApplicationData.directory))
            sys.exit(1)
        instance_lock.listen(self._raise_main_window)      # a second Blink started: this one comes to the front
        from blink import profiles
        try:
            switched = profiles.apply_pending_switch()      # before anything reads the configuration
        except Exception as e:
            switched = None
            ActivityLog().error(f'[profile] Cannot switch profiles: {e!r}')
        self._log_versions()
        self.new_profile = False
        if switched:
            ActivityLog().info(f'[profile] Switched from profile {switched[0]} to {switched[1]}')
            if os.path.isdir(ApplicationData.get('profiles/.deleted')) and not os.path.isdir(ApplicationData.get(f'profiles/{switched[0]}')):
                ActivityLog().info(f'[profile] Profile {switched[0]} deleted (kept in {ApplicationData.get("profiles/.deleted")})')
            self.new_profile = not profiles.has_accounts()      # offer to add an account, as on a first run
        ActivityLog().info(f'[profile] Profile: {profiles.current_profile()}')
        from PyQt6.QtGui import QImageReader
        if b'svg' not in [bytes(image_format) for image_format in QImageReader.supportedImageFormats()]:
            ActivityLog().error('[ui] Qt cannot read SVG images: most icons will be missing. Install qt6-svg-plugins (Debian 13 and later) or libqt6svg6')
        from blink import dns_cache
        dns_cache.install()     # last good DNS answers, used when the name servers do not answer
        # kill -USR1 <pid>: the stack of every thread, appended to logs/stacks.txt (works while
        # Python threads are stuck, as it runs in the signal handler, not in a Python thread)
        import faulthandler
        try:
            self._stacks_file = open(ApplicationData.get('logs/stacks.txt'), 'a')
            faulthandler.register(signal.SIGUSR1, file=self._stacks_file, all_threads=True)
            ActivityLog().info(f'[debug] kill -USR1 {os.getpid()} writes the stack of every thread to {self._stacks_file.name}')
        except Exception as e:
            ActivityLog().warning(f'[debug] Thread stacks on SIGUSR1 are not available: {e!r}')
        self.registrar_addresses = {}
        self.registration_watch = RegistrationWatch()     # says so when a registration gets no result at all
        self._tls_diagnosed = {}
        self._certificate_errors_logged = {}  # (server, reason) -> monotonic time of the last logged certificate error
        self._registrar_lookups = {}     # DNSLookup -> account, for logging where a failed registration was sent
        self._registrar_logged = {}      # account id -> (monotonic time, routes) of the last logged lookup
        self.contact_addresses = {}
        self.setAttribute(Qt.ApplicationAttribute.AA_DontShowIconsInMenus, False)
        self.sip_application = SIPApplication()
        self.first_run = False
        self.reinit = False
        self.quitting = False
        self._pending_signal = None

        translator = QTranslator(self)
        system_language = QLocale.system().name().split('_')[0]
        language = system_language
        if os.path.exists(ApplicationData.get('config')):
            pre_loaded_settings = FileBackend(ApplicationData.get('config')).load()
            try:
                language = pre_loaded_settings['BlinkSettings']['interface']['language']
            except KeyError:
                pass
            if language == 'default':
                language = system_language
            if translator.load(Resources.get(f'i18n/blink_{language}')):
                self.installTranslator(translator)

        self.setOrganizationDomain("ag-projects.com")
        self.setOrganizationName("AG Projects")
        self.setApplicationName("Blink")
        self.setApplicationVersion(__version__)
        self.setDesktopFileName("blink")  # Wayland app_id / X11 WM_CLASS -> blink.desktop, so GNOME picks the right icon
        self.setWindowIcon(QIcon(Resources.get('icons/blink.png')))
        self._check_default_font()
        from blink.widgets.style import BlinkStyle
        self.setStyle(BlinkStyle(self.style().name()))     # rounded push buttons over the platform's style
        try:
            self.styleHints().colorSchemeChanged.connect(lambda scheme: QTimer.singleShot(100, self._match_color_scheme))
        except AttributeError:
            pass        # Qt older than 6.5: the palette change alone
        self._own_palette = None        # 'dark' or 'light' while we set the palette ourselves
        self._platform_palettes = {}    # 'dark'/'light' -> the palette the platform gave us for it
        from blink.widgets.color import PortalColorScheme
        PortalColorScheme.instance().changed.connect(lambda scheme: QTimer.singleShot(100, self._match_color_scheme))
        self._match_color_scheme()
        self._log_theme('Theme at start')
        if WAYLAND_FRAME_WORKAROUND:
            ActivityLog().info('[ui] GNOME on Wayland: running through XWayland so the window frame follows light/dark (set QT_QPA_PLATFORM=wayland to override)')

        self.main_window = MainWindow()
        self.chat_window = ChatWindow()
        self.video_window_manager = VideoWindowManager()
        self.screen_share_manager = ScreenShareManager()     # remote pointer, screen requests; before the SIP application starts
        self.logs_window = LogsWindow()
        self.main_window.__closed__ = True
        self.chat_window.__closed__ = True
        self.main_window.installEventFilter(self)
        self.chat_window.installEventFilter(self)
        self.logs_window.installEventFilter(self)

        self.main_window.addAction(self.chat_window.control_button.actions.main_window)
        self.chat_window.addAction(self.main_window.quit_action)
        self.chat_window.addAction(self.main_window.help_action)
        self.chat_window.addAction(self.main_window.redial_action)
        self.chat_window.addAction(self.main_window.join_conference_action)
        self.chat_window.addAction(self.main_window.mute_action)
        self.chat_window.addAction(self.main_window.silent_action)
        self.chat_window.addAction(self.main_window.preferences_action)
        self.chat_window.addAction(self.main_window.transfers_window_action)
        self.chat_window.addAction(self.main_window.logs_window_action)

        self.ip_address_monitor = IPAddressMonitor()
        self.log_manager = LogManager()
        self.presence_manager = PresenceManager()
        self.session_manager = SessionManager()
        self.update_manager = UpdateManager()
        self.server_call_history = ServerCallHistory()

        # Prevent application from exiting after last window is closed if system tray was initialized
        if self.main_window.system_tray_icon:
            self.setQuitOnLastWindowClosed(False)

        self.main_window.check_for_updates_action.triggered.connect(self.update_manager.check_for_updates)
        self.main_window.check_for_updates_action.setVisible(self.update_manager != Null)

        if getattr(sys, 'frozen', False):
            XMLDocument.schema_path = Resources.get('xml-schemas')

        Account.register_extension(AccountExtension)
        BonjourAccount.register_extension(BonjourAccountExtension)
        Contact.register_extension(ContactExtension)
        ContactURI.register_extension(ContactURIExtension)
        Group.register_extension(GroupExtension)
        # stamp every local contact and group write with this device, its user agent and the time
        addressbook_origin.install(Contact, Group,
                                   device_id=this_device_id,
                                   agent=lambda: SIPSimpleSettings().user_agent,
                                   log=lambda line: ActivityLog().info(line))
        from blink.rtp_log import RTPLog
        RTPLog().start()        # the RTP Media tab of the logs window and logs/rtp_trace.txt
        from blink.sylk_discovery import SylkServerDiscovery
        SylkServerDiscovery().start()   # the domains' SylkServer settings (DNS TXT _sylkserver.<domain>), cached
        from blink.account_storage import AccountStorage
        AccountStorage().start()        # contact avatars in the SylkServer account storage (docs/CONTACT-AVATARS.md)
        from blink.key_storage import KeyStorage
        KeyStorage().start()            # the PGP key escrow in the account storage (SylkServer docs/PRIVATE-KEY-STORAGE.md)
        SIPSimpleSettings.register_extension(SIPSimpleSettingsExtension)

        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.sip_application)
        for name in self.__activity_notifications__:
            notification_center.add_observer(self, name=name)

        branding.setup(self)

    def run(self):
        self.first_run = not os.path.exists(ApplicationData.get('config')) or getattr(self, 'new_profile', False)
        self._install_signal_handlers()
        self.sip_application.start(FileStorage(ApplicationData.directory))
        self.exec()
        self.quitting = True
        self.session_manager.stopping = True    # no more downloads: the event loop that would tell it is gone
        activity = ActivityLog()
        activity.info('User interface closed, stopping the SIP application')
        self.update_manager.shutdown()
        self.sip_application.stop()
        self.sip_application.thread.join()
        activity.info('SIP application stopped')
        self.log_manager.stop()
        if self.reinit:
            from blink import instance_lock
            instance_lock.release()     # the restarted image takes it again
            os.execl(sys.executable, sys.executable, *sys.argv)

    def _install_signal_handlers(self):
        # Python only runs signal handlers when the interpreter gets control,
        # which may not happen while Qt sits in its event loop. The wakeup fd
        # makes the event loop notice the signal immediately.
        self._signal_rsock, self._signal_wsock = socket.socketpair()
        self._signal_rsock.setblocking(False)
        self._signal_wsock.setblocking(False)
        signal.set_wakeup_fd(self._signal_wsock.fileno())
        self._signal_notifier = QSocketNotifier(self._signal_rsock.fileno(), QSocketNotifier.Type.Read, self)
        self._signal_notifier.activated.connect(self._SH_SignalWakeup)
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum, frame):
        name = signal.Signals(signum).name
        if self.quitting:
            # second signal while shutting down (e.g. the SIP stack waits for
            # unregistration to time out): give up waiting
            ActivityLog().warning('Received %s during shutdown, exiting immediately' % name)
            os._exit(1)
        # quit from the event loop (see _SH_SignalWakeup), not from inside
        # whatever code the handler interrupted
        self._pending_signal = name

    def _SH_SignalWakeup(self):
        try:
            while self._signal_rsock.recv(64):
                pass
        except BlockingIOError:
            pass
        name, self._pending_signal = self._pending_signal, None
        if name is not None and not self.quitting:
            ActivityLog().info('Received %s, quitting' % name)
            self.quitting = True
            self.quit()

    def _check_default_font(self):
        """Some desktops (Raspberry Pi OS among them, with fonts-noto-color-emoji installed and no
        platform theme) resolve the default sans-serif to the colour emoji font: its digits, colon
        and space are emoji-wide, so a time reads "0 9 : 2 3" and every widget is too large. The
        text font then becomes the first real one available; emoji still come from the emoji font
        by fallback."""
        from PyQt6.QtGui import QFont, QFontDatabase, QFontInfo
        font = self.font()
        family = QFontInfo(font).family()
        if 'emoji' not in family.lower():
            return
        available = set(QFontDatabase.families())
        for candidate in ('Noto Sans', 'DejaVu Sans', 'Liberation Sans', 'Cantarell', 'Ubuntu', 'FreeSans', 'Arial'):
            if candidate in available:
                replacement = QFont(font)
                replacement.setFamilies([candidate])
                self.setFont(replacement)
                ActivityLog().warning(f'[ui] The default font resolved to {family} (an emoji font), using {candidate} instead. '
                                      f'Check with: fc-match sans-serif')
                return
        ActivityLog().warning(f'[ui] The default font resolved to {family} (an emoji font) and no other sans-serif font was found: install fonts-noto-core or fonts-dejavu-core')

    def quit(self):
        ActivityLog().info('Quit requested')
        import sys
        if 'blink.webrtc.videoroomwindow' in sys.modules:     # loaded only when a room was joined
            for window in list(sys.modules['blink.webrtc.videoroomwindow'].VideoroomWindow.windows.values()):
                window.close()      # leaves the room
        self.chat_window.close()
        self.main_window.close()
        super(Blink, self).quit()

    def restart(self):
        self.reinit = True
        self.quit()

    @property
    def available_codecs(self):
        if SIPApplication and SIPApplication.engine and SIPApplication.engine._ua:
            return list(codec.decode() for codec in SIPApplication.engine._ua.available_codecs)
        else:
            return []

    @property
    def available_video_codecs(self):
        if SIPApplication and SIPApplication.engine and SIPApplication.engine._ua:
            return list(codec.decode() for codec in SIPApplication.engine._ua.available_video_codecs)
        else:
            return []

    def _log_versions(self):
        from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR
        activity = ActivityLog()
        activity.info('Starting Blink %s (%s)' % (__version__, __date__))
        activity.info('Running on %s %s (%s), Python %s, PyQt %s, Qt %s' % (platform.system(), platform.release(), platform.machine(), platform.python_version(), PYQT_VERSION_STR, QT_VERSION_STR))
        try:
            from sipsimple.core import CORE_REVISION, PJ_VERSION, PJ_SVN_REVISION
        except ImportError:
            activity.info('Using SIP SIMPLE SDK version %s' % sdk_version)
        else:
            try:
                from sipsimple.core import CORE_BUILD
            except ImportError:
                CORE_BUILD = None
            core_version = '%s build %s' % (CORE_REVISION, CORE_BUILD) if CORE_BUILD is not None else CORE_REVISION
            pj_version = PJ_VERSION.decode() if isinstance(PJ_VERSION, bytes) else PJ_VERSION
            activity.info('Using SIP SIMPLE SDK version %s, core version %s, PJSIP version %s (rev %s)' % (sdk_version, core_version, pj_version, PJ_SVN_REVISION))
        activity.info('Data directory: %s' % ApplicationData.directory)

    def _log_media(self):
        settings = SIPSimpleSettings()
        activity = ActivityLog()
        activity.info('SIP device ID: %s' % settings.instance_id)
        activity.info('Core audio codecs: %s' % ', '.join(self.available_codecs))
        activity.info('Configured audio codecs: %s' % ', '.join(settings.rtp.audio_codec_list))
        # stereo calls (blink/stereo.py): an SDK with stereo audio (audio.stereo), and Opus
        if not hasattr(settings.audio, 'stereo'):
            activity.info('Stereo audio: not supported by this SDK')
        elif 'opus' not in [codec.lower() for codec in self.available_codecs]:
            activity.info('Stereo audio: supported by the SDK, but Opus is not available')
        else:
            activity.info('Stereo audio: supported (Opus stereo), Enable Stereo Mode %s, audio %s' % ('on' if settings.audio.enable_stereo else 'off', 'in stereo' if settings.audio.stereo else 'in mono'))
        activity.info('Conference audio levels (RFC 6465): %s' % conference_audio_levels_support())
        activity.info('Core video codecs: %s' % ', '.join(self.available_video_codecs))
        activity.info('Configured video codecs: %s' % ', '.join(settings.rtp.video_codec_list))
        activity.info('Audio devices: input %s, output %s, alert %s' % (settings.audio.input_device, settings.audio.output_device, settings.audio.alert_device))
        engine = SIPApplication.engine
        try:
            video_devices = [device for device in engine.video_devices if device not in ('system_default', None)]
        except Exception:
            video_devices = []
        if video_devices:
            activity.info('Available video cameras: %s' % ', '.join(video_devices))
            from blink.camera_formats import log_camera_formats
            log_camera_formats(video_devices)
        activity.info('Using video camera %s' % settings.video.device)

    def event(self, event):
        if event.type() == QEvent.Type.ApplicationPaletteChange and not getattr(self, '_theme_change_pending', False):
            self._theme_change_pending = True     # one per burst: a change arrives as several palette events
            QTimer.singleShot(0, self._theme_did_change)
        return super(Blink, self).event(event)

    def _theme_did_change(self):
        self._theme_change_pending = False
        if self._match_color_scheme():
            return          # our own palette is coming, with its own change
        from blink.widgets.color import apply_theme_change
        self._log_theme('The theme changed')
        apply_theme_change()

    def _log_theme(self, what):
        from blink.widgets.color import color_scheme, is_dark_theme
        window = self.palette().color(QPalette.ColorRole.Window).name()
        from blink.widgets.color import PortalColorScheme
        portal = PortalColorScheme.instance()
        portal_text = (portal.value or 'no preference') if portal.available else 'not available'
        ActivityLog().info(f"[ui] {what}: system scheme {color_scheme() or 'unknown'} (desktop portal: {portal_text}), palette {'dark' if is_dark_theme() else 'light'} (window {window}"
                           f"{', set by Blink' if self._own_palette else ''}), platform {self.platformName()}, style {self.style().baseStyle().name() if isinstance(self.style(), QProxyStyle) else self.style().name()}, "
                           f"platform theme {os.environ.get('QT_QPA_PLATFORMTHEME') or '-'}, desktop {os.environ.get('XDG_CURRENT_DESKTOP') or '-'}")

    def _match_color_scheme(self):
        """Make the palette agree with the system's light/dark scheme. Returns True when it set one.

        Some platform themes report the scheme but keep handing out a light palette (seen on
        Linux: every switch produced a light palette, dark included). Then Blink sets the
        palette itself: its own dark or light one (the style's standard palette is the platform theme's, dark under gtk2)."""
        from blink.widgets.color import color_scheme, dark_palette, is_dark_theme, light_palette
        scheme = color_scheme()
        if scheme is None:
            return False
        if self._own_palette is None:
            # the platform's own palette, kept to be put back: it is the desktop's look
            # (gtk2 reads Yaru), where ours is only Fusion's
            self._platform_palettes.setdefault('dark' if is_dark_theme() else 'light', QPalette(self.palette()))
            if (scheme == 'dark') == is_dark_theme():
                return False    # the platform follows the scheme: leave it the platform's palette
        if self._own_palette == scheme:
            return False
        self._own_palette = scheme
        palette = self._platform_palettes.get(scheme)
        source = "the desktop's, kept from earlier" if palette is not None else "Blink's own"
        ActivityLog().info(f"[ui] The system scheme is {scheme} and the palette did not follow, setting a {scheme} palette ({source})")
        self.setPalette(palette if palette is not None else dark_palette() if scheme == 'dark' else light_palette())
        return True

    def eventFilter(self, watched, event):
        if watched in (self.main_window, self.chat_window):
            if event.type() == QEvent.Type.Show:
                watched.__closed__ = False
            elif event.type() == QEvent.Type.Close:
                watched.__closed__ = True
                if self.main_window.__closed__ and self.chat_window.__closed__:
                    # close auxiliary windows
                    self.main_window.conference_dialog.close()
                    self.main_window.podcast_dialog.close()
                    self.main_window.filetransfer_window.close()
                    self.main_window.preferences_window.close()
        if watched is self.chat_window:
            if event.type() == QEvent.Type.WindowActivate:
                #self.main_window.hide_new_messages_label()
                try:
                    watched.confirm_read_messages(watched.selected_session)
                except KeyError:
                    pass
        return False

    def customEvent(self, event):
        handler = getattr(self, '_EH_%s' % event.name, Null)
        handler(event)

    def _EH_CallFunctionEvent(self, event):
        try:
            event.function(*event.args, **event.kw)
        except:
            log.exception('Exception occurred while calling function %s in the GUI thread' % event.function.__name__)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPApplicationWillStart(self, notification):
        self.log_manager.start()
        self.presence_manager.start()

    VIDEO_SETTINGS_VERSION = 2

    def _migrate_video_settings(self):
        """Once, put the video settings to the defaults in configuration.settings."""
        blink_settings = BlinkSettings()
        if blink_settings.video_settings_version >= self.VIDEO_SETTINGS_VERSION:
            return
        settings = SIPSimpleSettings()
        video = settings.video
        changes = []
        for name, group, value in (('resolution', video, '640x480'), ('framerate', video, 24), ('max_bitrate', video, 0.8)):
            attribute = name.rsplit('.', 1)[-1]
            if str(getattr(group, attribute)) != str(value):
                changes.append('%s %s -> %s' % (name, getattr(group, attribute), value))
                setattr(group, attribute, value)
        if changes:
            settings.save()
            ActivityLog().info('Video settings updated: %s' % ', '.join(changes))
        blink_settings.video_settings_version = self.VIDEO_SETTINGS_VERSION
        blink_settings.save()

    PREFERRED_MEDIA_VERSION = 1

    def _migrate_preferred_media(self):
        """Once, contacts that prefer audio go to messages: double-click / Enter follows the
        preferred media again, and 'audio' was what contacts made from the call history and
        imports got, and the old default, not a choice made in the contact editor."""
        blink_settings = BlinkSettings()
        if blink_settings.preferred_media_version >= self.PREFERRED_MEDIA_VERSION:
            return
        from sipsimple.addressbook import AddressbookManager
        from blink.contacts import in_one_xcap_update
        contacts = [contact for contact in AddressbookManager().get_contacts() if contact.preferred_media == 'audio']

        def reset_preferred_media():
            for contact in contacts:
                contact.preferred_media = 'messages'
                contact.save()
        if contacts:
            in_one_xcap_update('preferred-media-migration', reset_preferred_media)
            ActivityLog().info('Preferred media of %d contacts changed from audio to messages' % len(contacts))
        blink_settings.preferred_media_version = self.PREFERRED_MEDIA_VERSION
        blink_settings.save()

    @staticmethod
    def _pin_h264_settings():
        """H.264 is not configurable: Constrained Baseline, which is all WebRTC peers
        (libwebrtc, Sylk Mobile, browsers) decode, at the level of the resolution."""
        settings = SIPSimpleSettings()
        h264 = settings.video.h264
        level = H264_LEVELS.get(str(settings.video.resolution), '3.1')
        changes = []
        if h264.profile != 'baseline':
            changes.append('profile %s -> baseline' % h264.profile)
            h264.profile = 'baseline'
        if h264.level != level:
            changes.append('level %s -> %s' % (h264.level, level))
            h264.level = level
        if changes:
            settings.save()
            ActivityLog().info('H.264 settings: %s' % ', '.join(changes))

    @run_in_gui_thread
    def _NH_SIPApplicationDidStart(self, notification):
        try:
            self._migrate_video_settings()
            self._pin_h264_settings()
        except Exception as e:
            ActivityLog().error('Cannot update the video settings: %s' % e)
        try:
            self._migrate_preferred_media()
        except Exception as e:
            ActivityLog().error('Cannot migrate the contacts preferred media: %s' % e)
        self.ip_address_monitor.start()
        try:
            from blink.reactor_watch import ReactorWatch
            self.reactor_watch = ReactorWatch()
            self.reactor_watch.start()          # a blocked SIP reactor thread (DNS lookups that time out) is logged, with its stack
        except Exception as e:
            ActivityLog().error('Cannot watch the SIP reactor thread: %s' % e)
        try:
            from blink.desktop_dnd import DesktopDoNotDisturb
            DesktopDoNotDisturb().start()       # the desktop's Do Not Disturb turns Silent on and off
        except Exception as e:
            ActivityLog().error('Cannot follow the desktop Do Not Disturb: %s' % e)
        self.main_window.show()
        try:
            from blink.pgp_decryptor import BackgroundDecryptor
            BackgroundDecryptor().start()       # stored ciphertext opened slowly, out of the GUI and db threads
        except Exception as e:
            ActivityLog().error('Cannot start the background decryption: %s' % e)
        accounts = AccountManager().get_accounts()
        if not accounts or (self.first_run and accounts == [BonjourAccount()]):
            self.main_window.preferences_window.show_create_account_dialog()
        self.update_manager.initialize()
        self._log_media()
        msg = 'Available audio codecs: %s\n' % ", ".join(self.available_codecs)
        NotificationCenter().post_notification('UILogMessage', data=NotificationData(message=msg, section='sip'))
        msg = 'Available video codecs: %s\n' % ", ".join(self.available_video_codecs)
        NotificationCenter().post_notification('UILogMessage', data=NotificationData(message=msg, section='sip'))

    def _NH_SIPApplicationWillEnd(self, notification):
        ActivityLog().info('Stopping Blink')
        calls = getattr(getattr(self, 'main_window', None), 'cutemusic_calls', None)
        if calls is not None:
            calls.stop()        # AG CuteMusic no longer shows our calls
        self.ip_address_monitor.stop()
        if getattr(self, 'reactor_watch', None) is not None:
            self.reactor_watch.stop()
        from blink.desktop_dnd import DesktopDoNotDisturb
        DesktopDoNotDisturb().stop()

    def _NH_SIPAccountManagerWillStart(self, notification):
        if getattr(notification.data, 'bonjour_available', False):
            ActivityLog().info('Bonjour discovery is available')
        else:
            ActivityLog().info('Bonjour discovery is not available')

    def _NH_SIPAccountDidActivate(self, notification):
        ActivityLog().info('Account %s activated' % notification.sender.id)
        self.registration_watch.arm(notification.sender)

    def _NH_SIPAccountDidDeactivate(self, notification):
        ActivityLog().info('Account %s deactivated' % notification.sender.id)
        self.registration_watch.disarm(notification.sender)

    def _NH_SIPAccountRegistrationDidSucceed(self, notification):
        account = notification.sender
        self.registration_watch.disarm(account)
        data = notification.data
        address = '%s:%s;transport=%s' % (data.registrar.address, data.registrar.port, data.registrar.transport)
        contact = str(data.contact_header.uri)
        registrar_changed = self.registrar_addresses.get(account.id) != address
        contact_changed = self.contact_addresses.get(account.id) != contact
        if registrar_changed and contact_changed:
            ActivityLog().info('[register] Account %s registered contact %s at %s for %d seconds' % (account.id, contact, address, data.expires))
        elif contact_changed:
            ActivityLog().debug('[register] Account %s changed contact to %s' % (account.id, contact))
        elif registrar_changed:
            ActivityLog().debug('[register] Account %s changed registrar to %s' % (account.id, address))
        self.registrar_addresses[account.id] = address
        self.contact_addresses[account.id] = contact
        if account.contact.public_gruu is not None:
            ActivityLog().debug('[register] Account %s has public SIP GRUU %s' % (account.id, account.contact.public_gruu))

    def _NH_SIPAccountRegistrationDidFail(self, notification):
        account = notification.sender
        self.registration_watch.disarm(account)
        error = notification.data.error
        error = error.decode(errors='replace') if isinstance(error, bytes) else str(error)
        ActivityLog().warning('[register] Account %s failed to register: %s' % (account.id, error))
        self._log_registrar_routes(account)
        if 'ECERTVERIF' in error or 'certificate' in error.lower():
            self._diagnose_tls(account)

    def _NH_SIPAccountRegistrationGotAnswer(self, notification):
        # one answer per registrar tried, when the SDK reports them
        data = notification.data
        registrar = getattr(data, 'registrar', None)
        code = getattr(data, 'code', None)
        if registrar is None or code is None or 200 <= code < 300:
            return
        reason = data.reason.decode(errors='replace') if isinstance(getattr(data, 'reason', None), bytes) else getattr(data, 'reason', '')
        ActivityLog().warning('[register] Account %s registrar %s:%s;transport=%s answered %s %s' % (notification.sender.id, registrar.address, registrar.port, registrar.transport, code, reason))

    def _log_registrar_routes(self, account):
        """Log where the registration goes: the same lookup the SDK makes (outbound proxy, or the
        domain's NAPTR/SRV/A records), in the order the registrars are tried."""
        from sipsimple.core import SIPURI
        from sipsimple.lookup import DNSLookup
        proxy = account.sip.outbound_proxy
        if proxy is not None:
            uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
            source = 'outbound proxy %s' % proxy.host
        else:
            uri = SIPURI(host=account.id.domain)
            source = 'DNS of %s' % account.id.domain
        lookup = DNSLookup()
        self._registrar_lookups[lookup] = (account, source)
        NotificationCenter().add_observer(self, sender=lookup)
        lookup.lookup_sip_proxy(uri, SIPSimpleSettings().sip.transport_list, tls_name=account.sip.tls_name or uri.host)

    def _NH_DNSLookupDidSucceed(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        account, source = self._registrar_lookups.pop(notification.sender, (None, None))
        if account is None:
            return
        routes = ', '.join('%s:%s;transport=%s' % (route.address, route.port, route.transport) for route in notification.data.result)
        now = time.monotonic()
        last_time, last_routes = self._registrar_logged.get(account.id, (None, None))
        if last_routes == routes and now - last_time < 600:
            return  # same destinations as the last failure, said once every 10 minutes
        self._registrar_logged[account.id] = (now, routes)
        ActivityLog().warning('[register] Account %s registers through %s: %s (tried in this order)' % (account.id, source, routes or 'no destinations'))

    def _NH_DNSLookupDidFail(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        account, source = self._registrar_lookups.pop(notification.sender, (None, None))
        if account is not None:
            ActivityLog().warning('[register] Account %s cannot find its registrar (%s): %s' % (account.id, source, notification.data.error))

    tls_diagnosis_interval = 300  # seconds between certificate checks of one account

    def _diagnose_tls(self, account):
        """Find out why a TLS certificate was refused: PJSIP only says that it was.

        The server is contacted again from Python with the same CA list and server
        name, and the refusal reason (unknown issuer, name mismatch, expired) is
        logged with who issued the certificate, for whom and until when.
        """
        now = time.monotonic()
        if now - self._tls_diagnosed.get(account.id, -self.tls_diagnosis_interval) < self.tls_diagnosis_interval:
            return
        self._tls_diagnosed[account.id] = now
        settings = SIPSimpleSettings()
        ca_file = settings.tls.ca_list.normalized if settings.tls.ca_list is not None else None
        server_name = account.sip.tls_name or account.id.domain
        targets = []
        registrar = self.registrar_addresses.get(account.id)
        if registrar and registrar.endswith('transport=tls'):
            host, _, port = registrar.partition(';')[0].rpartition(':')
            targets.append((host, int(port)))
        proxy = account.sip.outbound_proxy
        if proxy is not None and proxy.transport == 'tls':
            targets.append((proxy.host, proxy.port or 5061))
        if not targets:
            targets.append((account.id.domain, 5061))
        Thread(target=self._check_tls_certificate, args=(account.id, targets[0], server_name, ca_file), name='tls-check', daemon=True).start()

    @staticmethod
    def _check_tls_certificate(account_id, target, server_name, ca_file):
        """Check every address of the server: the chain against the CA list, and the
        certificate's name against the TLS name and against the host name."""
        import ssl
        from gnutls.crypto import X509Certificate
        activity = ActivityLog()
        host, port = target
        try:
            addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
        except OSError as e:
            activity.warning('[tls] Cannot resolve %s for account %s: %s' % (host, account_id, e))
            return

        def attempt(address, name, check_name, cafile=ca_file):
            context = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
            context.check_hostname = check_name
            try:
                with socket.create_connection((address, port), timeout=10) as raw_socket:
                    with context.wrap_socket(raw_socket, server_hostname=name) as tls_socket:
                        tls_socket.getpeercert(binary_form=True)
            except ssl.SSLCertVerificationError as e:
                return e.verify_message or str(e)
            except (OSError, ssl.SSLError) as e:
                return 'cannot connect: %s' % e
            return 'ok'

        def describe(address):
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            try:
                with socket.create_connection((address, port), timeout=10) as raw_socket:
                    with context.wrap_socket(raw_socket, server_hostname=server_name) as tls_socket:
                        der = tls_socket.getpeercert(binary_form=True)
                certificate = X509Certificate(ssl.DER_cert_to_PEM_cert(der).encode())
                until = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(certificate.expiration_time))
                alt_names = ', '.join(str(name) for name in getattr(certificate, 'alternative_names', None).dns) if getattr(certificate, 'alternative_names', None) else ''
                return '%s%s, issued by %s, valid until %s' % (certificate.subject, (' (also %s)' % alt_names) if alt_names else '', certificate.issuer, until)
            except Exception as e:
                return 'certificate unreadable: %s' % e

        names = [server_name] + ([host] if host != server_name else [])
        refused = False
        for address in addresses:
            chain = attempt(address, server_name, False)
            checks = ['chain %s' % chain] + ['name %s %s' % (name, attempt(address, name, True) if chain == 'ok' else 'not checked') for name in names]
            if chain != 'ok' and ca_file:
                checks.append('system CA store %s' % attempt(address, server_name, False, cafile=None))
            refused = refused or any(not check.endswith(' ok') for check in checks[:2])
            activity.info('[tls] %s %s:%d for account %s: %s; %s' % (host, address, port, account_id, ', '.join(checks), describe(address)))
        if not refused:
            activity.info('[tls] Every address of %s verifies here with %s and name %s; the SIP stack checks something else (see the PJSIP trace)'
                          % (host, ca_file or 'the system CA store', server_name))

    # Calls, one line when they start, are answered, and end or fail

    @staticmethod
    def _call_party(session):
        identity = getattr(session, 'remote_identity', None)
        uri = getattr(identity, 'uri', None)
        if uri is None:
            return '?'
        user, host = uri.user, uri.host
        user = user.decode(errors='replace') if isinstance(user, bytes) else user
        host = host.decode(errors='replace') if isinstance(host, bytes) else host
        name = getattr(identity, 'display_name', None)
        return f'{name} <{user}@{host}>' if name else f'{user}@{host}'

    @staticmethod
    def _call_info(session, streams=None):
        streams = streams if streams is not None else (session.streams or session.proposed_streams or ())
        media = ', '.join(stream.type for stream in streams) or 'no media'
        call_id = getattr(getattr(session, '_invitation', None), 'call_id', None)
        call_id = call_id.decode(errors='replace') if isinstance(call_id, bytes) else call_id
        account = getattr(getattr(session, 'account', None), 'id', '?')
        return f'{media}, account {account}' + (f', Call-ID {call_id}' if call_id else '')

    @staticmethod
    def _call_route(session):
        """Where the INVITE went: transport:address:port (and the TLS name), or '' before it is known."""
        return Blink._route_text(getattr(session, 'route', None))

    @staticmethod
    def _route_text(route):
        """' via transport:address:port (tls_name ...)' of a route, or ''."""
        if route is None:
            return ''
        address = getattr(route, 'address', None)
        address = address.decode(errors='replace') if isinstance(address, bytes) else address
        transport = getattr(route, 'transport', None) or 'udp'
        tls_name = getattr(route, 'tls_name', None)
        tls_name = tls_name.decode(errors='replace') if isinstance(tls_name, bytes) else tls_name
        return f' via {transport}:{address}:{getattr(route, "port", "?")}' + (f' (tls_name {tls_name})' if transport == 'tls' and tls_name else '')

    @staticmethod
    def _call_duration(session):
        start, end = getattr(session, 'start_time', None), getattr(session, 'end_time', None)
        if not start or not end:
            return ''
        seconds = int((end - start).total_seconds())
        return f' after {seconds // 3600}h{seconds % 3600 // 60:02d}m{seconds % 60:02d}s' if seconds >= 3600 else f' after {seconds // 60}m{seconds % 60:02d}s'

    def _NH_SIPSessionNewOutgoing(self, notification):
        session = notification.sender
        streams = getattr(notification.data, 'streams', None)
        ActivityLog().info(f'[call] Outgoing call to {self._call_party(session)}{self._call_route(session)} ({self._call_info(session, streams)})')

    def _NH_SIPSessionNewIncoming(self, notification):
        session = notification.sender
        streams = getattr(notification.data, 'streams', None)
        ActivityLog().info(f'[call] Incoming call from {self._call_party(session)} ({self._call_info(session, streams)})')

    def _NH_SIPSessionDidStart(self, notification):
        session = notification.sender
        ActivityLog().info(f'[call] Call with {self._call_party(session)} started ({self._call_info(session)})')

    def _NH_SIPSessionDidEnd(self, notification):
        session = notification.sender
        originator = getattr(notification.data, 'originator', None)
        by = f' by {originator}' if originator else ''
        ActivityLog().info(f'[call] Call with {self._call_party(session)} ended{by}{self._call_duration(session)} ({self._call_info(session)})')

    def _NH_SIPSessionWillTryNextRoute(self, notification):
        # sipsimple Session.connect: the INVITE could not reach a proxy (a transport error, no answer), the next one is tried
        session = notification.sender
        data = notification.data
        reason = getattr(data, 'reason', None) or 'unreachable'
        ActivityLog().warning(f'[call] Call to {self._call_party(session)} not sent{self._route_text(data.failed_route)}: {reason}; trying{self._route_text(data.route)}'.replace('trying via', 'trying'))

    def _NH_SIPSessionDidFail(self, notification):
        session = notification.sender
        data = notification.data
        code = getattr(data, 'code', None)
        reason = getattr(data, 'reason', None)
        failure = getattr(data, 'failure_reason', None)
        originator = getattr(data, 'originator', None)
        what = ' '.join(str(part) for part in (code, reason) if part) or 'no answer'
        detail = f', {failure}' if failure and failure != reason else ''
        by = f' ({originator})' if originator else ''
        route = self._call_route(session) if getattr(session, 'direction', None) == 'outgoing' else ''
        ActivityLog().warning(f'[call] Call with {self._call_party(session)} failed{by}: {what}{detail}{route} ({self._call_info(session)})')
        if 'media stream' in f'{reason} {failure}'.lower() or 'msrp' in f'{reason} {failure}'.lower():
            self._explain_msrp_failure(session, failure or reason)

    @staticmethod
    def _msrp_paths(session):
        """(stream type, the far end's MSRP path) of each MSRP stream of a session, from its SDP."""
        paths = []
        for stream in list(getattr(session, 'streams', None) or []) + list(getattr(session, 'proposed_streams', None) or []):
            if getattr(stream, 'type', None) not in ('chat', 'file-transfer'):
                continue
            media = getattr(stream, 'remote_media', None)
            try:
                path = media.attributes.getfirst(b'path') if media is not None else None
            except Exception:
                path = None
            if path:
                path = path.decode() if isinstance(path, bytes) else str(path)
                if (stream.type, path) not in paths:
                    paths.append((stream.type, path))
        return paths

    def _explain_msrp_failure(self, session, reason):
        """Why an MSRP stream could not start, in words: the address the far end gave, and whether it can be reached at all."""
        import ipaddress
        import re
        from blink.logging import msrp_note
        party = self._call_party(session)
        paths = self._msrp_paths(session)
        if not paths:
            text = f'MSRP with {party} did not start ({reason}): no MSRP path known for the far end'
            ActivityLog().warning(f'[msrp] {text}')
            msrp_note(text)
            return
        for stream_type, path in paths:
            uri = path.split()[-1]       # the far end is the last hop of the path
            match = re.match(r'^msrps?://([^:/;]+|\[[^\]]+\]):(\d+)', uri)
            host, port = (match.group(1).strip('[]'), match.group(2)) if match else (None, None)
            try:
                address = ipaddress.ip_address(host) if host else None
            except ValueError:
                address = None         # a host name
            certificate = re.search(r'(peer certificate[^(]*|certificate[^(]*(not trusted|expired|revoked|issuer is unknown)[^(]*)', str(reason), re.IGNORECASE)
            if certificate is not None:
                issued = re.search(r'for CN (.+?) issued by (.+?)(?: at |$)', str(reason))
                why = (f'the TLS certificate of {host}:{port} was refused ({certificate.group(0).strip().rstrip(":")}'
                       + (f'; it is for {issued.group(1)}, issued by {issued.group(2)}' if issued else '')
                       + '): the far end reached, but its MSRP server uses a certificate that is not trusted '
                         '(on SylkServer: [TLS] certificate, a certificate for its MSRP hostname)')
            elif address is not None and (address.is_private or address.is_loopback or address.is_link_local):
                why = (f'the far end advertised the private address {host}:{port}, which cannot be reached from here: '
                       f'its MSRP server is behind NAT or in a container without a public address (on SylkServer: '
                       f'[MSRP] msrp_hostname and a reachable port, e.g. host networking)')
            elif host:
                why = (f'no MSRP connection to {host}:{port} within the timeout: the far end does not answer there '
                       f'(a firewall, or a port that is not forwarded to it)')
            else:
                why = f'the far end gave an MSRP path that cannot be read: {uri}'
            text = f'MSRP {stream_type} with {party} did not start ({reason}): {why}'
            ActivityLog().warning(f'[msrp] {text}')
            msrp_note(text)

    def _NH_SIPAccountRegistrationDidEnd(self, notification):
        account = notification.sender
        ActivityLog().info('[register] Account %s was unregistered' % account.id)
        self.registrar_addresses.pop(account.id, None)
        self.contact_addresses.pop(account.id, None)

    def _NH_TLSTransportHasChanged(self, notification):
        data = notification.data
        ActivityLog().info('TLS transport verify server: %s' % data.verify_server)
        ActivityLog().info('TLS transport certificate: %s' % data.certificate)
        ActivityLog().info('TLS transport authorities: %s' % data.ca_file)

    certificate_error_interval = 600  # seconds between identical certificate error lines for one server

    def _NH_SIPEngineTransportGotCertificateError(self, notification):
        # PJSIP refused a TLS server certificate: log the exact reasons, per server tried,
        # also when a later route (e.g. TCP) registers fine and no failure is reported
        data = notification.data
        reason = getattr(data, 'reason', None) or 'unknown verification error'
        server = getattr(data, 'remote_ip', None) or getattr(data, 'remote_address', None)
        key = (server, reason)
        now = time.monotonic()
        if now - self._certificate_errors_logged.get(key, -self.certificate_error_interval) < self.certificate_error_interval:
            return
        self._certificate_errors_logged[key] = now
        ActivityLog().warning('TLS certificate of %s refused (server name %s): %s (verify status 0x%x)' % (server, getattr(data, 'remote_hostname', None), reason, getattr(data, 'verify_status', 0) or 0))
        certificate = getattr(data, 'certificate', None)
        if certificate:
            ActivityLog().warning('TLS certificate of %s: subject %s, issuer %s, valid %s - %s, names %s' % (server,
                                  certificate.get('subject_info') or certificate.get('subject'),
                                  certificate.get('issuer_info') or certificate.get('issuer'),
                                  certificate.get('not_before'), certificate.get('not_after'),
                                  ', '.join(certificate.get('alternative_names') or []) or 'none'))

    def _NH_XCAPManagerDidDiscoverServerCapabilities(self, notification):
        manager = notification.sender
        if manager.xcap_root is None:
            return
        ActivityLog().debug('Using XCAP root %s for account %s' % (manager.xcap_root, manager.account.id))
        ActivityLog().debug('XCAP server capabilities: %s' % ', '.join(notification.data.auids))

    def _NH_XCAPManagerClientError(self, notification):
        manager = notification.sender
        ActivityLog().error('XCAP error for account %s (%s): %s' % (manager.account.id, manager.xcap_root, notification.data.error))

    def _NH_SystemIPAddressDidChange(self, notification):
        ActivityLog().info('IP address changed from %s to %s' % (notification.data.old_ip_address, notification.data.new_ip_address))

    def _NH_SIPApplicationDidEnd(self, notification):
        self.presence_manager.stop()

    @run_in_gui_thread
    def _NH_SIPApplicationGotFatalError(self, notification):
        log.error('Fatal error:\n{}'.format(notification.data.traceback))
        ActivityLog().error('Fatal error:\n%s' % notification.data.traceback)
        QMessageBox.critical(self.main_window, "Fatal Error", "A fatal error occurred, {} will now exit.".format(self.applicationName()))
        sys.exit(1)
