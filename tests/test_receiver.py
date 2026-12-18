import threading

from school_compass.receiver import Receiver
from school_compass.store import Store
from school_compass.telegram import TelegramError


class FakeTelegram:
    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = []

    def get_updates(self, offset, timeout=30):
        self.calls.append(offset)
        if not self.batches:
            raise StopIteration
        batch = self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch


def test_receiver_dispatches_and_persists_offset(tmp_path):
    handled = []
    telegram = FakeTelegram([[{"update_id": 10}, {"update_id": 11}], [], [{"update_id": 12}]])
    stop = threading.Event()
    with Store(tmp_path / "s.db") as store:
        receiver = Receiver(telegram, handled.append, store, stop, sleep=lambda s: None)
        try:
            receiver.run()
        except StopIteration:
            pass
        assert handled == [{"update_id": 10}, {"update_id": 11}, {"update_id": 12}]
        assert telegram.calls == [None, 12, 12, 13]
        assert store.get_kv("telegram_offset") == "13"


def test_receiver_resumes_from_stored_offset_and_survives_errors(tmp_path):
    handled = []
    telegram = FakeTelegram([TelegramError("boom"), [{"update_id": 50}]])
    stop = threading.Event()
    slept = []
    with Store(tmp_path / "s.db") as store:
        store.set_kv("telegram_offset", "49")
        receiver = Receiver(telegram, handled.append, store, stop, sleep=slept.append)
        try:
            receiver.run()
        except StopIteration:
            pass
        assert telegram.calls[0] == 49
        assert slept == [10]
        assert handled == [{"update_id": 50}]


def test_receiver_handler_exception_does_not_stop_loop(tmp_path):
    def handler(update):
        raise ValueError("bad")

    telegram = FakeTelegram([[{"update_id": 1}], [{"update_id": 2}]])
    with Store(tmp_path / "s.db") as store:
        receiver = Receiver(telegram, handler, store, threading.Event(), sleep=lambda s: None)
        try:
            receiver.run()
        except StopIteration:
            pass
        assert store.get_kv("telegram_offset") == "3"


def test_receiver_stops_when_asked(tmp_path):
    stop = threading.Event()
    stop.set()
    telegram = FakeTelegram([[{"update_id": 1}]])
    with Store(tmp_path / "s.db") as store:
        Receiver(telegram, lambda u: None, store, stop, sleep=lambda s: None).run()
        assert telegram.calls == []
