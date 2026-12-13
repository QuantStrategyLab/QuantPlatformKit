from unittest.mock import Mock

import pytest

from quant_platform_kit.common import _execution_state_session
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from pilot_reservation_support import ORDER, guard, port, snapshot
from test_execution_state import _account_session, _JournalObjects, _JournalStore


def cloud_session(objects):
    return _account_session(_JournalStore(objects), account=ORDER.account_id, broker="broker-x")


def test_preflight_has_no_prepared_side_effect_and_dispatch_rechecks(tmp_path):
    risk = guard(tmp_path, initialize=True)
    risk.session.require_writer_authority()
    assert risk.session.read_state()["generation"] == 0
    risk.session.require_writer_authority()
    assert not risk.session.read_state()["attempts"]


def test_cloud_restart_can_only_read_and_cannot_claim_or_reserve(tmp_path, monkeypatch):
    objects = _JournalObjects()
    original = cloud_session(objects)
    risk = guard(tmp_path, session=original, initialize=True)
    original.require_writer_authority()
    assert len(objects.data) == 1
    before = objects.data.copy()
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    restarted = guard(tmp_path, session=cloud_session(objects))
    assert restarted.read_state() == risk.read_state()
    delegate = Mock()
    with pytest.raises(PilotCapRejected):
        port(restarted, delegate).submit_order(ORDER)
    with pytest.raises(AccountSubmissionError):
        restarted.session.require_writer_authority()
    assert objects.data == before
    assert not restarted.session.read_state()["attempts"]
    assert not restarted.read_state().pending
    delegate.submit_order.assert_not_called()


def test_ambiguous_writer_creation_never_retries_with_new_grant():
    objects = _JournalObjects()
    objects.lose_kind = "WRITER_OWNERSHIP"
    session = cloud_session(objects)
    with pytest.raises(AccountSubmissionError):
        session.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        session.reserve(ORDER)
    assert not session.read_state()["attempts"]


def test_writer_identity_lost_after_preflight_blocks_dispatch():
    objects = _JournalObjects()
    session = cloud_session(objects)
    session.require_writer_authority()
    grant = session.reserve(ORDER, new_risk=True)
    objects.fail_read = True
    with pytest.raises((AccountSubmissionError, OSError)):
        session.dispatch(grant, ORDER, lambda: pytest.fail("unauthorized"))
