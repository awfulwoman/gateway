from __future__ import annotations
from gateway.config import Config


def test_imap_config_no_longer_exists():
    import gateway.config as config_module
    assert not hasattr(config_module, "IMAPConfig")
    assert not hasattr(Config(), "imap")
