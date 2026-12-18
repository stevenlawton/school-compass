from __future__ import annotations

import logging
import os
import sys
import threading
from functools import partial

from .budget_gate import BudgetGate
from .commands import Commander
from .config import Config, ConfigError
from .credentials import read_token
from .mailbox import Mailbox
from .poller import Poller
from .profiles import Profiles
from .receiver import Receiver
from .scheduler import Scheduler
from .store import Store
from .summariser import Summariser
from .telegram import Telegram


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = Config.from_env(os.environ)
    except ConfigError as exc:
        logging.error("configuration error: %s", exc)
        return 2

    telegram = Telegram(config.telegram_bot_token, config.telegram_chat_id)

    def system_note(text: str) -> None:
        poller._notify("system", text)

    gate = BudgetGate(config.usage_threshold_percent, system_note,
                      sleep=lambda seconds: poller.gate_sleep(seconds))
    mailbox = Mailbox("imap.gmail.com", config.email_user, config.email_app_password, config.email_labels)
    claude_home = config.data_dir / "claude"

    profiles = Profiles(config.data_dir / "profiles")
    subjects = tuple(k.name for k in config.kids) + config.sources

    def summariser_factory(token: str) -> Summariser:
        return Summariser(config.claude_model, token, claude_home, config.audiences, config.kids,
                          profiles_text=lambda: profiles.render(subjects), sources=config.sources)

    once = "--once" in sys.argv[1:]
    with Store(config.data_dir / "state.db") as store:
        poller = Poller(config, store, mailbox, telegram, gate, summariser_factory,
                        partial(read_token, config.credentials_path))
        logging.info("school-compass started; labels=%s audiences=%s poll=%dm once=%s",
                     config.email_labels, config.audiences, config.poll_interval_minutes, once)
        if once:
            poller.run_once()
            return 0

        stop = threading.Event()

        def receive() -> None:
            with Store(config.data_dir / "state.db") as receiver_store:
                commander = Commander(config, receiver_store, profiles, telegram, poller.wake,
                                      read_token=lambda: read_token(config.credentials_path).access_token)
                commander.digest_now = Scheduler(config, lambda: receiver_store, telegram).digest_now
                Receiver(telegram, commander.handle, receiver_store, stop).run()

        def schedule() -> None:
            with Store(config.data_dir / "state.db") as scheduler_store:
                Scheduler(config, lambda: scheduler_store, telegram).run(stop)

        try:
            telegram.set_commands([
                ("profile", "Facts about a kid or organisation"),
                ("learn", "name: fact — add a fact"),
                ("forget", "name: words — remove facts"),
                ("review", "Re-post unconfirmed facts with buttons"),
                ("digest", "What's coming up in the next two weeks"),
                ("dates", "Every date on record, oldest first"),
                ("notify", "Which messages the bot may send"),
                ("kids", "Configured kids and sources"),
                ("status", "Usage, last run, counts"),
                ("run", "Check the mailbox now"),
                ("replay", "N — re-send the last N days"),
                ("help", "List commands"),
            ])
        except Exception as exc:
            logging.warning("could not register commands: %s", exc)
        threading.Thread(target=receive, name="telegram-receiver", daemon=True).start()
        threading.Thread(target=schedule, name="scheduler", daemon=True).start()
        try:
            poller.run_forever()
        finally:
            stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
