"""Physical IBKR account formats accepted by the submission journal (synthetic numbers)."""

import pytest

from quant_platform_kit.common.execution_state import (
    AccountSubmissionError, AccountSubmissionSession, ExecutionMarkerStore,
)


def _session(path, account):
    return AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=path), broker="ibkr", account_id=account,
        owner_id="o", profile="p", intent_id="1" * 64, release_id="2" * 64,
    )


# IBKR issues newer paper accounts with one letter after DU.
@pytest.mark.parametrize("account", ["DU0000001", "DUR000001", "DUA000001", "U0000001", "F0000001", "I0000001"])
def test_physical_account_opens_an_empty_journal(tmp_path, account):
    session = _session(tmp_path, account)
    assert session.account_id == account
    assert session.read_state()["attempts"] == {}


@pytest.mark.parametrize("account", ["DU", "DUR", "DURX000001", "UR000001", "DUR-00001", "DUR000001A", "paper", "All"])
def test_non_physical_account_is_refused(tmp_path, account):
    with pytest.raises(AccountSubmissionError, match="physical IBKR account identity required"):
        _session(tmp_path, account)
