import os

from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.system import makedirs, unlink, openfile, FileExistsError

from otr import OTRTransport
from otr.exceptions import IgnoreMessage, UnencryptedMessage, EncryptedMessageError, OTRError, OTRFinishedError
from sipsimple.account import AccountManager
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.streams import IMediaStream, MediaStreamType, UnknownStreamError
from sipsimple.streams.msrp.chat import OTREncryption
from sipsimple.threading import run_in_thread
from sipsimple.threading.green import run_in_green_thread

from zope.interface import implementer

from pgpy import PGPKey, PGPUID, PGPMessage
from pgpy.errors import PGPError, PGPDecryptionError
from pgpy.constants import PubKeyAlgorithm, KeyFlags, HashAlgorithm, SymmetricKeyAlgorithm, CompressionAlgorithm

from blink import pgp_files
from blink.logging import MessagingTrace as log
from blink.util import run_in_gui_thread, UniqueFilenameGenerator


def pgp_plaintext(decrypted_message):
    """The text of a decrypted PGP message, from the literal packet's raw bytes as UTF-8.

    pgpy's own view decodes a 't' literal as latin-1 and a 'u' literal as UTF-8, and
    rejects text literals that are not valid in their declared encoding; the raw
    bytes avoid both. Invalid UTF-8 is replaced rather than dropping the message.
    """
    contents = getattr(getattr(decrypted_message, '_message', None), '_contents', None)
    if contents is None:
        contents = decrypted_message.message
        if isinstance(contents, str):
            return contents
    return bytes(contents).decode('utf-8', 'replace')


__all__ = ['MessageStream', 'bare_address', 'create_account_keys', 'peer_key_file']


def bare_address(address):
    """An address as keys are kept by: no scheme or parameters, lowercased."""
    text = str(address or '').strip()
    for scheme in ('sips:', 'sip:'):
        if text.lower().startswith(scheme):
            text = text[len(scheme):]
            break
    return text.split(';', 1)[0].split('?', 1)[0].lower()


def peer_key_file(address):
    """The file with the public key of a peer (an address or a Bonjour instance id), whatever case
    it is spelled in. Keys are saved lowercased; one saved before that is found as it was spelled.
    The path is returned also when there is no such file yet."""
    directory = SIPSimpleSettings().chat.keys_directory.normalized
    name = bare_address(address).replace('/', '_') + '.pubkey'
    filename = os.path.join(directory, name)
    if not os.path.exists(filename):
        try:
            other = next((entry for entry in os.listdir(directory) if entry.lower() == name), None)
        except OSError:
            other = None
        if other is not None:
            return os.path.join(directory, other)
    return filename


def create_account_keys(account):
    """A new RSA 4096 PGP keypair for the account, written to the keys directory.
    Returns (private key, private key file, public key file); the account is not changed."""
    private_key = PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 4096)
    uid = PGPUID.new(account.display_name, comment='Blink QT client', email=account.id)
    private_key.add_uid(uid,
                        usage={KeyFlags.Sign, KeyFlags.EncryptCommunications, KeyFlags.EncryptStorage},
                        hashes=[HashAlgorithm.SHA512],
                        ciphers=[SymmetricKeyAlgorithm.AES256],
                        compression=[CompressionAlgorithm.Uncompressed])

    settings = SIPSimpleSettings()
    directory = os.path.join(settings.chat.keys_directory.normalized, 'private')
    filename = os.path.join(directory, account.id)
    makedirs(directory)

    with open(f'{filename}.privkey', 'wb') as f:
        f.write(str(private_key).encode())

    with open(f'{filename}.pubkey', 'wb') as f:
        f.write(str(private_key.pubkey).encode())

    return private_key, f'{filename}.privkey', f'{filename}.pubkey'


@implementer(IMediaStream, IObserver)
class MessageStream(object, metaclass=MediaStreamType):
    type = 'messages'
    priority = 20

    hold_supported = False
    on_hold = False
    on_hold_by_local = False
    on_hold_by_remote = False

    def __init__(self, **kw):
        for keyword in kw:
            self.keyword = kw[keyword]
        self.private_key = None
        self.public_key = None
        self.remote_public_key = None
        self.remote_address = None      # the address remote_public_key was looked for (bare_address)
        self.other_private_keys = []
        self.encryption = OTREncryption(self)
        notification_center = NotificationCenter()
        notification_center.add_observer(self, name='PGPKeysShouldReload')

    @run_in_green_thread
    def initialize(self, session, direction):
        pass

    @run_in_green_thread
    def start(self, local_sdp, remote_sdp, stream_index):
        pass

    def validate_update(self, remote_sdp, stream_index):
        return True

    def update(self, local_sdp, remote_sdp, stream_index):
        pass

    def hold(self):
        pass

    def unhold(self):
        pass

    def reset(self, stream_index):
        pass

    def connect(self):
        pass

    def deactivate(self):
        pass

    def end(self):
        pass

    @property
    def local_uri(self):
        return None

    @property
    def msrp(self):
        return None

    @property
    def can_encrypt(self):
        return self.private_key is not None and self.remote_public_key is not None

    @property
    def can_decrypt(self):
        return self.private_key is not None

    @property
    def can_decrypt_with_others(self):
        return len(self.other_private_keys) > 0

    def _get_private_key(self):
        return self.__dict__['private_key']

    def _set_private_key(self, value):
        self.__dict__['private_key'] = value

    private_key = property(_get_private_key, _set_private_key)

    del _get_private_key, _set_private_key

    def _get_public_key(self):
        return self.__dict__['public_key']

    def _set_public_key(self, value):
        self.__dict__['public_key'] = value

    public_key = property(_get_public_key, _set_public_key)

    del _get_public_key, _set_public_key

    def _get_remote_public_key(self):
        return self.__dict__['remote_public_key']

    def _set_remote_public_key(self, value):
        self.__dict__['remote_public_key'] = value

    remote_public_key = property(_get_remote_public_key, _set_remote_public_key)

    del _get_remote_public_key, _set_remote_public_key

    @classmethod
    def new_from_sdp(cls, session, remote_sdp, stream_index):
        raise UnknownStreamError

    @run_in_thread('file-io')
    def generate_keys(self):
        session = self.blink_session
        log.info(f'-- Generating key for {session.account.uri}')
        private_key, private_file, public_file = create_account_keys(session.account)
        session.account.sms.private_key = private_file
        session.account.sms.public_key = public_file
        session.account.save()
        self._load_pgp_keys()

        notification_center = NotificationCenter()
        notification_center.post_notification('PGPKeysDidGenerate', sender=session, data=NotificationData(private_key=private_key, public_key=private_key.pubkey))

    def inject_otr_message(self, data):
        from blink.messages import MessageManager
        MessageManager().send_otr_message(self.blink_session, data)

    def enable_pgp(self):
        self._load_pgp_keys()

    def enable_otr(self):
        self.encryption.start()

    def disable_otr(self):
        self.encryption.stop()

    def check_otr(self, message):
        content = None
        notification_center = NotificationCenter()
        try:
            content = self.encryption.otr_session.handle_input(message.content.encode(), message.content_type)
        except IgnoreMessage:
            return None
        except UnencryptedMessage:
            return message
        except EncryptedMessageError as e:
            log.warning(f'OTR encrypted message error: {e}')
            return None
        except OTRFinishedError:
            log.info('OTR has finished')
            return None
        except OTRError as e:
            log.warning(f'OTR message error: {e}')
            return None
        else:
            content = content.decode() if isinstance(content, bytes) else content

            if content.startswith('?OTR:'):
                notification_center.post_notification('ChatStreamOTRError', sender=self, data=NotificationData(error='OTR message could not be decoded'))
                log.warning('OTR message could not be decoded')
                if self.encryption.active:
                    self.encryption.stop()
                return None

            log.info("Message uses OTR encryption, message is decoded")
            message.is_secure = self.encryption.active
            message.content = content.decode() if isinstance(content, bytes) else content
            return message

    def encrypt(self, content, content_type=None, remote_key=None, use_otr=True):
        """Encrypt for the other party: with remote_key, the key of the address the message goes to,
        else with the key of the conversation's address. An OTR session is with the conversation's
        address: use_otr is False for a message that goes to another one."""
        if self.encryption.active and use_otr:
            try:
                encrypted_content = self.encryption.otr_session.handle_output(content.encode(), content_type)
            except OTRError as e:
                log.info("Encryption failed OTR encryption has been disabled by remote party")
                self.encryption.stop()
                raise Exception(f"OTR encryption has been disabled by remote party {e}")
            except OTRFinishedError:
                log.info("OTR encryption has been disabled by remote party")
                self.encryption.stop()
                raise Exception("OTR encryption has been disabled by remote party")
            else:
                if not encrypted_content.startswith(b'?OTR:'):
                    self.encryption.stop()
                    log.info("OTR encryption has been stopped")
                    raise Exception("OTR encryption has been stopped")
                return str(encrypted_content.decode())

        pgp_message = PGPMessage.new(content, compression=CompressionAlgorithm.Uncompressed)
        cipher = SymmetricKeyAlgorithm.AES256

        sessionkey = cipher.gen_key()
        encrypted_content = self.public_key.encrypt(pgp_message, cipher=cipher, sessionkey=sessionkey)
        encrypted_content = (remote_key or self.remote_public_key).encrypt(encrypted_content, cipher=cipher, sessionkey=sessionkey)
        del sessionkey
        return str(encrypted_content)

    @run_in_thread('pgp')
    def decrypt(self, message):
        try:
            self._decrypt(message)
        except Exception as e:
            # never silent: the message is reported as not decrypted (its stored ciphertext stays)
            log.error(f'Decryption of {getattr(message, "id", None)} failed: {e!r}')
            NotificationCenter().post_notification('PGPMessageDidNotDecrypt', sender=self.blink_session, data=NotificationData(message=message, error=f'Decryption failed: {e}'))

    def _decrypt(self, message):
        session = self.blink_session
        notification_center = NotificationCenter()

        if self.private_key is None and len(self.other_private_keys) == 0:
            notification_center.post_notification('PGPMessageDidNotDecrypt', sender=session, data=NotificationData(message=message, error='No private key'))
            return

        try:
            msg_id = message.message_id
        except AttributeError:
            msg_id = message.id

        try:
            pgpMessage = PGPMessage.from_blob(message.content)
        except (ValueError, NotImplementedError) as e:
            log.warning(f'Decryption error for {msg_id}, not a PGPMessage: {e}')
            notification_center.post_notification('PGPMessageDidNotDecrypt', sender=session, data=NotificationData(message=message, error=f'Not a PGP message: {e}'))
            return

        key_list = [(session.account, self.private_key)] if self.private_key is not None else []
        key_list.extend(self.other_private_keys)

        error = None
        for (account, key) in key_list:
            try:
                decrypted_message = key.decrypt(pgpMessage)
            except (PGPDecryptionError, PGPError) as e:
                error = str(e)
                #log.debug(f'-- Decryption error for {msg_id} from {session.contact_uri.uri} with {account.id} : {error}')
                continue
            else:
                message.content = pgp_plaintext(decrypted_message)
                notification_center.post_notification('PGPMessageDidDecrypt', sender=session, data=NotificationData(message=message, account=account))
                return

        log.debug(f'-- Message {msg_id} from {session.contact_uri.uri} decryption error: {error}')
        notification_center.post_notification('PGPMessageDidNotDecrypt', sender=session, data=NotificationData(message=message, error=error))

    @run_in_thread('pgp')
    def encrypt_file(self, filename, transfer_session):
        # in a child process (blink.pgp_files): pgpy armors big files one bit at a time, holding the GIL
        session = self.blink_session
        notification_center = NotificationCenter()
        try:
            encrypted_content = pgp_files.encrypt_file(filename, [str(self.public_key), str(self.remote_public_key)])
        except Exception as e:
            log.warning(f'Encryption failed for {filename}: {e}')
            encrypted_content = None
        notification_center.post_notification('PGPFileDidEncrypt', sender=session, data=NotificationData(filename=f'{filename}.asc', contents=encrypted_content))

    @run_in_thread('pgp')
    def decrypt_file(self, filename, transfer_session, must_open=False, id=None):
        session = self.blink_session
        notification_center = NotificationCenter()
        log.info(f'Decrypting {filename}')

        if self.private_key is None and len(self.other_private_keys) == 0:
            notification_center.post_notification('PGPFileDidNotDecrypt', sender=session, data=NotificationData(filename=filename, error="No private keys found"))
            return

        key_list = [(session.account, self.private_key)] if self.private_key is not None else []
        key_list.extend(self.other_private_keys)

        # The name is the transfer's own, without .asc. The name in the
        # PGP literal data packet is not used: other clients leave it
        # empty (which made it the download directory), PGP replaces _
        # with spaces, and a name from the sender must not choose where
        # the file is written.
        basename = os.path.basename(filename)
        decrypted_filepath = os.path.join(os.path.dirname(filename), basename[:-4] if basename.lower().endswith('.asc') and len(basename) > 4 else basename + '.decrypted')
        temporary_filepath = decrypted_filepath + '.part'

        # in a child process (blink.pgp_files): pgpy checks the armor of big files one bit at a time, holding the GIL
        try:
            index = pgp_files.decrypt_file(filename, temporary_filepath, [str(key) for account, key in key_list])
            os.replace(temporary_filepath, decrypted_filepath)
        except pgp_files.NotPGPError as e:
            unlink(temporary_filepath)
            log.warning(f'Decryption failed for {filename}, this is not a PGP File, error: {e}')
            return
        except Exception as e:
            unlink(temporary_filepath)
            log.warning(f'Decryption failed for {filename}, error: {e}')
            notification_center.post_notification('PGPFileDidNotDecrypt', sender=transfer_session, data=NotificationData(filename=filename, error=str(e)))
            return

        account = key_list[index][0]
        log.info(f'Decrypted file saved: {decrypted_filepath}')
        unlink(filename)

        notification_center.post_notification('PGPFileDidDecrypt', sender=session, data=NotificationData(filename=decrypted_filepath, account=account, must_open=must_open, id=id))

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_PGPKeysShouldReload(self, notification):
        if notification.sender is not self.blink_session:
            return

        # print('-- Reload PGP keys in stream')
        session = self.blink_session

        self.load_remote_key()
        self.public_key = self._load_key(str(session.account.id))
        self.private_key = self._load_key(str(session.account.id), public_key=False)
        self.other_private_keys = []
        self._load_other_keys(session)
        if None not in [self.public_key, self.private_key] or self.can_decrypt_with_others:
            notification_center = NotificationCenter()
            notification_center.post_notification('MessageStreamPGPKeysDidLoad', sender=self)

    @property
    def _remote_id(self):
        """What the other party's key is kept by: the instance id of a Bonjour neighbour, else the
        address messages go to (a file transfer has only the address it goes to)."""
        session = self.blink_session
        return session.remote_instance_id or getattr(session, 'message_address', None) or str(session.contact_uri.uri)

    def load_remote_key(self):
        """Load the key of the address messages go to; none is kept from an address used before."""
        remote_id = self._remote_id
        self.remote_public_key = self._load_key(remote_id, True)
        self.remote_address = bare_address(remote_id)

    def remote_key_for(self, address):
        """The key to encrypt to this address of the contact with, or None: never another address's."""
        if self.blink_session.remote_instance_id or bare_address(address) == self.remote_address:
            return self.remote_public_key
        return self._load_key(address, True)

    def _load_key(self, id, remote=False, public_key=True):
        settings = SIPSimpleSettings()
        loaded_key = None
        address = id
        id = id.replace('/', '_')
        extension = 'pubkey'
        if not public_key:
            extension = 'privkey'

        directory = os.path.join(settings.chat.keys_directory.normalized, 'private')

        filename = peer_key_file(address) if remote else os.path.join(directory, f'{id}.{extension}')
        if not os.path.exists(filename):
            return loaded_key

        try:
            loaded_key, _ = PGPKey.from_file(filename)
        except Exception as e:
            log.warning(f"Can't load PGP key: {str(e)}")

        return loaded_key

    def _load_pgp_keys(self):
        # print('-- Load PGP keys in stream')
        session = self.blink_session

        if self.remote_public_key is None or self.remote_address != bare_address(self._remote_id):
            self.load_remote_key()

        if self.public_key is None:
            self.public_key = self._load_key(str(session.account.id))

        if self.private_key is None:
            self.private_key = self._load_key(str(session.account.id), public_key=False)

        self.other_private_keys = []
        self._load_other_keys(session)

        if None not in [self.public_key, self.private_key] or self.can_decrypt_with_others:
            notification_center = NotificationCenter()
            notification_center.post_notification('MessageStreamPGPKeysDidLoad', sender=self)

    def _load_other_keys(self, session):
        account_manager = AccountManager()
        for account in (account for account in account_manager.iter_accounts() if account is not session.account and account.enabled):
            loaded_key = self._load_key(str(account.id), public_key=False)
            if loaded_key is None:
                continue
            self.other_private_keys.append((account, loaded_key))


OTRTransport.register(MessageStream)
