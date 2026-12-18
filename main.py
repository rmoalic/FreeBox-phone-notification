import asyncio
import logging
import sys
import time

from CallInfo import CallInfoProviderDummy, CallInfoService
from FreeBox import FreeBox
from FreeBoxWatcher import FreeBoxWatcher_Call, FreeBoxWatcher_VoiceMail
from Notification import Notification, NoNotificationServiceException

logger = logging.getLogger(__name__)


def wait_for_freebox_ready(fb: FreeBox) -> bool:
    try_attempts = 0
    while not fb.is_ready():
        if try_attempts == 0:
            logger.info("Waiting for the Freebox API to become available")
        time.sleep(2)
        if try_attempts > 150:  # 150 * 2 sec is 5 minutes
            return False
        try_attempts += 1
    return True


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logger.info("Starting FreeBox phone notification")
    loop = asyncio.new_event_loop()

    try:
        fb = FreeBox(
            app_id="fr.polms.phone_notification",
            app_name="Phone notification",
            app_version="0.0.1",
        )
        if not wait_for_freebox_ready(fb):
            logger.critical("Freebox API did not become available within 5 minutes")
            return 1
        if fb.easy_login() is None:
            logger.critical("Could not log in to the Freebox")
            return 1
        logger.info("Authenticated with the Freebox")

        cip = CallInfoService(CallInfoProviderDummy())
        notif = Notification(config_file="notify_config.yml", cip=cip)

        FreeBoxWatcher_Call(fb, loop).register(notif.new_call_notify)
        FreeBoxWatcher_VoiceMail(fb, loop).register(notif.new_voicemail_notify)
        logger.info("Monitoring calls and voicemails")
        loop.run_forever()
    except NoNotificationServiceException:
        logger.error("No notification service loaded; check notify_config.yml")
        return 1
    except Exception:
        logger.exception("Application stopped because of an unexpected error")
        return 1
    finally:
        if not loop.is_closed():
            loop.run_until_complete(loop.shutdown_asyncgens())
            pending = asyncio.all_tasks(loop=loop)
            for task in pending:
                task.cancel()
                try:
                    loop.run_until_complete(task)
                except asyncio.CancelledError:
                    pass
            loop.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Shutting down after keyboard interrupt")
        sys.exit(0)