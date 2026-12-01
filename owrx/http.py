from owrx.controllers.status import StatusController
from owrx.controllers.template import IndexController, MapController, PolicyController
from owrx.controllers.feature import FeatureController
from owrx.controllers.assets import OwrxAssetsController, AprsSymbolsController, CompiledAssetsController
from owrx.controllers.websocket import WebSocketController
from owrx.controllers.api import ApiController
from owrx.controllers.metrics import MetricsController
from owrx.controllers.file import FilesController, FileController
from owrx.controllers.clients import ClientController
from owrx.controllers.services import ServiceController
from owrx.controllers.settings import SettingsController
from owrx.controllers.settings.general import GeneralSettingsController
from owrx.controllers.settings.wifi import WifiSettingsController
from owrx.controllers.settings.sdr import (
    SdrDeviceListController,
    SdrDeviceController,
    SdrProfileController,
    NewSdrDeviceController,
    NewProfileController,
)
from owrx.controllers.settings.reporting import ReportingController
from owrx.controllers.settings.backgrounddecoding import BackgroundDecodingController
from owrx.controllers.settings.decoding import DecodingSettingsController
from owrx.controllers.settings.bookmarks import BookmarksController
from owrx.controllers.session import SessionController
from owrx.controllers.profile import ProfileController
from owrx.controllers.imageupload import ImageUploadController
from owrx.controllers.robots import RobotsController
from owrx.storage import Storage
from owrx.config import Config

from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from abc import ABC, abstractmethod
from http.cookies import SimpleCookie
from datetime import datetime
from typing import Union

import ipaddress
import posixpath
import re
import logging
import threading

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# strip IPv6 header and parse remaining IPv4 address
def parseIp(ip):
    try:
        return ipaddress.ip_address(re.sub("^::ffff:", "", ip))
    except ValueError:
        return None


class Request(object):
    def __init__(self, url, method, headers, ip):
        parsed_url = urlparse(url)
        self.path = parsed_url.path
        self.query = parse_qs(parsed_url.query)
        self.matches = None
        self.method = method
        self.headers = headers
        self.cookies = SimpleCookie()
        self.ip = ip;
        if "Cookie" in headers:
            self.cookies.load(headers["Cookie"])

    def isLocal(self):
        return self.ip and self.ip.is_private

    def setMatches(self, matches):
        self.matches = matches


class Route(ABC):
    def __init__(self, controller, method="GET", options=None):
        self.controller = controller
        self.controllerOptions = options if options is not None else {}
        self.method = method

    @abstractmethod
    def matches(self, request):
        pass


class StaticRoute(Route):
    def __init__(self, route, controller, method="GET", options=None):
        self.route = route
        super().__init__(controller, method, options)

    def matches(self, request):
        return request.path == self.route and self.method == request.method


class RegexRoute(Route):
    def __init__(self, regex, controller, method="GET", options=None):
        self.regex = re.compile(regex)
        super().__init__(controller, method, options)

    def matches(self, request):
        matches = self.regex.match(request.path)
        # this is probably not the cleanest way to do it...
        request.setMatches(matches)
        return matches is not None and self.method == request.method


class Router(object):
    sharedInstance = None
    creationLock = threading.Lock()

    # get shared instance of Router class
    @staticmethod
    def getSharedInstance():
        with Router.creationLock:
            if Router.sharedInstance is None:
                Router.sharedInstance = Router()
        return Router.sharedInstance

    def __init__(self):
        self.bannedAgents = None
        self.bannedNets = None
        pm = Config().get()
        pm.wireProperty("banned_agents", self._setBannedAgents)
        pm.wireProperty("banned_nets", self._setBannedNets)

        self.routes = [
            StaticRoute("/", IndexController),
            StaticRoute("/status.json", StatusController),
            #StaticRoute("/robots.txt", RobotsController),
            RegexRoute("^(/robots.txt)$", OwrxAssetsController),
            RegexRoute("^/static/(.+)$", OwrxAssetsController),
            RegexRoute("^/compiled/(.+)$", CompiledAssetsController),
            RegexRoute("^/aprs-symbols/(.+)$", AprsSymbolsController),
            StaticRoute("/ws/", WebSocketController),
            RegexRoute("^(/favicon.ico)$", OwrxAssetsController),
            StaticRoute("/map", MapController),
            StaticRoute("/features", FeatureController),
            StaticRoute("/api/features", ApiController),
            StaticRoute("/metrics", MetricsController, options={"action": "prometheusAction"}),
            StaticRoute("/metrics.json", MetricsController),
            StaticRoute("/settings", SettingsController),
            StaticRoute("/settings/general", GeneralSettingsController),
            StaticRoute(
                "/settings/general", GeneralSettingsController, method="POST", options={"action": "processFormData"}
            ),
            StaticRoute("/settings/sdr", SdrDeviceListController),
            StaticRoute("/settings/newsdr", NewSdrDeviceController),
            StaticRoute(
                "/settings/newsdr", NewSdrDeviceController, method="POST", options={"action": "processFormData"}
            ),
            RegexRoute("^/settings/sdr/([^/]+)$", SdrDeviceController),
            RegexRoute(
                "^/settings/sdr/([^/]+)$", SdrDeviceController, method="POST", options={"action": "processFormData"}
            ),
            RegexRoute("^/settings/deletesdr/([^/]+)$", SdrDeviceController, options={"action": "deleteDevice"}),
            RegexRoute("^/settings/sdr/([^/]+)/newprofile$", NewProfileController),
            RegexRoute("^/settings/sdr/([^/]+)/newprofile/([^/]+)$", NewProfileController),
            RegexRoute(
                "^/settings/sdr/([^/]+)/newprofile(/[^/]+)?$",
                NewProfileController,
                method="POST",
                options={"action": "processFormData"},
            ),
            RegexRoute("^/settings/sdr/([^/]+)/profile/([^/]+)$", SdrProfileController),
            RegexRoute(
                "^/settings/sdr/([^/]+)/profile/([^/]+)$",
                SdrProfileController,
                method="POST",
                options={"action": "processFormData"},
            ),
            RegexRoute(
                "^/settings/sdr/([^/]+)/deleteprofile/([^/]+)$",
                SdrProfileController,
                options={"action": "deleteProfile"},
            ),
            RegexRoute(
                "^/settings/sdr/([^/]+)/moveprofileup/([^/]+)$",
                SdrProfileController,
                options={"action": "moveProfileUp"},
            ),
            RegexRoute(
                "^/settings/sdr/([^/]+)/moveprofiledown/([^/]+)$",
                SdrProfileController,
                options={"action": "moveProfileDown"},
            ),
            StaticRoute("/settings/bookmarks", BookmarksController),
            StaticRoute("/settings/bookmarks", BookmarksController, method="POST", options={"action": "new"}),
            RegexRoute("^/settings/bookmarks/(.+)$", BookmarksController, method="POST", options={"action": "update"}),
            RegexRoute(
                "^/settings/bookmarks/(.+)$", BookmarksController, method="DELETE", options={"action": "delete"}
            ),
            StaticRoute("/settings/reporting", ReportingController),
            StaticRoute(
                "/settings/reporting", ReportingController, method="POST", options={"action": "processFormData"}
            ),
            StaticRoute("/settings/backgrounddecoding", BackgroundDecodingController),
            StaticRoute(
                "/settings/backgrounddecoding",
                BackgroundDecodingController,
                method="POST",
                options={"action": "processFormData"},
            ),
            StaticRoute("/settings/decoding", DecodingSettingsController),
            StaticRoute(
                "/settings/decoding", DecodingSettingsController, method="POST", options={"action": "processFormData"}
            ),
            StaticRoute("/settings/wifi", WifiSettingsController),
            StaticRoute(
                "/settings/wifi", WifiSettingsController, method="POST", options={"action": "processFormData"}
            ),
            StaticRoute("/login", SessionController, options={"action": "loginAction"}),
            StaticRoute("/login", SessionController, method="POST", options={"action": "processLoginAction"}),
            StaticRoute("/logout", SessionController, options={"action": "logoutAction"}),
            StaticRoute("/pwchange", ProfileController),
            StaticRoute("/pwchange", ProfileController, method="POST", options={"action": "processPwChange"}),
            StaticRoute("/imageupload", ImageUploadController),
            StaticRoute("/imageupload", ImageUploadController, method="POST", options={"action": "processImage"}),
            StaticRoute("/files", FilesController),
            RegexRoute("^/files/(%s)$" % Storage.getNamePattern(), FileController),
            StaticRoute("/files/delete", FilesController, method="POST", options={"action": "delete"}),
            StaticRoute("/policy", PolicyController),
            StaticRoute("/clients", ClientController),
            StaticRoute("/services", ServiceController),
            StaticRoute("/ban", ClientController, method="POST", options={"action": "ban"}),
            StaticRoute("/unban", ClientController, method="POST", options={"action": "unban"}),
            StaticRoute("/broadcast", ClientController, method="POST", options={"action": "broadcast"}),
        ]

    def find_route(self, request):
        for r in self.routes:
            if r.matches(request):
                return r

    def route(self, handler, request):
        # convert relative path contianing ../. to absolute path
        path = posixpath.normpath(request.path)
        if request.path.endswith("/") and not path.endswith("/"):
            path += "/"
        request.path = path
        # check for bans
        if self._agentBanned(request):
            # this user agent has been banned
            route = None
        elif self._networkBanned(request):
            # this network has been banned
            route = None
        else:
            # get route for this URL
            route = self.find_route(request)
        # follow the route
        if route is not None:
            controller = route.controller
            controller(handler, request, route.controllerOptions).handle_request()
        else:
            handler.send_error(404, "Not Found", "The page you requested could not be found.")

    def _agentBanned(self, request):
        if not self.bannedAgents or "User-Agent" not in request.headers:
            return False
        else:
            return self.bannedAgents.search(request.headers["User-Agent"])

    def _networkBanned(self, request):
        if not self.bannedNets:
            return False
        else:
            # check origin of forwarded request
            if "x-forwarded-for" in request.headers:
                ip = parseIp(request.headers['x-forwarded-for'].split(',')[0])
                if ip and not ip.is_private and any(ip in net for net in self.bannedNets):
                    return True
            # check actual request IP, always allow local IPs
            ip = request.ip
            return ip and not ip.is_private and any(ip in net for net in self.bannedNets)

    def _setBannedAgents(self, banned: Union[str, None]):
        # clean comma-separated list of banned agent strings
        # and convert it to a regular expression
        if not banned:
            self.bannedAgents = None
        else:
            self.bannedAgents = re.compile("|".join(
                re.sub(r"[^a-zA-Z0-9@_\-]", "", x).strip()
                for x in banned.split(",")
            ))

    def _setBannedNets(self, banned: Union[str, None]):
        # clean comma-separated list of banned IP patterns
        # and convert it to a list of networks
        if not banned:
            self.bannedNets = None
        else:
            nets = []
            for pattern in banned.split(","):
                parts = pattern.strip().split(".")
                wilds = 0
                for part in reversed(parts):
                    if part == "*":
                        wilds += 1
                    else:
                        break
                addr = ".".join("0" if x == "*" else x for x in parts)
                prefix = 32 - wilds * 8
                try:
                    nets.append(ipaddress.ip_network(f"{addr}/{prefix}"))
                except ValueError:
                    logger.error(f"Bad banned network '{addr}/{prefix}'")
            self.bannedNets = nets


class RequestHandler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, format, *args):
        logger.debug("%s - - [%s] %s", self.address_string(), self.log_date_time_string(), format % args)

    def do_GET(self):
        Router.getSharedInstance().route(self, self._build_request("GET"))

    def do_POST(self):
        Router.getSharedInstance().route(self, self._build_request("POST"))

    def do_DELETE(self):
        Router.getSharedInstance().route(self, self._build_request("DELETE"))

    def _build_request(self, method):
        return Request(self.path, method, self.headers, parseIp(self.address_string()))
