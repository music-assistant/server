"""A player already holds the next item when the end-of-item timer is armed."""
import time
from unittest.mock import Mock

from music_assistant_models.enums import SleepTimerMode
from tests.controllers.player_queues.test_sleep_timer import _controller


class MissingStop(AssertionError):
    """The queue left the player free to advance before the next position report."""


def test_prequeued_sleep(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    ctrl, queue, mass = _controller()
    ctrl.get_playback_protocol = Mock(return_value=None)
    ctrl._queue_data["q1"].next_item_id_enqueued = "item_2"
    ctrl._stop_for_sleep_timer = Mock()
    expires = ctrl.set_sleep_timer_target("q1", SleepTimerMode.END_OF_ITEM)
    assert expires == 1560.0
    if not mass.call_later.called:
        raise MissingStop("no stop before item_2")
    delay, callback, *args = mass.call_later.call_args.args
    assert 558 <= delay < 560
    monkeypatch.setattr(time, "time", lambda: 1000.0 + delay)
    callback(*args)
    ctrl._stop_for_sleep_timer.assert_called_once_with(queue.queue_id)
