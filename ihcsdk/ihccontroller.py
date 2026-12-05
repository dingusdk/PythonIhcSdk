"""
Wraps the ihcclient in a more user friendly interface to handle lost connection.

Notify thread to handle change notifications
"""

# pylint: disable=invalid-name, bare-except, too-many-instance-attributes
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any, Literal

import requests

from ihcsdk.ihcclient import IHCSTATE_READY, IHCSoapClient

_LOGGER = logging.getLogger(__name__)


class IHCController:
    """
    Implements the notification thread.

    will re-authenticate if needed.
    """

    def __init__(self, url: str, username: str, password: str) -> None:
        """Initialize the IHC controller with connection data."""
        self.client = IHCSoapClient(url)
        self.reauthenticatetimeout = 30
        self.retryinterval = 10
        self._username = username
        self._password = password
        self._ihcevents = {}
        self._ihcvalues = {}
        self._notifythread = threading.Thread(target=self._notify_fn)
        self._notifyrunning = False
        self._newnotifyids = []
        self._project = None
        self._mutex = threading.Lock()
        # Seconds between the checks for a new project on the controller,
        # see _check_project_download()
        self.projectcheckinterval = 30
        self._projectinfo = None
        self._projectchecked = 0.0
        self._resubscribe = False

    @staticmethod
    def is_ihc_controller(url: str) -> bool:
        """Will return True if the url respods like an IHC controller."""
        client = IHCSoapClient(url)
        try:
            response = client.connection.session.get(
                f"{url}/wsdl/controller.wsdl",
                verify=False,
                timeout=client.connection.timeout,
            )
            if response.status_code != HTTPStatus.OK:
                return False
            if not response.headers.get("content-type").startswith("text/xml"):
                return False
            return not response.text.find("getIHCProject") < 0
        except requests.exceptions.RequestException as exp:
            _LOGGER.warning("is_ihc_controller %s", exp)
            return False
        finally:
            client.close()

    def authenticate(self) -> bool:
        """Authenticate and enable the registered notifications."""
        with self._mutex:
            _LOGGER.debug("Authenticating login on ihc controller")
            if not self.client.authenticate(self._username, self._password):
                _LOGGER.debug("Authentication failed")
                return False
            _LOGGER.debug("Authentication was successful")
            if self._ihcevents:
                self.client.enable_runtime_notifications(self._ihcevents.keys())
            return True

    def disconnect(self, timeout: float | None = 60) -> None:
        """Disconnect by stopping the notification thread. And closing the client."""
        self._notifyrunning = False
        thread = self._notifythread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            # wait for notify thread to finish
            thread.join(timeout)
            if thread.is_alive():
                _LOGGER.warning("The notification thread did not stop in time")
        self.client.close()

    def get_runtime_value(
        self, ihcid: int
    ) -> bool | int | float | str | datetime | None:
        """Get runtime value with re-authenticate if needed."""
        value = self.client.get_runtime_value(ihcid)
        if value is not None:
            return value
        # if we did not get a value we will try to re-authenticate and try again
        self.re_authenticate()
        return self.client.get_runtime_value(ihcid)

    def get_runtime_values(self, ihcids: list[int]) -> dict[int, Any] | Literal[False]:
        """Get runtime value with re-authenticate if needed."""
        value = self.client.get_runtime_values(ihcids)
        if value is not None:
            return value
        self.re_authenticate()
        return self.client.get_runtime_values(ihcids)

    def cycle_bool_value(self, resourceid: int) -> bool | None:
        """Turn a booelan resource On and back Off."""
        value = self.client.cycle_bool_value(resourceid)
        if value is not None:
            return value
        self.re_authenticate()
        return self.client.cycle_bool_value(resourceid)

    def set_runtime_value_bool(self, ihcid: int, value: bool) -> bool:
        """Set bool runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_bool(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_bool(ihcid, value)

    def set_runtime_value_int(self, ihcid: int, value: int) -> bool:
        """Set integer runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_int(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_int(ihcid, value)

    def set_runtime_value_float(self, ihcid: int, value: float) -> bool:
        """Set float runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_float(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_float(ihcid, value)

    def set_runtime_value_timer(self, ihcid: int, value: int) -> bool:
        """Set timer runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_timer(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_timer(ihcid, value)

    def set_runtime_value_time(
        self, ihcid: int, hours: int, minutes: int, seconds: int
    ) -> bool:
        """Set time runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_time(ihcid, hours, minutes, seconds):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_time(ihcid, hours, minutes, seconds)

    def get_project(self, insegments: bool = True) -> str:
        """Get the ihc project and make sure controller is ready before."""
        with self._mutex:
            if self._project is None:
                if self.client.get_state() != IHCSTATE_READY:
                    ready = self.client.wait_for_state_change(IHCSTATE_READY, 10)
                    if ready != IHCSTATE_READY:
                        return None
                if insegments:
                    self._project = self.client.get_project_in_segments()
                else:
                    self._project = self.client.get_project()
        return self._project

    def add_notify_event(
        self,
        resourceid: int,
        callback: Callable[[int, bool | float | str | datetime], None],
        delayed: bool = False,
    ) -> bool:
        """
        Add a notify callback for a specified resource id.

        If delayed is set to true the enable request will be send from the
        notofication thread
        """
        with self._mutex:
            if resourceid in self._ihcevents:
                self._ihcevents[resourceid].append(callback)
            else:
                self._ihcevents[resourceid] = [callback]
                if delayed:
                    self._newnotifyids.append(resourceid)
                elif not self.client.enable_runtime_notification(resourceid):
                    return False
            if not self._notifyrunning:
                self._notifyrunning = True
                self._notifythread.start()

            return True

    def _notify_fn(self) -> None:
        """Notify thread function."""
        _LOGGER.debug("Starting notify thread")
        while self._notifyrunning:
            try:
                with self._mutex:
                    # Are there are any new ids to be added?
                    if self._newnotifyids:
                        self.client.enable_runtime_notifications(self._newnotifyids)
                        self._newnotifyids = []

                changes = self.client.wait_for_resource_value_change_list()
                if changes is False:
                    self.re_authenticate(notify=True)
                    continue
                for ihcid, value in changes:
                    self._dispatch(ihcid, value)
                self._check_project_download()
            except Exception:
                _LOGGER.exception("Exception in notify thread")
                self.re_authenticate(notify=True)

    def _check_project_download(self) -> None:
        """
        Enable the notifications again after a project download.

        When a project is downloaded to the controller (from IHC Visual) and the
        controller is not restarted afterwards, it forgets the notifications
        that were enabled, but the login stays valid. The long poll keeps
        returning an empty list, so no request fails, nothing triggers a
        re-authenticate, and no changes are received until the application is
        restarted.

        A download changes the project info (revision and last modified), so
        this is checked from the notify thread. When it has changed, the
        notifications are enabled again as soon as the controller is ready.
        The controller then sends the current values, so a change made in the
        meantime is not lost.
        """
        if not self._resubscribe:
            now = time.monotonic()
            if (
                self._projectinfo is not None
                and now - self._projectchecked < self.projectcheckinterval
            ):
                return
            self._projectchecked = now
            info = self.client.get_project_info()
            if not info:
                return
            unchanged = self._projectinfo is None or info == self._projectinfo
            self._projectinfo = info
            if unchanged:
                return
            _LOGGER.debug("A new project was downloaded to the ihc controller")
            self._resubscribe = True

        # The controller is in the initialize state while it loads the project
        if self.client.get_state() != IHCSTATE_READY:
            return
        with self._mutex:
            if self._ihcevents and not self.client.enable_runtime_notifications(
                self._ihcevents.keys()
            ):
                # Keep _resubscribe set, and try again after the next long poll
                return
        _LOGGER.debug("Notifications enabled again after the project download")
        self._resubscribe = False

    def _dispatch(self, ihcid: int, value: Any) -> None:
        """Call the callbacks of a resource if its value changed."""
        changed = ihcid not in self._ihcvalues or value != self._ihcvalues[ihcid]
        self._ihcvalues[ihcid] = value
        if not changed:
            return
        callbacks = list(self._ihcevents.get(ihcid, ()))
        if not callbacks:
            return
        for callback in callbacks:
            try:
                callback(ihcid, value)
            except Exception:
                _LOGGER.exception("Exception in notify callback for %s", ihcid)

    def re_authenticate(self, notify: bool = False) -> bool:
        """
        Authenticate again after failure.

        Keep trying with 10 sec interval. If called from the notify thread
        we will not have a timeout, but will end if the notify thread has
        been cancled.
        Will return True if authentication was successful.
        """
        timeout = datetime.now() + timedelta(seconds=self.reauthenticatetimeout)  # noqa: DTZ005
        while True:
            _LOGGER.debug("Reauthenticating login on ihc controller")
            if self.authenticate():
                return True
            _LOGGER.debug(
                "Authenticate failed, reauthenticating login on ihc controller in 10s"
            )

            # if called from the notify and notify a cancled we do not want to retry
            if notify:
                if not self._notifyrunning:
                    return False
            elif timeout and datetime.now() > timeout:  # noqa: DTZ005
                return False
            # wait before we try to authenticate again
            time.sleep(self.retryinterval)
