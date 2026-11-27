"""凭证强加密存储(AES-256-GCM, 认证加密)。

- 密钥: 首次使用时生成 32 字节随机密钥, 落盘 MAIN_PATH/credential.key,
  与数据库分离 —— 单纯拖库(只拿到 DB 文件)无法还原凭证
- 每条凭证独立 12 字节随机 nonce; GCM 自带完整性校验,
  篡改/换密钥解密必然抛错(调用方按"凭证损坏"回退网页登录)
- 可逆: 自动登录需要还原明文, 因此是对称加密而非哈希;
  服务器文件与数据库同时泄露仍可解, 页面勾选处已向用户明示风险
"""

from __future__ import annotations

import os
import time
import base64
from pathlib import Path

from Crypto.Cipher import AES

from gsuid_core.logger import logger

_KEY_LEN = 32
_NONCE_LEN = 12
_TAG_LEN = 16


def _key_path() -> Path:
    # 局部导入避免模块加载期的潜在循环依赖(credential_store 位于 utils/auth/ 下)
    from ..resource.RESOURCE_PATH import MAIN_PATH

    return MAIN_PATH / "credential.key"


def _create_key_file(path: Path) -> None:
    """用 O_EXCL 新建密钥文件: 已存在就抛 FileExistsError, 绝不覆盖。"""
    data = base64.urlsafe_b64encode(os.urandom(_KEY_LEN))
    path.parent.mkdir(parents=True, exist_ok=True)
    # 0o600: 密钥文件只允许运行进程的主人读(Windows 会忽略该 mode)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _read_key(path: Path) -> bytes:
    """读出 32 字节密钥; 读得到但内容不是合法密钥时抛 ValueError。"""
    key = base64.urlsafe_b64decode(path.read_bytes().strip())
    if len(key) != _KEY_LEN:
        raise ValueError(f"credential.key 长度异常: {len(key)}")
    return key


def _regenerate_key(path: Path) -> bytes:
    """密钥文件内容确实坏了: 挪走备份后重建(旧密文此后不可解, reveal 走"损坏"回退)。"""
    backup = path.with_name(f"{path.name}.corrupt-{time.time_ns()}")
    try:
        os.replace(path, backup)
    except OSError:
        # 挪不动(只读目录等): 退回原地覆盖, 至少让新的登录能存得下来
        backup = None
    try:
        _create_key_file(path)
    except FileExistsError:
        pass  # 另一个 core 实例刚重建好, 直接读它的
    logger.warning(f"[NIKIUID] credential.key 内容无效, 已重建; 旧密文不可解, 用户需重新登录(备份: {backup})")
    return _read_key(path)


def _load_key() -> bytes:
    path = _key_path()
    if not path.is_file():
        # O_EXCL 创建: 两个 core 实例共用数据目录时同时首启, 只有一方建得出来,
        # 另一方读到的是同一把密钥(各写各的会互相覆盖, 让对方加密的凭证全部失效)
        try:
            _create_key_file(path)
        except FileExistsError:
            pass
    try:
        key = _read_key(path)
    except OSError:
        # 读不出来(占用/权限/磁盘抖动)绝不能当成"密钥损坏"去重建 ——
        # 那等于把全部已存凭证换成乱码。让异常抛出去, 登录侧记日志后失败
        raise
    except ValueError:
        key = _regenerate_key(path)
    return key


def encrypt_text(text: str) -> str:
    """强加密(每条独立随机 nonce)。"""
    nonce = os.urandom(_NONCE_LEN)
    cipher = AES.new(_load_key(), AES.MODE_GCM, nonce=nonce)
    ct, tag = cipher.encrypt_and_digest(text.encode("utf-8"))
    return base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def decrypt_text(blob: str) -> str:
    """解密; 密钥不匹配/密文被篡改/格式损坏时抛 ValueError。"""
    raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    if len(raw) < _NONCE_LEN + _TAG_LEN:
        raise ValueError("credential blob too short")
    nonce = raw[:_NONCE_LEN]
    tag = raw[_NONCE_LEN : _NONCE_LEN + _TAG_LEN]
    ct = raw[_NONCE_LEN + _TAG_LEN :]
    cipher = AES.new(_load_key(), AES.MODE_GCM, nonce=nonce)
    return cipher.decrypt_and_verify(ct, tag).decode("utf-8")


def mask_account(account: str) -> str:
    """账号打码展示:138****1234 / ab***cd。"""
    if not account:
        return "***"
    if len(account) <= 4:
        return "*" * len(account)
    if len(account) < 8:
        return f"{account[:2]}***{account[-2:]}"
    return f"{account[:3]}****{account[-4:]}"
