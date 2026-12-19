from FreeBox import FreeBox
import asyncio
import abc
import logging

logger = logging.getLogger(__name__)

class AbstractWatcher(abc.ABC):

    def __init__(self, event_loop=None):
        self.loop = event_loop if event_loop is not None else asyncio.get_event_loop()
        self.running_poll_task = None
        self.watchers = set()


    def register(self, fun):
        if self.running_poll_task is None:
            self.running_poll_task = self.loop.create_task(self._poll())
            self.running_poll_task.add_done_callback(self._poll_task_done)
        self.watchers.add(fun)

    def _poll_task_done(self, task):
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            logger.error(
                "%s polling task stopped unexpectedly",
                type(self).__name__,
                exc_info=(type(exception), exception, exception.__traceback__),
            )

    def unregister(self, fun):
        self.watchers.remove(fun)
        if len(self.watchers) == 0:
            self.running_poll_task.cancel()
            self.running_poll_task = None

    def _notify(self, *args, **kwds):
        for w in self.watchers:
            try:
                w(*args, **kwds)
            except Exception:
                logger.exception("Notification callback failed in %s", type(self).__name__)

    @abc.abstractmethod
    async def _poll(self):
        pass


class FreeBoxWatcher(AbstractWatcher):

    def __init__(self, fb: FreeBox, event_loop=None):
        super().__init__(event_loop)
        self.fb = fb


class FreeBoxWatcher_Call(FreeBoxWatcher):
    CALLS_POLL_INTERVAL = 1

    @staticmethod
    def call_is_ringing(call):
        return call["type"] == "missed" and call["duration"] == 0

    async def _poll(self):
        try:
            calls = self.fb.get_calls()
        except Exception:
            logger.exception("Unable to fetch initial call history; call monitoring stopped")
            return None
        last_call = None if len(calls) == 0 else calls[0]
        next_call_id = 0
        call_fetch_failed = False
        while True:
            if last_call is not None:
                next_call_id = last_call["id"] + 1
                if self.call_is_ringing(last_call):
                    self._notify(last_call)
            await asyncio.sleep(self.CALLS_POLL_INTERVAL)
            try:
                last_call = self.fb.get_call(next_call_id)
                if call_fetch_failed:
                    logger.info("Freebox call-log polling recovered")
                    call_fetch_failed = False
            except Exception:
                if not call_fetch_failed:
                    logger.exception("Unable to fetch call %s", next_call_id)
                    call_fetch_failed = True
                else:
                    logger.debug("Call-log polling is still failing for call %s", next_call_id)


class FreeBoxWatcher_VoiceMail(FreeBoxWatcher):
    VOICEMAILS_POLL_INTERVAL = 350

    async def _poll(self):
        voicemails = []
        last_voicemail_date = 0
        while True:
            try:
                voicemails = self.fb.get_voicemails()
            except Exception:
                logger.exception("Unable to fetch voicemails; voicemail monitoring stopped")
                return None
            for vm in reversed(voicemails):
                if vm["read"] == True:
                    continue
                if vm["date"] > last_voicemail_date:
                    try:
                        path = self.fb.download_voicemail(vm["id"])
                    except Exception:
                        logger.exception("Unable to download voicemail %s", vm["id"])
                        continue
                    last_voicemail_date = vm["date"]
                    vm["path"] = path
                    self._notify(vm)
            await asyncio.sleep(self.VOICEMAILS_POLL_INTERVAL)
