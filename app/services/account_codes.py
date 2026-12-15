"""勘定科目コードの正規化・検証。

許可文字は英小文字・数字・``-``・``.``。入力は前後の空白を除き、大文字を
小文字にし、頭の ``0`` を省略する (すべて ``0`` のときは ``"0"``)。
アカウント作成/更新だけでなく、仕訳・取込・API・MCP など科目コードを
受け取るすべての経路で :func:`normalize_account_code` を通すこと。
"""

import re

ACCOUNT_CODE_MAX_LENGTH = 10
ACCOUNT_CODE_RE = re.compile(r"^[0-9a-z.-]+$")


def normalize_account_code(raw) -> str:
    """科目コードを正規化する。空入力は空文字を返す。"""
    if raw is None:
        return ""
    code = str(raw).strip().lower()
    if not code:
        return ""
    stripped = code.lstrip("0")
    return stripped if stripped else "0"
