
import hashlib
import importlib.util
import os
import sys

from functools import partial

from PyQt6.QtCore import Qt, QRectF, QSettings, QSize, QTimer, QUrl, QTranslator
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QAction, QActionGroup, QPainter, QPalette, QShortcut
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QStyle, QStyleOptionComboBox, QStyleOptionFrame, QSystemTrayIcon, QApplication, QStyleFactory
from PyQt6.QtWidgets import QLabel, QMessageBox, QProgressBar, QSizePolicy, QSplitter, QToolButton, QVBoxLayout, QWidget

from application.notification import IObserver, NotificationCenter
from application.python import Null, limit
from zope.interface import implementer

from sipsimple.account import Account, AccountManager, BonjourAccount
from sipsimple.application import SIPApplication
from sipsimple.configuration.datatypes import Path
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.session import IllegalStateError

from blink import cutemusic
from blink.aboutpanel import AboutPanel
from blink.camera_formats import log_camera_formats, usable_cameras
from blink.accounts import AccountModel, ActiveAccountModel, ServerToolsAccountModel
from blink.contacts import Contact, ContactEditorDialog, ContactModel, ContactSearchModel, URIUtils, ContactURI, conversation_uri, google_contacts_available
from blink.filetransferwindow import FileTransferWindow
from blink.history import HistoryManager, conversation_key
from blink.messages import MessageManager
from blink.screensharing.support import can_share_my_screen, can_view_screens, vnc_screen_sharing_offered
from blink.launcher import LauncherBadge
from blink.logging import ActivityLog
from blink.messagepane import MessagePane
from blink.preferences import PreferencesWindow
from blink.sessions import ConferenceDialog, SessionManager, AudioSessionModel, ConferenceParticipantListView, StreamDescription
from blink.configuration.datatypes import IconDescriptor, FileURL, PresenceState
from blink.configuration.settings import BlinkSettings
from blink.presence import PendingWatcherDialog
from blink.resources import ApplicationData, IconManager, Resources, themed_icon, ui_settings, load_ui_type
from blink.util import run_in_gui_thread, translate
from blink.widgets.buttons import AccountState, SwitchViewButton
from blink.widgets.color import follow_theme
from blink.widgets.style import make_segmented


# the server tools show the account's web pages in a QtWebEngine window: builds without
# QtWebEngine (Windows) have none
if importlib.util.find_spec('PyQt6.QtWebEngineWidgets') is not None:
    from blink.servertools import ServerToolsWindow
else:
    ServerToolsWindow = None


__all__ = ['MainWindow']


ui_class, base_class = load_ui_type('blink.ui')


class ProgressLine(QWidget):
    """A progress bar of a background job, with an optional button beside it. Shown only when the
    job takes a while (show_delay); the text is the longest label that fits the bar."""

    show_delay = 1500       # ms

    def __init__(self, parent, font, button=None):
        super().__init__(parent)
        from PyQt6.QtWidgets import QHBoxLayout
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.bar = QProgressBar(self)
        self.bar.setTextVisible(True)
        self.bar.setFont(font)
        self.bar.setFixedHeight(self.bar.fontMetrics().height() + 4)
        layout.addWidget(self.bar, 1)
        self.button = button
        if button is not None:
            button.setParent(self)
            button.setFixedHeight(self.bar.height())
            button.hide()
            layout.addWidget(button)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(self.show_delay)
        self.timer.timeout.connect(self.show)
        self.shown = None       # the last (labels, done, total, account, extra): drawn again to fit when the bar is resized
        self.bar.installEventFilter(self)
        self.hide()

    def hide_progress(self):
        self.shown = None
        self.timer.stop()
        self.hide()

    def show_progress(self, labels, done, total, account=None, extra=None):
        """labels: the label, longest first, then shorter ones: the longest text that fits the bar is
        shown (with the percentage when there is room), else the count alone, elided if need be."""
        bar = self.bar
        if not self.isVisible() and not self.timer.isActive():
            self.timer.start()
        self.shown = (labels, done, total, account, extra)
        if total:
            bar.setRange(0, total)
            bar.setValue(min(done, total))
            count = f'{min(done, total)}/{total}'
            percent = f' ({min(done, total) * 100 // total}%)'
            candidates = [f'{label} {count}{percent}' for label in labels] + [f'{label} {count}' for label in labels] + [count]
        else:
            # the total is not known (a server without X-Sylk-Journal-Remaining); not the busy mode
            # (range 0, 0): most styles draw no text in it, and the count is the point
            bar.setRange(0, 1)
            bar.setValue(0)
            candidates = [f'{label} {done}' for label in labels] + [str(done)]
        metrics = bar.fontMetrics()
        room = max(0, bar.contentsRect().width() - 12)
        text = next((candidate for candidate in candidates if metrics.horizontalAdvance(candidate) <= room), None)
        if text is None:
            text = metrics.elidedText(candidates[-1], Qt.TextElideMode.ElideRight, room) if room else ''
        bar.setFormat(text)     # no %v/%m/%p left in it: the numbers are written in
        of = f' of {account}' if account else ''
        bar.setToolTip((f'{labels[0]}{of}: {done} of {total}' if total else f'{labels[0]}{of}: {done}') + (f'\n{extra}' if extra else ''))

    def eventFilter(self, watched, event):
        from PyQt6.QtCore import QEvent
        if watched is self.bar and event.type() == QEvent.Type.Resize and self.shown is not None:
            self.show_progress(*self.shown)     # the text that fits the new width
        return super().eventFilter(watched, event)


class MixerNotice(QWidget):
    """Above the progress lines, while AG CuteMusic's mixer is the audio input: AG CuteMusic's icon with an Open Mixer
    button under it (both open its mixer), and a notice that echo cancelling is off with an Enable Stereo checkbox
    under it (Preferences, Audio: Enable Stereo Mode). Shown at once, no delay (as Blink Cocoa's
    JournalProgressStrip)."""

    def __init__(self, parent, font):
        super().__init__(parent)
        from PyQt6.QtWidgets import QCheckBox, QHBoxLayout, QPushButton
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(8)
        size = 32       # as Blink Cocoa: the icon about as tall as two lines of the notice
        icon_column = QVBoxLayout()
        icon_column.setContentsMargins(0, 0, 0, 0)
        icon_column.setSpacing(2)
        self.icon = QToolButton(self)
        self.icon.setAutoRaise(True)
        self.icon.setIcon(QIcon(Resources.get('icons/ag-cute-music.png')))
        self.icon.setIconSize(QSize(size, size))
        self.icon.setToolTip(translate('main_window', "Open AG CuteMusic's mixer"))
        self.icon.setCursor(Qt.CursorShape.PointingHandCursor)
        self.icon.clicked.connect(cutemusic.open_mixer)
        icon_column.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignHCenter)
        self.open_mixer_button = QPushButton(translate('main_window', 'Open Mixer'), self)
        self.open_mixer_button.setFont(font)
        self.open_mixer_button.setToolTip(translate('main_window', "Open AG CuteMusic's mixer"))
        self.open_mixer_button.clicked.connect(cutemusic.open_mixer)
        icon_column.addWidget(self.open_mixer_button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addLayout(icon_column)
        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(2)
        self.label = QLabel(self)
        self.label.setFont(font)
        self.label.setWordWrap(True)
        self.label.setText(translate('main_window', 'You are now using AG CuteMusic Podcast Mixer for mixing audio. Wear headsets to make sure echo is cancelled. To change the device, go to the Devices menu.'))
        self.label.setForegroundRole(QPalette.ColorRole.Highlight)       # the accent colour, as on macOS
        self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)     # wraps to any width
        self.label.installEventFilter(self)     # its height follows the lines it wraps to (see eventFilter)
        text_column.addWidget(self.label)
        self.stereo_box = QCheckBox(translate('main_window', 'Enable Stereo'), self)
        self.stereo_box.setFont(font)
        self.stereo_box.setToolTip(translate('main_window', 'Stereo audio calls (Preferences, Audio: Enable Stereo Mode)'))
        self.stereo_box.clicked.connect(self._SH_StereoBoxClicked)
        text_column.addWidget(self.stereo_box)
        layout.addLayout(text_column, 1)
        self.setToolTip(translate('main_window', 'Echo cancelling is off while AG CuteMusic Podcast Mixer is the audio device, for music: without headsets, the other party hears themselves'))
        self.hide()

    def eventFilter(self, watched, event):
        from PyQt6.QtCore import QEvent
        if watched is self.label and event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.FontChange):
            # a wrapped label in nested layouts gets the height of one line: as tall as the lines at its width
            height = self.label.heightForWidth(self.label.width())
            if height > 0 and height != self.label.minimumHeight():
                self.label.setMinimumHeight(height)
        return super().eventFilter(watched, event)

    def _SH_StereoBoxClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.audio.enable_stereo = checked
        settings.save()

    def update_state(self, settings=None):
        if settings is None:
            settings = SIPSimpleSettings()
        self.stereo_box.setVisible(hasattr(settings.audio, 'stereo'))     # an SDK with stereo audio
        self.stereo_box.setChecked(bool(getattr(settings.audio, 'enable_stereo', False)))
        self.setVisible(cutemusic.selected(settings))


@implementer(IObserver)
class MainWindow(base_class, ui_class):

    def __init__(self, parent=None):
        super(MainWindow, self).__init__(parent)
        self.saved_account_state = None

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='SIPApplicationWillStart')
        notification_center.add_observer(self, name='SIPApplicationDidStart')
        notification_center.add_observer(self, name='SIPAccountGotMessageSummary')
        notification_center.add_observer(self, name='SIPAccountGotPendingWatcher')
        notification_center.add_observer(self, name='BlinkSessionNewOutgoing')
        notification_center.add_observer(self, name='BlinkSessionDidReinitializeForOutgoing')
        notification_center.add_observer(self, name='BlinkSessionTransferNewOutgoing')
        notification_center.add_observer(self, name='BlinkFileTransferNewIncoming')
        notification_center.add_observer(self, name='BlinkDataExportWasAnnounced')
        notification_center.add_observer(self, name='BlinkFileTransferNewOutgoing')
        notification_center.add_observer(self, name='BlinkUnreadMessagesChanged')
        self.launcher_badge = LauncherBadge()       # the unread count on the dock icon
        from blink.notifications import MessageNotifier
        self.message_notifier = MessageNotifier(self)   # desktop notifications of incoming messages
        # an incoming message changes the unread counts: recounted from history, coalesced
        self._unread_timer = QTimer(self)
        self._unread_timer.setSingleShot(True)
        self._unread_timer.setInterval(300)
        self._unread_timer.timeout.connect(lambda: HistoryManager().message_history.get_unread_messages())
        notification_center.add_observer(self, name='ChatSessionUnreadMessagesCountChanged')
        notification_center.add_observer(self, name='BlinkMessageHistoryUnreadMessagesDidLoad')
        notification_center.add_observer(self, name='BlinkMessageNewUnread')
        notification_center.add_observer(self, name='BlinkMessageHistoryMessageDidStore')
        notification_center.add_observer(self, name='BlinkSessionConfirmReadMessages')
        notification_center.add_observer(self, name='BlinkConfirmReadMessagesOnOtherDevice')
        notification_center.add_observer(self, name='BlinkMessagePaneDidReadConversation')
        notification_center.add_observer(self, name='BlinkJournalProgress')
        notification_center.add_observer(self, name='BlinkJournalBacklogProgress')
        notification_center.add_observer(self, name='BlinkJournalImportSpeedDidChange')
        notification_center.add_observer(self, name='BlinkBackgroundDecryptionProgress')

        notification_center.add_observer(self, sender=AccountManager())

        icon_manager = IconManager()

        self.pending_watcher_dialogs = []
        self.unread_messages = {}
        self.unread_bonjour_keys = set()    # the conversations among them of the Bonjour account

        self.mwi_icons = [QIcon(Resources.get('icons/mwi-%d.png' % i)) for i in range(0, 11)]
        self.mwi_icons.append(QIcon(Resources.get('icons/mwi-many.png')))

        with Resources.directory:
            self.setupUi()

        self.setWindowTitle('Blink')

        geometry = ui_settings().value("main_window/geometry")
        if geometry:
            self.restoreGeometry(geometry)

        self.default_icon_path = Resources.get('icons/default-avatar.png')
        self.default_icon = themed_icon(self.default_icon_path)
        self._set_button_icons()
        follow_theme(self)
        self.last_icon_directory = Path('~').normalized
        self.set_user_icon(icon_manager.get('avatar'))
        self.enable_call_buttons(False)
        self.conference_button.setEnabled(False)
        self.hangup_all_button.setEnabled(False)
        self.sip_server_settings_action.setEnabled(False)
        self.search_for_people_action.setEnabled(False)
        self.history_on_server_action.setEnabled(False)
        self.main_view.setCurrentWidget(self.contacts_panel)
        self.contacts_view.setCurrentWidget(self.contact_list_panel)
        self.search_view.setCurrentWidget(self.search_list_panel)
        self.export_pgp_key_action.setEnabled(False)
        self.generate_pgp_key.setEnabled(False)
        self.open_unread_messages_button.setEnabled(False)
        self.open_unread_messages_button.setVisible(False)
        self.active_sessions_label.hide()
        self.switch_view_button.hide()      # shown only while there are calls (_SH_AudioSessionModelChangedStructure)

        # System tray
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.system_tray_icon = QSystemTrayIcon(QIcon(Resources.get('icons/blink.png')), self)
            self.system_tray_icon.activated.connect(self._SH_SystemTrayIconActivated)
            menu = QMenu(self)
            menu.addAction(translate("main_window", "Show"), self._AH_SystemTrayShowWindow)
            menu.addAction(QIcon(Resources.get('icons/application-exit.png')), translate("main_window", "Quit"), self._AH_QuitActionTriggered)
            self.system_tray_icon.setContextMenu(menu)
            self.system_tray_icon.show()
        else:
            self.system_tray_icon = None

        # Accounts
        self.account_model = AccountModel(self)
        self.enabled_account_model = ActiveAccountModel(self.account_model, self)
        self.server_tools_account_model = ServerToolsAccountModel(self.account_model, self)
        self.identity.setModel(self.enabled_account_model)

        # Contacts
        self.contact_model = ContactModel(self)
        self.contact_search_model = ContactSearchModel(self.contact_model, self)
        self.contact_list.setModel(self.contact_model)
        self.search_list.setModel(self.contact_search_model)

        # Sessions (audio)
        self.session_model = AudioSessionModel(self)
        self.session_list.setModel(self.session_model)
        self.session_list.selectionModel().selectionChanged.connect(self._SH_SessionListSelectionChanged)
        # the participants of the selected call when it is a conference, under the calls (as the
        # chat window shows them): the chat item's model of that session, shared with the chat window
        self.sessions_layout.removeWidget(self.session_list)
        self.sessions_splitter = QSplitter(Qt.Orientation.Vertical, self.sessions_panel)
        self.sessions_splitter.setObjectName('sessions_splitter')
        self.sessions_splitter.setChildrenCollapsible(False)
        self.sessions_splitter.setHandleWidth(5)
        # the WebRTC rooms' tiles (blink.webrtc.drawer) above the SIP calls, in the same pane
        self.calls_widget = QWidget(self.sessions_splitter)
        calls_layout = QVBoxLayout(self.calls_widget)
        calls_layout.setContentsMargins(0, 0, 0, 0)
        calls_layout.setSpacing(0)
        self.room_audio_panel = QWidget(self.calls_widget)
        room_layout = QVBoxLayout(self.room_audio_panel)
        room_layout.setContentsMargins(0, 0, 0, 0)
        room_layout.setSpacing(0)
        self.room_audio_panel.hide()
        calls_layout.addWidget(self.room_audio_panel)
        calls_layout.addWidget(self.session_list, 1)
        self.sessions_splitter.addWidget(self.calls_widget)
        # the participants, with a button above them to the conference's chat (joined with audio and
        # chat, the chat window does not come up by itself)
        self.audio_participants_panel = QWidget(self.sessions_splitter)
        self.audio_participants_panel.setObjectName('audio_participants_panel')
        panel_layout = QVBoxLayout(self.audio_participants_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)
        self.conference_chat_button = QToolButton(self.audio_participants_panel)
        self.conference_chat_button.setObjectName('conference_chat_button')
        self.conference_chat_button.setText(translate('main_window', 'Conference chat'))
        self.conference_chat_button.setIcon(QIcon(Resources.get('icons/chat.svg')))
        self.conference_chat_button.setIconSize(QSize(18, 18))
        self.conference_chat_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.conference_chat_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.conference_chat_button.setMinimumHeight(34)
        self.conference_chat_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.conference_chat_button.setToolTip(translate('main_window', 'Open the chat of the conference in the chat window'))
        self.conference_chat_button.setStyleSheet('QToolButton { margin: 4px 5px; padding: 4px; font-weight: bold; }')
        self.conference_chat_button.clicked.connect(self._SH_ConferenceChatButtonClicked)
        self.conference_chat_button.hide()
        panel_layout.addWidget(self.conference_chat_button)
        self.audio_participants_list = ConferenceParticipantListView(self.audio_participants_panel)
        self.audio_participants_list.setObjectName('audio_participants_list')
        self.audio_participants_list.setDragDropMode(self.audio_participants_list.DragDropMode.DropOnly)    # drop contacts to invite them, as in the chat window
        self.audio_participants_list.setMouseTracking(True)     # hover: the remove cross
        self.audio_participants_list.setAlternatingRowColors(True)
        self.audio_participants_list.setSelectionMode(self.audio_participants_list.SelectionMode.NoSelection)
        self.audio_participants_list.setStyleSheet('QListView { border: none; border-top: 1px solid palette(mid); }')
        panel_layout.addWidget(self.audio_participants_list, 1)
        self.audio_participants_panel.hide()
        self.sessions_splitter.addWidget(self.audio_participants_panel)
        self.sessions_splitter.setStretchFactor(0, 3)
        self.sessions_splitter.setStretchFactor(1, 2)
        self.sessions_layout.insertWidget(0, self.sessions_splitter)
        self._audio_participants_model = None
        self.session_model.modelReset.connect(self._update_audio_participants)
        self.session_model.rowsRemoved.connect(self._update_audio_participants)

        # History
        self.history_manager = HistoryManager()

        # Windows, dialogs and panels
        self.about_panel = AboutPanel(self)
        self.conference_dialog = ConferenceDialog(self)
        self.podcast_dialog = ConferenceDialog(self, podcast=True)
        self.contact_editor_dialog = ContactEditorDialog(self)
        self.filetransfer_window = FileTransferWindow()
        self.preferences_window = PreferencesWindow(self.account_model, None)
        self.server_tools_window = ServerToolsWindow(self.server_tools_account_model, None) if ServerToolsWindow is not None else None

        # Signals
        self.account_state.stateChanged.connect(self._SH_AccountStateChanged)
        self.account_state.clicked.connect(self._SH_AccountStateClicked)
        self.activity_note.editingFinished.connect(self._SH_ActivityNoteEditingFinished)
        # a person, as on macOS: a menu to add a contact or a group, or to go to a group
        self.contacts_menu = QMenu(self.add_contact_button)
        self.contacts_menu.aboutToShow.connect(self._fill_contacts_menu)
        self.add_contact_button.setMenu(self.contacts_menu)
        self.add_contact_button.setPopupMode(self.add_contact_button.ToolButtonPopupMode.InstantPopup)
        self.add_contact_button.setStyleSheet('QToolButton::menu-indicator { image: none; }')
        self.add_contact_button.setToolTip(translate('main_window', 'Add a contact or a group, or go to a group'))
        self.add_search_contact_button.clicked.connect(self._SH_AddContactButtonClicked)
        self.audio_call_button.clicked.connect(self._SH_AudioCallButtonClicked)
        self.video_call_button.clicked.connect(self._SH_VideoCallButtonClicked)
        self.chat_session_button.clicked.connect(self._SH_ChatSessionButtonClicked)
        # the call buttons as one segmented control
        self.dial_buttons_layout.setSpacing(0)
        if vnc_screen_sharing_offered():
            make_segmented('call', self.audio_call_button, self.video_call_button, self.chat_session_button, self.screen_sharing_button)
        else:
            self.screen_sharing_button.hide()   # screens are shared in video calls now (screensharing/support.py)
            make_segmented('call', self.audio_call_button, self.video_call_button, self.chat_session_button)
        self.back_to_contacts_button.clicked.connect(self.search_box.clear)  # this can be set in designer -Dan
        self.back_to_contacts_button.hide()     # the search box's clear button (X) does the same
        self.conference_button.makeConference.connect(self._SH_MakeConference)
        self.conference_button.breakConference.connect(self._SH_BreakConference)

        self.contact_list.selectionModel().selectionChanged.connect(self._SH_ContactListSelectionChanged)
        self.contact_model.itemsAdded.connect(self._SH_ContactModelAddedItems)
        self.contact_model.itemsRemoved.connect(self._SH_ContactModelRemovedItems)

        self.display_name.editingFinished.connect(self._SH_DisplayNameEditingFinished)
        self.hangup_all_button.clicked.connect(self._SH_HangupAllButtonClicked)

        self.identity.activated[int].connect(self._SH_IdentityChanged)
        self.identity.currentIndexChanged[int].connect(self._SH_IdentityCurrentIndexChanged)

        self.mute_button.clicked.connect(self._SH_MuteButtonClicked)

        self.search_box.textChanged.connect(self._SH_SearchBoxTextChanged)
        self.search_box.returnPressed.connect(self._SH_SearchBoxReturnPressed)
        self.search_box.shortcut.activated.connect(self.search_box.setFocus)
        self.search_box.searchModeChanged.connect(self._SH_SearchBoxModeChanged)
        self.message_search_timer.timeout.connect(self._search_messages)

        self.search_list.selectionModel().selectionChanged.connect(self._SH_SearchListSelectionChanged)

        self.server_tools_account_model.rowsInserted.connect(self._SH_ServerToolsAccountModelChanged)
        self.server_tools_account_model.rowsRemoved.connect(self._SH_ServerToolsAccountModelChanged)

        self.session_model.sessionAdded.connect(self._SH_AudioSessionModelAddedSession)
        self.session_model.sessionRemoved.connect(self._SH_AudioSessionModelRemovedSession)
        self.session_model.structureChanged.connect(self._SH_AudioSessionModelChangedStructure)

        self.silent_button.clicked.connect(self._SH_SilentButtonClicked)
        self.switch_view_button.viewChanged.connect(self._SH_SwitchViewButtonChangedView)
        self.open_unread_messages_button.clicked.connect(self._AH_ShowUnreadMessagesActionTriggered)

        # Blink menu actions
        self.about_action.triggered.connect(self.about_panel.show)
        self.add_account_action.triggered.connect(self.preferences_window.show_add_account_dialog)
        self.manage_accounts_action.triggered.connect(self.preferences_window.show_for_accounts)
        self.help_action.triggered.connect(partial(QDesktopServices.openUrl, QUrl('https://icanblink.com/help/')))
        self.preferences_action.triggered.connect(self.preferences_window.show)
        self.received_messages_sound_action.triggered.connect(self._AH_ReceivedMessagesSoundActionTriggered)
        self.answering_machine_action.triggered.connect(self._AH_EnableAnsweringMachineActionTriggered)
        self.release_notes_action.triggered.connect(partial(QDesktopServices.openUrl, QUrl('https://icanblink.com/changelog-linux/')))
        self.quit_action.triggered.connect(self._AH_QuitActionTriggered)

        # Blink > Profiles: sets of accounts with their own address book (blink.profiles)
        self.profiles_menu = QMenu(translate('main_window', 'Profiles'), self)
        actions = self.blink_menu.actions()
        position = actions.index(self.accounts_menu.menuAction()) + 1
        self.blink_menu.insertMenu(actions[position] if position < len(actions) else None, self.profiles_menu)
        self.profiles_menu.aboutToShow.connect(self._fill_profiles_menu)

        # Call menu actions
        self.redial_action.triggered.connect(self._AH_RedialActionTriggered)
        self.join_conference_action.triggered.connect(self.conference_dialog.show)
        # Join Podcast..., right under Join Conference...: the room's audio in stereo over WebRTC (blink.podcast)
        self.join_podcast_action = QAction(translate('main_window', 'Join &Podcast...'), self)
        self.join_podcast_action.triggered.connect(self.podcast_dialog.show)
        actions = self.call_menu.actions()
        position = actions.index(self.join_conference_action) + 1
        self.call_menu.insertAction(actions[position] if position < len(actions) else None, self.join_podcast_action)
        self.call_menu.aboutToShow.connect(self._update_join_podcast_action)
        # Call me, maybe? (as Sylk Mobile): shown when an account's domain runs SylkServer
        self.call_me_action = QAction(translate('main_window', 'Call me, maybe?...'), self)
        self.call_me_action.triggered.connect(self._AH_CallMeMaybeActionTriggered)
        self.call_menu.insertAction(self.call_menu.actions()[0] if self.call_menu.actions() else None, self.call_me_action)    # first in the menu
        self.call_menu.aboutToShow.connect(self._update_call_me_action)
        NotificationCenter().add_observer(self, name='SylkServerConfigurationDidChange')
        NotificationCenter().add_observer(self, name='VideoroomManagerDidAddSession')     # a room's tile in the audio call drawer
        self._update_call_me_action()
        self._update_video_conference_action()
        self.history_menu.aboutToShow.connect(self._SH_HistoryMenuAboutToShow)
        self.history_menu.triggered.connect(self._AH_HistoryMenuTriggered)
        self.transfer_menu.aboutToShow.connect(self._SH_TransferMenuAboutToShow)
        self.transfer_menu.triggered.connect(self._AH_TransferMenuTriggered)
        self.output_devices_group.triggered.connect(self._AH_AudioOutputDeviceChanged)
        self.input_devices_group.triggered.connect(self._AH_AudioInputDeviceChanged)
        self.alert_devices_group.triggered.connect(self._AH_AudioAlertDeviceChanged)
        self.video_devices_group.triggered.connect(self._AH_VideoDeviceChanged)
        self.mute_action.triggered.connect(self._SH_MuteButtonClicked)
        self.silent_action.triggered.connect(self._SH_SilentButtonClicked)
        self.auto_answer_action.triggered.connect(self._SH_AutoAnswerButtonClicked)
        self.auto_record_action.triggered.connect(self._SH_AutoRecordButtonClicked)

        # Tools menu actions
        self.sip_server_settings_action.triggered.connect(self._AH_SIPServerSettings)
        self.search_for_people_action.triggered.connect(self._AH_SearchForPeople)
        self.history_on_server_action.triggered.connect(self._AH_HistoryOnServer)
        self.google_contacts_action.triggered.connect(self._AH_GoogleContactsActionTriggered)
        for action in (self.sip_server_settings_action, self.search_for_people_action, self.history_on_server_action):
            action.setVisible(ServerToolsWindow is not None)
        self.google_contacts_action.setVisible(google_contacts_available)

        self.export_pgp_key_action.triggered.connect(self._AH_ExportPGPkeyActionTriggered)
        self.generate_pgp_key.triggered.connect(self._AH_GeneratePGPkeyActionTriggered)

        # Devices menu
        self.devices_menu.aboutToShow.connect(self.refresh_devices)
        # RTSP cameras, under the video camera: the saved network cameras, each opening the manager with it selected
        self.rtsp_cameras_menu = QMenu(translate('main_window', 'RTSP cameras'), self.devices_menu)
        self.rtsp_cameras_menu.setIcon(QIcon(Resources.get('icons/camera.svg')))
        self.rtsp_cameras_menu.setToolTipsVisible(True)
        self.rtsp_cameras_menu.aboutToShow.connect(self._load_rtsp_cameras)
        self.devices_menu.insertMenu(self.devices_menu.actions()[self.devices_menu.actions().index(self.video_camera_menu.menuAction()) + 1], self.rtsp_cameras_menu)

        # Window menu actions
        self.chat_window_action.triggered.connect(self._AH_ChatWindowActionTriggered)
        self.transfers_window_action.triggered.connect(self._AH_TransfersWindowActionTriggered)
        self.logs_window_action.triggered.connect(self._AH_LogsWindowActionTriggered)
        self.message_pane_action.toggled.connect(self.set_message_pane_visible)

        # Blink -> Data manager, after the Accounts and Profiles submenus (the window is made on first use)
        self.data_window = None
        self.data_window_action = QAction(translate('main_window', 'Data manager'), self)
        self.data_window_action.triggered.connect(self._AH_DataWindowActionTriggered)
        actions = self.blink_menu.actions()
        position = actions.index(self.profiles_menu.menuAction()) + 1
        self.blink_menu.insertAction(actions[position] if position < len(actions) else None, self.data_window_action)
        # Blink -> Refetch history from server, after the Data manager
        self.refetch_journal_action = QAction(translate('main_window', 'Refetch history from server...'), self)
        self.refetch_journal_action.triggered.connect(self._AH_RefetchJournalActionTriggered)
        actions = self.blink_menu.actions()
        position = actions.index(self.data_window_action) + 1
        self.blink_menu.insertAction(actions[position] if position < len(actions) else None, self.refetch_journal_action)
        # both only for the account selected in the main window, and only when its domain runs SylkServer
        self.blink_menu.aboutToShow.connect(self._update_sylkserver_actions)
        self._update_sylkserver_actions()

    def refresh_devices(self):
        """Read the sound devices again; a chosen device that is gone falls back to the system default.
        Each side is checked against its own list: a microphone need not be a speaker too."""
        SIPApplication.engine._ua.refresh_sound_devices()
        settings = SIPSimpleSettings()
        inputs = set(cutemusic.visible(SIPApplication.engine.input_devices)) | {'system_default', None}
        outputs = set(cutemusic.visible(SIPApplication.engine.output_devices)) | {'system_default', None}
        changed = False
        for name, available in (('input_device', inputs), ('output_device', outputs), ('alert_device', outputs)):
            device = getattr(settings.audio, name)
            if device not in available:
                ActivityLog().info(f'[audio] {name.replace("_", " ").capitalize()} {device} is gone, using the system default')
                setattr(settings.audio, name, 'system_default')
                changed = True
        if changed:
            settings.save()
        self._update_combined_audio_devices()

    def setupUi(self):
        super(MainWindow, self).setupUi(self)

        self.search_box.shortcut = QShortcut(self.search_box)
        self.search_box.shortcut.setKey('Ctrl+F')
        self.search_box.enable_message_search(translate('main_window', 'Search Contacts or Enter Address'),
                                              translate('main_window', 'Search Messages (at least 4 letters)'))
        # messages are searched once typing pauses, the query runs over the whole database
        self.message_search_timer = QTimer(self)
        self.message_search_timer.setSingleShot(True)
        self.message_search_timer.setInterval(300)
        self._message_search_answered = None   # the text the last message search answered
        self._not_found_text = self.not_found_label.text()

        self.output_devices_group = QActionGroup(self)
        self.input_devices_group = QActionGroup(self)
        self.alert_devices_group = QActionGroup(self)
        self.video_devices_group = QActionGroup(self)

        self.request_screen_action = QAction(translate('main_window', 'Request screen'), self.screen_sharing_button, triggered=self._AH_RequestScreenActionTriggered)
        self.share_my_screen_action = QAction(translate('main_window', 'Share my screen'), self.screen_sharing_button, triggered=self._AH_ShareMyScreenActionTriggered)
        self.request_screen_action.setEnabled(can_view_screens())
        self.share_my_screen_action.setEnabled(can_share_my_screen())
        self.screen_sharing_button.addAction(self.request_screen_action)
        self.screen_sharing_button.addAction(self.share_my_screen_action)

        # adjust search box height depending on theme as the value set in designer isn't suited for all themes
        search_box = self.search_box
        option = QStyleOptionFrame()
        search_box.initStyleOption(option)
        frame_width = search_box.style().pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth, option, search_box)
        if frame_width < 4:
            search_box.setMinimumHeight(20 + 2 * frame_width)

        # adjust the combo boxes for themes with too much padding (like the default theme on Ubuntu 10.04)
        option = QStyleOptionComboBox()
        self.identity.initStyleOption(option)
        wide_padding = self.identity.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, self.identity).height() < 10
        self.identity.setStyleSheet("""QComboBox { padding: 0px 4px 0px 4px; }""" if wide_padding else "")

        # Above the buttons bar at the bottom (of the contacts or the sessions view, whichever is
        # shown), one line per background job, each shown only when it takes a while and all of
        # them at once: the message journal (download and import), the older history
        # of a first sync, the background decryption of stored messages. The last two have a button
        # beside the bar that sets how much CPU they take.
        from PyQt6.QtWidgets import QVBoxLayout
        sample = QProgressBar(self)
        font = sample.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.8)
        else:
            font.setPixelSize(max(8, round(font.pixelSize() * 0.8)))
        sample.deleteLater()
        self.progress_area = QWidget(self)
        progress_layout = QVBoxLayout(self.progress_area)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(2)
        self.mixer_notice = MixerNotice(self.progress_area, font)       # AG CuteMusic's mixer is the input
        progress_layout.addWidget(self.mixer_notice)
        self.journal_line = ProgressLine(self.progress_area, font)
        from blink.pgp_decryptor import BackgroundDecryptor
        self.import_speed_button, self.import_speed_group = self._speed_button(
            font, MessageManager.journal_import_speed_names, MessageManager.journal_import_speed_descriptions,
            translate('main_window', 'How much CPU importing the older messages may use'), self._SH_ImportSpeedChosen)
        self.backlog_line = ProgressLine(self.progress_area, font, self.import_speed_button)
        self.decryption_speed_button, self.decryption_speed_group = self._speed_button(
            font, BackgroundDecryptor.speed_names, BackgroundDecryptor.speed_descriptions,
            translate('main_window', 'How much CPU decrypting stored messages may use'), self._SH_DecryptionSpeedChosen)
        self.decryption_line = ProgressLine(self.progress_area, font, self.decryption_speed_button)
        for line in (self.journal_line, self.backlog_line, self.decryption_line):
            progress_layout.addWidget(line)
        self.main_view.currentChanged.connect(self._place_progress_area)
        self._place_progress_area()
        self._decryption_progress = None        # (done, total, speed, eta) of the background decryption, while it runs
        self._backlog_progress = None           # (done, total, account, phase) of the older history of a first sync, while it runs

        # the message pane, right of the contact list (which becomes the conversation switcher);
        # closed at start whatever it was when Blink quit, so starting never shows (and reads) a conversation
        self.contacts_column = self.takeCentralWidget()
        self.contacts_column.setMinimumWidth(self.contacts_column_minimum_width)
        self.message_pane = MessagePane()
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.main_splitter.setObjectName('main_splitter')
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self.contacts_column)
        self.main_splitter.addWidget(self.message_pane)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.splitterMoved.connect(self._SH_MainSplitterMoved)
        self.main_splitter.installEventFilter(self)
        self.setCentralWidget(self.main_splitter)
        # the window may narrow the pane below its minimum (it is hidden once narrower than the contact list); the splitter handle may not
        self.message_pane.setMinimumWidth(1)
        self.message_pane.hide()
        self._message_pane_opening = False
        self._message_pane_squeezed = False
        self._width_lock = None                 # (minimum, maximum) width of the window while it is held after the pane was squeezed out

        self.message_pane_action = QAction(translate('main_window', 'Messages Pane'), self)
        self.message_pane_action.setCheckable(True)
        self.message_pane_action.setShortcut('Ctrl+M')
        first_action = self.window_menu.actions()[0] if self.window_menu.actions() else None
        self.window_menu.insertAction(first_action, self.message_pane_action)
        self.window_menu.insertSeparator(first_action)
        self.addAction(self.message_pane_action)     # the shortcut works with the menu bar hidden too

        self.next_unread_action = QAction(translate('main_window', 'Next Unread Conversation'), self)
        self.next_unread_action.setShortcut('Ctrl+U')
        self.next_unread_action.setEnabled(False)       # while there is something unread (_NH_BlinkUnreadMessagesChanged)
        self.next_unread_action.triggered.connect(self._AH_ShowUnreadMessagesActionTriggered)
        self.window_menu.insertAction(first_action, self.next_unread_action)
        self.addAction(self.next_unread_action)

        # the info panel of a call, under it in the audio panel; from any window (the video window too)
        self.call_info_action = QAction(translate('main_window', 'Call Info'), self)
        self.call_info_action.setShortcut('Ctrl+I')
        self.call_info_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self.call_info_action.triggered.connect(lambda checked=False: self.toggle_call_info())
        self.window_menu.insertAction(first_action, self.call_info_action)
        self.addAction(self.call_info_action)
        self.call_info_action.setVisible(False)     # shown while there are calls (_SH_AudioSessionModelChangedStructure)

        # the open video conference windows, to bring one back when minimized or behind others
        self._video_room_actions = []
        self.window_menu.aboutToShow.connect(self._fill_video_room_actions)

    def _fill_video_room_actions(self):
        for action in self._video_room_actions:
            self.window_menu.removeAction(action)
            action.deleteLater()
        self._video_room_actions = []
        import sys
        module = sys.modules.get('blink.webrtc.videoroomwindow')    # loaded only once a room was joined
        windows = list(module.VideoroomWindow.windows.values()) if module is not None else []
        if not windows:
            return
        actions = self.window_menu.actions()
        # after the windows (Chat, Transfers, Logs), before the separator that ends them
        anchor = self.logs_window_action
        position = actions.index(anchor) + 1 if anchor in actions else len(actions)
        before = actions[position] if position < len(actions) else None
        info = sys.modules.get('blink.webrtc.infopanel')
        panels = info.ConferenceInfoPanel.panels if info is not None else {}
        for window in windows:
            action = QAction(window.windowTitle() or window.title, self)
            action.triggered.connect(lambda checked=False, window=window: self._show_video_room_window(window))
            self.window_menu.insertAction(before, action)
            self._video_room_actions.append(action)
            panel = panels.get(window)
            if panel is not None:       # its Conference info, open: back in front when behind others
                action = QAction(panel.windowTitle(), self)
                action.triggered.connect(lambda checked=False, window=window: info.ConferenceInfoPanel.show_for(window))
                self.window_menu.insertAction(before, action)
                self._video_room_actions.append(action)

    @staticmethod
    def _show_video_room_window(window):
        if window.isMinimized():
            window.showNormal()
        window.raise_and_activate()

    contacts_column_minimum_width = 274

    @property
    def message_pane_width(self):
        try:
            width = int(ui_settings().value('main_window/message_pane_width', MessagePane.default_width))
        except (TypeError, ValueError):
            width = MessagePane.default_width
        return max(width, MessagePane.minimum_width)

    def _save_message_pane_width(self):
        if self.message_pane.isVisible():
            ui_settings().setValue('main_window/message_pane_width', self.message_pane.width())

    def _SH_MainSplitterMoved(self, position, index):
        if self.message_pane.isVisible() and self.message_pane.width() < MessagePane.minimum_width:
            total = sum(self.main_splitter.sizes())
            self.main_splitter.setSizes([total - MessagePane.minimum_width, MessagePane.minimum_width])
        self._save_message_pane_width()

    def eventFilter(self, watched, event):
        if watched is self.main_splitter and event.type() == event.Type.Resize:
            self._check_message_pane_room(event.size().width())
        return super(MainWindow, self).eventFilter(watched, event)

    def _check_message_pane_room(self, splitter_width):
        """Hide the message pane when the window is scaled down until it would be narrower than the contact list."""
        if self._message_pane_opening or not self.message_pane.isVisible():
            return
        list_width = self.contacts_column.width()
        if splitter_width - list_width - self.main_splitter.handleWidth() < list_width:
            self._message_pane_squeezed = True
            try:
                self.set_message_pane_visible(False)
            finally:
                self._message_pane_squeezed = False

    def set_message_pane_visible(self, visible):
        """Open or close the message pane; the window grows or shrinks by its width, the contact list keeps its own."""
        if self.message_pane_action.isChecked() != visible:
            self.message_pane_action.setChecked(visible)     # comes back here through toggled
            return
        if visible == self.message_pane.isVisible():
            return
        resizable = not (self.isMaximized() or self.isFullScreen())
        list_width = self.contacts_column.width()
        handle = self.main_splitter.handleWidth()
        if visible:
            pane_width = self.message_pane_width
            self._unlock_width()
            self._message_pane_opening = True
            try:
                self.message_pane.show()
                if resizable:
                    self.resize(list_width + handle + pane_width, self.height())
                    self._keep_on_screen()
                self.main_splitter.setSizes([list_width, pane_width])
            finally:
                self._message_pane_opening = False
            ActivityLog().info(f'[ui] Message pane opened ({pane_width} px wide' + (f', showing {self.message_pane.key})' if self.message_pane.key else ', no conversation selected)'))
        elif self._message_pane_squeezed:
            # closed as by Ctrl+M: the window shrinks to the contact list, which keeps its width; the squeezed pane width is not saved
            self.message_pane.hide()
            if resizable:
                self._lock_width(list_width)
            ActivityLog().info('[ui] Message pane closed (window narrower than room for it)')
        else:
            self._save_message_pane_width()
            self.message_pane.hide()
            if resizable:
                self.resize(list_width, self.height())
            ActivityLog().info('[ui] Message pane closed')

    def close_empty_message_pane(self, reason):
        """Close the message pane when no conversation is selected in it: with a video or a shared screen
        starting it would only take up room. A pane that shows a conversation stays."""
        if not self.message_pane_action.isChecked() or self.message_pane.key is not None:
            return
        ActivityLog().info(f'[ui] Message pane without a conversation closed: {reason}')
        self.set_message_pane_visible(False)

    def _lock_width(self, width):
        """Hold the window at the contact list's width, so the window drag that squeezed the pane out stops acting on it.

        The window manager owns an interactive resize until the button is released and does not let it be cancelled; a fixed
        width makes the rest of the drag do nothing. Released when the pointer comes back into the window (the drag is over),
        when the pane is opened, or after a few seconds at most."""
        if self._width_lock is None:
            self._width_lock = (self.minimumWidth(), self.maximumWidth())
        self.setFixedWidth(width)
        QTimer.singleShot(3000, self._unlock_width)

    def _unlock_width(self):
        if self._width_lock is None:
            return
        minimum, maximum = self._width_lock
        self._width_lock = None
        self.setMinimumWidth(minimum)
        self.setMaximumWidth(maximum)

    def enterEvent(self, event):
        super(MainWindow, self).enterEvent(event)
        self._unlock_width()

    def _keep_on_screen(self):
        screen = self.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        if frame.right() > available.right():
            self.move(max(available.left(), self.x() - (frame.right() - available.right())), self.y())

    def closeEvent(self, event):
        # the geometry is kept without the pane, which is closed at the next start
        self.set_message_pane_visible(False)
        ui_settings().setValue("main_window/geometry", self.saveGeometry())
        super(MainWindow, self).closeEvent(event)
        self.about_panel.close()
        self.contact_editor_dialog.close()
        if self.server_tools_window is not None:
            self.server_tools_window.close()
        for dialog in self.pending_watcher_dialogs[:]:
            dialog.close()

    def show(self):
        first_show = not getattr(self, '_shown_once', False)
        self._shown_once = True
        super(MainWindow, self).show()
        self.raise_()
        self.activateWindow()
        if first_show:
            # the search box is the first tab stop and would take the focus: start on the contact list (Ctrl+F searches)
            self.contact_list.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_user_icon(self, icon):
        from blink.contact_mangler import mangling_enabled
        self._user_icon = icon
        # no own photograph while contacts are mangled: it names me as surely as my address does
        self.account_state.setIcon(self.default_icon if mangling_enabled() else (icon or self.default_icon))

    def _show_display_name(self, account):
        """The account's display name in the editor at the top, invented while contacts are mangled;
        what was shown is remembered so that it is never saved back as the real name."""
        from blink.contact_mangler import mangled_name, mangling_enabled
        name = account.display_name or ''
        if name and mangling_enabled():
            name = mangled_name(name, uri=str(account.id))
        self._shown_display_name = name
        self.display_name.setText(name)

    def apply_theme(self):
        self.default_icon = themed_icon(self.default_icon_path)
        self.set_user_icon(getattr(self, '_user_icon', None))
        self._set_button_icons()

    def _set_button_icons(self):
        """The bottom bar's glyphs are dark: light copies under a dark theme."""
        for button, filename in ((self.add_contact_button, 'icons/user.svg'), (self.audio_call_button, 'icons/handset.png'),
                                 (self.video_call_button, 'icons/camera.png'), (self.chat_session_button, 'icons/chat.png'),
                                 (self.screen_sharing_button, 'icons/screen.png')):
            button.setIcon(themed_icon(Resources.get(filename), '#d0d0d0'))
        bell = themed_icon(Resources.get('icons/bell-on.png'), '#d0d0d0')
        bell.addFile(Resources.get('icons/bell-off.png'), QSize(), QIcon.Mode.Normal, QIcon.State.On)     # silent stays red
        self.silent_button.setIcon(bell)
        microphone = themed_icon(Resources.get('icons/mic-on.svg'), '#d0d0d0')
        microphone.addFile(Resources.get('icons/mic-off.svg'), QSize(), QIcon.Mode.Normal, QIcon.State.On)
        self.mute_button.setIcon(microphone)

    def enable_call_buttons(self, enabled):  # todo: review this
        self.audio_call_button.setEnabled(enabled)
        self.video_call_button.setEnabled(enabled)
        self.chat_session_button.setEnabled(enabled)
        self.screen_sharing_button.setEnabled(enabled and (can_view_screens() or can_share_my_screen()))

    def load_audio_devices(self):
        settings = SIPSimpleSettings()

        action_map = {}

        action = action_map['system_default'] = self.output_device_menu.addAction(translate('main_window', 'System default'))
        action.setData('system_default')
        action.setCheckable(True)
        self.output_devices_group.addAction(action)

        self.output_device_menu.addSeparator()

        # AG CuteMusic's devices left out: its mixer is chosen once, in the combined section (kept here while chosen)
        for device in cutemusic.separate(SIPApplication.engine.output_devices, keep=settings.audio.output_device):
            action = action_map[device] = self.output_device_menu.addAction(device)
            action.setData(device)
            action.setCheckable(True)
            self.output_devices_group.addAction(action)

        action = action_map[None] = self.output_device_menu.addAction(translate('main_window', 'None'))
        action.setData(None)
        action.setCheckable(True)
        self.output_devices_group.addAction(action)

        active_action = action_map.get(settings.audio.output_device, Null)
        active_action.setChecked(True)

        action_map = {}

        action = action_map['system_default'] = self.input_device_menu.addAction(translate('main_window', 'System default'))
        action.setData('system_default')
        action.setCheckable(True)
        self.input_devices_group.addAction(action)

        self.input_device_menu.addSeparator()

        for device in cutemusic.separate(SIPApplication.engine.input_devices, keep=settings.audio.input_device):
            action = action_map[device] = self.input_device_menu.addAction(device)
            action.setData(device)
            action.setCheckable(True)
            self.input_devices_group.addAction(action)

        action = action_map[None] = self.input_device_menu.addAction(translate('main_window', 'None'))
        action.setData(None)
        action.setCheckable(True)
        self.input_devices_group.addAction(action)

        active_action = action_map.get(settings.audio.input_device, Null)
        active_action.setChecked(True)

        action_map = {}

        action = action_map['system_default'] = self.alert_device_menu.addAction(translate('main_window', 'System default'))
        action.setData('system_default')
        action.setCheckable(True)
        self.alert_devices_group.addAction(action)

        self.alert_device_menu.addSeparator()

        for device in cutemusic.separate(SIPApplication.engine.output_devices):      # alerts never on AG CuteMusic's
            action = action_map[device] = self.alert_device_menu.addAction(device)
            action.setData(device)
            action.setCheckable(True)
            self.alert_devices_group.addAction(action)

        action = action_map[None] = self.alert_device_menu.addAction(translate('main_window', 'None'))
        action.setData(None)
        action.setCheckable(True)
        self.alert_devices_group.addAction(action)

        active_action = action_map.get(settings.audio.alert_device, Null)
        active_action.setChecked(True)

        self._load_combined_audio_devices()

    # generic ALSA/PulseAudio/PipeWire names: present on both sides on every machine, not a device you plug in
    combined_device_exclusions = {'system_default', 'default', 'pulse', 'pipewire', 'sysdefault', 'dmix', 'dsnoop', 'jack', 'oss', 'speex', 'upmix', 'vdownmix', 'samplerate', 'speexrate', 'lavrate'}

    def _load_combined_audio_devices(self):
        """At the top of the Devices menu, as on macOS: the devices that are both an input and an output
        (a USB headset, a speakerphone), each one item that selects it for both."""
        for action in getattr(self, 'combined_device_actions', []):
            self.devices_menu.removeAction(action)
            action.deleteLater()
        self.combined_device_actions = []
        outputs = cutemusic.visible(SIPApplication.engine.output_devices)      # AG CuteMusic's mixer only while it runs
        inputs = set(cutemusic.visible(SIPApplication.engine.input_devices))
        devices = [device for device in outputs if device in inputs and not cutemusic.podcast_device(device) and
                   device.split(':', 1)[0].strip().lower() not in self.combined_device_exclusions]
        first = self.devices_menu.actions()[0] if self.devices_menu.actions() else None
        # AG CuteMusic's mixer, always first: chosen as any other while it runs, grayed out otherwise (how to get it)
        available = cutemusic.DEVICE in outputs and cutemusic.DEVICE in inputs
        action = QAction(cutemusic.DEVICE if available else f'{cutemusic.DEVICE} ({cutemusic.unavailable_reason()})', self.devices_menu)
        action.setCheckable(True)
        action.setEnabled(available)
        action.setToolTip(cutemusic.DEVICE_HINT if available else cutemusic.unavailable_hint())
        action.setData(cutemusic.DEVICE)
        action.triggered.connect(partial(self._AH_CombinedAudioDeviceTriggered, cutemusic.DEVICE))
        self.devices_menu.insertAction(first, action)
        self.combined_device_actions.append(action)
        short_names = [device.split(':', 1)[0].strip() or device for device in devices]
        for device, short in zip(devices, short_names):
            label = short if short_names.count(short) == 1 else device
            action = QAction(label, self.devices_menu)
            action.setCheckable(True)
            action.setToolTip(device)
            action.setData(device)
            action.triggered.connect(partial(self._AH_CombinedAudioDeviceTriggered, device))
            self.devices_menu.insertAction(first, action)
            self.combined_device_actions.append(action)
        separator = QAction(self.devices_menu)
        separator.setSeparator(True)
        self.devices_menu.insertAction(first, separator)
        self.combined_device_actions.append(separator)
        self.devices_menu.setToolTipsVisible(True)
        self._update_combined_audio_devices()

    def _update_combined_audio_devices(self):
        settings = SIPSimpleSettings()
        for action in getattr(self, 'combined_device_actions', []):
            if not action.isSeparator():
                action.setChecked(settings.audio.input_device == action.data() == settings.audio.output_device)
                if action.data() == cutemusic.DEVICE and not action.isEnabled():
                    # what to do, as it is now (AG CuteMusic started, its mixer still off): read each time the menu opens
                    action.setText(f'{cutemusic.DEVICE} ({cutemusic.unavailable_reason()})')
                    action.setToolTip(cutemusic.unavailable_hint())

    def _AH_CombinedAudioDeviceTriggered(self, device, checked=False):
        settings = SIPSimpleSettings()
        settings.audio.input_device = device
        settings.audio.output_device = device
        settings.save()
        ActivityLog().info(f'[audio] {device} selected for both input and output')
        self._update_combined_audio_devices()

    def _load_rtsp_cameras(self):
        """Devices -> RTSP cameras: the network cameras saved, each opening Manage cameras... with it selected,
        then Manage cameras... (blink.webrtc.camerasetup)."""
        self.rtsp_cameras_menu.clear()
        missing = None
        try:
            from blink.webrtc.videoroom import _has, _init
            if not _init():
                missing = translate('main_window', 'GStreamer is not available (install gir1.2-gstreamer-1.0)')
            elif not _has('rtspsrc'):
                missing = translate('main_window', 'GStreamer rtspsrc is not installed (install gstreamer1.0-plugins-good)')
            from blink.webrtc.extravideo import saved_sources
            sources = saved_sources()
        except Exception as e:
            ActivityLog().warning(f'[cameras] Cannot list the RTSP cameras: {e}')
            missing = missing or str(e)
            sources = []
        from urllib.parse import urlsplit
        for source in sources:
            try:
                host = urlsplit(source['url']).hostname or ''
            except ValueError:
                host = ''
            action = self.rtsp_cameras_menu.addAction(('\u2713 ' if source.get('verified') else '') + (source.get('label') or host or source['url']))
            action.setToolTip(missing or (host + (f' ({source["user"]})' if source.get('user') else '') + ('' if source.get('verified') else translate('main_window', ', not verified'))))
            action.setEnabled(missing is None)
            action.triggered.connect(partial(self._AH_ManageRtspCameras, source['url']))
        if sources:
            self.rtsp_cameras_menu.addSeparator()
        action = self.rtsp_cameras_menu.addAction(translate('main_window', 'Manage cameras...'))
        action.setToolTip(missing or translate('main_window', 'Find the cameras on the network, test them and save them, with their passwords'))
        action.setEnabled(missing is None)
        action.triggered.connect(partial(self._AH_ManageRtspCameras, ''))

    def _AH_ManageRtspCameras(self, url, checked=False):
        from blink.webrtc.camerasetup import manage_cameras
        manage_cameras(url, parent=self)

    def load_video_devices(self):
        settings = SIPSimpleSettings()

        action_map = {}

        action = action_map['system_default'] = self.video_camera_menu.addAction(translate('main_window', 'System default'))
        action.setData('system_default')
        action.setCheckable(True)
        self.video_devices_group.addAction(action)

        self.video_camera_menu.addSeparator()

        # the screen is shared from a call's video window, it is no default camera; the SDK's
        # test devices and nodes that deliver no picture are no cameras (camera_formats.py)
        for device in usable_cameras(SIPApplication.engine.video_devices):
            action = action_map[device] = self.video_camera_menu.addAction(device)
            action.setData(device)
            action.setCheckable(True)
            self.video_devices_group.addAction(action)

        action = action_map[None] = self.video_camera_menu.addAction(translate('main_window', 'None'))
        action.setData(None)
        action.setCheckable(True)
        self.video_devices_group.addAction(action)

        active_action = action_map.get(settings.video.device, Null)
        active_action.setChecked(True)

    def _AH_AccountActionTriggered(self, enabled):
        account = self.sender().data()
        account.enabled = enabled
        account.save()

    def _AH_AudioAlertDeviceChanged(self, action):
        settings = SIPSimpleSettings()
        settings.audio.alert_device = action.data()
        settings.save()

    def _AH_AudioInputDeviceChanged(self, action):
        settings = SIPSimpleSettings()
        settings.audio.input_device = action.data()
        settings.save()

    def _AH_AudioOutputDeviceChanged(self, action):
        settings = SIPSimpleSettings()
        settings.audio.output_device = action.data()
        settings.save()

    def _AH_VideoDeviceChanged(self, action):
        settings = SIPSimpleSettings()
        settings.video.device = action.data()
        settings.save()

    def _AH_ReceivedMessagesSoundActionTriggered(self, checked):
        settings = SIPSimpleSettings()
        settings.sounds.play_message_alerts = checked
        settings.save()

    def _AH_EnableAnsweringMachineActionTriggered(self, checked):
        settings = SIPSimpleSettings()
        settings.answering_machine.enabled = checked
        settings.save()

    def _AH_GoogleContactsActionTriggered(self):
        settings = SIPSimpleSettings()
        settings.google_contacts.enabled = not settings.google_contacts.enabled
        settings.save()

    def _selected_account(self):
        index = self.identity.currentIndex()
        return self.identity.itemData(index).account if index != -1 else None

    def _update_call_me_action(self, *args):
        # only for the account selected in the main window, and only when its domain runs SylkServer
        if getattr(self, 'call_me_action', None) is None:
            return              # the account list is filled before the menus are set up
        from blink.callme import call_me_target
        try:
            self.call_me_action.setVisible(call_me_target(self._selected_account()) is not None)
        except Exception as e:
            self.call_me_action.setVisible(False)
            ActivityLog().warning(f'[ui] Cannot tell whether the account can be called from the web: {e!r}')

    def _update_join_podcast_action(self, *args):
        """Join Podcast... for a SIP account whose domain runs SylkServer, when WebRTC media can be done here. Whether
        the room has WebRTC is the dialog's to find out (a room of another domain is looked up there)."""
        from blink.webrtc import ws_server
        account = self._selected_account()
        if account is None or account is BonjourAccount():
            reason = 'no SIP account'
        elif ws_server(account) is None:
            reason = 'no SylkServer for the account'
        else:
            from blink.webrtc.videoroom import media_missing
            missing = media_missing()
            reason = ', '.join(what for what, package in missing) if missing else None
        self.join_podcast_action.setVisible(reason is None)
        if reason != getattr(self, '_podcast_hidden_logged', ''):
            self._podcast_hidden_logged = reason
            ActivityLog().info('[ui] Join Podcast is ' + ('in the Call menu' if reason is None else f'hidden: {reason}'))

    def _update_video_conference_action(self, *args):
        """Join Conference joins with video (WebRTC, blink.webrtc) when the selected account's domain runs SylkServer: say so in the Activity log."""
        from blink.webrtc import ws_server
        account = self._selected_account()
        server = ws_server(account)
        if server is None:
            self._log_video_conference_state(account, None, None)
            return
        # SylkServer is there: only now is the WebRTC code loaded, to see whether the media can be done
        from blink.webrtc.videoroom import media_missing
        self._log_video_conference_state(account, server, media_missing())

    def _log_video_conference_state(self, account, server, missing):
        """Say in the Activity log whether video conferences can be joined, when that changes."""
        if account is None:
            return
        state = (str(account.id), server, tuple(missing) if missing is not None else None)
        if state == getattr(self, '_video_conference_state', None):
            return
        self._video_conference_state = state
        if server is None:
            ActivityLog().info(f'[webrtc] Video conferences: {account.id} has no SylkServer WebSocket server, conferences are joined without video')
            return
        from blink.webrtc.videoroom import media_report
        if missing:
            packages = ' '.join(sorted({package for what, package in missing}))
            ActivityLog().warning(f'[webrtc] Video conferences for {account.id} through {server} need: {", ".join(what for what, package in missing)} (install {packages})')
        else:
            ActivityLog().info(f'[webrtc] Video conferences available for {account.id} through {server}')
        ActivityLog().info(f'[webrtc] WebRTC media: {media_report()}')

    def _NH_SylkServerConfigurationDidChange(self, notification):
        self._update_call_me_action()
        self._update_video_conference_action()
        self._update_pgp_key_actions()      # a domain found to run SylkServer

    def _AH_CallMeMaybeActionTriggered(self):
        from blink.callme import CallMeMaybeDialog, call_me_target
        account = self._selected_account()
        call_url = call_me_target(account)
        if call_url is None:
            self.call_me_action.setVisible(False)
            return
        ActivityLog().info(f'[ui] Call me, maybe: {account.id} at {call_url}')
        CallMeMaybeDialog(account, call_url, self).exec()

    def _AH_RedialActionTriggered(self):
        session_manager = SessionManager()
        if session_manager.last_dialed_uri is not None:
            contact, contact_uri = URIUtils.find_contact(session_manager.last_dialed_uri)
            account = session_manager.last_dialed_account
            if account is not None and not getattr(account, 'enabled', True):
                account = None
            # the same media as the last call: audio and video stay audio and video
            streams = [StreamDescription(stream_type) for stream_type in session_manager.last_dialed_streams]
            session_manager.create_session(contact, contact_uri, streams, account=account)

    def _AH_SIPServerSettings(self, checked):
        account = self.identity.itemData(self.identity.currentIndex()).account
        account = account if account is not BonjourAccount() and account.server.settings_url else None
        self.server_tools_window.open_settings_page(account)

    def _AH_SearchForPeople(self, checked):
        account = self.identity.itemData(self.identity.currentIndex()).account
        account = account if account is not BonjourAccount() and account.server.settings_url else None
        self.server_tools_window.open_search_for_people_page(account)

    def _AH_HistoryOnServer(self, checked):
        account = self.identity.itemData(self.identity.currentIndex()).account
        account = account if account is not BonjourAccount() and account.server.settings_url else None
        self.server_tools_window.open_history_page(account)

    def _AH_ChatWindowActionTriggered(self, checked):
        """Window > MSRP sessions: the window for MSRP chat, video and screen sharing, even if it has none."""
        blink = QApplication.instance()
        blink.chat_window.show()

    def _AH_ShowUnreadMessagesActionTriggered(self, checked):
        """The conversation with the newest unread message, in the message pane; another one than the
        selected one if there is, so doing it again goes through all of them."""
        keys = [key for key, count in self.unread_messages.items() if count]
        if not keys:
            return
        selected = [index.data(Qt.ItemDataRole.UserRole) for index in self.contact_list.selectionModel().selectedIndexes()]
        shown = {key for item in selected if isinstance(item, Contact) for key in item.conversation_keys}
        keys = [key for key in keys if key not in shown] or keys
        from blink.history import ConversationPreviews
        times = ConversationPreviews().message_times
        key = max(keys, key=lambda key: (times.get(key) is not None, times.get(key) or 0))
        contact = self._select_conversation_row(key)
        if contact is None:
            contact, contact_uri = URIUtils.find_contact(key)
            self.show_conversation_in_pane(contact, contact_uri)
        else:
            self.set_message_pane_visible(True)
            self._bring_to_front()
        ActivityLog().info(f'[Message with {key}] Opened as the next unread conversation ({len(keys)} left, this one included)')

    def _select_conversation_row(self, key):
        """Select the contact list row of a conversation (in the Unread group, else the Messages group, if it is there) and return its contact, or None."""
        model = self.contact_model
        rows = [(position, item) for position, item in enumerate(model.items) if isinstance(item, Contact) and key in item.conversation_keys]
        if not rows:
            return None
        from blink.contacts import is_messages_group, is_unread_group
        position, contact = min(rows, key=lambda row: (not is_unread_group(row[1].group.settings), not is_messages_group(row[1].group.settings)))
        if self.search_box.text():
            self.search_box.clear()
        self.main_view.setCurrentWidget(self.contacts_panel)
        self.contacts_view.setCurrentWidget(self.contact_list_panel)
        index = model.index(position)
        if self.contact_list.isRowHidden(position) and getattr(contact.group, 'widget', None) is not None:
            contact.group.widget.collapse_button.setChecked(False)     # expand its group
        self.contact_list.selectionModel().select(index, self.contact_list.selectionModel().SelectionFlag.ClearAndSelect)
        self.contact_list.setCurrentIndex(index)
        self.contact_list.scrollTo(index)
        return contact

    def show_conversation_in_pane(self, contact, contact_uri):
        """Open the message pane on the conversation with a contact, on this address."""
        from blink.history import conversation_key
        from blink.contacts import neighbour_instance_id
        key = neighbour_instance_id(contact, str(contact_uri.uri)) or conversation_key(str(contact_uri.uri), AccountManager().default_account)
        self.set_message_pane_visible(True)
        self.message_pane.show_conversation(contact, contact_uri, key)
        self._bring_to_front()

    def _call_info_item(self):
        """The call Ctrl+I is about: the video window's in front, else the selected call, else the active one, else the first."""
        window = QApplication.activeWindow()
        blink_session = getattr(window, 'blink_session', None)
        if blink_session is not None and blink_session.items.audio is not None:
            return blink_session.items.audio
        selected = self.session_list.selectionModel().selectedIndexes()
        if selected:
            return selected[0].data(Qt.ItemDataRole.UserRole)
        active = SessionManager().active_session
        if active is not None and active.items.audio is not None:
            return active.items.audio
        return self.session_model.sessions[0] if self.session_model.sessions else None

    def toggle_call_info(self, item=None):
        """Show the info panel under a call in the audio panel, or hide it if it is already in view."""
        item = item if item is not None else self._call_info_item()
        if item is None:
            return
        on_screen = self.isVisible() and not self.isMinimized() and self.main_view.currentWidget() is self.sessions_panel
        session_list = self.session_list
        self.switch_view_button.view = SwitchViewButton.SessionView
        self.main_view.setCurrentWidget(self.sessions_panel)
        if on_screen and session_list.info_session is item:
            session_list.hide_session_info()
            return
        self._bring_to_front()
        session_list.show_session_info(item)

    def _bring_to_front(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _AH_ExportPGPkeyActionTriggered(self, checked):
        account = self.identity.itemData(self.identity.currentIndex()).account
        account = account if account is not BonjourAccount() else None
        MessageManager().export_private_key(account)

    def _AH_GeneratePGPkeyActionTriggered(self, checked):
        account = self.identity.itemData(self.identity.currentIndex()).account
        account = account if account is not BonjourAccount() else None
        if account is None:
            return
        title = translate('main_window', "Generate new private key")
        if account.sms.private_key is not None and os.path.exists(account.sms.private_key.normalized):
            message = translate('main_window', "You should generate a new private key for %s only if one of your devices have been compromised. Do you want to generate a new private key?") % (account.id)
        else:
            message = translate('main_window', "There is no private key for %s on this computer.\n\n"
                                "If you use this account on another device, choose 'Export private key' there instead. "
                                "Generate a new private key only if you lost access to all your devices: messages "
                                "encrypted to the old key cannot be read with the new one.\n\n"
                                "Do you want to generate a new private key?") % (account.id)
        if QMessageBox.critical(self, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            MessageManager().generate_private_key(account)

    def _AH_TransfersWindowActionTriggered(self, checked):
        self.filetransfer_window.show()

    def _AH_LogsWindowActionTriggered(self, checked):
        blink = QApplication.instance()
        blink.logs_window.show()

    def _AH_DataWindowActionTriggered(self, checked):
        if self.data_window is None:
            from blink.datawindow import DataWindow
            self.data_window = DataWindow()
        self.data_window.show()

    def _place_progress_area(self, index=None):
        """The progress lines go right above the buttons bar of the view shown: they move with it."""
        if self.main_view.currentWidget() is self.sessions_panel:
            layout, buttons = self.sessions_layout, self.session_buttons_layout
        else:
            layout, buttons = self.contacts_layout, self.contact_buttonbox_layout
        for other in (self.contacts_layout, self.sessions_layout):
            if other.indexOf(self.progress_area) >= 0:
                other.removeWidget(self.progress_area)
        position = next((i for i in range(layout.count()) if layout.itemAt(i).layout() is buttons), layout.count())
        layout.insertWidget(position, self.progress_area)     # reparented to that view's page
        self.progress_area.show()       # the lines show and hide themselves

    def _update_sylkserver_actions(self):
        from blink.sylk_discovery import has_sylkserver
        account = self._selected_account()
        self.data_window_action.setVisible(has_sylkserver(account))
        self.refetch_journal_action.setVisible(account in self._refetch_journal_accounts())

    @staticmethod
    def _refetch_journal_accounts():
        # the journal is SylkServer's: only accounts whose domain runs it
        from blink.sylk_discovery import has_sylkserver
        return [account for account in AccountManager().iter_accounts()
                if account is not BonjourAccount() and account.enabled and has_sylkserver(account) and account.sms.history_synchronization_url]

    def _AH_RefetchJournalActionTriggered(self, checked=False):
        """Download the message journal of an account again: all of it, or its last days. What is
        in the database stays, what is missing is added."""
        from PyQt6.QtWidgets import QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QRadioButton, QSpinBox, QVBoxLayout
        from blink.messages import MessageManager
        accounts = self._refetch_journal_accounts()
        title = translate('main_window', 'Refetch history from server')
        if not accounts:
            QMessageBox.information(self, title, translate('main_window', 'No enabled account has SylkServer keeping its messages.'))
            return
        manager = MessageManager()
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        explanation = QLabel(translate('main_window', 'Download the message history of the account from the server again. '
                                                      'Messages on this device are kept, the missing ones are added.'))
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        form = QFormLayout()
        account_box = QComboBox(dialog)
        for account in accounts:
            account_box.addItem(str(account.id), account)
        default = self._selected_account()
        if default in accounts:
            account_box.setCurrentIndex(accounts.index(default))
        form.addRow(translate('main_window', 'Account:'), account_box)
        all_button = QRadioButton(translate('main_window', 'All (last %d years)') % manager.journal_since_years, dialog)
        days_button = QRadioButton(translate('main_window', 'Last'), dialog)
        days_box = QSpinBox(dialog)
        days_box.setRange(1, 365 * manager.journal_since_years)
        days_box.setValue(30)
        days_box.setSuffix(translate('main_window', ' days'))
        group = QButtonGroup(dialog)
        group.addButton(all_button)
        group.addButton(days_button)
        days_button.setChecked(True)
        days_box.valueChanged.connect(lambda value: days_button.setChecked(True))
        period = QVBoxLayout()
        period.addWidget(all_button)
        row = QHBoxLayout()
        row.addWidget(days_button)
        row.addWidget(days_box)
        row.addStretch()
        period.addLayout(row)
        form.addRow(translate('main_window', 'Period:'), period)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, dialog)
        buttons.addButton(translate('main_window', 'Refetch'), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        account = account_box.currentData()
        days = None if all_button.isChecked() else days_box.value()
        error = manager.refetch_journal(account, days)
        if error:
            QMessageBox.warning(self, title, error)

    def _AH_VoicemailActionTriggered(self, checked):
        account = self.sender().data()
        contact, contact_uri = URIUtils.find_contact(account.voicemail_uri, display_name='Voicemail')
        session_manager = SessionManager()
        session_manager.create_session(contact, contact_uri, [StreamDescription('audio')], account=account)

    def _SH_HistoryMenuAboutToShow(self):
        self.history_menu.clear()
        if self.history_manager.calls:
            for entry in reversed(self.history_manager.calls):
                action = self.history_menu.addAction(entry.icon, entry.text)
                action.entry = entry
                action.setToolTip(entry.uri)
        else:
            action = self.history_menu.addAction(translate("main_window", "Call history is empty"))
            action.setEnabled(False)

    def _SH_TransferMenuAboutToShow(self):
        self.transfer_menu.clear()

        session_manager = SessionManager()
        if not session_manager.active_session:
            action = self.transfer_menu.addAction(translate("main_window", "No active call"))
            action.setEnabled(False)
            return

        for session in self.session_model.sessions:
            if session.active:
                continue

            title = session.blink_session.contact.name
            action = self.transfer_menu.addAction(translate("main_window", "To call with %s" % title))
            action.session = session.blink_session
            action.remote_uri = session.blink_session.contact_uri

        search_text = self.search_box.text()
        if len(search_text):
            selected_items = self.search_list.selectionModel().selectedIndexes()
            if selected_items:
                item = selected_items[0].data(Qt.ItemDataRole.UserRole) if selected_items else None
                if isinstance(item, Contact):
                    selected_uri = item.uri
                    title = item.name 
                    action = self.transfer_menu.addAction(translate("main_window", "To found contact %s" % title))
                    action.session = None
                    action.remote_uri = item.uri
            else:
                contact, contact_uri = URIUtils.find_contact(search_text)
                if contact_uri:
                    title = contact.name
                    action = self.transfer_menu.addAction(translate("main_window", "To search contact %s" % title))
                    action.session = None
                    action.remote_uri = contact_uri
            return

        try:
            selected_items = self.contact_list.selectionModel().selectedIndexes()
        except IndexError:
            pass
        else:
            item = selected_items[0].data(Qt.ItemDataRole.UserRole) if selected_items else None
            if isinstance(item, Contact):
                if item.uri == session_manager.active_session.contact_uri:
                    return
                title = item.name 
                action = self.transfer_menu.addAction(translate("main_window", "To selected contact %s" % title))
                action.session = None
                action.remote_uri = item.uri

    def _AH_TransferMenuTriggered(self, action):
        session_manager = SessionManager()
        if not session_manager.active_session:
            return

        try:
            session_manager.active_session.transfer(action.remote_uri, replaced_session=action.session)
        except IllegalStateError:
            pass
        else:
            self.main_view.setCurrentWidget(self.sessions_panel)

    def _AH_HistoryMenuTriggered(self, action):
        account_manager = AccountManager()
        session_manager = SessionManager()
        try:
            account = account_manager.get_account(action.entry.account_id)
        except KeyError:
            account = None
        contact, contact_uri = URIUtils.find_contact(action.entry.uri)
        session_manager.create_session(contact, contact_uri, [StreamDescription('audio')], account=account)  # TODO: memorize media type and use it? -Saul (not sure about history in/out -Dan)

    def _AH_SystemTrayShowWindow(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def _fill_profiles_menu(self):
        from blink import profiles
        menu = self.profiles_menu
        menu.clear()
        current = profiles.current_profile()
        group = QActionGroup(menu)
        for name in profiles.profile_names():
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(name == current)
            group.addAction(action)
            if name != current:
                action.triggered.connect(partial(self._switch_profile, name))
        menu.addSeparator()
        menu.addAction(translate('main_window', 'Save Profile As...'), self._save_profile_as)
        menu.addAction(translate('main_window', 'New Profile...'), self._new_profile)
        delete = menu.addAction(translate('main_window', 'Delete Profile...'), self._delete_profile)
        delete.setEnabled(len(profiles.profile_names()) > 1)

    def _ask_profile_name(self, title, label, text=''):
        from PyQt6.QtWidgets import QInputDialog, QLabel, QLineEdit
        from blink import profiles
        dialog = QInputDialog(self)
        dialog.setWindowTitle(title)
        dialog.setInputMode(QInputDialog.InputMode.TextInput)
        dialog.setLabelText(label)
        dialog.setTextValue(text)
        for child in dialog.findChildren(QLabel):
            child.setWordWrap(True)         # the explanation wraps instead of widening the box
        for child in dialog.findChildren(QLineEdit):
            child.setMinimumWidth(240)
        dialog.setFixedWidth(340)
        ok = dialog.exec() == QInputDialog.DialogCode.Accepted
        name = dialog.textValue().strip()
        if not ok or not name:
            return None
        if not profiles.valid_name(name):
            QMessageBox.warning(self, title, translate('main_window', 'A profile name cannot contain / \\ or : and cannot start with a dot.'))
            return None
        if name in profiles.profile_names():
            QMessageBox.warning(self, title, translate('main_window', 'There is a profile named %s already.') % name)
            return None
        return name

    def _save_profile_as(self):
        from blink import profiles
        current = profiles.current_profile()
        name = self._ask_profile_name(translate('main_window', 'Save Profile As'), translate('main_window', 'Name of this profile (contains the current accounts, their address book and general settings):'), current)
        if name is None or name == current:
            return
        try:
            profiles.rename_current(name)
        except Exception as e:
            QMessageBox.warning(self, translate('main_window', 'Save Profile As'), str(e))
            return
        ActivityLog().info(f'[profile] Profile {current} renamed to {name}')

    def _new_profile(self):
        from blink import profiles
        name = self._ask_profile_name(translate('main_window', 'New Profile'), translate('main_window', 'Name of the new profile (will copy general settings but have no accounts, yet).'))
        if name is None:
            return
        try:
            profiles.create_profile(name)
        except Exception as e:
            QMessageBox.warning(self, translate('main_window', 'New Profile'), str(e))
            return
        ActivityLog().info(f'[profile] Profile {name} created from the general settings of {profiles.current_profile()}')
        self._switch_profile(name)

    def _switch_profile(self, name):
        from blink import profiles
        answer = QMessageBox.question(self, translate('main_window', 'Switch Profile'),
                                      translate('main_window', 'Switch to profile %s? Blink restarts to use it.') % name)
        if answer != QMessageBox.StandardButton.Yes:
            return
        profiles.request_switch(name)
        ActivityLog().info(f'[profile] Switching to profile {name}, restarting')
        QApplication.instance().restart()

    def _delete_profile(self):
        """Delete the profile in use: choose the one to continue with, Blink restarts in it and
        the deleted one is put aside (profiles/.deleted), never erased."""
        from PyQt6.QtWidgets import QInputDialog
        from blink import profiles
        current = profiles.current_profile()
        others = [name for name in profiles.profile_names() if name != current]
        if not others:
            return
        accounts = profiles.accounts_of_current()
        what = (translate('main_window', 'Delete profile %s, with its accounts %s?') % (current, ', '.join(accounts)) if accounts
                else translate('main_window', 'Delete profile %s?') % current)
        dialog = QInputDialog(self)
        dialog.setWindowTitle(translate('main_window', 'Delete Profile'))
        dialog.setLabelText(what + '\n\n' + translate('main_window', 'It is kept in profiles/.deleted. Continue with profile:'))
        dialog.setComboBoxItems(others)
        dialog.setComboBoxEditable(False)
        dialog.setOkButtonText(translate('main_window', 'Delete and Restart'))
        for child in dialog.findChildren(QLabel):
            child.setWordWrap(True)
        dialog.setFixedWidth(360)
        if dialog.exec() != QInputDialog.DialogCode.Accepted:
            return
        switch_to = dialog.textValue()
        if switch_to not in others:
            return
        profiles.request_delete_current(switch_to)
        ActivityLog().info(f'[profile] Deleting profile {current}, continuing with {switch_to}, restarting')
        QApplication.instance().restart()

    def _AH_QuitActionTriggered(self):
        if self.system_tray_icon is not None:
            self.system_tray_icon.hide()
        QApplication.instance().quit()

    def _SH_AccountStateChanged(self):
        self.activity_note.setText(self.account_state.note)
        if self.account_state.state is AccountState.Invisible:
            self.activity_note.inactiveText = translate('main_window', '(invisible)')
            self.activity_note.setEnabled(False)
        else:
            if not self.activity_note.isEnabled():
                self.activity_note.inactiveText = translate('main_window', 'Add an activity note here')
                self.activity_note.setEnabled(True)
        if not self.account_state.state.internal:
            self.saved_account_state = None
        blink_settings = BlinkSettings()
        blink_settings.presence.current_state = PresenceState(self.account_state.state, self.account_state.note)
        blink_settings.presence.state_history = [PresenceState(state, note) for state, note in self.account_state.history]
        blink_settings.save()

    def _SH_AccountStateClicked(self, checked):
        # the camera to take one's picture (as on macOS), or a file; cropped to a square (blink.avatar)
        from blink.avatar import choose_picture
        choice, self.last_icon_directory = choose_picture(self, self.last_icon_directory)
        if choice is not None:
            action, filename = choice
            if action == 'set':
                filename = filename if os.path.realpath(filename) != os.path.realpath(self.default_icon_path) else None
            else:
                filename = None
            blink_settings = BlinkSettings()
            icon_manager = IconManager()
            if filename is not None:
                icon = icon_manager.store_file('avatar', filename)
                if icon is not None:
                    blink_settings.presence.icon = IconDescriptor(FileURL(icon.filename), hashlib.sha1(icon.content).hexdigest())
                else:
                    icon_manager.remove('avatar')
                    blink_settings.presence.icon = None
            else:
                icon_manager.remove('avatar')
                blink_settings.presence.icon = None
            blink_settings.save()

    def _SH_ActivityNoteEditingFinished(self):
        self.activity_note.clearFocus()
        note = self.activity_note.text()
        if note != self.account_state.note:
            self.account_state.state.internal = False
            self.account_state.setState(self.account_state.state, note)

    def _SH_AddContactButtonClicked(self, clicked):
        self.contact_editor_dialog.open_for_add(self.search_box.text(), None)

    def _fill_contacts_menu(self):
        """Add Contact..., Add Group..., then every group shown in the list to scroll to (macOS's group menu)."""
        from blink.contacts import Group
        menu = self.contacts_menu
        menu.clear()
        menu.addAction(translate('main_window', 'Add Contact...'), lambda: self._SH_AddContactButtonClicked(False))
        menu.addAction(translate('main_window', 'Add Group...'), self._add_group)
        menu.addSeparator()
        menu.addAction(translate('main_window', 'Scroll to:')).setEnabled(False)
        for row, item in enumerate(self.contact_model.items):
            if isinstance(item, Group) and not self.contact_list.isRowHidden(row):
                menu.addAction('    ' + item.name, lambda group=item: self._go_to_group(group))

    def _show_contact_list(self):
        if self.contacts_view.currentWidget() is not self.contact_list_panel:
            self.search_box.clear()         # back from the search results to the list
        self.switch_view_button.view = SwitchViewButton.ContactView

    def _add_group(self):
        self._show_contact_list()
        self.contact_list._AH_AddGroup()

    def _go_to_group(self, group):
        self._show_contact_list()
        model = self.contact_model
        if group not in model.items:
            return
        index = model.index(model.items.index(group))       # only scrolled to: the selection stays as it is
        if group.collapsed:
            group.expand()
        self.contact_list.scrollTo(index, self.contact_list.ScrollHint.PositionAtTop)

    def _SH_AudioCallButtonClicked(self):
        list_view = self.contact_list if self.contacts_view.currentWidget() is self.contact_list_panel else self.search_list
        if list_view.detail_view.isVisible():
            list_view.detail_view._AH_StartAudioCall()
        else:
            selected_indexes = list_view.selectionModel().selectedIndexes()
            if selected_indexes:
                contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
                contact_uri = contact.uri
            else:
                contact, contact_uri = URIUtils.find_contact(self.search_box.text())
            session_manager = SessionManager()
            session_manager.create_session(contact, contact_uri, [StreamDescription('audio')])

    def _SH_VideoCallButtonClicked(self):
        list_view = self.contact_list if self.contacts_view.currentWidget() is self.contact_list_panel else self.search_list
        if list_view.detail_view.isVisible():
            list_view.detail_view._AH_StartVideoCall()
        else:
            selected_indexes = list_view.selectionModel().selectedIndexes()
            if selected_indexes:
                contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
                contact_uri = contact.uri
            else:
                contact, contact_uri = URIUtils.find_contact(self.search_box.text())
            session_manager = SessionManager()
            session_manager.create_session(contact, contact_uri, [StreamDescription('audio'), StreamDescription('video')])

    def _SH_ChatSessionButtonClicked(self):
        list_view = self.contact_list if self.contacts_view.currentWidget() is self.contact_list_panel else self.search_list
        if list_view.detail_view.isVisible():
            list_view.detail_view._AH_StartChatSession()
        else:
            selected_indexes = list_view.selectionModel().selectedIndexes()
            if selected_indexes:
                contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
                contact_uri = contact.uri
            else:
                contact, contact_uri = URIUtils.find_contact(self.search_box.text())
            session_manager = MessageManager()
            session_manager.create_message_session(contact_uri.uri, contact.name, selected=True)

    def _AH_RequestScreenActionTriggered(self):
        list_view = self.contact_list if self.contacts_view.currentWidget() is self.contact_list_panel else self.search_list
        if list_view.detail_view.isVisible():
            list_view.detail_view._AH_RequestScreen()
        else:
            selected_indexes = list_view.selectionModel().selectedIndexes()
            if selected_indexes:
                contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
                contact_uri = contact.uri
            else:
                contact, contact_uri = URIUtils.find_contact(self.search_box.text())
            session_manager = SessionManager()
            session_manager.create_session(contact, contact_uri, [StreamDescription('screen-sharing', mode='viewer'), StreamDescription('audio')])

    def _AH_ShareMyScreenActionTriggered(self):
        list_view = self.contact_list if self.contacts_view.currentWidget() is self.contact_list_panel else self.search_list
        if list_view.detail_view.isVisible():
            list_view.detail_view._AH_ShareMyScreen()
        else:
            selected_indexes = list_view.selectionModel().selectedIndexes()
            if selected_indexes:
                contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole)
                contact_uri = contact.uri
            else:
                contact, contact_uri = URIUtils.find_contact(self.search_box.text())
            session_manager = SessionManager()
            session_manager.create_session(contact, contact_uri, [StreamDescription('screen-sharing', mode='server'), StreamDescription('audio')])

    def _SH_BreakConference(self):
        active_session = self.session_list.selectionModel().selectedIndexes()[0].data(Qt.ItemDataRole.UserRole)
        self.session_model.breakConference(active_session.client_conference)

    def _SH_ContactListSelectionChanged(self, selected, deselected):
        account_manager = AccountManager()
        selected_items = self.contact_list.selectionModel().selectedIndexes()
        self.enable_call_buttons(account_manager.default_account is not None and len(selected_items) == 1 and isinstance(selected_items[0].data(Qt.ItemDataRole.UserRole), Contact))
        self._follow_selection(selected_items)

    def _follow_selection(self, selected_indexes, search=None):
        """The message pane shows the one selected contact's conversation (and opens only when asked).
        A result of searching messages opens the pane, its conversation searched for the same text."""
        contact = selected_indexes[0].data(Qt.ItemDataRole.UserRole) if len(selected_indexes) == 1 else None
        if isinstance(contact, Contact):
            uri, key = conversation_uri(contact)
            if uri is not None:
                if search:
                    self.set_message_pane_visible(True)
                self.message_pane.show_conversation(contact, uri, key, search=search)
                return
        self.message_pane.clear()

    def _SH_ContactModelAddedItems(self, items):
        if not self.search_box.text():
            return
        self._show_search_results()
        self._update_add_search_contact_button()

    def _show_search_results(self):
        """The result list, or the not found panel when nothing matched. Searching messages, the
        list (empty) stays while the text is too short or the query has not answered yet."""
        if self.search_box.searching_messages:
            searched = self.search_box.text().strip()
            answered = getattr(self, '_message_search_answered', None) == searched and len(searched) >= self.history_manager.message_history.search_min_length
            empty = answered and not self.contact_search_model.rowCount()
            self.not_found_label.setText(translate('main_window', 'No conversation contains "%s".') % searched if empty else self._not_found_text)
        else:
            empty = not self.contact_search_model.rowCount()
            self.not_found_label.setText(self._not_found_text)
        self.search_view.setCurrentWidget(self.not_found_panel if empty else self.search_list_panel)

    def _searched_addresses(self, text):
        """The addresses the search text stands for: itself when it has a domain, else the text
        at the domain of every enabled SIP account (3333 -> 3333@sylk.link)."""
        text = text.strip().lower()
        if text.startswith(('sip:', 'sips:')):
            text = text.split(':', 1)[1]
        if not text:
            return set()
        if '@' in text:
            return {text}
        domains = {str(account.id.domain).lower() for account in AccountManager().iter_accounts() if account is not BonjourAccount() and account.enabled}
        return {f'{text}@{domain}' for domain in domains}

    def _update_add_search_contact_button(self):
        """No Add Contact while the searched address is already a contact in the results, nor
        while searching messages (the text is no address)."""
        wanted = set() if self.search_box.searching_messages else self._searched_addresses(self.search_box.text())
        found = self.search_box.searching_messages
        if wanted:
            model = self.contact_search_model
            for row in range(model.rowCount()):
                contact = model.index(row, 0).data(Qt.ItemDataRole.UserRole)
                for contact_uri in getattr(contact, 'uris', None) or ():
                    address = str(getattr(contact_uri, 'uri', contact_uri) or '').lower()
                    if address.startswith(('sip:', 'sips:')):
                        address = address.split(':', 1)[1]
                    if address in wanted:
                        found = True
                        break
                if found:
                    break
        self.add_search_contact_button.setVisible(not found)
        # the row the button sits in takes no room without it (its spacers and margins would)
        shown = not found
        from PyQt6.QtWidgets import QSizePolicy
        layout = self.search_topbox_layout      # uic does not keep spacers as attributes
        for spacer in (layout.itemAt(index).spacerItem() for index in range(layout.count())):
            if spacer is not None:
                spacer.changeSize(40 if shown else 0, 20 if shown else 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.search_topbuttons_layout.setContentsMargins(0, 3 if shown else 0, 0, 3 if shown else 0)
        self.search_layout.setSpacing(2 if shown else 0)
        self.search_topbox_layout.invalidate()

    def _SH_ContactModelRemovedItems(self, items):
        if not self.search_box.text():
            return
        if any(type(item) is Contact for item in items) and self.contact_search_model.rowCount() == 0 and not self.search_box.searching_messages:
            self.search_box.clear()  # check this. it is no longer be the correct behaviour as now contacts can be deleted from remote -Dan
        else:
            self._show_search_results()
            self._update_add_search_contact_button()

    def _SH_DisplayNameEditingFinished(self):
        self.display_name.clearFocus()
        index = self.identity.currentIndex()
        if index != -1:
            from blink.contact_mangler import mangling_enabled
            name = self.display_name.text()
            if mangling_enabled() and name == getattr(self, '_shown_display_name', None):
                return      # the invented name, untouched: not an edit
            account = self.identity.itemData(index).account
            account.display_name = name if name else None
            account.save()

    def _SH_HangupAllButtonClicked(self):
        for session in self.session_model.sessions:
            session.end()
        drawer = sys.modules.get('blink.webrtc.drawer')
        if drawer is not None and drawer.RoomAudio._instance is not None:
            drawer.RoomAudio.instance().leave_all()

    def _SH_IdentityChanged(self, index):
        account_manager = AccountManager()
        account_manager.default_account = self.identity.itemData(index).account
        self._update_pgp_key_actions()

    def _update_pgp_key_actions(self):
        """Export and Generate private key: for the selected account when it uses PGP over
        SylkServer. PGP messaging works only with SylkServer (key lookup, escrow, journal) and with
        Bonjour, whose key is made on its own and is not exported. Export needs a key; Generate does
        not -- with every other device lost it is the only way to go on."""
        from blink.sylk_discovery import has_sylkserver
        account = AccountManager().default_account
        pgp = account is not None and account is not BonjourAccount() and account.sms.enable_pgp and has_sylkserver(account)
        has_key = pgp and account.sms.private_key is not None and os.path.exists(account.sms.private_key.normalized)
        self.export_pgp_key_action.setEnabled(has_key)
        self.generate_pgp_key.setEnabled(pgp)

    def _SH_IdentityCurrentIndexChanged(self, index):
        self._update_call_me_action()
        self._update_video_conference_action()
        if index != -1:
            account = self.identity.itemData(index).account
            self._show_display_name(account)
            self.display_name.setEnabled(True)
            self.activity_note.setEnabled(True)
            self.account_state.setEnabled(True)
        else:
            self.display_name.clear()
            self.display_name.setEnabled(False)
            self.activity_note.setEnabled(False)
            self.account_state.setEnabled(False)
            self.account_state.setState(AccountState.Invisible)
            self.saved_account_state = None

    def _SH_MakeConference(self):
        self.session_model.conferenceSessions([session for session in self.session_model.active_sessions if session.client_conference is None])

    def _SH_MuteButtonClicked(self, muted):
        settings = SIPSimpleSettings()
        settings.audio.muted = muted
        settings.save()

    def _SH_SearchBoxReturnPressed(self):
        """Enter in the search box. A contact matching the typed text exactly (its name or one of
        its addresses) gets what Enter on a contact does, its preferred media. Otherwise the
        selected result, else the first one, else the typed address gets an audio call or the
        message pane, as set in Preferences > Advanced > Interface (interface.search_enter_action)."""
        address = self.search_box.text().strip()
        if not address:
            return
        from blink.contacts import DELETED_GROUP_ID, is_conference_uri, start_contact_conversation
        selected = self.search_list.selectionModel().selectedIndexes()
        index = selected[0] if len(selected) == 1 else self.contact_search_model.index(0, 0)
        item = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
        if self.search_box.searching_messages:
            # searched text, not an address: the result's conversation, searched for it
            if isinstance(item, Contact):
                self._follow_selection([index], search=address)
            return

        def usable(contact):
            return isinstance(contact, Contact) and contact.uri is not None and getattr(contact.group.settings, 'id', None) != DELETED_GROUP_ID

        # an exact contact: the contact's preference decides
        wanted = address.casefold()
        results = (self.contact_search_model.index(row, 0).data(Qt.ItemDataRole.UserRole) for row in range(self.contact_search_model.rowCount()))
        exact = next((contact for contact in results if usable(contact) and (contact.name or '').strip().casefold() == wanted), None)
        if exact is not None:
            start_contact_conversation(exact, exact.uri)
            return
        try:
            contact, contact_uri = URIUtils.find_contact(address)
        except Exception:
            contact, contact_uri = None, None
        if contact is not None and contact.type != 'dummy':
            start_contact_conversation(contact, contact_uri)
            return

        # no exact contact: the search bar setting decides
        if usable(item):
            contact, contact_uri = item, item.uri
        elif contact is None:
            contact, contact_uri = URIUtils.find_contact(address)
        uri = str(getattr(contact_uri, 'uri', contact_uri) or '')
        if is_conference_uri(uri):
            start_contact_conversation(contact, contact_uri)    # a room has no message conversation, its chat window opens
        elif BlinkSettings().interface.search_enter_action == 'audio':
            SessionManager().create_session(contact, contact_uri, [StreamDescription('audio')])
        else:
            self.show_conversation_in_pane(contact, contact_uri)

    def _SH_SearchBoxModeChanged(self, messages):
        self.contact_search_model.set_messages_mode(messages)
        self._message_search_answered = None
        self.search_list.selectionModel().clearSelection()
        self._SH_SearchBoxTextChanged(self.search_box.text())

    def _search_messages(self):
        """Ask the database which conversations contain the searched text (enabled accounts only)."""
        if not self.search_box.searching_messages:
            return
        text = self.search_box.text().strip()
        if len(text) >= self.history_manager.message_history.search_min_length:
            self.history_manager.message_history.search_conversations(text, self._SH_MessageSearchFinished)

    def _SH_MessageSearchFinished(self, text, matches):
        if not self.search_box.searching_messages or text != self.search_box.text().strip():
            return      # an answer to text since changed
        self._message_search_answered = text
        self.contact_search_model.set_message_matches(matches)
        if self.contacts_view.currentWidget() is self.search_panel:
            self._show_search_results()
            # the result still selected follows the text typed since: its conversation searched again
            selected = self.search_list.selectionModel().selectedIndexes()
            if len(selected) == 1 and self.message_pane.isVisible():
                self._follow_selection(selected, search=text)

    def _SH_SearchBoxTextChanged(self, text):
        self.contact_search_model.setFilterFixedString(text)
        account_manager = AccountManager()
        if self.search_box.searching_messages:
            self.message_search_timer.stop()
            if len(text.strip()) >= self.history_manager.message_history.search_min_length:
                self.message_search_timer.start()
            else:
                self._message_search_answered = None
                self.contact_search_model.set_message_matches({})
        if text:
            self.switch_view_button.view = SwitchViewButton.ContactView
            if self.contacts_view.currentWidget() is not self.search_panel:
                self.search_list.selectionModel().clearSelection()
            self.contacts_view.setCurrentWidget(self.search_panel)
            self._show_search_results()
            selected_items = self.search_list.selectionModel().selectedIndexes()
            self.enable_call_buttons(account_manager.default_account is not None and len(selected_items) <= 1)
            self._update_add_search_contact_button()
        else:
            self.contacts_view.setCurrentWidget(self.contact_list_panel)
            selected_items = self.contact_list.selectionModel().selectedIndexes()
            self.enable_call_buttons(account_manager.default_account is not None and len(selected_items) == 1 and type(selected_items[0].data(Qt.ItemDataRole.UserRole)) is Contact)
        self.search_list.detail_model.contact = None
        self.search_list.detail_view.hide()

    def _SH_SearchListSelectionChanged(self, selected, deselected):
        account_manager = AccountManager()
        selected_items = self.search_list.selectionModel().selectedIndexes()
        self.enable_call_buttons(account_manager.default_account is not None and len(selected_items) <= 1)
        self._follow_selection(selected_items, search=self.search_box.text().strip() if self.search_box.searching_messages else None)

    def _SH_ServerToolsAccountModelChanged(self, parent_index, start, end):
        server_tools_enabled = self.server_tools_account_model.rowCount() > 0
        self.sip_server_settings_action.setEnabled(server_tools_enabled)
        self.search_for_people_action.setEnabled(server_tools_enabled)
        self.history_on_server_action.setEnabled(server_tools_enabled)

    def _update_audio_participants(self, *args):
        """The participants list under the calls: the selected call's conference participants, hidden
        when the selected call is not a conference (or nothing is selected, or nobody is in the room yet)."""
        indexes = self.session_list.selectionModel().selectedIndexes()
        item = indexes[0].data(Qt.ItemDataRole.UserRole) if indexes else None
        blink_session = getattr(item, 'blink_session', None)
        chat_item = getattr(getattr(blink_session, 'items', None), 'chat', None)
        model = getattr(chat_item, 'participants_model', None)
        if model is not self._audio_participants_model:
            previous = self._audio_participants_model
            if previous is not None:
                for signal in (previous.rowsInserted, previous.rowsRemoved, previous.modelReset):
                    try:
                        signal.disconnect(self._update_audio_participants)
                    except TypeError:
                        pass
            self._audio_participants_model = model
            if model is not None:
                for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset):
                    signal.connect(self._update_audio_participants)
            self.audio_participants_list.setModel(model)
        self._audio_participants_session = blink_session
        self.conference_chat_button.setVisible(blink_session is not None and bool(blink_session.is_conference) and 'chat' in blink_session.streams
                                               and str(blink_session.state or '').startswith('connected'))
        self.audio_participants_panel.setVisible(model is not None and model.rowCount() > 0)

    def _SH_ConferenceChatButtonClicked(self):
        blink_session = getattr(self, '_audio_participants_session', None)
        if blink_session is not None:
            QApplication.instance().chat_window.show_session(blink_session)

    def _SH_SessionListSelectionChanged(self, selected, deselected):
        self._update_audio_participants()
        selected_indexes = selected.indexes()
        if selected_indexes:        # a SIP call took the focus: the WebRTC rooms on hold
            drawer = sys.modules.get('blink.webrtc.drawer')
            if drawer is not None:
                drawer.RoomAudio.instance(self).hold_all()
        active_session = selected_indexes[0].data(Qt.ItemDataRole.UserRole) if selected_indexes else Null
        if active_session.client_conference:
            self.conference_button.setEnabled(True)
            self.conference_button.setChecked(True)
        else:
            self.conference_button.setEnabled(len([session for session in self.session_model.active_sessions if session.client_conference is None]) > 1)
            self.conference_button.setChecked(False)

    def _SH_AudioSessionModelAddedSession(self, session_item):
        # a call, with or without video: it shows in the audio drawer, the video window
        # comes up only once the remote picture arrives; a conference (audio with chat, from Join
        # Conference) shows in the audio drawer too, its participants under it
        blink_session = session_item.blink_session
        streams = blink_session.streams
        if blink_session.is_conference or ('chat' not in streams and 'screen-sharing' not in streams):
            self.switch_view_button.view = SwitchViewButton.SessionView

    def _SH_AudioSessionModelRemovedSession(self, session_item):
        if self.session_model.rowCount() == 0 and not self._room_tiles():
            self.switch_view_button.view = SwitchViewButton.ContactView

    @staticmethod
    def _room_tiles():
        """The WebRTC rooms' tiles in the audio call drawer (blink.webrtc.drawer, loaded once a room was joined)."""
        drawer = sys.modules.get('blink.webrtc.drawer')
        return list(drawer.RoomAudio.instance().tiles) if drawer is not None and drawer.RoomAudio._instance is not None else []

    def _NH_VideoroomManagerDidAddSession(self, notification):
        from blink.webrtc.drawer import RoomAudio
        RoomAudio.instance(self).add(notification.data.session)

    def rooms_changed(self, joined):
        """A room's tile added (joined) or removed: the drawer shown with it, the view button as for the calls."""
        calls = bool(self.session_model.sessions) or bool(self._room_tiles())
        self.switch_view_button.setVisible(calls)
        self.hangup_all_button.setEnabled(bool(self.session_model.active_sessions) or bool(self._room_tiles()))
        if joined:
            self.switch_view_button.view = SwitchViewButton.SessionView
        elif not calls:
            self.switch_view_button.view = SwitchViewButton.ContactView

    @property
    def total_unread_messages(self):
        new_messages = 0
        for k in self.unread_messages.copy().keys():
            new_messages = new_messages + self.unread_messages[k]
        return new_messages

    @run_in_gui_thread
    def _NH_BlinkConfirmReadMessagesOnOtherDevice(self, notification):
        try:
            del(self.unread_messages[notification.data.remote_uri])
        except KeyError:
            pass
        else:
            NotificationCenter().post_notification('BlinkUnreadMessagesChanged')

    @run_in_gui_thread
    def _NH_BlinkMessagePaneDidReadConversation(self, notification):
        if self.unread_messages.pop(notification.data.remote_uri, None) is not None:
            NotificationCenter().post_notification('BlinkUnreadMessagesChanged')

    def changeEvent(self, event):
        super(MainWindow, self).changeEvent(event)
        if event.type() in (event.Type.ActivationChange, event.Type.WindowStateChange) and hasattr(self, 'message_pane'):
            self.message_pane.check_read()      # becoming active (or restored) may make the shown conversation read

    @run_in_gui_thread
    def _NH_BlinkSessionConfirmReadMessages(self, notification):
        session = notification.sender
        # history keys a Bonjour neighbour by its instance id, everyone else by user@host
        keys = {str(session.uri).partition(':')[2], str(session.contact_uri.uri).partition(';')[0],
                conversation_key(session.contact_uri.uri, session.account), conversation_key(session.uri, session.account)}
        if session.remote_instance_id:
            keys.add(session.remote_instance_id)
        removed = [self.unread_messages.pop(key) for key in keys if key in self.unread_messages]
        if removed:
            NotificationCenter().post_notification('BlinkUnreadMessagesChanged')

    @run_in_gui_thread
    def _NH_BlinkUnreadMessagesChanged(self, notification):
        # the count is on the Messages group of the contact list (ContactModel) and on the dock icon,
        # not above the call buttons
        self.open_unread_messages_button.setVisible(False)
        self.next_unread_action.setEnabled(bool(self.total_unread_messages))
        self.launcher_badge.set_count(self.total_unread_messages)
        self._update_tray_icon(self.total_unread_messages)

    _tray_count = 0

    def _update_tray_icon(self, count):
        """The unread count on the icon in the system tray (the top bar): a red badge with the number."""
        if self.system_tray_icon is None or count == self._tray_count:
            return
        self._tray_count = count
        icon = QIcon(Resources.get('icons/blink.png'))
        if count:
            size = 64
            pixmap = icon.pixmap(size, size)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            text = str(count) if count < 100 else '99+'
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(int(size * (0.42 if len(text) < 3 else 0.32)))
            painter.setFont(font)
            diameter = int(size * 0.62)
            width = max(diameter, painter.fontMetrics().horizontalAdvance(text) + int(size * 0.18))
            badge = QRectF(size - width, 0, width, diameter)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor('#e0245e'))
            painter.drawRoundedRect(badge, diameter / 2, diameter / 2)
            painter.setPen(QColor('#ffffff'))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
            painter.end()
            icon = QIcon(pixmap)
        self.system_tray_icon.setIcon(icon)
        self.system_tray_icon.setToolTip(translate('main_window', 'Blink: 1 unread message') if count == 1 else
                                         translate('main_window', 'Blink: %d unread messages') % count if count else 'Blink')

    def _NH_BlinkMessageNewUnread(self, notification):
        uri = conversation_key(notification.sender)     # keyed as history files the conversation

        try:
            self.unread_messages[uri]
        except KeyError:
            self.unread_messages[uri] = 1
        else:
            self.unread_messages[uri] = self.unread_messages[uri] + 1

        NotificationCenter().post_notification('BlinkUnreadMessagesChanged')

    def _NH_BlinkMessageHistoryMessageDidStore(self, notification):
        if getattr(notification.data, 'direction', None) == 'incoming':
            self._unread_timer.start()

    def _NH_BlinkMessageHistoryUnreadMessagesDidLoad(self, notification):
        unread_messages = notification.data.unread_messages
        total = 0
        self.unread_messages = {}
        self.unread_bonjour_keys = notification.data.bonjour_keys
        for k in unread_messages.keys():
            try:
                um = self.unread_messages[k]
            except KeyError:
                self.unread_messages[k] = unread_messages[k]
            else:
                self.unread_messages[k] = self.unread_messages[k] + unread_messages[k]
            total = total + self.unread_messages[k]

        NotificationCenter().post_notification('BlinkUnreadMessagesChanged')

    def hide_new_messages_label(self):
        self.active_sessions_label.setVisible(False)

    def _SH_AudioSessionModelChangedStructure(self):
        active_sessions = self.session_model.active_sessions
        self.switch_view_button.active_calls = len(active_sessions)     # the red "Return to the call" button, no banner
        self.switch_view_button.setVisible(bool(self.session_model.sessions) or bool(self._room_tiles()))
        self.call_info_action.setVisible(bool(self.session_model.sessions))     # only while there are calls
        self.hangup_all_button.setEnabled(any(active_sessions) or bool(self._room_tiles()))
        selected_indexes = self.session_list.selectionModel().selectedIndexes()
        active_session = selected_indexes[0].data(Qt.ItemDataRole.UserRole) if selected_indexes else Null
        if active_session.client_conference:
            self.conference_button.setEnabled(True)
            self.conference_button.setChecked(True)
        else:
            self.conference_button.setEnabled(len([session for session in active_sessions if session.client_conference is None]) > 1)
            self.conference_button.setChecked(False)
        if active_sessions:
            if self.account_state.state is not AccountState.Invisible:
                if self.saved_account_state is None:
                    self.saved_account_state = self.account_state.state, self.activity_note.text()
                self.account_state.setState(AccountState.Busy.Internal, note=translate('main_window', 'On the phone'))
        elif self.saved_account_state is not None:
            state, note = self.saved_account_state
            self.saved_account_state = None
            self.account_state.setState(state, note)

    def set_on_air(self, on_air):
        """Join Podcast's Do Not Disturb (blink.podcast): Busy, "Do Not Disturb: on air", from when the podcast starts until
        it ends (incoming calls are refused meanwhile), then the state as it was. A call meanwhile shows "On the phone"
        over it and comes back to it; a state chosen by hand meanwhile is kept."""
        note = translate('main_window', 'Do Not Disturb: on air')
        if on_air:
            if self.account_state.state is AccountState.Invisible or self.account_state.note == note:
                return
            current = self.saved_account_state or (self.account_state.state, self.activity_note.text())
            self.saved_on_air_state = current
            if self.saved_account_state is not None:        # a call is on: it comes back to on air when it ends
                self.saved_account_state = AccountState.Busy.Internal, note
            else:
                self.account_state.setState(AccountState.Busy.Internal, note=note)
            return
        saved, self.saved_on_air_state = getattr(self, 'saved_on_air_state', None), None
        if saved is None:
            return
        if self.saved_account_state is not None and self.saved_account_state[1] == note:
            self.saved_account_state = saved        # a call is on: after it, the state from before the podcast
        elif self.account_state.note == note:
            self.account_state.setState(*saved)

    def _SH_AutoAnswerButtonClicked(self, answer):
        settings = SIPSimpleSettings()
        settings.sip.auto_answer = not settings.sip.auto_answer
        settings.save()

    def _SH_AutoRecordButtonClicked(self, answer):
        settings = SIPSimpleSettings()
        settings.sip.auto_record = not settings.sip.auto_record
        settings.save()

    def _SH_SilentButtonClicked(self, silent):
        settings = SIPSimpleSettings()
        settings.audio.silent = silent
        settings.save()

    def _SH_SwitchViewButtonChangedView(self, view):
        self.main_view.setCurrentWidget(self.contacts_panel if view is SwitchViewButton.ContactView else self.sessions_panel)

    def _SH_PendingWatcherDialogFinished(self, result):
        self.pending_watcher_dialogs.remove(self.sender())

    def _SH_SystemTrayIconActivated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show()
            self.raise_()
            self.activateWindow()

    # The progress lines under the contact list (ProgressLine): the journal run, the older
    # history of a first sync, the background decryption (blink.pgp_decryptor), each on its own

    def _speed_button(self, font, names, descriptions, tooltip, slot):
        """A button with a menu of speeds (and Pause / Resume), for beside a progress bar."""
        button = QToolButton(self)
        button.setFont(font)
        button.setAutoRaise(True)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        # the style's menu arrow is drawn over the text of a small button: a ▾ in the text instead
        button.setStyleSheet('QToolButton::menu-indicator { image: none; width: 0px; }')
        button.setToolTip(tooltip)
        menu = QMenu(button)
        group = QActionGroup(menu)
        for speed, name in names:
            action = menu.addAction(translate('main_window', name))
            action.setToolTip(translate('main_window', descriptions[speed]))
            action.setStatusTip(action.toolTip())
            action.setData(speed)
            action.setCheckable(True)
            group.addAction(action)
            if speed == 'paused':
                menu.insertSeparator(action)
        menu.setToolTipsVisible(True)
        group.triggered.connect(slot)
        button.setMenu(menu)
        return button, group

    @staticmethod
    def _update_speed_button(button, group, speed, names, descriptions):
        # the menu says what to do (Pause), the button what is (Paused)
        for action in group.actions():
            if action.data() == 'paused':
                action.setText(translate('main_window', 'Resume' if speed == 'paused' else 'Pause'))
                action.setToolTip(translate('main_window', 'Go on at the speed it had before' if speed == 'paused' else descriptions['paused']))
                action.setChecked(False)
            else:
                action.setChecked(action.data() == speed)
        button.setText(translate('main_window', 'Paused' if speed == 'paused' else dict(names).get(speed, 'Normal')) + ' \u25be')

    def _NH_BlinkJournalProgress(self, notification):
        phase = notification.data.phase
        if phase == 'done':
            self.journal_line.hide_progress()
            return
        if phase == 'download':
            labels = (translate('main_window', 'Downloading messages'), translate('main_window', 'Downloading'))
        else:
            labels = (translate('main_window', 'Importing messages'), translate('main_window', 'Importing'))
        self.journal_line.show_progress(labels, notification.data.done or 0, notification.data.total, notification.sender.id)

    def _NH_BlinkJournalBacklogProgress(self, notification):
        if notification.data.phase == 'done':
            self._backlog_progress = None
            self.backlog_line.hide_progress()
            return
        self._backlog_progress = (notification.data.done or 0, notification.data.total, notification.sender.id, notification.data.phase)
        self._show_backlog_progress()

    def _show_backlog_progress(self):
        done, total, account, phase = self._backlog_progress
        speed = MessageManager().journal_import_speed
        if phase == 'download':
            self.import_speed_button.hide()     # the network only: nothing to slow down
            labels = (translate('main_window', 'Downloading older messages'), translate('main_window', 'Older messages'))
        else:
            self._update_speed_button(self.import_speed_button, self.import_speed_group, speed,
                                      MessageManager.journal_import_speed_names, MessageManager.journal_import_speed_descriptions)
            self.import_speed_button.show()
            if speed == 'paused':
                labels = (translate('main_window', 'Importing older messages paused'), translate('main_window', 'Older messages paused'), translate('main_window', 'Paused'))
            else:
                labels = (translate('main_window', 'Importing older messages'), translate('main_window', 'Older messages'))
        self.backlog_line.show_progress(labels, done, total, account)

    def _SH_ImportSpeedChosen(self, action):
        manager = MessageManager()
        if action.data() == 'paused' and manager.journal_import_speed == 'paused':
            manager.resume_journal_import()
        else:
            manager.set_journal_import_speed(action.data())

    def _NH_BlinkJournalImportSpeedDidChange(self, notification):
        if self._backlog_progress is not None:
            self._show_backlog_progress()

    def _NH_BlinkBackgroundDecryptionProgress(self, notification):
        if notification.data.phase == 'done':
            self._decryption_progress = None
            self.decryption_line.hide_progress()
            return
        self._decryption_progress = (notification.data.done or 0, notification.data.total, getattr(notification.data, 'speed', 'normal'), getattr(notification.data, 'eta', None))
        self._show_decryption_progress()

    def _show_decryption_progress(self):
        from blink.pgp_decryptor import BackgroundDecryptor
        done, total, speed, eta = self._decryption_progress
        self._update_speed_button(self.decryption_speed_button, self.decryption_speed_group, speed,
                                  BackgroundDecryptor.speed_names, BackgroundDecryptor.speed_descriptions)
        self.decryption_speed_button.show()
        if speed == 'paused':
            labels = (translate('main_window', 'Decrypting messages paused'), translate('main_window', 'Decrypting paused'), translate('main_window', 'Paused'))
        else:
            labels = (translate('main_window', 'Decrypting messages'), translate('main_window', 'Decrypting'))
        self.decryption_line.show_progress(labels, done, total, extra=eta)

    def _SH_DecryptionSpeedChosen(self, action):
        from blink.pgp_decryptor import BackgroundDecryptor
        decryptor = BackgroundDecryptor()
        if action.data() == 'paused' and decryptor.paused:
            decryptor.resume()
        else:
            decryptor.set_speed(action.data())

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPApplicationWillStart(self, notification):
        account_manager = AccountManager()
        settings = SIPSimpleSettings()
        self.silent_action.setChecked(settings.audio.silent)
        self.silent_button.setChecked(settings.audio.silent)
        self.auto_answer_action.setChecked(settings.sip.auto_answer)
        self.auto_record_action.setChecked(settings.sip.auto_record)
        self.answering_machine_action.setChecked(settings.answering_machine.enabled)
        self.received_messages_sound_action.setChecked(settings.sounds.play_message_alerts)
        if settings.google_contacts.enabled:
            self.google_contacts_action.setText(translate('main_window', 'Disable &Google Contacts'))
        else:
            self.google_contacts_action.setText(translate('main_window', 'Enable &Google Contacts...'))
        if not any(account.enabled for account in account_manager.iter_accounts()):
            self.display_name.setEnabled(False)
            self.activity_note.setEnabled(False)
            self.account_state.setEnabled(False)

    def _NH_SIPApplicationDidStart(self, notification):
        self.load_audio_devices()
        self.load_video_devices()
        # AG CuteMusic's mixer (blink/cutemusic.py): listed while its PipeWire nodes are there
        self.cutemusic_watcher = cutemusic.Watcher(self)
        self.cutemusic_calls = cutemusic.CallPublisher(self)      # who is in the call, for AG CuteMusic's BLINK strip
        engine = SIPApplication.engine
        ActivityLog().info(f'[audio] {cutemusic.DEVICE}: '
                           f'{"an input" if cutemusic.DEVICE in engine.input_devices else "not an input"} and '
                           f'{"an output" if cutemusic.DEVICE in engine.output_devices else "not an output"} of the engine, '
                           f'AG CuteMusic\'s PipeWire nodes {"there" if self.cutemusic_watcher.running else "not there"}; '
                           f'engine inputs: {", ".join(engine.input_devices)}')
        self.cutemusic_watcher.changed.connect(self._cutemusic_changed)
        self.mixer_notice.update_state()
        cutemusic.keep_alert_device()
        if not self.cutemusic_watcher.running and cutemusic.DEVICE in (SIPSimpleSettings().audio.input_device, SIPSimpleSettings().audio.output_device):
            self._cutemusic_changed(False)
        notification.center.add_observer(self, name='CFGSettingsObjectDidChange')
        notification.center.add_observer(self, name='AudioDevicesDidChange')
        notification.center.add_observer(self, name='VideoDevicesDidChange')
        blink_settings = BlinkSettings()
        self.account_state.history = [(item.state, item.note) for item in blink_settings.presence.state_history]
        state = getattr(AccountState, blink_settings.presence.current_state.state, AccountState.Available)
        self.account_state.setState(state, blink_settings.presence.current_state.note)
        MessageManager()

    def _cutemusic_changed(self, running):
        """AG CuteMusic's PipeWire nodes came or went: the engine's devices read again, no restart (its ALSA PCM comes
        and goes with them); its mixer listed or not (and, chosen, the system default instead)."""
        self.refresh_devices()
        self.output_device_menu.clear()
        self.input_device_menu.clear()
        self.alert_device_menu.clear()
        self.load_audio_devices()

    def _NH_AudioDevicesDidChange(self, notification):
        self.output_device_menu.clear()  # because actions are owned by the menu and only referenced by their corresponding action groups,
        self.input_device_menu.clear()   # clearing the menus will result in the actions automatically disappearing from the corresponding
        self.alert_device_menu.clear()   # action groups as well
        if self.session_model.active_sessions:
            # a headset plugged in during a call is used at once; AG CuteMusic's mixer starting is not: it is chosen
            added_devices = set(notification.data.new_devices).difference(notification.data.old_devices) - {cutemusic.DEVICE}
            if added_devices:
                new_device = added_devices.pop()
                settings = SIPSimpleSettings()
                settings.audio.input_device = new_device
                settings.audio.output_device = new_device
                settings.save()
        self.load_audio_devices()

    def _NH_VideoDevicesDidChange(self, notification):
        log_camera_formats(sorted(set(notification.data.new_devices).difference(notification.data.old_devices), key=str))
        self.video_camera_menu.clear()  # actions will be removed automatically from the action group because they are owned by the menu and only referenced in the action group
        if self.session_model.active_sessions:
            added_devices = set(notification.data.new_devices).difference(notification.data.old_devices)
            if added_devices:
                settings = SIPSimpleSettings()
                settings.video.device = added_devices.pop()
                settings.save()
        self.load_video_devices()

    @staticmethod
    def _check_device_action(group, device, kind):
        """Tick the device's item in its menu. A device the menu does not list (set before the menu was
        reloaded for a device that came or went, or the screen as camera, which the menu leaves out)
        leaves the menu as it is: the menu is rebuilt when the device list changes."""
        action = next((action for action in group.actions() if action.data() == device), None)
        if action is None:
            ActivityLog().info(f'[ui] The {kind} device is set to {device!r}, which the menu does not list (yet)')
            return
        action.setChecked(True)

    def _NH_CFGSettingsObjectDidChange(self, notification):
        settings = SIPSimpleSettings()
        blink_settings = BlinkSettings()
        icon_manager = IconManager()
        if notification.sender is settings:
            if 'audio.muted' in notification.data.modified:
                self.mute_action.setChecked(settings.audio.muted)
                self.mute_button.setChecked(settings.audio.muted)
            if 'audio.silent' in notification.data.modified:
                self.silent_action.setChecked(settings.audio.silent)
                self.silent_button.setChecked(settings.audio.silent)
            if 'audio.auto_answer' in notification.data.modified:
                self.auto_answer_action.setChecked(settings.audio.auto_answer)
            if 'audio.output_device' in notification.data.modified:
                self._check_device_action(self.output_devices_group, settings.audio.output_device, 'audio output')
            if 'audio.input_device' in notification.data.modified:
                self._check_device_action(self.input_devices_group, settings.audio.input_device, 'audio input')
                cutemusic.apply_music_mode()        # AG CuteMusic's mixer: echo cancelling off while it is the input
                self.mixer_notice.update_state(settings)
            if 'audio.enable_stereo' in notification.data.modified:
                self.mixer_notice.update_state(settings)       # its Enable Stereo checkbox, as in the preferences
            if 'audio.alert_device' in notification.data.modified:
                cutemusic.keep_alert_device()       # never on AG CuteMusic's devices
                self._check_device_action(self.alert_devices_group, settings.audio.alert_device, 'alert')
            if 'video.device' in notification.data.modified:
                self._check_device_action(self.video_devices_group, settings.video.device, 'video')
            if 'answering_machine.enabled' in notification.data.modified:
                self.answering_machine_action.setChecked(settings.answering_machine.enabled)
            if 'sounds.play_message_alerts' in notification.data.modified:
                self.received_messages_sound_action.setChecked(settings.sounds.play_message_alerts)
            if 'google_contacts.enabled' in notification.data.modified:
                if notification.sender.google_contacts.enabled:
                    self.google_contacts_action.setText(translate('main_window', 'Disable &Google Contacts'))
                else:
                    self.google_contacts_action.setText(translate('main_window', 'Enable &Google Contacts...'))
        elif notification.sender is blink_settings:
            if 'presence.current_state' in notification.data.modified:
                state = getattr(AccountState, blink_settings.presence.current_state.state, AccountState.Available)
                self.account_state.setState(state, blink_settings.presence.current_state.note)
            if 'presence.icon' in notification.data.modified:
                self.set_user_icon(icon_manager.get('avatar'))
            if 'interface.mangle_contacts' in notification.data.modified:
                from blink.contact_mangler import invalidate
                invalidate()
                model = self.account_model
                if model.rowCount():
                    model.dataChanged.emit(model.index(0, 0), model.index(model.rowCount() - 1, 0))
                self.identity.update()
                self.set_user_icon(getattr(self, '_user_icon', None))
                index = self.identity.currentIndex()
                if index != -1:
                    self._show_display_name(self.identity.itemData(index).account)
            if 'presence.offline_note' in notification.data.modified:
                # TODO: set offline note -Saul
                pass
        elif isinstance(notification.sender, (Account, BonjourAccount)):
            account_manager = AccountManager()
            account = notification.sender
            if 'enabled' in notification.data.modified:
                action = next(action for action in self.accounts_menu.actions() if action.data() is account)
                action.setChecked(account.enabled)
            if 'display_name' in notification.data.modified and account is account_manager.default_account:
                self._show_display_name(account)
            if {'enabled', 'message_summary.enabled', 'message_summary.voicemail_uri'}.intersection(notification.data.modified):
                action = next(action for action in self.voicemail_menu.actions() if action.data() is account)
                action.setVisible(False if account is BonjourAccount() else account.enabled)
                action.setEnabled(False if account is BonjourAccount() else account.voicemail_uri is not None)
            if {'sms.private_key', 'sms.enable_pgp'}.intersection(notification.data.modified) and account is account_manager.default_account:
                self._update_pgp_key_actions()


    def _NH_SIPAccountManagerDidAddAccount(self, notification):
        account = notification.data.account

        # an account made elsewhere without the TLS name of its domain's servers (accounts.py sets it
        # before the account starts): it is already registering with the domain's name, so again
        from blink.accounts import apply_tls_name_exception
        tls_name = apply_tls_name_exception(account)
        if tls_name:
            account.save()
            ActivityLog().info(f'[accounts] TLS name of {account.id} set to {tls_name}, the certificate of {account.id.domain} servers')
            if account.enabled and account.sip.register:
                account.reregister()

        action = self.accounts_menu.addAction(account.id if account is not BonjourAccount() else 'Bonjour')
        action.setEnabled(True if account is not BonjourAccount() else BonjourAccount.mdns_available)
        action.setCheckable(True)
        action.setChecked(account.enabled)
        action.setData(account)
        action.triggered.connect(self._AH_AccountActionTriggered)

        action = self.voicemail_menu.addAction(self.mwi_icons[0], account.id)
        action.setVisible(False if account is BonjourAccount() else account.enabled)
        action.setEnabled(False if account is BonjourAccount() else account.voicemail_uri is not None)
        action.setData(account)
        action.triggered.connect(self._AH_VoicemailActionTriggered)

    def _NH_SIPAccountManagerDidStart(self, notification):
        self._update_pgp_key_actions()

    def _NH_SIPAccountManagerDidRemoveAccount(self, notification):
        account = notification.data.account
        action = next(action for action in self.accounts_menu.actions() if action.data() is account)
        self.accounts_menu.removeAction(action)
        action = next(action for action in self.voicemail_menu.actions() if action.data() is account)
        self.voicemail_menu.removeAction(action)

    def _NH_SIPAccountManagerDidChangeDefaultAccount(self, notification):
        # an account added in this run becomes the default: its domain's SylkServer configuration
        # may be cached already (no SylkServerConfigurationDidChange), so the PGP menu is set here
        self._update_pgp_key_actions()
        if notification.data.account is None:
            self.enable_call_buttons(False)
        else:
            selected_items = self.contact_list.selectionModel().selectedIndexes()
            self.enable_call_buttons(len(selected_items) == 1 and isinstance(selected_items[0].data(Qt.ItemDataRole.UserRole), Contact))

    def _NH_SIPAccountGotMessageSummary(self, notification):
        account = notification.sender
        summary = notification.data.message_summary
        action = next(action for action in self.voicemail_menu.actions() if action.data() is account)
        action.setEnabled(account.voicemail_uri is not None)
        if summary.messages_waiting:
            try:
                new_messages = limit(int(summary.summaries['voice-message']['new_messages']), min=0, max=11)
            except (KeyError, ValueError):
                new_messages = 0
        else:
            new_messages = 0
        action.setIcon(self.mwi_icons[new_messages])

    def _NH_SIPAccountGotPendingWatcher(self, notification):
        dialog = PendingWatcherDialog(notification.sender, notification.data.uri, notification.data.display_name)
        dialog.finished.connect(self._SH_PendingWatcherDialogFinished)
        self.pending_watcher_dialogs.append(dialog)
        dialog.show()

    def _NH_BlinkSessionNewOutgoing(self, notification):
        self.search_box.clear()

    def _NH_BlinkSessionDidReinitializeForOutgoing(self, notification):
        self.search_box.clear()

    def _NH_BlinkSessionTransferNewOutgoing(self, notification):
        self.search_box.clear()
        self.switch_view_button.view = SwitchViewButton.SessionView

    def _NH_BlinkDataExportWasAnnounced(self, notification):
        # another device of ours is exporting its history: the Data manager comes forward on Import from device
        if self.data_window is None:
            from blink.datawindow import DataWindow
            self.data_window = DataWindow()
        self.data_window.open_import(notification.sender, notification.data.announcement)

    def _NH_BlinkFileTransferNewIncoming(self, notification):
        self.filetransfer_window.show(activate=QApplication.activeWindow() is not None)

    def _NH_BlinkFileTransferNewOutgoing(self, notification):
        from blink.messagepane.uploads import is_http_upload
        if is_http_upload(notification.sender):
            return          # sent over HTTP: shown in the message pane, the window is for MSRP transfers
        from blink.pstn_normalize import is_conference_uri
        contact_uri = getattr(notification.sender, 'contact_uri', None)
        if contact_uri is not None and is_conference_uri(str(contact_uri.uri), getattr(notification.sender, 'account', None)):
            return          # to a conference: its tile is in the files pane of the chat window
        self.filetransfer_window.show(activate=QApplication.activeWindow() is not None)


del ui_class, base_class
