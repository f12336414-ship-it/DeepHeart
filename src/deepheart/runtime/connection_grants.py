"""Encrypted credentials bound to their intended account and controller context."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet
from filelock import FileLock

from deepheart.runtime.state import private_state_directory


class GrantCipher:
    def __init__(self, state_dir: Path):
        private_state_directory(state_dir)
        path = state_dir / "connection-grants.key"
        with FileLock(str(path) + ".lock", timeout=5):
            if not path.exists():
                with NamedTemporaryFile(dir=state_dir, delete=False) as temp:
                    temp.write(Fernet.generate_key())
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp.name, path)
            self.cipher = Fernet(path.read_bytes())

    def seal(self, bot: str, connector: str, provider: str, account: str | list[str], credentials: list[str]) -> bytes:
        return self.cipher.encrypt(json.dumps([bot, connector, provider, account, credentials]).encode())

    def open(self, bot: str, connector: str, provider: str, account: str | list[str], ciphertext: bytes) -> list[str]:
        *scope, credentials = json.loads(self.cipher.decrypt(ciphertext))
        if scope != [bot, connector, provider, account]:
            raise ValueError("授权绑定与当前账号不匹配。")
        return credentials

    def seal_account(self, bot, connector, provider, binding, account, credentials):
        return self.seal(bot, connector, provider, [binding, account], credentials)

    def open_account(self, bot, connector, provider, binding, account, ciphertext):
        return self.open(bot, connector, provider, [binding, account], ciphertext)
