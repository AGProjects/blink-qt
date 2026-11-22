
import html
import os
import re
import urllib.parse

from datetime import timezone
from dateutil.tz import tzlocal

from PyQt6.QtCore import Qt, QEvent, QRegularExpression
from PyQt6.QtGui import QRegularExpressionValidator, QValidator, QActionGroup, QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QTextBrowser, QVBoxLayout, QListView, QListWidgetItem, QMessageBox, QSpinBox, QStyle, QStyleOptionComboBox, QStyledItemDelegate

from application import log
from application.notification import IObserver, NotificationCenter
from application.python import Null, limit
from gnutls.crypto import X509Certificate, X509PrivateKey
from gnutls.errors import GNUTLSError
from zope.interface import implementer

from sipsimple.account import AccountManager, BonjourAccount
from sipsimple.application import SIPApplication
from sipsimple.configuration import DefaultValue
from sipsimple.configuration.datatypes import MSRPRelayAddress, Path, PortRange, SIPProxyAddress, STUNServerAddress, STUNServerAddressList, VideoResolution
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.threading import run_in_thread
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp

from blink import cutemusic
from blink.accounts import AddAccountDialog
from blink.camera_formats import resolution_support, usable_cameras
from blink.configuration.settings import H264_LEVELS, BlinkSettings
from blink.sip_domain_check import DomainInspector, HtmlReport, RelayInspector, system_ca_file
from blink.screen_pointer import is_screen_device, screen_index
from blink.screen_share import ScreenShareManager
from blink.resources import ApplicationData, Resources, lightness_inverted_icon, load_ui_type
from blink.logging import LogManager
from blink.pstn_normalize import pstn_apply_leading_zero_rule
from blink.util import QSingleton, call_in_gui_thread, call_later, run_in_gui_thread, translate


__all__ = ['PreferencesWindow', 'AccountListView', 'SIPPortEditor']


# Settings for developers (Interface > Screenshots: Mangle contacts), hidden unless True
SHOW_DEVELOPER_SETTINGS = False


class LanguageError(Exception): pass


class DNSInformationDialog(QDialog):
    """What scripts/check_sip_domain.py finds for the domain of an account, without the registration:
    the NAPTR, SRV and A records, the routes the SDK would try and the TLS certificate of every server
    (the Servers tab); or, with nat_traversal 'msrp' or 'stun', the MSRP relay or the STUN servers (the NAT
    Traversal tab).
    Drawn as the message info panel draws a message (blink.messagepane.info). All text can be selected."""

    def __init__(self, account, parent=None, nat_traversal=None):
        super().__init__(parent)
        self.account = account
        self.domain = account.id.domain
        self.nat_traversal = nat_traversal
        self.closed = False
        self.report = None
        self.running = False
        self.render_pending = False
        self.setWindowTitle(translate('preferences_window', 'DNS Information for %s') % self.domain)
        self.setModal(True)
        self.resize(640, 640)
        self.browser = QTextBrowser(self)
        self.browser.setOpenLinks(False)
        self.browser.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.refresh_button = self.buttons.addButton(translate('preferences_window', 'Refresh'), QDialogButtonBox.ButtonRole.ActionRole)
        self.buttons.rejected.connect(self.reject)
        self.refresh_button.clicked.connect(self.start)
        layout = QVBoxLayout(self)
        layout.addWidget(self.browser)
        layout.addWidget(self.buttons)

    def start(self):
        self.refresh_button.setEnabled(False)
        self.running = True
        report = self.report = HtmlReport(changed=lambda: call_in_gui_thread(self._changed, report))
        self._render()
        self._check(report, self._inspector(report))

    def _inspector(self, report):
        account = self.account
        if not self.nat_traversal:
            return DomainInspector(self.domain, report, tls_name=account.sip.tls_name or None, ca_file=system_ca_file())
        relay = account.nat_traversal.msrp_relay
        msrp_relay = (relay.host, relay.port, relay.transport) if relay is not None and relay.host else None
        stun_servers = [(server.host, server.port) for server in account.nat_traversal.stun_server_list or ()]
        return RelayInspector(self.domain, report, msrp_relay=msrp_relay, stun_servers=stun_servers, ca_file=system_ca_file(), parts=(self.nat_traversal,))

    @run_in_green_thread
    def _check(self, report, inspector):
        # the SDK's resolver needs the reactor's hub: the lookups in a green thread, openssl outside it
        inspector.check_lookups()
        self._check_certificates(inspector, report)

    @run_in_thread('sip-domain-check')
    def _check_certificates(self, inspector, report):
        inspector.check_certificates()
        call_in_gui_thread(self._finished, report)

    def _changed(self, report):
        # many findings arrive at once: drawn once for all of them, when the event loop is free
        if self.closed or report is not self.report or self.render_pending:
            return
        self.render_pending = True
        call_later(0, self._render)

    def _render(self):
        self.render_pending = False
        if self.closed or self.report is None:
            return
        scrollbar = self.browser.verticalScrollBar()
        position = scrollbar.value()
        body = self.report.html()
        if self.running:
            looking = html.escape(translate('preferences_window', 'Looking up %s...') % self.domain)
            body += f'<p style="color:gray;margin-top:14px">{looking}</p>'
        self.browser.setHtml(body)
        scrollbar.setValue(position)

    def _finished(self, report):
        if self.closed or report is not self.report:
            return
        self.running = False
        report.section(translate('preferences_window', 'Result'))
        if report.failures:
            report.fail(translate('preferences_window', '%d check(s) failed') % report.failures, count=False)
        else:
            report.ok(translate('preferences_window', 'All checks passed'))
        self.refresh_button.setEnabled(True)
        self._render()

    def done(self, result):
        self.closed = True      # a check still running finds nobody to tell
        super().done(result)


class Language(object):
    filename_regex = re.compile(r'(\w+)_(\w+).*\.(\w+$)')
    mapping = {"default": "Automatic (Default)",
               "en": "English",
               "nl": "Nederlands",
               "ro": "Română"}

    def __init__(self, file):
        if file in ['default', 'en']:
            self.name = self.mapping[file]
            self.language_code = file
            return

        match = self.filename_regex.match(file)
        if match[3] != 'qm':
            raise LanguageError('Unsupported file')

        try:
            self.name = self.mapping[match[2]]
        except KeyError:
            raise LanguageError('Unsupported file')

        self.language_code = match[2]


# Codec lists
#
def available_codecs(kind='audio'):
    """The codecs the running SIP engine was built with, or an empty set when it is not running."""
    try:
        ua = SIPApplication.engine._ua
        codecs = ua.available_codecs if kind == 'audio' else ua.available_video_codecs
    except Exception:
        return set()
    return {codec.decode() if isinstance(codec, bytes) else str(codec) for codec in codecs or ()}


def codec_list_item(codec, list_widget, enabled, kind='audio'):
    """A codec row: checked when enabled, greyed out when this build of the SDK lacks it.

    The configured order and enabled flags are kept as they are, so a build
    that has the codec uses them unchanged.
    """
    item = QListWidgetItem(codec, list_widget)
    item.setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
    available = available_codecs(kind)
    if available and codec not in available:
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        item.setToolTip(translate('preferences_window', '%s is not available in this build of the SIP SIMPLE SDK') % codec)
    return item


# LineEdit and ComboBox validators
#
class IDDPrefixValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(IDDPrefixValidator, self).__init__(QRegularExpression('[0-9+*#]+'), parent)

    def fixup(self, input):
        return super(IDDPrefixValidator, self).fixup(input or '+')


class PrefixValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(PrefixValidator, self).__init__(QRegularExpression('(None|[0-9+*#]+)'), parent)

    def fixup(self, input):
        return super(PrefixValidator, self).fixup(input or 'None')


class DigitsValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(DigitsValidator, self).__init__(QRegularExpression('[0-9]*'), parent)


class HostnameValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(HostnameValidator, self).__init__(QRegularExpression(r'^([\w\-_]+(\.[\w\-_]+)*)?$', QRegularExpression.PatternOption.CaseInsensitiveOption), parent)


class SIPAddressValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(SIPAddressValidator, self).__init__(QRegularExpression(r'^([\w\-_+%]+@[\w\-_]+(\.[\w\-_]+)*)?$', QRegularExpression.PatternOption.CaseInsensitiveOption), parent)

    def fixup(self, input):
        if input and '@' not in input:
            preferences_window = self.parent()
            input += '@%s' % preferences_window.selected_account.id.domain
        return super(SIPAddressValidator, self).fixup(input)


class WebURLValidator(QRegularExpressionValidator):
    def __init__(self, parent=None):
        super(WebURLValidator, self).__init__(QRegularExpression(r'^(https?://[\w\-_]+(\.[\w\-_]+)*(:\d+)?(/.*)?)?$', QRegularExpression.PatternOption.CaseInsensitiveOption), parent)


class XCAPRootValidator(WebURLValidator):
    def fixup(self, input):
        url = urllib.parse.urlparse(input)
        if not (url.scheme and url.netloc):
            input = ''
        return super(XCAPRootValidator, self).fixup(input)

    def validate(self, input, pos):
        state, input, pos = super(XCAPRootValidator, self).validate(input, pos)
        if state == QValidator.State.Acceptable:
            if input.endswith(('?', ';', '&')):
                state = QValidator.State.Invalid
            else:
                url = urllib.parse.urlparse(input)
                if url.params or url.query or url.fragment:
                    state = QValidator.State.Invalid
                elif url.port is not None:
                    port = int(url.port)
                    if not (0 < port <= 65535):
                        state = QValidator.State.Invalid
        return state, input, pos


# Custom widgets used in preferences.ui
#
class SIPPortEditor(QSpinBox):
    def __init__(self, parent=None):
        super(SIPPortEditor, self).__init__(parent)
        self.setRange(0, 65535)
        self.sibling = Null  # if there is a sibling port, its value is invalid for this port

    def stepBy(self, steps):
        value = self.value()
        sibling_value = self.sibling.value()
        if value + steps == sibling_value != 0:
            steps += steps/abs(steps)  # add one more unit in the right direction
        if 0 < value + steps < 1024:
            if steps < 0:
                steps = -value
            else:
                steps = 1024 - value
        if value+steps == sibling_value != 0:
            steps += steps / abs(steps)  # add one more unit in the right direction
        return super(SIPPortEditor, self).stepBy(steps)

    def validate(self, input, pos):
        state, input, pos = super(SIPPortEditor, self).validate(input, pos)
        if state == QValidator.State.Acceptable:
            value = int(input)
            if 0 < value < 1024:
                state = QValidator.State.Intermediate
            elif value == self.sibling.value() != 0:
                state = QValidator.State.Intermediate
        return state, input, pos


class AccountDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        account_info = index.data(Qt.ItemDataRole.UserRole)
        if not account_info.account.enabled:
            option.state &= ~QStyle.StateFlag.State_Enabled
        super(AccountDelegate, self).paint(painter, option, index)


class AccountListView(QListView):
    def __init__(self, parent=None):
        super(AccountListView, self).__init__(parent)
        self.setItemDelegate(AccountDelegate(self))
        # self.setDropIndicatorShown(False)

    def selectionChanged(self, selected, deselected):
        super(AccountListView, self).selectionChanged(selected, deselected)
        selection_model = self.selectionModel()
        selection = selection_model.selection()
        if selection_model.currentIndex() not in selection:
            index = selection.indexes()[0] if not selection.isEmpty() else self.model().index(-1)
            selection_model.setCurrentIndex(index, selection_model.SelectionFlag.Select)


class blocked_qt_signals(object):
    def __init__(self, qobject):
        self.qobject = qobject

    def __enter__(self):
        self.qobject.blockSignals(True)
        return self.qobject

    def __exit__(self, type, value, traceback):
        self.qobject.blockSignals(False)


class UnspecifiedOutboundProxy(object):
    host = ''
    port = 5060
    transport = 'UDP'


class UnspecifiedMSRPRelay(object):
    host = ''
    port = 0
    transport = 'TLS'


ui_class, base_class = load_ui_type('preferences.ui')


@implementer(IObserver)
class PreferencesWindow(base_class, ui_class, metaclass=QSingleton):

    def __init__(self, account_model, parent=None):
        super(PreferencesWindow, self).__init__(parent)

        with Resources.directory:
            self.setupUi()

        self.setWindowTitle(translate('preferences_window', 'Blink Preferences'))

        self.account_list.setModel(account_model)
        self.delete_account_button.setEnabled(False)

        self.camera_preview.installEventFilter(self)

        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='SIPApplicationDidStart')

        # Dialogs
        self.add_account_dialog = AddAccountDialog(self)

        # Signals
        self.toolbar.actionTriggered.connect(self._SH_ToolbarActionTriggered)

        # Account
        self.account_list.selectionModel().selectionChanged.connect(self._SH_AccountListSelectionChanged)
        self.account_list.model().dataChanged.connect(self._SH_AccountListDataChanged)
        self.add_account_button.clicked.connect(self.show_add_account_dialog)
        self.delete_account_button.clicked.connect(self._SH_DeleteAccountButtonClicked)

        # Account information
        self.account_enabled_button.clicked.connect(self._SH_AccountEnabledButtonClicked)
        self.account_enabled_presence_button.clicked.connect(self._SH_AccountEnabledPresenceButtonClicked)
        self.account_enabled_mwi_button.clicked.connect(self._SH_AccountEnabledMWIButtonClicked)
        self.display_name_editor.editingFinished.connect(self._SH_DisplayNameEditorEditingFinished)
        self.account_label_editor.editingFinished.connect(self._SH_AccountLabelEditorEditingFinished)
        self.password_editor.editingFinished.connect(self._SH_PasswordEditorEditingFinished)
        from blink.widgets.lineedit import add_password_reveal
        add_password_reveal(self.password_editor)

        # Account media settings
        self.account_audio_codecs_list.itemChanged.connect(self._SH_AccountAudioCodecsListItemChanged)
        self.account_audio_codecs_list.model().rowsMoved.connect(self._SH_AccountAudioCodecsListModelRowsMoved)
        self.reset_account_audio_codecs_button.clicked.connect(self._SH_ResetAudioCodecsButtonClicked)
        self.account_video_codecs_list.itemChanged.connect(self._SH_AccountVideoCodecsListItemChanged)
        self.account_video_codecs_list.model().rowsMoved.connect(self._SH_AccountVideoCodecsListModelRowsMoved)
        self.reset_account_video_codecs_button.clicked.connect(self._SH_ResetVideoCodecsButtonClicked)
        self.inband_dtmf_button.clicked.connect(self._SH_InbandDTMFButtonClicked)
        self.rtp_encryption_button.clicked.connect(self._SH_RTPEncryptionButtonClicked)
        self.key_negotiation_button.activated[int].connect(self._SH_KeyNegotiationButtonActivated)

        # Account server settings
        self.always_use_my_proxy_button.clicked.connect(self._SH_AlwaysUseMyProxyButtonClicked)
        self.outbound_proxy_host_editor.editingFinished.connect(self._SH_OutboundProxyHostEditorEditingFinished)
        self.outbound_proxy_host_editor.textChanged.connect(self._update_outbound_proxy_fields)
        self.outbound_proxy_port.valueChanged[int].connect(self._SH_OutboundProxyPortValueChanged)
        self.outbound_proxy_transport_button.activated[int].connect(self._SH_OutboundProxyTransportButtonActivated)
        self.auth_username_editor.editingFinished.connect(self._SH_AuthUsernameEditorEditingFinished)
        self.always_use_my_msrp_relay_button.clicked.connect(self._SH_AlwaysUseMyMSRPRelayButtonClicked)
        self.msrp_relay_host_editor.editingFinished.connect(self._SH_MSRPRelayHostEditorEditingFinished)
        self.msrp_relay_host_editor.textChanged.connect(self._update_msrp_relay_fields)
        self.stun_server_list_editor.editingFinished.connect(self._SH_StunServerListEditorEditingFinished)
        self.msrp_relay_port.valueChanged[int].connect(self._SH_MSRPRelayPortValueChanged)
        self.msrp_relay_transport_button.activated[int].connect(self._SH_MSRPRelayTransportButtonActivated)
        self.voicemail_uri_editor.editingFinished.connect(self._SH_VoicemailURIEditorEditingFinished)
        self.xcap_root_editor.editingFinished.connect(self._SH_XCAPRootEditorEditingFinished)
        self.server_tools_url_editor.editingFinished.connect(self._SH_ServerToolsURLEditorEditingFinished)
        self.conference_server_editor.editingFinished.connect(self._SH_ConferenceServerEditorEditingFinished)
        self.enable_xcap_button.clicked.connect(self._SH_EnableXcapButtonClicked)
        self.xcap_diff_button.clicked.connect(self._SH_XCAPDiffButtonClicked)

        # Account NAT traversal settings
        self.use_ice_button.clicked.connect(self._SH_UseICEButtonClicked)
        self.msrp_transport_button.activated[int].connect(self._SH_MSRPTransportButtonActivated)

        # Account advanced settings
        self.register_interval.valueChanged[int].connect(self._SH_RegisterIntervalValueChanged)
        self.publish_interval.valueChanged[int].connect(self._SH_PublishIntervalValueChanged)
        self.subscribe_interval.valueChanged[int].connect(self._SH_SubscribeIntervalValueChanged)
        self.reregister_button.clicked.connect(self._SH_ReregisterButtonClicked)
        self.dns_information_button.clicked.connect(self._SH_DNSInformationButtonClicked)
        self.msrp_dns_information_button.clicked.connect(self._SH_MSRPDNSInformationButtonClicked)
        self.stun_dns_information_button.clicked.connect(self._SH_STUNDNSInformationButtonClicked)
        self.idd_prefix_button.activated[int].connect(self._SH_IDDPrefixButtonActivated)
        self.prefix_button.activated[int].connect(self._SH_PrefixButtonActivated)
        self.replace_leading_zero_editor.textChanged.connect(self._update_pstn_example_label)
        self.replace_leading_zero_editor.editingFinished.connect(self._SH_ReplaceLeadingZeroEditorEditingFinished)
        self.account_tls_name_editor.editingFinished.connect(self._SH_TLSPeerNameEditorEditingFinished)

        # Account sms settings
        self.message_cpim_enabled_button.clicked.connect(self._SH_EnableMessageCPIMButtonClicked)
        self.message_iscomposing_enabled_button.clicked.connect(self._SH_EnableMessageIsComposingButtonClicked)
        self.message_imdn_enabled_button.clicked.connect(self._SH_EnableMessageIMDNButtonClicked)
        self.message_pgp_enabled_button.clicked.connect(self._SH_EnablePGPButtonClicked)
        self.last_id_editor.editingFinished.connect(self._SH_LastIdEditorEditingFinished)

        # Audio devices
        self.audio_alert_device_button.activated[int].connect(self._SH_AudioAlertDeviceButtonActivated)
        self.audio_input_device_button.activated[int].connect(self._SH_AudioInputDeviceButtonActivated)
        self.audio_output_device_button.activated[int].connect(self._SH_AudioOutputDeviceButtonActivated)
        self.audio_sample_rate_button.activated[int].connect(self._SH_AudioSampleRateButtonActivated)
        self.enable_echo_cancelling_button.clicked.connect(self._SH_EnableEchoCancellingButtonClicked)
        self.enable_stereo_button.clicked.connect(self._SH_EnableStereoButtonClicked)
        self.tail_length_slider.valueChanged.connect(self._SH_TailLengthSliderValueChanged)

        # Audio codecs
        self.audio_codecs_list.itemChanged.connect(self._SH_AudioCodecsListItemChanged)
        self.audio_codecs_list.model().rowsMoved.connect(self._SH_AudioCodecsListModelRowsMoved)

        # Answering machine
        self.enable_answering_machine_button.clicked.connect(self._SH_EnableAnsweringMachineButtonClicked)
        self.answer_delay.valueChanged[int].connect(self._SH_AnswerDelayValueChanged)
        self.max_recording.valueChanged[int].connect(self._SH_MaxRecordingValueChanged)

        # Video devices
        self.video_camera_button.activated[int].connect(self._SH_VideoCameraButtonActivated)
        self.video_resolution_button.activated[int].connect(self._SH_VideoResolutionButtonActivated)
        self.video_framerate_button.activated[int].connect(self._SH_VideoFramerateButtonActivated)
        self.video_background_blur_button.clicked.connect(self._SH_VideoBackgroundBlurButtonClicked)

        # Video codecs
        self.video_codecs_list.itemChanged.connect(self._SH_VideoCodecsListItemChanged)
        self.video_codecs_list.model().rowsMoved.connect(self._SH_VideoCodecsListModelRowsMoved)
        self.video_codec_bitrate_button.activated[int].connect(self._SH_VideoCodecBitrateButtonActivated)

        # Chat
        self.auto_accept_chat_button.clicked.connect(self._SH_AutoAcceptChatButtonClicked)
        self.chat_message_alert_button.clicked.connect(self._SH_ChatMessageAlertButtonClicked)
        self.message_read_sound_button.clicked.connect(self._SH_MessageReadSoundButtonClicked)
        self.sms_replication_button.clicked.connect(self._SH_SMSReplicationButtonClicked)


        # Screen sharing
        self.screen_sharing_scale_button.clicked.connect(self._SH_ScreenSharingScaleButtonClicked)
        self.screen_sharing_fullscreen_button.clicked.connect(self._SH_ScreenSharingFullscreenButtonClicked)
        self.screen_sharing_viewonly_button.clicked.connect(self._SH_ScreenSharingViewonlyButtonClicked)

        # File logging
        self.trace_sip_button.clicked.connect(self._SH_TraceSIPButtonClicked)
        self.trace_messaging_button.clicked.connect(self._SH_TraceMessagingButtonClicked)
        self.trace_msrp_button.clicked.connect(self._SH_TraceMSRPButtonClicked)
        self.trace_xcap_button.clicked.connect(self._SH_TraceXCAPButtonClicked)
        self.trace_notifications_button.clicked.connect(self._SH_TraceNotificationsButtonClicked)
        self.trace_pjsip_button.clicked.connect(self._SH_TracePJSIPButtonClicked)
        self.pjsip_trace_level.valueChanged[int].connect(self._SH_PJSIPTraceLevelValueChanged)
        self.clear_log_files_button.clicked.connect(self._SH_ClearLogFilesButtonClicked)

        # SIP and RTP
        self.sip_transports_button_group.buttonClicked.connect(self._SH_SIPTransportsButtonClicked)
        self.udp_port.valueChanged[int].connect(self._SH_UDPPortValueChanged)
        self.tcp_port.valueChanged[int].connect(self._SH_TCPPortValueChanged)
        self.tls_port.valueChanged[int].connect(self._SH_TLSPortValueChanged)
        self.media_ports_start.valueChanged[int].connect(self._SH_MediaPortsStartValueChanged)
        self.media_ports.valueChanged[int].connect(self._SH_MediaPortsValueChanged)

        # Files and directories

        # TLS settings
        self.tls_ca_file_editor.locationCleared.connect(self._SH_TLSCAFileEditorLocationCleared)
        self.tls_ca_file_browse_button.clicked.connect(self._SH_TLSCAFileBrowseButtonClicked)
        self.tls_cert_file_editor.locationCleared.connect(self._SH_TLSCertFileEditorLocationCleared)
        self.tls_cert_file_browse_button.clicked.connect(self._SH_TLSCertFileBrowseButtonClicked)
        self.tls_verify_server_button.clicked.connect(self._SH_TLSVerifyServerButtonClicked)

        # Auto answer
        self.auto_answer_interval.valueChanged[int].connect(self._SH_AutoAnswerIntervalChanged)
        self.account_auto_answer.clicked.connect(self._SH_AccountAutoAnswerChanged)
        # Bonjour only: sessions to addresses outside the neighbourhood
        # on the Account tab, in the password row (Bonjour has no password: only one of them is shown)
        self.bonjour_outside_button = QCheckBox(translate('preferences_window', 'Allow calls to addresses outside the neighbourhood'), self.account_information_tab)
        self.bonjour_outside_button.setToolTip(translate('preferences_window', 'Sessions from Bonjour to addresses at SIP domains. When off, Blink asks which account to use for them'))
        self.account_information_tab_layout.addWidget(self.bonjour_outside_button, 3, 0, 1, 2)     # from the left edge, as Enabled
        self.bonjour_outside_button.hide()
        self.bonjour_outside_button.clicked.connect(self._SH_BonjourOutsideButtonClicked)

        # Interface
        self.history_name_and_uri_button.clicked.connect(self._SH_HistoryNameAndUriButtonClicked)
        self.mangle_contacts_button.clicked.connect(self._SH_MangleContactsButtonClicked)
        self.language_button.activated[int].connect(self._SH_LanguageButtonActivated)
        self.search_enter_action_button.activated[int].connect(self._SH_SearchEnterActionButtonActivated)

        # Setup initial state (show the accounts page right after start)
        self.accounts_action.trigger()
        self.account_tab_widget.setCurrentIndex(0)

    def setupUi(self):
        super(PreferencesWindow, self).setupUi(self)

        if not SHOW_DEVELOPER_SETTINGS:
            for widget in (self.screenshots_label, self.line_screenshots, self.mangle_contacts_button):
                widget.hide()

        # Accounts
        self.key_negotiation_button.clear()
        self.key_negotiation_button.addItem(translate('preferences_window', 'Opportunistic'), 'opportunistic')
        self.key_negotiation_button.addItem(translate('preferences_window', 'ZRTP'), 'zrtp')
        self.key_negotiation_button.addItem(translate('preferences_window', 'SDES optional'), 'sdes_optional')
        self.key_negotiation_button.addItem(translate('preferences_window', 'SDES mandatory'), 'sdes_mandatory')

        # Audio

        # Hide the tail_length slider as it is only useful for debugging -Dan
        self.tail_length_label.hide()
        self.tail_length_slider.hide()
        self.tail_length_value_label.hide()

        # Hide the controls for the features that are not yet implemented -Dan
        self.answering_machine_group_box.hide()
        self.sms_replication_button.hide()

        # Video
        size_policy = self.camera_preview.sizePolicy()
        size_policy.setHeightForWidth(True)
        self.camera_preview.setSizePolicy(size_policy)
        self.camera_preview.mirror = True
        from blink.webrtc.ptzcontrols import PtzOverlay
        self.camera_ptz = PtzOverlay(self.camera_preview)     # pan, tilt and zoom of a USB camera with them (V4L2)
        # Follow me (or F): Off, Calm, Normal or Fast, the one control (blink.webrtc.tracker.FollowMe), here and in the
        # video rooms and calls (their menus, our own tile's button). In the background blur's row: the blur and the spacer under it move down.
        from PyQt6.QtWidgets import QComboBox, QLabel
        from blink.webrtc.tracker import FOLLOW_CHOICES, FollowMe
        camera_box = self.camera_preview.parentWidget()
        self.follow_me_label = QLabel(translate('preferences_window', 'Follow me:'), camera_box)
        self.follow_me_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTrailing | Qt.AlignmentFlag.AlignVCenter)
        self.follow_me_button = QComboBox(camera_box)
        for choice, label in FOLLOW_CHOICES:
            self.follow_me_button.addItem(translate('preferences_window', label), choice)
        tip = translate('preferences_window', 'Your cameras with pan and tilt (PTZ) turn to keep you in the picture: off, or how quickly (F: on or off)')
        self.follow_me_label.setToolTip(tip)
        self.follow_me_button.setToolTip(tip)
        video_layout = camera_box.layout()
        row, column, rows, columns = video_layout.getItemPosition(video_layout.indexOf(self.video_background_blur_button))
        below = video_layout.itemAtPosition(row + 1, 0)
        if below is not None and below.spacerItem() is not None:
            video_layout.removeItem(below)
            video_layout.addItem(below, row + 2, 0, 1, 3)
        video_layout.removeWidget(self.video_background_blur_button)
        video_layout.addWidget(self.video_background_blur_button, row + 1, column, rows, columns)
        video_layout.addWidget(self.follow_me_label, row, 0)
        video_layout.addWidget(self.follow_me_button, row, 1)
        self._SH_FollowMeChanged()
        self.follow_me_button.activated.connect(self._SH_FollowMeButtonActivated)
        FollowMe.instance().changed.connect(self._SH_FollowMeChanged)
        self.follow_shortcut = QShortcut(QKeySequence(Qt.Key.Key_F), self)
        self.follow_shortcut.activated.connect(self._SH_FollowShortcutActivated)

        self.video_framerate_button.clear()
        for rate in (10, 15, 20, 24, 25, 30):
            self.video_framerate_button.addItem('%d fps' % rate, rate)

        self.video_codec_bitrate_button.clear()
        self.video_codec_bitrate_button.addItem(translate('preferences_window', 'automatic'), None)
        for bitrate in (0.8, 1.0, 2.0, 4.0):
            self.video_codec_bitrate_button.addItem('%g Mbps' % bitrate, bitrate)

        # H.264 is not configurable: baseline at the level of the resolution (Blink._pin_h264_settings)
        self.h264_profile_label.hide()
        self.h264_profile_button.hide()

        self.section_group = QActionGroup(self)
        self.section_group.setExclusive(True)
        for index, action in enumerate(action for action in self.toolbar.actions() if not action.isSeparator()):
            action.index = index
            self.section_group.addAction(action)
        self._apply_toolbar_icons()
        from blink.widgets.color import follow_theme
        follow_theme(self)
        # the VNC screen sharing settings are obsolete: a screen is now shared as a video call
        # (the page indexes above still count it, so the other sections keep their pages)
        self.screen_sharing_action.setVisible(False)

        for index in range(self.idd_prefix_button.count()):
            text = self.idd_prefix_button.itemText(index)
            self.idd_prefix_button.setItemData(index, None if text == "+" else text)
        for index in range(self.prefix_button.count()):
            text = self.prefix_button.itemText(index)
            self.prefix_button.setItemData(index, None if text == "None" else text)

        self.voicemail_uri_editor.setValidator(SIPAddressValidator(self))
        self.xcap_root_editor.setValidator(XCAPRootValidator(self))
        self.server_tools_url_editor.setValidator(WebURLValidator(self))
        self.conference_server_editor.setValidator(HostnameValidator(self))
        self.idd_prefix_button.setValidator(IDDPrefixValidator(self))
        self.prefix_button.setValidator(PrefixValidator(self))
        self.replace_leading_zero_editor.setValidator(DigitsValidator(self))

        # Languages
        self.search_enter_action_button.clear()
        self.search_enter_action_button.addItem(translate('preferences_window', 'Start call'), 'audio')
        self.search_enter_action_button.addItem(translate('preferences_window', 'Open message pane'), 'messages')

        self.language_button.clear()
        languages_path = Resources.get('i18n')
        self.language_button.addItem(translate('preferences_window', 'Automatic (Default)'), Language('default'))
        self.language_button.addItem('English', Language('en'))
        for language_file in os.listdir(languages_path):
            try:
                language = Language(language_file)
            except LanguageError:
                pass
            else:
                self.language_button.addItem(language.name, language)

        # Adding the button group in designer has issues on Ubuntu 10.04
        self.sip_transports_button_group = QButtonGroup(self)
        self.sip_transports_button_group.setObjectName("sip_transports_button_group")
        self.sip_transports_button_group.setExclusive(False)
        self.sip_transports_button_group.addButton(self.enable_udp_button)
        self.sip_transports_button_group.addButton(self.enable_tcp_button)
        self.sip_transports_button_group.addButton(self.enable_tls_button)

        self.enable_udp_button.name = 'udp'
        self.enable_tcp_button.name = 'tcp'
        self.enable_tls_button.name = 'tls'

        self.tcp_port.sibling = self.tls_port
        self.tls_port.sibling = self.tcp_port

        # Adjust some minimum label widths in order to better align settings in different group boxes, widgets or tabs

        # account server and network tab
        font_metrics = self.outbound_proxy_label.fontMetrics()  # we assume all labels have the same font
        labels = (self.outbound_proxy_label, self.auth_username_label, self.msrp_relay_label,
                  self.voicemail_uri_label, self.xcap_root_label, self.server_tools_url_label,
                  self.conference_server_label, self.msrp_transport_label)
        text_width = max(font_metrics.size(Qt.TextFlag.TextSingleLine, label.text()).width() for label in labels) + 15
        self.outbound_proxy_label.setMinimumWidth(text_width)
        self.msrp_transport_label.setMinimumWidth(text_width)
        # the outbound proxy's port and transport keep their place when hidden: the columns stay as they are
        for widget in (self.outbound_proxy_port_label, self.outbound_proxy_port, self.outbound_proxy_transport_label, self.outbound_proxy_transport_button,
                       self.msrp_relay_port_label, self.msrp_relay_port, self.msrp_relay_transport_label, self.msrp_relay_transport_button):
            policy = widget.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            widget.setSizePolicy(policy)

        # account advanced tab
        font_metrics = self.register_interval_label.fontMetrics()  # we assume all labels have the same font
        labels = (self.register_interval_label, self.publish_interval_label, self.subscribe_interval_label,
                  self.idd_prefix_label, self.prefix_label)
        text_width = max(font_metrics.size(Qt.TextFlag.TextSingleLine, label.text()).width() for label in labels) + 15
        self.register_interval_label.setMinimumWidth(text_width)
        self.idd_prefix_label.setMinimumWidth(text_width)
        self.tls_cert_file_label.setMinimumWidth(text_width)

        # audio settings
        font_metrics = self.answer_delay_label.fontMetrics()  # we assume all labels have the same font
        labels = (self.audio_input_device_label, self.audio_output_device_label, self.audio_alert_device_label, self.audio_sample_rate_label,
                  self.answer_delay_label, self.max_recording_label, self.unavailable_message_label)
        text_width = max(font_metrics.size(Qt.TextFlag.TextSingleLine, label.text()).width() for label in labels)
        self.audio_input_device_label.setMinimumWidth(text_width)
        self.answer_delay_label.setMinimumWidth(text_width)

        # Adjust the combo boxes for themes with too much padding (like the default theme on Ubuntu 10.04)
        combo_box = self.audio_input_device_button
        option = QStyleOptionComboBox()
        combo_box.initStyleOption(option)
        wide_padding = (combo_box.height() - combo_box.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, combo_box).height() >= 10)
        if False and wide_padding: # TODO: review later and decide if its worth or not -Dan
            self.audio_alert_device_button.setStyleSheet("""QComboBox { padding: 4px 4px 4px 4px; }""")
            self.audio_input_device_button.setStyleSheet("""QComboBox { padding: 4px 4px 4px 4px; }""")
            self.audio_output_device_button.setStyleSheet("""QComboBox { padding: 4px 4px 4px 4px; }""")
            self.audio_sample_rate_button.setStyleSheet("""QComboBox { padding: 4px 4px 4px 4px; }""")
            self.unavailable_message_button.setStyleSheet("""QComboBox { padding: 4px 4px 4px 4px; }""")


    def eventFilter(self, watched, event):
        if watched is self.camera_preview:
            event_type = event.type()
            if event_type == QEvent.Type.Show:
                self._show_camera_preview()
            elif event_type == QEvent.Type.Hide:
                self._show_camera_preview(False)
        return False

    def _SH_FollowMeChanged(self):
        from blink.webrtc.tracker import FollowMe
        follow_me = FollowMe.instance()
        from blink.webrtc.tracker import follow_choice
        index = self.follow_me_button.findData(follow_choice())
        if index >= 0 and index != self.follow_me_button.currentIndex():
            self.follow_me_button.setCurrentIndex(index)
        self.camera_ptz.update()

    def _SH_FollowMeButtonActivated(self, index):
        """Off, or on at a speed; on is kept even when the camera shown cannot turn (it follows once one can), with a beep."""
        from blink.webrtc.tracker import FollowMe, set_follow_choice
        choice = self.follow_me_button.itemData(index)
        if choice != 'off' and not FollowMe.instance().available:
            QApplication.beep()
        set_follow_choice(choice)

    def _SH_FollowShortcutActivated(self):
        from blink.webrtc.tracker import FollowMe
        if not self.camera_preview.isVisible():
            return
        if not FollowMe.instance().toggle():
            QApplication.beep()     # the camera cannot turn, or the person model is not there

    def _show_camera_preview(self, visible=True):
        """The camera in the Video page, blurred as the video rooms send it when the blur is on."""
        from blink.webrtc.background_blur import BlurredCamera, blur_enabled
        producer = SIPApplication.video_device.producer if visible else None
        blurred = producer is not None and blur_enabled() and not is_screen_device(SIPSimpleSettings().video.device)
        if blurred:
            self.camera_preview.producer = None
            if getattr(self, '_preview_blurred', False):
                BlurredCamera().refresh()       # the camera was switched
            else:
                BlurredCamera().add_listener(self, self.camera_preview.set_frame)
        else:
            if getattr(self, '_preview_blurred', False):
                BlurredCamera().remove_listener(self)
                self.camera_preview.clear_frame()
            self.camera_preview.producer = producer
        self._preview_blurred = blurred
        try:
            camera_name = SIPApplication.video_device.real_name if producer is not None and not is_screen_device(SIPSimpleSettings().video.device) else None
        except AttributeError:
            camera_name = None
        self.camera_ptz.attach(camera_name)
        from blink.webrtc.tracker import FollowMe
        if visible:
            FollowMe.instance().show(self, camera_name)
        else:
            FollowMe.instance().hide(self)

    def closeEvent(self, event):
        super(PreferencesWindow, self).closeEvent(event)
        self.add_account_dialog.close()

    @property
    def account_msrp_relay(self):
        host = self.msrp_relay_host_editor.text()
        port = self.msrp_relay_port.value()
        transport = self.msrp_relay_transport_button.currentText().lower()
        return MSRPRelayAddress(host, port, transport) if host else None

    @property
    def account_outbound_proxy(self):
        host = self.outbound_proxy_host_editor.text()
        port = self.outbound_proxy_port.value()
        transport = self.outbound_proxy_transport_button.currentText().lower()
        return SIPProxyAddress(host, port, transport) if host else None

    @property
    def selected_account(self):
        try:
            selected_index = self.account_list.selectionModel().selectedIndexes()[0]
        except IndexError:
            return None
        else:
            return selected_index.data(Qt.ItemDataRole.UserRole).account

    def _sync_defaults(self):
        settings = SIPSimpleSettings()
        account_manager = AccountManager()

        if settings.rtp.audio_codec_order is not SIPSimpleSettings.rtp.audio_codec_order.default or settings.rtp.audio_codec_list is not SIPSimpleSettings.rtp.audio_codec_list.default:
            # user has a non-default codec order, we need to sync with the new settings
            added_codecs = set(SIPSimpleSettings.rtp.audio_codec_order.default).difference(settings.rtp.audio_codec_order)
            removed_codecs = set(settings.rtp.audio_codec_order).difference(SIPSimpleSettings.rtp.audio_codec_order.default)
            removed_codecs.update(set(settings.rtp.audio_codec_list).difference(SIPSimpleSettings.rtp.audio_codec_list.default))

            if added_codecs:
                settings.rtp.audio_codec_order = DefaultValue  # reset codec order
                settings.rtp.audio_codec_list  = DefaultValue  # reset codec list
                settings.save()
            elif removed_codecs:
                codec_order = [codec for codec in settings.rtp.audio_codec_order if codec not in removed_codecs]
                codec_list  = [codec for codec in settings.rtp.audio_codec_list if codec not in removed_codecs]
                if codec_order == SIPSimpleSettings.rtp.audio_codec_order.default:
                    codec_order = DefaultValue
                if codec_list == SIPSimpleSettings.rtp.audio_codec_list.default:
                    codec_list = DefaultValue
                settings.rtp.audio_codec_order = codec_order
                settings.rtp.audio_codec_list  = codec_list
                settings.save()

        for account in (account for account in account_manager.iter_accounts() if account.rtp.audio_codec_order is not None):
            # user has a non-default codec order, we need to sync with the new settings
            added_codecs = set(SIPSimpleSettings.rtp.audio_codec_order.default).difference(account.rtp.audio_codec_order)
            removed_codecs = set(account.rtp.audio_codec_order).difference(SIPSimpleSettings.rtp.audio_codec_order.default)
            if added_codecs:
                account.rtp.audio_codec_order = DefaultValue  # reset codec order
                account.rtp.audio_codec_list  = DefaultValue  # reset codec list
                account.save()
            elif removed_codecs:
                codec_order = [codec for codec in account.rtp.audio_codec_order if codec not in removed_codecs]
                codec_list  = [codec for codec in account.rtp.audio_codec_list if codec not in removed_codecs]
                if codec_order == SIPSimpleSettings.rtp.audio_codec_order.default and codec_list == SIPSimpleSettings.rtp.audio_codec_list.default:
                    codec_order = DefaultValue
                    codec_list  = DefaultValue
                account.rtp.audio_codec_order = codec_order
                account.rtp.audio_codec_list  = codec_list
                account.save()

        if settings.rtp.video_codec_order is not SIPSimpleSettings.rtp.video_codec_order.default or settings.rtp.video_codec_list is not SIPSimpleSettings.rtp.video_codec_list.default:
            # user has a non-default codec order, we need to sync with the new settings
            added_codecs = set(SIPSimpleSettings.rtp.video_codec_order.default).difference(settings.rtp.video_codec_order)
            removed_codecs = set(settings.rtp.video_codec_order).difference(SIPSimpleSettings.rtp.video_codec_order.default)
            if added_codecs:
                settings.rtp.video_codec_order = DefaultValue  # reset codec order
                settings.rtp.video_codec_list  = DefaultValue  # reset codec list
                settings.save()
            elif removed_codecs:
                codec_order = [codec for codec in settings.rtp.video_codec_order if codec not in removed_codecs]
                codec_list  = [codec for codec in settings.rtp.video_codec_list if codec not in removed_codecs]
                if codec_order == SIPSimpleSettings.rtp.video_codec_order.default:
                    codec_order = DefaultValue
                if codec_list == SIPSimpleSettings.rtp.video_codec_list.default:
                    codec_list = DefaultValue
                settings.rtp.video_codec_order = codec_order
                settings.rtp.video_codec_list  = codec_list
                settings.save()

        for account in (account for account in account_manager.iter_accounts() if account.rtp.video_codec_order is not None):
            # user has a non-default codec order, we need to sync with the new settings
            added_codecs = set(SIPSimpleSettings.rtp.video_codec_order.default).difference(account.rtp.video_codec_order)
            removed_codecs = set(account.rtp.video_codec_order).difference(SIPSimpleSettings.rtp.video_codec_order.default)
            if added_codecs:
                account.rtp.video_codec_order = DefaultValue  # reset codec order
                account.rtp.video_codec_list  = DefaultValue  # reset codec list
                account.save()
            elif removed_codecs:
                codec_order = [codec for codec in account.rtp.video_codec_order if codec not in removed_codecs]
                codec_list  = [codec for codec in account.rtp.video_codec_list if codec not in removed_codecs]
                if codec_order == SIPSimpleSettings.rtp.video_codec_order.default and codec_list == SIPSimpleSettings.rtp.video_codec_list.default:
                    codec_order = DefaultValue
                    codec_list  = DefaultValue
                account.rtp.video_codec_order = codec_order
                account.rtp.video_codec_list  = codec_list
                account.save()

    def load_audio_devices(self):
        settings = SIPSimpleSettings()

        class Separator: pass

        self.audio_input_device_button.clear()
        self.audio_input_device_button.addItem(translate('preferences_window', 'System Default'), 'system_default')
        self.audio_input_device_button.insertSeparator(1)
        self.audio_input_device_button.setItemData(1, Separator)  # prevent the separator from being selected (must have different itemData than the None device)
        # AG CuteMusic's devices left out (its mixer chosen in the Devices menu's combined section; kept when chosen)
        for device in cutemusic.separate(SIPApplication.engine.input_devices, keep=settings.audio.input_device):
            self.audio_input_device_button.addItem(device, device)
        self.audio_input_device_button.addItem(translate('preferences_window', 'None'), None)
        self.audio_input_device_button.setCurrentIndex(self.audio_input_device_button.findData(settings.audio.input_device))

        self.audio_output_device_button.clear()
        self.audio_output_device_button.addItem(translate('preferences_window', 'System Default'), 'system_default')
        self.audio_output_device_button.insertSeparator(1)
        self.audio_output_device_button.setItemData(1, Separator)  # prevent the separator from being selected (must have different itemData than the None device)
        for device in cutemusic.separate(SIPApplication.engine.output_devices, keep=settings.audio.output_device):
            self.audio_output_device_button.addItem(device, device)
        self.audio_output_device_button.addItem(translate('preferences_window', 'None'), None)
        self.audio_output_device_button.setCurrentIndex(self.audio_output_device_button.findData(settings.audio.output_device))

        self.audio_alert_device_button.clear()
        self.audio_alert_device_button.addItem(translate('preferences_window', 'System Default'), 'system_default')
        self.audio_alert_device_button.insertSeparator(1)
        self.audio_alert_device_button.setItemData(1, Separator)  # prevent the separator from being selected (must have different itemData than the None device)
        for device in cutemusic.separate(SIPApplication.engine.output_devices):      # alerts never on AG CuteMusic's
            self.audio_alert_device_button.addItem(device, device)
        self.audio_alert_device_button.addItem(translate('preferences_window', 'None'), None)
        self.audio_alert_device_button.setCurrentIndex(self.audio_alert_device_button.findData(settings.audio.alert_device))

    def load_video_devices(self):
        settings = SIPSimpleSettings()

        class Separator: pass

        self.video_camera_button.clear()
        self.video_camera_button.addItem(translate('preferences_window', 'System Default'), 'system_default')
        self.video_camera_button.insertSeparator(1)
        self.video_camera_button.setItemData(1, Separator)  # prevent the separator from being selected (must have different itemData than the None device)
        devices = SIPApplication.engine.video_devices
        cameras = usable_cameras(devices)
        screens = sorted((device for device in devices if is_screen_device(device)), key=screen_index)
        for device in cameras:
            self.video_camera_button.addItem(device, device)
        self.video_camera_button.addItem(translate('preferences_window', 'None'), None)
        if screens:
            # every screen the SDK has a device for (one per monitor; where the desktop is
            # asked which monitor, as on Wayland, there is one and the desktop's picker shows)
            self.video_camera_button.insertSeparator(self.video_camera_button.count())
            self.video_camera_button.setItemData(self.video_camera_button.count() - 1, Separator)
            for device in screens:
                self.video_camera_button.addItem(device, device)
        self.video_camera_button.setCurrentIndex(self.video_camera_button.findData(settings.video.device))
        self.load_video_resolutions()

    def load_video_resolutions(self, adjust=False):
        """The resolutions the selected camera delivers. When the user picked the
        camera (adjust) and it does not deliver the resolution set, the largest it
        delivers below it is set instead."""
        settings = SIPSimpleSettings()
        current = str(settings.video.resolution)
        no_camera = settings.video.device is None
        self.video_framerate_button.setEnabled(not no_camera)
        if no_camera:
            # no camera, nothing to choose: the resolution set stays for when one is chosen
            self.video_resolution_button.clear()
            self.video_resolution_button.setEnabled(False)
            return
        support = resolution_support(settings.video.device)
        known = all(fps is not None for size, label, bitrate, fps in support)
        offered = [entry for entry in support if entry[3] != 0] if known else support
        self.video_resolution_button.clear()
        for size, label, bitrate, fps in offered:
            if fps:
                text = translate('preferences_window', '%s (%s, up to %d fps)') % (label, size, round(fps))
            else:
                text = '%s (%s)' % (label, size)
            self.video_resolution_button.addItem(text, str(size))
        self.video_resolution_button.setEnabled(bool(offered))
        if not offered:
            return
        index = self.video_resolution_button.findData(current)
        if index == -1 and adjust and known and not is_screen_device(settings.video.device):
            area = settings.video.resolution.width * settings.video.resolution.height
            below = [entry for entry in offered if entry[0].width * entry[0].height <= area]
            size = (below[-1] if below else offered[0])[0]      # CAMERA_RESOLUTIONS goes small to large
            index = self.video_resolution_button.findData(str(size))
            self._set_video_resolution(str(size))
        self.video_resolution_button.setCurrentIndex(index)

    def load_settings(self):
        """Load settings from configuration into the UI controls"""
        settings = SIPSimpleSettings()
        blink_settings = BlinkSettings()

        # Audio devices
        self.load_audio_devices()
        self.enable_echo_cancelling_button.setChecked(settings.audio.echo_canceller.enabled)
        # stereo calls need an SDK with stereo audio (python3-sipsimple 5.7: audio.stereo, AudioStream(stereo=...))
        stereo_sdk = hasattr(settings.audio, 'stereo')
        self.enable_stereo_button.setVisible(stereo_sdk)
        self.stereo_note_label.setVisible(stereo_sdk)
        self.enable_stereo_button.setChecked(settings.audio.enable_stereo and stereo_sdk)
        with blocked_qt_signals(self.tail_length_slider):
            self.tail_length_slider.setValue(settings.audio.echo_canceller.tail_length)
        self.audio_sample_rate_button.clear()
        for rate in SIPSimpleSettings.audio.sample_rate.type.valid_values:
            self.audio_sample_rate_button.addItem(str(rate), rate)
        self.audio_sample_rate_button.setCurrentIndex(self.audio_sample_rate_button.findText(str(settings.audio.sample_rate)))

        # Audio codecs
        with blocked_qt_signals(self.audio_codecs_list):
            self.audio_codecs_list.clear()
            for codec in settings.rtp.audio_codec_order:
                codec_list_item(codec, self.audio_codecs_list, codec in settings.rtp.audio_codec_list, 'audio')

        # Answering Machine settings
        self.enable_answering_machine_button.setChecked(settings.answering_machine.enabled)
        with blocked_qt_signals(self.answer_delay):
            self.answer_delay.setValue(settings.answering_machine.answer_delay)
        with blocked_qt_signals(self.max_recording):
            self.max_recording.setValue(settings.answering_machine.max_recording)
        # TODO: load unavailable message -Dan

        # Video devices
        self.load_video_devices()

        self.video_framerate_button.setCurrentIndex(self.video_framerate_button.findData(settings.video.framerate))
        from blink.webrtc.background_blur import blur_available
        self.video_background_blur_button.setEnabled(blur_available())
        self.video_background_blur_button.setChecked(blur_available() and settings.video.background_blur)
        if not blur_available():
            self.video_background_blur_button.setToolTip(translate('preferences_window', 'Needs python3-numpy'))

        # Video codecs
        with blocked_qt_signals(self.video_codecs_list):
            self.video_codecs_list.clear()
            for codec in settings.rtp.video_codec_order:
                codec_list_item(codec, self.video_codecs_list, codec in settings.rtp.video_codec_list, 'video')

        self.video_codec_bitrate_button.setCurrentIndex(self.video_codec_bitrate_button.findData(settings.video.max_bitrate))

        # Chat
        self.auto_accept_chat_button.setChecked(settings.chat.auto_accept)
        self.chat_message_alert_button.setChecked(settings.sounds.play_message_alerts)
        self.message_read_sound_button.setChecked(settings.sounds.play_message_read_sound)
        self.sms_replication_button.setChecked(settings.chat.sms_replication)


        # Screen sharing settings
        self.screen_sharing_scale_button.setChecked(blink_settings.screen_sharing.scale)
        self.screen_sharing_fullscreen_button.setChecked(blink_settings.screen_sharing.open_fullscreen)
        self.screen_sharing_viewonly_button.setChecked(blink_settings.screen_sharing.open_viewonly)

        # File logging settings
        self.trace_sip_button.setChecked(settings.logs.trace_sip)
        self.trace_messaging_button.setChecked(settings.logs.trace_messaging)
        self.trace_msrp_button.setChecked(settings.logs.trace_msrp)
        self.trace_xcap_button.setChecked(settings.logs.trace_xcap)
        self.trace_notifications_button.setChecked(settings.logs.trace_notifications)
        self.trace_pjsip_button.setChecked(settings.logs.trace_pjsip)
        with blocked_qt_signals(self.pjsip_trace_level):
            self.pjsip_trace_level.setValue(limit(settings.logs.pjsip_level, min=0, max=5))

        # Advanced settings
        for button in self.sip_transports_button_group.buttons():
            button.setChecked(button.name in settings.sip.transport_list)

        if settings.sip.tcp_port and settings.sip.tcp_port == settings.sip.tls_port:
            log.warning("the SIP TLS and TCP ports cannot be the same")
            settings.sip.tls_port = settings.sip.tcp_port + 1 if settings.sip.tcp_port < 65535 else 65534
            settings.save()

        with blocked_qt_signals(self.udp_port):
            self.udp_port.setValue(settings.sip.udp_port)
        with blocked_qt_signals(self.tcp_port):
            self.tcp_port.setValue(settings.sip.tcp_port)
        with blocked_qt_signals(self.tls_port):
            self.tls_port.setValue(settings.sip.tls_port)
        with blocked_qt_signals(self.media_ports_start):
            self.media_ports_start.setValue(settings.rtp.port_range.start)
        with blocked_qt_signals(self.media_ports):
            self.media_ports.setValue(settings.rtp.port_range.end - settings.rtp.port_range.start)
        with blocked_qt_signals(self.auto_answer_interval):
            self.auto_answer_interval.setValue(settings.sip.auto_answer_interval)

        self.tls_ca_file_editor.setText(settings.tls.ca_list or '')
        self.tls_cert_file_editor.setText(settings.tls.certificate or '')
        self.tls_verify_server_button.setChecked(settings.tls.verify_server)

        self.history_name_and_uri_button.setChecked(blink_settings.interface.show_history_name_and_uri)
        self.mangle_contacts_button.setChecked(blink_settings.interface.mangle_contacts)
        search_enter_index = self.search_enter_action_button.findData(blink_settings.interface.search_enter_action)
        self.search_enter_action_button.setCurrentIndex(search_enter_index if search_enter_index != -1 else self.search_enter_action_button.findData('audio'))

        language_index = self.language_button.findText(Language.mapping[blink_settings.interface.language])
        if language_index == -1:
            language_index = 0
            blink_settings.interface.language = self.language_button.itemData(language_index).language_code
            blink_settings.save()
        self.language_button.setCurrentIndex(language_index)

    def _show_mangled(self, editor, value, kind, account):
        """Put an account's value in its editor, invented while contacts are mangled (blink.contact_mangler)
        so the panel can be photographed. What was shown is remembered with the real value: an editor
        left as it was shown gives the real value back (_edited_text), so the invention is never saved."""
        from blink.contact_mangler import mangled_name, mangled_text, mangled_username, mangling_enabled
        value = value or ''
        shown = value
        if value and mangling_enabled():
            if kind == 'name':
                shown = mangled_name(value, uri=str(account.id))
            elif kind == 'username':
                shown = mangled_username(value)
            else:
                shown = mangled_text(value)
        shown = str(shown)
        self.__dict__.setdefault('_mangled_fields', {})[editor] = (shown, value)
        editor.setText(shown)

    def _edited_text(self, editor):
        """The editor's text, or the real value when the editor still holds the invented one."""
        text = editor.text()
        shown, real = self.__dict__.get('_mangled_fields', {}).get(editor, (None, None))
        return real if shown is not None and text == shown else text

    def load_account_settings(self, account):
        """Load the account settings from configuration into the UI controls"""
        settings = SIPSimpleSettings()
        bonjour_account = BonjourAccount()

        # Account information tab
        self.account_enabled_button.setChecked(account.enabled)
        self.account_enabled_button.setEnabled(True if account is not bonjour_account else BonjourAccount.mdns_available)

        self.account_enabled_presence_button.setEnabled(account is not bonjour_account)
        self.account_enabled_presence_button.setChecked(account.presence.enabled if account is not bonjour_account else False)

        self.account_enabled_mwi_button.setEnabled(account is not bonjour_account)
        self.account_enabled_mwi_button.setChecked(account.message_summary.enabled if account is not bonjour_account else False)

        self._show_mangled(self.display_name_editor, account.display_name, 'name', account)
        self.account_label_editor.setText(account.label or '' if account is not bonjour_account else '')
        for widget in (self.account_label_line, self.account_label_label, self.account_label_editor, self.account_label_note):
            widget.setVisible(account is not bonjour_account)

        if account is not bonjour_account:
            self.password_editor.setText(account.auth.password)
            selected_index = self.account_list.selectionModel().selectedIndexes()[0]
            selected_account_info = self.account_list.model().data(selected_index, Qt.ItemDataRole.UserRole)
            if not account.enabled:
                selected_account_info.registration_state = None
                selected_account_info.registrar = None

            self._show_registration(selected_account_info)
        else:
            self.account_registration_label.setText('')
            self.registrar_value_label.setText('')

        # Media tab
        with blocked_qt_signals(self.account_audio_codecs_list):
            self.account_audio_codecs_list.clear()
            audio_codec_order = account.rtp.audio_codec_order or settings.rtp.audio_codec_order
            audio_codec_list = account.rtp.audio_codec_list or settings.rtp.audio_codec_list
            for codec in audio_codec_order:
                codec_list_item(codec, self.account_audio_codecs_list, codec in audio_codec_list, 'audio')

        with blocked_qt_signals(self.account_video_codecs_list):
            self.account_video_codecs_list.clear()
            video_codec_order = account.rtp.video_codec_order or settings.rtp.video_codec_order
            video_codec_list = account.rtp.video_codec_list or settings.rtp.video_codec_list
            for codec in video_codec_order:
                codec_list_item(codec, self.account_video_codecs_list, codec in video_codec_list, 'video')

        self.reset_account_audio_codecs_button.setEnabled(account.rtp.audio_codec_order is not None)
        self.reset_account_video_codecs_button.setEnabled(account.rtp.video_codec_order is not None)

        self.inband_dtmf_button.setChecked(account.rtp.inband_dtmf)
        self.rtp_encryption_button.setChecked(account.rtp.encryption.enabled)
        self.key_negotiation_button.setEnabled(account.rtp.encryption.enabled)
        self.key_negotiation_button.setCurrentIndex(self.key_negotiation_button.findData(account.rtp.encryption.key_negotiation))

        self.account_auto_answer.setChecked(account.sip.auto_answer)
        self.bonjour_outside_button.setVisible(account is bonjour_account)
        if account is bonjour_account:
            self.bonjour_outside_button.setChecked(account.sip.outside_neighbourhood)

        # SMS settings tab, also relevant for bonjour
        self.message_cpim_enabled_button.setChecked(account.sms.use_cpim)
        self.message_iscomposing_enabled_button.setChecked(account.sms.enable_iscomposing)
        self.message_imdn_enabled_button.setEnabled(account.sms.use_cpim)
        self.message_imdn_enabled_button.setChecked(account.sms.enable_imdn)
        self.message_pgp_enabled_button.setChecked(account.sms.enable_pgp)

        if account is not bonjour_account:
            self.account_auto_answer.setText(translate('preferences_window', 'Auto answer from allowed contacts'))
            # Server settings tab
            self.always_use_my_proxy_button.setChecked(account.sip.always_use_my_proxy)
            outbound_proxy = account.sip.outbound_proxy or UnspecifiedOutboundProxy
            self.outbound_proxy_host_editor.setText(outbound_proxy.host)
            self._update_outbound_proxy_fields()
            if account.nat_traversal.stun_server_list:
                stun_server_list = ", ".join('%s:%s' % (s.host, s.port) for s in account.nat_traversal.stun_server_list)
            else:
                stun_server_list = ""
            self.stun_server_list_editor.setText(stun_server_list)

            with blocked_qt_signals(self.outbound_proxy_port):
                self.outbound_proxy_port.setValue(outbound_proxy.port)
            self.outbound_proxy_transport_button.setCurrentIndex(self.outbound_proxy_transport_button.findText(outbound_proxy.transport.upper()))
            self._show_mangled(self.auth_username_editor, account.auth.username, 'username', account)

            self.always_use_my_msrp_relay_button.setChecked(account.nat_traversal.use_msrp_relay_for_outbound)
            msrp_relay = account.nat_traversal.msrp_relay or UnspecifiedMSRPRelay
            self.msrp_relay_host_editor.setText(msrp_relay.host)
            self._update_msrp_relay_fields()
            with blocked_qt_signals(self.msrp_relay_port):
                self.msrp_relay_port.setValue(msrp_relay.port)
            self.msrp_relay_transport_button.setCurrentIndex(self.msrp_relay_transport_button.findText(msrp_relay.transport.upper()))

            self.enable_xcap_button.setChecked(account.xcap.enabled)
            self._show_mangled(self.voicemail_uri_editor, account.message_summary.voicemail_uri, 'text', account)
            self.xcap_root_editor.setEnabled(account.xcap.enabled)
            self.xcap_root_editor.setText(account.xcap.xcap_root or '')
            self._show_discovered_xcap_root(account)
            self._show_discovered_voicemail_uri(account)
            self.server_tools_url_editor.setText(account.server.settings_url or '')
            self.conference_server_editor.setText(account.server.conference_server or '')

            # Network tab
            self.use_ice_button.setChecked(account.nat_traversal.use_ice)
            self.msrp_transport_button.setCurrentIndex(self.msrp_transport_button.findText(account.msrp.transport.upper()))

            # Advanced tab
            self.account_tls_name_editor.setText(account.sip.tls_name or account.id.domain)

            with blocked_qt_signals(self.register_interval):
                self.register_interval.setValue(account.sip.register_interval)
            with blocked_qt_signals(self.publish_interval):
                self.publish_interval.setValue(account.sip.publish_interval)
            with blocked_qt_signals(self.subscribe_interval):
                self.subscribe_interval.setValue(account.sip.subscribe_interval)
            self.reregister_button.setEnabled(account.enabled)

            item_text = account.pstn.idd_prefix or '+'
            index = self.idd_prefix_button.findText(item_text)
            if index == -1:
                self.idd_prefix_button.addItem(item_text)
            self.idd_prefix_button.setCurrentIndex(self.idd_prefix_button.findText(item_text))

            item_text = account.pstn.prefix or translate('preferences_window', 'None')
            index = self.prefix_button.findText(item_text)
            if index == -1:
                self.prefix_button.addItem(item_text)
            self.prefix_button.setCurrentIndex(self.prefix_button.findText(item_text))
            with blocked_qt_signals(self.replace_leading_zero_editor):
                self.replace_leading_zero_editor.setText(account.pstn.replace_leading_zero or '')
            self._update_pstn_example_label()

            # Servers tab, Messaging section: history and replication only where the domain runs SylkServer
            self._show_history_section(account)
            self._show_mangled(self.history_url_editor, account.sms.history_synchronization_url, 'text', account)
            self._show_journal_cursor(account)
        else:
            self.account_auto_answer.setText(translate('preferences_window', 'Auto answer from all neighbours'))

            self._show_history_section(account)

    def _show_history_section(self, account):
        """The Servers tab's Messaging section (history synchronization and replication): SylkServer's,
        shown only when the account's domain runs it (SylkServerDiscovery)."""
        from blink.sylk_discovery import has_sylkserver
        visible = has_sylkserver(account)
        for widget in (self.history_url_editor, self.history_url_label, self.last_id_editor, self.last_id_label, self.last_id_timestamp_label,
                       self.history_label, self.history_line):
            widget.setVisible(visible)
        if account is not None and account is not BonjourAccount():
            self._show_xcap_diff(account)
        self._show_conference_server(account)      # also unlocks it for Bonjour / no account
        # with SylkServer messages are always encrypted with OpenPGP and sent in a CPIM envelope,
        # which SylkServer requires (SylkServerDiscovery turns both on)
        self.message_pgp_enabled_button.setVisible(not visible)
        self.message_cpim_enabled_button.setEnabled(not visible)
        self.message_cpim_enabled_button.setToolTip(translate('preferences_window', 'Required by SylkServer') if visible else '')
        if visible:
            self.message_cpim_enabled_button.setChecked(True)
            self.message_imdn_enabled_button.setEnabled(True)

    def _show_conference_server(self, account):
        """Conference server: read only when the domain publishes one (conference.sipBridge, which
        SylkServerDiscovery writes into the account). As Blink for macOS."""
        from blink.sylk_discovery import conference_server
        server = conference_server(account)
        self.conference_server_editor.setReadOnly(bool(server))
        self.conference_server_editor.setToolTip(translate('preferences_window', 'Set by SylkServer') if server else '')
        if server:
            self.conference_server_editor.setText(server)

    def _show_journal_cursor(self, account):
        """The journal cursor and, below it, the journal timestamp of the entry it points at."""
        self.last_id_editor.setText(account.sms.history_synchronization_id or '')
        timestamp = account.sms.history_synchronization_id_timestamp
        if account.sms.history_synchronization_id and timestamp:
            try:
                when = ISOTimestamp(timestamp).replace(tzinfo=timezone.utc).astimezone(tzlocal())
            except (TypeError, ValueError):
                text = timestamp
            else:
                text = when.strftime('%Y-%m-%d %H:%M:%S %Z')
        elif account.sms.history_synchronization_id:
            text = translate('preferences_window', 'Timestamp not known')
            self._look_up_journal_cursor(account)
        else:
            text = ''
        self.last_id_timestamp_label.setText(text)

    def _look_up_journal_cursor(self, account):
        """A cursor without its timestamp (restored from journal/<account>/cursor, entered by hand, or
        from before the timestamp was kept): the message it points at, if history holds it, has it."""
        from blink.history import MessageHistory
        cursor = account.sms.history_synchronization_id

        def found(timestamp):
            if timestamp is None or account.sms.history_synchronization_id != cursor or account.sms.history_synchronization_id_timestamp:
                return
            account.sms.history_synchronization_id_timestamp = timestamp.isoformat()
            account.save()      # CFGSettingsObjectDidChange shows it
        MessageHistory().message_timestamp(cursor, found)

    def _NH_SylkServerConfigurationDidChange(self, notification):
        account = self.selected_account
        if account is not None and account is not BonjourAccount() and account.id.domain == notification.data.domain:
            self._show_history_section(account)

    def show(self):
        selection_model = self.account_list.selectionModel()
        if not selection_model.selectedIndexes():
            model = self.account_list.model()
            account_manager = AccountManager()
            default_account = account_manager.default_account
            try:
                index = next(index for index, account in enumerate(model.accounts) if account is default_account)
            except StopIteration:
                index = 0
            selection_model.select(model.index(index), selection_model.SelectionFlag.ClearAndSelect)
        self._update_logs_size_label()
        super(PreferencesWindow, self).show()
        self.raise_()
        self.activateWindow()

    def show_for_accounts(self):
        self.accounts_action.trigger()
        self.show()

    def show_add_account_dialog(self):
        self.add_account_dialog.open_for_add()

    def show_create_account_dialog(self):
        self.add_account_dialog.open_for_create()

    @staticmethod
    def _normalize_binary_size(size):
        """Return a human friendly string representation of size as a power of 2"""
        infinite = float('infinity')
        boundaries = [(             1024, '%d bytes',               1),
                      (          10*1024, '%.2f KB',           1024.0),  (     1024*1024, '%.1f KB',           1024.0),
                      (     10*1024*1024, '%.2f MB',      1024*1024.0),  (1024*1024*1024, '%.1f MB',      1024*1024.0),
                      (10*1024*1024*1024, '%.2f GB', 1024*1024*1024.0),  (      infinite, '%.1f GB', 1024*1024*1024.0)]
        for boundary, format, divisor in boundaries:
            if size < boundary:
                return format % (size/divisor,)
        else:
            return "%d bytes" % size

    def _update_logs_size_label(self):
        logs_size = 0
        for path, dirs, files in os.walk(os.path.join(ApplicationData.directory, 'logs')):
            for name in dirs:
                try:
                    logs_size += os.stat(os.path.join(path, name)).st_size
                except (OSError, IOError):
                    pass
            for name in files:
                try:
                    logs_size += os.stat(os.path.join(path, name)).st_size
                except (OSError, IOError):
                    pass
        self.log_files_size_label.setText(translate('preferences_window', "There are currently %s of log files") % self._normalize_binary_size(logs_size))

    def _update_pstn_example_label(self):
        prefix = self.prefix_button.currentText()
        prefix = '' if prefix == 'None' else prefix
        idd_prefix = self.idd_prefix_button.currentText()
        self.pstn_example_transformed_label.setText("%s%s442079460000" % (prefix, idd_prefix))
        national = self.pstn_national_example_original_label.text()
        replace_leading_zero = self.replace_leading_zero_editor.text().strip() or None
        self.pstn_national_example_transformed_label.setText(prefix + pstn_apply_leading_zero_rule(national, replace_leading_zero, None if idd_prefix == '+' else idd_prefix))

    # Signal handlers
    #
    def _SH_ToolbarActionTriggered(self, action):
        if action == self.logging_action:
            self._update_logs_size_label()
        self.pages.setCurrentIndex(action.index)

    def _show_registration(self, account_info):
        """The registration of the selected account: one line on the Account tab, and as
        Registered at: <registrar> at the end of the SIP section of the Servers tab."""
        state, registrar = account_info.registration_state, account_info.registrar
        if state == 'succeeded' and registrar is not None:
            self.account_registration_label.setText(translate('preferences_window', 'Registered at %s') % registrar)
            self.registrar_value_label.setText(str(registrar))
        elif state:
            text = translate('preferences_window', 'Registration %s') % state.title()
            self.account_registration_label.setText(text)
            self.registrar_value_label.setText(text)
        else:
            text = translate('preferences_window', 'Not Registered')
            self.account_registration_label.setText(text)
            self.registrar_value_label.setText(text)

    def _NH_SIPRegistrationInfoDidChange(self, notification):
        self.refresh_account_registration_widgets(notification.sender)

    def refresh_account_registration_widgets(self, account):
        try:
            selected_index = self.account_list.selectionModel().selectedIndexes()[0]
        except IndexError:
            return

        selected_account = selected_index.data(Qt.ItemDataRole.UserRole).account
        if account.id != selected_account.id:
            return

        self.load_account_settings(selected_account)

    def _SH_AccountListSelectionChanged(self, selected, deselected):
        try:
            selected_index = self.account_list.selectionModel().selectedIndexes()[0]
        except IndexError:
            self.delete_account_button.setEnabled(False)
            self.account_tab_widget.setEnabled(False)
        else:
            selected_account = selected_index.data(Qt.ItemDataRole.UserRole).account
            self.delete_account_button.setEnabled(selected_account is not BonjourAccount())
            tab_widget = self.account_tab_widget
            tab_widget.setEnabled(True)
            if selected_account is BonjourAccount():
                tab_widget.removeTab(tab_widget.indexOf(self.server_settings_tab))
                tab_widget.removeTab(tab_widget.indexOf(self.network_tab))
                tab_widget.removeTab(tab_widget.indexOf(self.advanced_tab))
                self.password_label.hide()
                self.password_editor.hide()
            else:
                if tab_widget.indexOf(self.server_settings_tab) == -1:
                    tab_widget.insertTab(1, self.server_settings_tab, translate('preferences_window', "Servers"))     # after Account
                if tab_widget.indexOf(self.network_tab) == -1:
                    tab_widget.addTab(self.network_tab, translate('preferences_window', "NAT Traversal"))
                if tab_widget.indexOf(self.advanced_tab) == -1:
                    tab_widget.addTab(self.advanced_tab, translate('preferences_window', "Advanced"))
                self.password_label.show()
                self.password_editor.show()
                self.voicemail_uri_editor.inactiveText = translate('preferences_window', "Discovered by subscribing to %s") % selected_account.id
                self.xcap_root_editor.inactiveText = translate('preferences_window', "Discovered from the DNS TXT record for xcap.%s") % selected_account.id.domain
            self.load_account_settings(selected_account)

    def _SH_AccountListDataChanged(self, topLeft, bottomRight):
        try:
            selected_index = self.account_list.selectionModel().selectedIndexes()[0]
        except IndexError:
            pass
        else:
            account_info = self.account_list.model().data(topLeft, Qt.ItemDataRole.UserRole)
            selected_account_info = self.account_list.model().data(selected_index, Qt.ItemDataRole.UserRole)
            if selected_account_info is account_info and account_info.account is not BonjourAccount():
                self._show_registration(account_info)

    def _SH_DeleteAccountButtonClicked(self):
        model = self.account_list.model()

        selected_index = self.account_list.selectionModel().selectedIndexes()[0]
        selected_account = selected_index.data(Qt.ItemDataRole.UserRole).account

        title, message = translate('preferences_window', "Remove Account"), translate('preferences_window', "Permanently remove account %s?") % selected_account.id
        if QMessageBox.question(self, title, message, QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Cancel:
            return

        account_manager = AccountManager()
        if account_manager.default_account is selected_account:
            active_accounts = [account_info.account for account_info in model.accounts if account_info.account.enabled]
            position = active_accounts.index(selected_account)
            if position < len(active_accounts) - 1:
                account_manager.default_account = active_accounts[position + 1]
            elif position > 0:
                account_manager.default_account = active_accounts[position - 1]
            else:
                account_manager.default_account = None

        selected_account.delete()

    # Account information
    def _SH_AccountEnabledButtonClicked(self, checked):
        account = self.selected_account
        account.enabled = checked
        account.save()

    def _SH_AccountEnabledPresenceButtonClicked(self, checked):
        account = self.selected_account
        account.presence.enabled = checked
        account.save()

    def _SH_AccountEnabledMWIButtonClicked(self, checked):
        account = self.selected_account
        account.message_summary.enabled = checked
        account.save()
        self._show_discovered_voicemail_uri(account)

    def _SH_DisplayNameEditorEditingFinished(self):
        account = self.selected_account
        display_name = self._edited_text(self.display_name_editor) or None
        if account.display_name != display_name:
            account.display_name = display_name
            account.save()

    def _SH_AccountLabelEditorEditingFinished(self):
        account = self.selected_account
        if account is None or account is BonjourAccount():
            return
        label = self.account_label_editor.text().strip() or None
        if account.label != label:
            account.label = label
            account.save()

    def _SH_PasswordEditorEditingFinished(self):
        account = self.selected_account
        password = self.password_editor.text()
        if account.auth.password != password:
            account.auth.password = password
            account.save()

    # Account media settings
    def _SH_AccountAudioCodecsListItemChanged(self, item):
        account = self.selected_account
        items = [self.account_audio_codecs_list.item(row) for row in range(self.account_audio_codecs_list.count())]
        account.rtp.audio_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        account.rtp.audio_codec_order = [item.text() for item in items]
        account.save()

    def _SH_AccountAudioCodecsListModelRowsMoved(self, source_parent, source_start, source_end, dest_parent, dest_row):
        account = self.selected_account
        items = [self.account_audio_codecs_list.item(row) for row in range(self.account_audio_codecs_list.count())]
        account.rtp.audio_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        account.rtp.audio_codec_order = [item.text() for item in items]
        account.save()

    def _SH_ResetAudioCodecsButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        account = self.selected_account

        with blocked_qt_signals(self.account_audio_codecs_list):
            self.account_audio_codecs_list.clear()
            audio_codec_order = settings.rtp.audio_codec_order
            audio_codec_list = settings.rtp.audio_codec_list
            for codec in audio_codec_order:
                codec_list_item(codec, self.account_audio_codecs_list, codec in audio_codec_list, 'audio')

        account.rtp.audio_codec_list  = DefaultValue
        account.rtp.audio_codec_order = DefaultValue
        account.save()

    def _SH_AccountVideoCodecsListItemChanged(self, item):
        account = self.selected_account
        items = [self.account_video_codecs_list.item(row) for row in range(self.account_video_codecs_list.count())]
        account.rtp.video_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        account.rtp.video_codec_order = [item.text() for item in items]
        account.save()

    def _SH_AccountVideoCodecsListModelRowsMoved(self, source_parent, source_start, source_end, dest_parent, dest_row):
        account = self.selected_account
        items = [self.account_video_codecs_list.item(row) for row in range(self.account_video_codecs_list.count())]
        account.rtp.video_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        account.rtp.video_codec_order = [item.text() for item in items]
        account.save()

    def _SH_ResetVideoCodecsButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        account = self.selected_account

        with blocked_qt_signals(self.account_video_codecs_list):
            self.account_video_codecs_list.clear()
            video_codec_order = settings.rtp.video_codec_order
            video_codec_list = settings.rtp.video_codec_list
            for codec in video_codec_order:
                codec_list_item(codec, self.account_video_codecs_list, codec in video_codec_list, 'video')

        account.rtp.video_codec_list  = DefaultValue
        account.rtp.video_codec_order = DefaultValue
        account.save()

    def _SH_InbandDTMFButtonClicked(self, checked):
        account = self.selected_account
        account.rtp.inband_dtmf = checked
        account.save()

    def _SH_RTPEncryptionButtonClicked(self, checked):
        self.key_negotiation_button.setEnabled(checked)
        account = self.selected_account
        account.rtp.encryption.enabled = checked
        account.save()

    def _SH_AutoAnswerIntervalChanged(self, interval):
        settings = SIPSimpleSettings()
        settings.sip.auto_answer_interval = interval
        settings.save()

    def _SH_BonjourOutsideButtonClicked(self, checked):
        account = self.selected_account
        if account is not BonjourAccount():
            return
        account.sip.outside_neighbourhood = checked
        account.save()

    def _SH_AccountAutoAnswerChanged(self, auto_answer):
        account = self.selected_account
        account.sip.auto_answer = not account.sip.auto_answer
        account.save()

    def _SH_KeyNegotiationButtonActivated(self, index):
        account = self.selected_account
        account.rtp.encryption.key_negotiation = self.key_negotiation_button.itemData(index)
        account.save()

    # Account server settings
    def _SH_AlwaysUseMyProxyButtonClicked(self, checked):
        account = self.selected_account
        account.sip.always_use_my_proxy = checked
        account.save()

    def _update_outbound_proxy_fields(self, *args):
        """Port and transport only for an outbound proxy that is set: without one the proxy is
        discovered from DNS. Hidden, they keep their place (retainSizeWhenHidden), so nothing moves."""
        visible = bool(self.outbound_proxy_host_editor.text().strip())
        for widget in (self.outbound_proxy_port_label, self.outbound_proxy_port, self.outbound_proxy_transport_label, self.outbound_proxy_transport_button):
            widget.setVisible(visible)

    def _update_msrp_relay_fields(self, *args):
        """Port and transport only for an MSRP relay that is set (as for the outbound proxy)."""
        visible = bool(self.msrp_relay_host_editor.text().strip())
        for widget in (self.msrp_relay_port_label, self.msrp_relay_port, self.msrp_relay_transport_label, self.msrp_relay_transport_button):
            widget.setVisible(visible)

    def _SH_OutboundProxyHostEditorEditingFinished(self):
        account = self.selected_account
        outbound_proxy = self.account_outbound_proxy
        if account.sip.outbound_proxy != outbound_proxy:
            account.sip.outbound_proxy = outbound_proxy
            account.save()

    def _SH_OutboundProxyPortValueChanged(self, value):
        account = self.selected_account
        outbound_proxy = self.account_outbound_proxy
        if account.sip.outbound_proxy != outbound_proxy:
            account.sip.outbound_proxy = outbound_proxy
            account.save()

    def _SH_OutboundProxyTransportButtonActivated(self, index):
        account = self.selected_account
        outbound_proxy = self.account_outbound_proxy
        if account.sip.outbound_proxy != outbound_proxy:
            account.sip.outbound_proxy = outbound_proxy
            account.save()

    def _SH_AuthUsernameEditorEditingFinished(self):
        account = self.selected_account
        auth_username = self._edited_text(self.auth_username_editor) or None
        if account.auth.username != auth_username:
            account.auth.username = auth_username
            account.save()

    def _SH_TLSPeerNameEditorEditingFinished(self):
        account = self.selected_account
        tls_name = self.account_tls_name_editor.text() or None
        if account.sip.tls_name != tls_name:
            account.sip.tls_name = tls_name
            account.save()

    def _SH_AlwaysUseMyMSRPRelayButtonClicked(self, checked):
        account = self.selected_account
        account.nat_traversal.use_msrp_relay_for_outbound = checked
        account.save()

    def _SH_MSRPRelayHostEditorEditingFinished(self):
        account = self.selected_account
        msrp_relay = self.account_msrp_relay
        if account.nat_traversal.msrp_relay != msrp_relay:
            account.nat_traversal.msrp_relay = msrp_relay
            account.save()

    def _SH_StunServerListEditorEditingFinished(self):
        account = self.selected_account
        stun_server_list = self.stun_server_list_editor.text().strip().lower() or ''
        new_stun_server_list = []
        if stun_server_list:
            for server in stun_server_list.split(","):
                try:
                    (host, port) = server.strip().split(':')
                except ValueError:
                    host = server
                    port = STUNServerAddress.default_port
                else:
                    try:
                        int(port)
                    except (TypeError, ValueError) as e:
                        port = STUNServerAddress.default_port

                try:
                    new_stun_server_list.append(STUNServerAddress(host, port))
                except ValueError as e:
                    continue

        new_stun_server_list = new_stun_server_list or None

        if account.nat_traversal.stun_server_list != new_stun_server_list:
            try:
                account.nat_traversal.stun_server_list = new_stun_server_list
                account.save()
            except ValueError as e:
                pass

    def _SH_MSRPRelayPortValueChanged(self, index):
        account = self.selected_account
        msrp_relay = self.account_msrp_relay
        if account.nat_traversal.msrp_relay != msrp_relay:
            account.nat_traversal.msrp_relay = msrp_relay
            account.save()

    def _SH_MSRPRelayTransportButtonActivated(self, index):
        account = self.selected_account
        msrp_relay = self.account_msrp_relay
        if account.nat_traversal.msrp_relay != msrp_relay:
            account.nat_traversal.msrp_relay = msrp_relay
            account.save()

    def _SH_VoicemailURIEditorEditingFinished(self):
        account = self.selected_account
        voicemail_uri = self._edited_text(self.voicemail_uri_editor) or None
        if account.message_summary.voicemail_uri != voicemail_uri:
            account.message_summary.voicemail_uri = voicemail_uri
            account.save()
        self._show_discovered_voicemail_uri(account)

    def _show_discovered_voicemail_uri(self, account):
        """Under Voicemail URI: the Message-Account of the message summary (MWI, RFC 3842) the
        server sends to one's own subscription; when there is one it is what Voicemail dials,
        before the address typed in (sipsimple Account.voicemail_uri)."""
        discovered = None
        if account is not None and account is not BonjourAccount() and account.message_summary.enabled:
            discovered = getattr(account, '_mwi_voicemail_uri', None)
        text = ''
        if discovered:
            text = translate('preferences_window', 'Discovered: %s') % discovered
            typed = account.message_summary.voicemail_uri
            if typed and str(typed) != str(discovered):
                text += ' ' + translate('preferences_window', '(used instead of the address above)')
        self.voicemail_uri_discovered_label.setText(text)
        self.voicemail_uri_discovered_label.setVisible(bool(text))

    def _NH_SIPAccountGotMessageSummary(self, notification):
        if notification.sender is self.selected_account:
            self._show_discovered_voicemail_uri(notification.sender)

    def _SH_EnableXcapButtonClicked(self, checked):
        account = self.selected_account
        account.xcap.enabled = checked
        self.xcap_root_editor.setEnabled(checked)
        account.save()
        self._show_discovered_xcap_root(account)
        self._show_xcap_diff(account)

    def _SH_XCAPDiffButtonClicked(self, checked):
        account = self.selected_account
        account.xcap.xcap_diff = checked
        account.save()      # the SDK's XCAPManager starts or stops the subscription

    def _show_xcap_diff(self, account):
        """Enable XCAP storage and Subscribe to xcap-diff: neither shown with SylkServer, whose address
        book is always stored with XCAP, without xcap-diff (SylkServerDiscovery sets both).
        Subscribe to xcap-diff with XCAP storage only."""
        from blink.sylk_discovery import has_sylkserver
        sylkserver = has_sylkserver(account)
        self.enable_xcap_button.setVisible(not sylkserver)
        self.xcap_diff_button.setVisible(not sylkserver)
        if sylkserver:
            self.enable_xcap_button.setChecked(account.xcap.enabled)
            self.xcap_root_editor.setEnabled(account.xcap.enabled)
        self.xcap_diff_button.setChecked(account.xcap.xcap_diff and not sylkserver)
        self.xcap_diff_button.setEnabled(account.xcap.enabled)

    def _show_discovered_xcap_root(self, account):
        """Under XCAP Root URL: the root in use when it was discovered (DNS TXT xcap.<domain>), not typed in."""
        root = None
        if account is not None and account is not BonjourAccount() and account.xcap.enabled and not account.xcap.xcap_root:
            root = getattr(getattr(account, 'xcap_manager', None), 'xcap_root', None)
        self.xcap_root_discovered_label.setText(translate('preferences_window', 'Discovered: %s') % root if root else '')
        self.xcap_root_discovered_label.setVisible(bool(root))

    def _NH_XCAPManagerClientDidInitialize(self, notification):
        account = self.selected_account
        if account is not None and getattr(account, 'xcap_manager', None) is notification.sender:
            self._show_discovered_xcap_root(account)

    def _SH_XCAPRootEditorEditingFinished(self):
        account = self.selected_account
        xcap_root = self.xcap_root_editor.text() or None
        if account.xcap.xcap_root != xcap_root:
            account.xcap.xcap_root = xcap_root
            account.save()
        self._show_discovered_xcap_root(account)

    def _SH_ServerToolsURLEditorEditingFinished(self):
        account = self.selected_account
        url = self.server_tools_url_editor.text() or None
        if account.server.settings_url != url:
            account.server.settings_url = url
            account.save()

    def _SH_ConferenceServerEditorEditingFinished(self):
        account = self.selected_account
        server = self.conference_server_editor.text() or None
        if account.server.conference_server != server:
            account.server.conference_server = server
            account.save()

    # Account network settings
    def _SH_UseICEButtonClicked(self, checked):
        account = self.selected_account
        account.nat_traversal.use_ice = checked
        account.save()

    def _SH_MSRPTransportButtonActivated(self, index):
        text = self.msrp_transport_button.itemText(index)
        account = self.selected_account
        account.msrp.transport = text.lower()
        account.save()

    # Account advanced settings
    def _SH_RegisterIntervalValueChanged(self, value):
        account = self.selected_account
        account.sip.register_interval = value
        account.save()

    def _SH_PublishIntervalValueChanged(self, value):
        account = self.selected_account
        account.sip.publish_interval = value
        account.save()

    def _SH_SubscribeIntervalValueChanged(self, value):
        account = self.selected_account
        account.sip.subscribe_interval = value
        account.save()

    def _SH_DNSInformationButtonClicked(self):
        self._show_dns_information()

    def _SH_MSRPDNSInformationButtonClicked(self):
        self._show_dns_information(nat_traversal='msrp')

    def _SH_STUNDNSInformationButtonClicked(self):
        self._show_dns_information(nat_traversal='stun')

    def _show_dns_information(self, nat_traversal=None):
        account = self.selected_account
        if account is None or account is BonjourAccount():
            return
        dialog = DNSInformationDialog(account, self, nat_traversal=nat_traversal)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()
        dialog.start()

    def _SH_ReregisterButtonClicked(self):
        account = self.selected_account
        account.reregister()

    def _SH_IDDPrefixButtonActivated(self, index):
        text = self.idd_prefix_button.itemText(index)
        self._update_pstn_example_label()
        account = self.selected_account
        idd_prefix = None if text == '+' else text
        if account.pstn.idd_prefix != idd_prefix:
            account.pstn.idd_prefix = idd_prefix
            account.save()

    def _SH_PrefixButtonActivated(self, index):
        text = self.prefix_button.itemText(index)
        self._update_pstn_example_label()
        account = self.selected_account
        prefix = None if text == 'None' else text
        if account.pstn.prefix != prefix:
            account.pstn.prefix = prefix
            account.save()

    def _SH_ReplaceLeadingZeroEditorEditingFinished(self):
        account = self.selected_account
        replace_leading_zero = self.replace_leading_zero_editor.text().strip() or None
        if account.pstn.replace_leading_zero != replace_leading_zero:
            account.pstn.replace_leading_zero = replace_leading_zero
            account.save()

    def _SH_TLSCertFileEditorLocationCleared(self):
        settings = SIPSimpleSettings()
        settings.tls.certificate = None
        settings.save()

    def _SH_TLSCertFileBrowseButtonClicked(self, checked):
        # TODO: open the file selection dialog in non-modal mode (and the error messages boxes as well). -Dan
        settings = SIPSimpleSettings()
        directory = os.path.dirname(settings.tls.certificate.normalized) if settings.tls.certificate else Path('~').normalized
        cert_path = QFileDialog.getOpenFileName(self, 'Select Certificate File', directory, "TLS certificates (*.crt *.pem)")[0] or None
        if cert_path is not None:
            cert_path = os.path.normpath(cert_path)
            if cert_path != settings.tls.certificate:
                try:
                    contents = open(cert_path).read()
                    X509Certificate(contents)
                    X509PrivateKey(contents)
                except (OSError, IOError) as e:
                    QMessageBox.critical(self, translate('preferences_window', "TLS Certificate Error"), translate('preferences_window', "The certificate file could not be opened: %s") % e.strerror)
                except GNUTLSError as e:
                    QMessageBox.critical(self, translate('preferences_window', "TLS Certificate Error"), translate('preferences_window', "The certificate file is invalid: %s") % e)
                else:
                    self.tls_cert_file_editor.setText(cert_path)
                    settings.tls.certificate = cert_path
                    settings.save()

    def _SH_TLSVerifyServerButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.tls.verify_server = checked
        settings.save()

    def _SH_EnableMessageCPIMButtonClicked(self, checked):
        account = self.selected_account
        account.sms.use_cpim = checked
        self.message_imdn_enabled_button.setEnabled(account.sms.use_cpim)
        account.save()

    def _SH_EnableMessageIsComposingButtonClicked(self, checked):
        account = self.selected_account
        account.sms.enable_iscomposing = checked
        account.save()

    def _SH_EnableMessageIMDNButtonClicked(self, checked):
        account = self.selected_account
        account.sms.enable_imdn = checked
        account.save()

    def _SH_AddUnknownContactsButtonClicked(self, checked):
        account = self.selected_account
        account.sms.add_unknown_contacts = checked
        account.save()

    def _SH_EnablePGPButtonClicked(self, checked):
        account = self.selected_account
        account.sms.enable_pgp = checked
        account.save()

    def _SH_LastIdEditorEditingFinished(self):
        account = self.selected_account
        last_id = self.last_id_editor.text() or None
        if account.sms.history_synchronization_id != last_id:
            account.sms.history_synchronization_id = last_id
            account.sms.history_synchronization_id_timestamp = None    # entered by hand: its timestamp is not known
            account.save()

    # Audio devices signal handlers
    def _SH_AudioAlertDeviceButtonActivated(self, index):
        device = self.audio_alert_device_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.audio.alert_device = device
        settings.save()

    def _SH_AudioInputDeviceButtonActivated(self, index):
        device = self.audio_input_device_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.audio.input_device = device
        settings.save()

    def _SH_AudioOutputDeviceButtonActivated(self, index):
        device = self.audio_output_device_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.audio.output_device = device
        settings.save()

    def _SH_AudioSampleRateButtonActivated(self, index):
        text = self.audio_sample_rate_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.audio.sample_rate = text
        settings.save()

    def _SH_EnableStereoButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.audio.enable_stereo = checked
        settings.save()

    def _SH_EnableEchoCancellingButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.audio.echo_canceller.enabled = checked
        settings.save()

    def _SH_TailLengthSliderValueChanged(self, value):
        settings = SIPSimpleSettings()
        settings.audio.echo_canceller.tail_length = value
        settings.save()

    # Audio codecs signal handlers
    def _SH_AudioCodecsListItemChanged(self, item):
        settings = SIPSimpleSettings()
        item_iterator = (self.audio_codecs_list.item(row) for row in range(self.audio_codecs_list.count()))
        settings.rtp.audio_codec_list = [item.text() for item in item_iterator if item.checkState() == Qt.CheckState.Checked]
        settings.save()

    def _SH_AudioCodecsListModelRowsMoved(self, source_parent, source_start, source_end, dest_parent, dest_row):
        settings = SIPSimpleSettings()
        items = [self.audio_codecs_list.item(row) for row in range(self.audio_codecs_list.count())]
        settings.rtp.audio_codec_order = [item.text() for item in items]
        settings.rtp.audio_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        settings.save()

    # Answering machine signal handlers
    def _SH_EnableAnsweringMachineButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.answering_machine.enabled = checked
        settings.save()

    def _SH_AnswerDelayValueChanged(self, value):
        if value == 0:
            self.answer_delay_seconds_label.setText('')
        elif value == 1:
            self.answer_delay_seconds_label.setText(translate('preferences_window', 'second'))
        else:
            self.answer_delay_seconds_label.setText(translate('preferences_window', 'seconds'))
        settings = SIPSimpleSettings()
        if settings.answering_machine.answer_delay != value:
            settings.answering_machine.answer_delay = value
            settings.save()

    def _SH_MaxRecordingValueChanged(self, value):
        self.max_recording_minutes_label.setText(translate('preferences_window', 'minute') if value == 1 else translate('preferences_window', 'minutes'))
        settings = SIPSimpleSettings()
        if settings.answering_machine.max_recording != value:
            settings.answering_machine.max_recording = value
            settings.save()

    # Video devices signal handlers
    def _SH_VideoCameraButtonActivated(self, index):
        device = self.video_camera_button.itemData(index)
        manager = ScreenShareManager()
        if is_screen_device(device):
            # through screen sharing: the desktop may have to be asked for the screen first,
            # and the camera comes back when sharing stops
            if not manager.share_screen(device):
                self.video_camera_button.setCurrentIndex(self.video_camera_button.findData(SIPSimpleSettings().video.device))
            return
        if manager.sharing:
            manager.stop_sharing(device)
        else:
            settings = SIPSimpleSettings()
            settings.video.device = device
            settings.save()
        self.load_video_resolutions(adjust=True)

    def _SH_VideoResolutionButtonActivated(self, index):
        self._set_video_resolution(self.video_resolution_button.itemData(index))

    def _set_video_resolution(self, resolution):
        if resolution is None or str(SIPSimpleSettings().video.resolution) == resolution:
            return
        if ScreenShareManager().set_camera_resolution(VideoResolution(resolution)):
            return      # with its bitrate, and applied to the calls going on
        settings = SIPSimpleSettings()   # the screen is shared: what the camera is sent at afterwards
        settings.video.resolution = resolution
        settings.video.h264.level = H264_LEVELS.get(resolution, '3.1')
        settings.save()

    def _SH_VideoBackgroundBlurButtonClicked(self, checked):
        from blink.webrtc.background_blur import set_blur_enabled
        set_blur_enabled(checked)
        if self.camera_preview.isVisible():
            self._show_camera_preview()

    def _SH_VideoFramerateButtonActivated(self, index):
        framerate = self.video_framerate_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.video.framerate = framerate
        settings.save()

    # Video codecs signal handlers
    def _SH_VideoCodecsListItemChanged(self, item):
        settings = SIPSimpleSettings()
        item_iterator = (self.video_codecs_list.item(row) for row in range(self.video_codecs_list.count()))
        settings.rtp.video_codec_list = [item.text() for item in item_iterator if item.checkState() == Qt.CheckState.Checked]
        settings.save()

    def _SH_VideoCodecsListModelRowsMoved(self, source_parent, source_start, source_end, dest_parent, dest_row):
        settings = SIPSimpleSettings()
        items = [self.video_codecs_list.item(row) for row in range(self.video_codecs_list.count())]
        settings.rtp.video_codec_order = [item.text() for item in items]
        settings.rtp.video_codec_list = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        settings.save()

    def _SH_VideoCodecBitrateButtonActivated(self, index):
        bitrate = self.video_codec_bitrate_button.itemData(index)
        settings = SIPSimpleSettings()
        settings.video.max_bitrate = bitrate
        settings.save()

    # Chat and SMS signal handlers
    def _SH_AutoAcceptChatButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.chat.auto_accept = checked
        settings.save()

    def _SH_ChatMessageAlertButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.sounds.play_message_alerts = checked
        settings.save()

    def _SH_MessageReadSoundButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.sounds.play_message_read_sound = checked
        settings.save()

    def _SH_SMSReplicationButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.chat.sms_replication = checked
        settings.save()

    def _SH_ScreenSharingScaleButtonClicked(self, checked):
        settings = BlinkSettings()
        settings.screen_sharing.scale = checked
        settings.save()

    def _SH_ScreenSharingFullscreenButtonClicked(self, checked):
        settings = BlinkSettings()
        settings.screen_sharing.open_fullscreen = checked
        settings.save()

    def _SH_ScreenSharingViewonlyButtonClicked(self, checked):
        settings = BlinkSettings()
        settings.screen_sharing.open_viewonly = checked
        settings.save()

    # File logging signal handlers
    def _SH_TraceSIPButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_sip = checked
        settings.save()

    def _SH_TraceMessagingButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_messaging = checked
        settings.save()

    def _SH_TraceMSRPButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_msrp = checked
        settings.save()

    def _SH_TraceXCAPButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_xcap = checked
        settings.save()

    def _SH_TraceNotificationsButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_notifications = checked
        settings.save()

    def _SH_TracePJSIPButtonClicked(self, checked):
        settings = SIPSimpleSettings()
        settings.logs.trace_pjsip = checked
        settings.save()

    def _SH_PJSIPTraceLevelValueChanged(self, value):
        settings = SIPSimpleSettings()
        if settings.logs.pjsip_level != value:
            settings.logs.pjsip_level = value
            settings.save()

    @run_in_thread('file-io')
    def _SH_ClearLogFilesButtonClicked(self):
        log_manager = LogManager()
        log_manager.stop()
        for path, dirs, files in os.walk(os.path.join(ApplicationData.directory, 'logs'), topdown=False):
            for name in files:
                try:
                    os.remove(os.path.join(path, name))
                except (OSError, IOError):
                    pass
            for name in dirs:
                try:
                    os.rmdir(os.path.join(path, name))
                except (OSError, IOError):
                    pass
        log_manager.start()
        call_in_gui_thread(self._update_logs_size_label)

    # SIP and RTP signal handlers
    def _SH_SIPTransportsButtonClicked(self, button):
        settings = SIPSimpleSettings()
        settings.sip.transport_list = [button.name for button in self.sip_transports_button_group.buttons() if button.isChecked()]
        settings.save()

    def _SH_UDPPortValueChanged(self, value):
        settings = SIPSimpleSettings()
        if settings.sip.udp_port != value:
            settings.sip.udp_port = value
            settings.save()

    def _SH_TCPPortValueChanged(self, value):
        settings = SIPSimpleSettings()
        if settings.sip.tcp_port != value:
            settings.sip.tcp_port = value
            settings.save()

    def _SH_TLSPortValueChanged(self, value):
        settings = SIPSimpleSettings()
        if settings.sip.tls_port != value:
            settings.sip.tls_port = value
            settings.save()

    def _SH_MediaPortsStartValueChanged(self, value):
        self.media_ports.setMaximum(limit(65535-value, min=10, max=10000))
        settings = SIPSimpleSettings()
        port_range = PortRange(value, value + self.media_ports.value())
        if settings.rtp.port_range != port_range:
            settings.rtp.port_range = port_range
            settings.save()

    def _SH_MediaPortsValueChanged(self, value):
        self.media_ports_start.setMaximum(limit(65535-value, min=10000, max=65000))
        settings = SIPSimpleSettings()
        port_range = PortRange(self.media_ports_start.value(), self.media_ports_start.value() + value)
        if settings.rtp.port_range != port_range:
            settings.rtp.port_range = port_range
            settings.save()

    # TLS signal handlers
    def _SH_TLSCAFileEditorLocationCleared(self):
        settings = SIPSimpleSettings()
        settings.tls.ca_list = None
        settings.save()

    def _SH_TLSCAFileBrowseButtonClicked(self):
        # TODO: open the file selection dialog in non-modal mode (and the error messages boxes as well). -Dan
        settings = SIPSimpleSettings()
        directory = os.path.dirname(settings.tls.ca_list.normalized) if settings.tls.ca_list else Path('~').normalized
        ca_path = QFileDialog.getOpenFileName(self, 'Select Certificate Authority File', directory, "TLS certificates (*.crt *.pem)")[0] or None
        if ca_path is not None:
            ca_path = os.path.normpath(ca_path)
            if ca_path != settings.tls.ca_list:
                try:
                    X509Certificate(open(ca_path).read())
                except (OSError, IOError) as e:
                    QMessageBox.critical(self, translate('preferences_window', "TLS Certificate Error"), translate('preferences_window', "The certificate authority file could not be opened: %s") % e.strerror)
                except GNUTLSError as e:
                    QMessageBox.critical(self, translate('preferences_window', "TLS Certificate Error"), translate('preferences_window', "The certificate authority file is invalid: %s") % e)
                else:
                    self.tls_ca_file_editor.setText(ca_path)
                    settings.tls.ca_list = ca_path
                    settings.save()

    def _SH_HistoryNameAndUriButtonClicked(self, checked):
        settings = BlinkSettings()
        settings.interface.show_history_name_and_uri = checked
        settings.save()

    def _SH_MangleContactsButtonClicked(self, checked):
        from blink.contact_mangler import invalidate
        settings = BlinkSettings()
        settings.interface.mangle_contacts = checked
        settings.save()
        invalidate()
        if self.selected_account is not None:
            self.load_account_settings(self.selected_account)     # the account fields, shown again

    _toolbar_icons = {'accounts_action': 'icons/accounts.png', 'audio_action': 'icons/audio.png', 'video_action': 'icons/video.png',
                      'chat_action': 'icons/chat.png', 'screen_sharing_action': 'icons/screensharing.png',
                      'logging_action': 'icons/logging.png', 'advanced_action': 'icons/advanced-settings.png'}

    def _apply_toolbar_icons(self):
        # dark shaded pictures that vanish on a dark toolbar: their lightness inverted there
        for name, filename in self._toolbar_icons.items():
            getattr(self, name).setIcon(lightness_inverted_icon(Resources.get(filename)))

    def apply_theme(self):
        self._apply_toolbar_icons()

    def _SH_SearchEnterActionButtonActivated(self, index):
        settings = BlinkSettings()
        settings.interface.search_enter_action = self.search_enter_action_button.itemData(index)
        settings.save()

    def _SH_LanguageButtonActivated(self, index):
        data = self.language_button.itemData(index)
        settings = BlinkSettings()
        if data.language_code != settings.interface.language:
            settings.interface.language = data.language_code
            settings.save()
            title = translate('preferences_window', "Restart required")
            question = translate('preferences_window', "The application language was changed. A restart is required to apply the change. Would you like to restart now?")
            if QMessageBox.question(self, title, question) == QMessageBox.StandardButton.No:
                return

            blink = QApplication.instance()
            blink.restart()

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPApplicationDidStart(self, notification):
        self._sync_defaults()
        self.load_settings()
        notification.center.add_observer(self, name='AudioDevicesDidChange')
        notification.center.add_observer(self, name='VideoDevicesDidChange')
        notification.center.add_observer(self, name='VideoDeviceDidChangeCamera')
        notification.center.add_observer(self, name='CFGSettingsObjectDidChange')
        notification.center.add_observer(self, name='SIPRegistrationInfoDidChange')
        notification.center.add_observer(self, name='SylkServerConfigurationDidChange')
        notification.center.add_observer(self, name='XCAPManagerClientDidInitialize')
        notification.center.add_observer(self, name='SIPAccountGotMessageSummary')

    def _NH_AudioDevicesDidChange(self, notification):
        self.load_audio_devices()

    def _NH_VideoDevicesDidChange(self, notification):
        self.load_video_devices()

    def _NH_VideoDeviceDidChangeCamera(self, notification):
        if self.camera_preview.isVisible():
            self._show_camera_preview()

    def _NH_CFGSettingsObjectDidChange(self, notification):
        settings = SIPSimpleSettings()
        if notification.sender is settings:
            if 'audio.alert_device' in notification.data.modified:
                self.audio_alert_device_button.setCurrentIndex(self.audio_alert_device_button.findData(settings.audio.alert_device))
            if 'audio.input_device' in notification.data.modified:
                self.audio_input_device_button.setCurrentIndex(self.audio_input_device_button.findData(settings.audio.input_device))
            if 'audio.output_device' in notification.data.modified:
                self.audio_output_device_button.setCurrentIndex(self.audio_output_device_button.findData(settings.audio.output_device))
            if 'audio.enable_stereo' in notification.data.modified:     # also set from the main window's mixer notice
                self.enable_stereo_button.setChecked(settings.audio.enable_stereo and hasattr(settings.audio, 'stereo'))
            if 'answering_machine.enabled' in notification.data.modified:
                self.enable_answering_machine_button.setChecked(settings.answering_machine.enabled)
            if 'chat.auto_accept' in notification.data.modified:
                self.auto_accept_chat_button.setChecked(settings.chat.auto_accept)
            if 'sounds.play_message_alerts' in notification.data.modified:
                self.chat_message_alert_button.setChecked(settings.sounds.play_message_alerts)
            if 'sounds.play_message_read_sound' in notification.data.modified:
                self.message_read_sound_button.setChecked(settings.sounds.play_message_read_sound)
            if 'sip.auto_answer_interval' in notification.data.modified:
                self.auto_answer_interval.setValue(settings.sip.auto_answer_interval)
            if 'video.device' in notification.data.modified:
                self.video_camera_button.setCurrentIndex(self.video_camera_button.findData(settings.video.device))
                self.load_video_resolutions()
            if 'video.background_blur' in notification.data.modified:      # from a video room's Camera menu
                self.video_background_blur_button.setChecked(settings.video.background_blur)
                if self.camera_preview.isVisible():
                    self._show_camera_preview()
        elif notification.sender is self.selected_account is not None:
            account = notification.sender
            if 'sip.auto_answer' in notification.data.modified:
                self.account_auto_answer.setChecked(account.sip.auto_answer)
            if 'sip.outside_neighbourhood' in notification.data.modified and account is BonjourAccount():
                self.bonjour_outside_button.setChecked(account.sip.outside_neighbourhood)
            if 'enabled' in notification.data.modified:
                self.account_enabled_button.setChecked(account.enabled)
                if not account.enabled:
                    self.refresh_account_registration_widgets(account)
                self.reregister_button.setEnabled(account.enabled)
            if 'message_summary.enabled' in notification.data.modified:
                self.account_enabled_mwi_button.setChecked(account.message_summary.enabled)
            if 'presence.enabled' in notification.data.modified:
                self.account_enabled_presence_button.setChecked(account.presence.enabled)
            if 'display_name' in notification.data.modified:
                self._show_mangled(self.display_name_editor, account.display_name, 'name', account)
            if 'label' in notification.data.modified and account is not BonjourAccount():
                self.account_label_editor.setText(account.label or '')
            if 'rtp.audio_codec_list' in notification.data.modified:
                self.reset_account_audio_codecs_button.setEnabled(account.rtp.audio_codec_list is not None)
            if 'rtp.video_codec_list' in notification.data.modified:
                self.reset_account_video_codecs_button.setEnabled(account.rtp.video_codec_list is not None)
            if {'xcap.xcap_diff', 'xcap.enabled'} & set(notification.data.modified) and account is not BonjourAccount():
                self._show_xcap_diff(account)
            if 'sms.history_synchronization_url' in notification.data.modified:
                if not account.sms.history_synchronization_url:
                    account.sms.history_synchronization_token = None
                    account.save()
                self._show_mangled(self.history_url_editor, account.sms.history_synchronization_url, 'text', account)
            if {'sms.history_synchronization_id', 'sms.history_synchronization_id_timestamp'} & set(notification.data.modified):
                self._show_journal_cursor(account)


del ui_class, base_class
