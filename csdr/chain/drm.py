from csdr.chain.demodulator import \
    BaseDemodulatorChain, FixedIfSampleRateChain, FixedAudioRateChain, \
    HdStereo, MetaProvider, DialFrequencyReceiver
from pycsdr.modules import Convert, Writer
from pycsdr.types import Format
from csdr.module.drm import DrmModule
from owrx.monitor import SocketMonitor
from owrx.feature import FeatureDetector
from owrx.drm_epg import (
    decode_epg, detect_image_mime, extract_logo_from_epg,
    epg_logo_references, match_logo_name,
)

import base64
import binascii
import pickle
import logging

logger = logging.getLogger(__name__)

MAX_MOT_BYTES = 1024 * 1024


class Drm(BaseDemodulatorChain, FixedIfSampleRateChain, FixedAudioRateChain, HdStereo, MetaProvider, DialFrequencyReceiver):
    def __init__(self):
        self.metaWriter = None
        self.frequency = 0
        # Cache of the latest decoded MOT media, keyed by "epg" / "logo".
        # Dream pushes media_content only once per object version, so keep a
        # copy here to serve clients that attach after the push.
        self.media = {}
        # MOT picture objects arrive one at a time, several minutes apart and
        # in several sizes.  Keep them all until the EPG reference is known.
        self.logoCandidates = {}
        self.logoRefs = []
        self.logoEmbedded = None
        self.stationName = ""
        self.serviceName = ""

        # Only Dream 2.2 has --status-socket option
        if FeatureDetector().is_available("dream-2-2"):
            # Monitor DRM decoder status
            socketPath = SocketMonitor.getNewPathName("dream_status")
            self.monitor = SocketMonitor(socketPath)
            self.monitor.add_callback(self._onDrmStatus)
            self.monitor.start()
        else:
            self.monitor = None
            socketPath = None

        self.drmModule = DrmModule(socketPath)
        workers = [
            Convert(Format.COMPLEX_FLOAT, Format.COMPLEX_SHORT),
            self.drmModule,
        ]
        super().__init__(workers)

    def supportsSquelch(self) -> bool:
        return False

    def getFixedIfSampleRate(self) -> int:
        return 48000

    def getFixedAudioRate(self) -> int:
        return 48000

    def setMetaWriter(self, writer: Writer) -> None:
        self.metaWriter = writer

    def setDialFrequency(self, frequency: int) -> None:
        if frequency != self.frequency:
            self.frequency = frequency
            self.media.clear()
            self._initLogoState()
            self.logoCandidates.clear()
            self.logoRefs = []
            self.logoEmbedded = None
            self.stationName = ""
            self.serviceName = ""

    def getMedia(self):
        """Return the latest decoded EPG / station logo metadata."""
        return dict(self.media)

    def stop(self):
        # Stop all components
        if self.monitor:
            self.monitor.stop()
        if self.drmModule:
            self.drmModule.stop()
        super().stop()

    def _writeMeta(self, data: dict) -> None:
        if self.metaWriter:
            self.metaWriter.write(pickle.dumps(data))

    def _onDrmStatus(self, status):
        try:
            # Forward DRM status via metadata writer. Strip the raw base64
            # media_content payload from the periodic status frame; media is
            # emitted as separate, decoded metadata messages below.
            media_content = status.pop("media_content", None)
            if media_content:
                # A faulty media object must not swallow the periodic status
                # frame: the panel would lose that second of updates.
                try:
                    self._onMediaContent(media_content)
                except Exception as e:
                    logger.error("DRM media decode error: {0}".format(e))

            # Older Dream builds only set media.program_guide from DAB-domain
            # DAB_AT_EPG (7) signalling, so a DRM data service that carries
            # EPG MOT objects without that signalling reports false. The
            # Dream-side fix is submitted separately (wwek/dream#9); here we
            # correct the indicators from the media we actually decoded and
            # cached, so the UI is right with any Dream build.
            media = status.get("media")
            if not isinstance(media, dict):
                media = {}
                status["media"] = media
            if "epg" in self.media:
                media["program_guide"] = True
                # Full service name decoded from the EIB, shown next to the
                # short service label in the DRM panel.
                station_name = (getattr(self, "stationName", "") or
                                self.media["epg"].get("station_name", ""))
                if station_name:
                    status["station_name"] = station_name
                # Short service name from the EIB <service><shortName>
                # (e.g. "中国之声"), shown after the service ID.
                service_name = (getattr(self, "serviceName", "") or
                                self.media["epg"].get("service_name", ""))
                if service_name:
                    status["service_name"] = service_name
            # A station logo is NOT a MOT Slideshow application: it is
            # carried in the EPG / Broadcast Website carousel, so it must
            # never light the Slideshow indicator. The flag is left exactly
            # as Dream signalled it from the SDC application set.

            # Dream's ETypeRxStatus2int reports 0=RX_OK, 1/2=CRC/DATA error,
            # -1=NOT_PRESENT. OpenWebRX's setIndicator() expects >0=on (green),
            # 0=off (grey), <0=error (red). Translate so a clean lock lights the
            # sync indicators instead of turning them all grey.
            sync = status.get("status")
            if isinstance(sync, dict):
                for key in ("io", "time", "frame", "fac", "sdc", "msc"):
                    if key in sync:
                        sync[key] = 1 if sync[key] == 0 else -1

            if "mode" in status:
                status["drm_mode"] = status["mode"]
            status["mode"] = "DRM"
            self._writeMeta(status)
        except Exception as e:
            logger.error("DRM status error: {0}".format(e))

    def _initLogoState(self):
        # Called from __init__, setDialFrequency and _onMediaContent. Every
        # attribute is checked on its own: __init__ pre-creates the logo
        # fields, so a single guarded block would leave stationName unset
        # and an EHB arriving before the EIB raised AttributeError, dropping
        # the decoded programme schedule.
        if not hasattr(self, "logoCandidates"):
            self.logoCandidates = {}
        if not hasattr(self, "logoRefs"):
            self.logoRefs = []
        if not hasattr(self, "logoEmbedded"):
            self.logoEmbedded = None
        if not hasattr(self, "stationName"):
            self.stationName = ""
        if not hasattr(self, "serviceName"):
            self.serviceName = ""

    def _onMediaContent(self, media_content: dict) -> None:
        """Decode Dream MOT media objects (EPG XML / station logo)."""
        if not self.metaWriter or not isinstance(media_content, dict):
            return
        self._initLogoState()

        if "program_guide" in media_content:
            obj = media_content["program_guide"]
            epg = self._decodeEpgObject(obj)
            # The EPG indicator represents EPG presence; light it as soon as
            # the MOT EPG object is received, even when its body format is not
            # decodable.
            if epg is not None or (isinstance(obj, dict) and obj.get("data")):
                name = epg.get("station_name", "") if epg else ""
                if name:
                    self.stationName = name
                else:
                    # EHB schedule has no service information; keep showing
                    # the full name decoded from the earlier EIB.
                    name = getattr(self, "stationName", "")
                short = epg.get("service_name", "") if epg else ""
                if short:
                    self.serviceName = short
                else:
                    # EHB schedule carries no <service><shortName>; keep the
                    # short name decoded from the earlier EIB.
                    short = getattr(self, "serviceName", "")
                message = {
                    "mode": "DRM",
                    "drm_media": "epg",
                    "tune_frequency": self.frequency,
                    "timestamp": obj.get("timestamp", 0),
                    "name": obj.get("name", ""),
                    "epg": epg,
                    "station_name": name,
                    "service_name": short,
                }
                self.media["epg"] = message
                self._writeMeta(message)

                # Broadcasters normally reference the logo by URL; the bytes
                # come from a separate MOT (Broadcast Website) object later.
                # The EHB programme schedule is another program_guide object
                # without <multimedia>; it must not clear the EIB references.
                if epg is not None:
                    refs = epg_logo_references(epg)
                    if refs:
                        self.logoRefs = refs

                # Some stations embed the logo in the EPG object instead.
                if epg is not None:
                    embedded = extract_logo_from_epg(epg)
                    if embedded is not None:
                        self.logoEmbedded = {
                            "mode": "DRM",
                            "drm_media": "logo",
                            "tune_frequency": self.frequency,
                            "timestamp": obj.get("timestamp", 0),
                            "name": obj.get("name", ""),
                            "mime": embedded["mime"],
                            "data": embedded["data"],
                        }
                self._selectLogo()

        # Current Dream names MOT picture objects "logo"; older builds
        # used "slideshow" for the same payload. Neither implies a MOT
        # Slideshow service is on air (CNR-1 6030 kHz has none).
        for picture_key in ("logo", "slideshow"):
            obj = media_content.get(picture_key)
            if not isinstance(obj, dict):
                continue
            logo = self._decodeLogoObject(obj)
            if logo is not None:
                key = logo.get("name") or str(logo.get("timestamp", 0))
                self.logoCandidates[key] = logo
                self._selectLogo()
            break

    def _selectLogo(self):
        """Publish the station logo from the received MOT pictures.

        A DRM station can send several differently sized images over several
        minutes. Show each picture as it arrives (CNR_1: 32x32, 128x128 and
        finally the 320x240 rectangle), then keep the EPG-referenced 320x240
        object once it is available. No explicit "hide" message is emitted.
        """
        self._initLogoState()
        chosen = None
        if self.logoRefs:
            # The station logo above the service list is the 320x240 rectangle;
            # smaller squares / strips are alternative renderings.
            targets = [r for r in self.logoRefs
                       if (r["width"], r["height"]) == (320, 240)]
            if not targets:
                targets = self.logoRefs[:1]
            for ref in targets:
                for key, logo in self.logoCandidates.items():
                    if match_logo_name(key, [ref])[0]:
                        chosen = logo
                        break
                if chosen is not None:
                    break
        if chosen is None and self.logoCandidates:
            # While the referenced object is still downloading, display the
            # most recently received picture rather than hiding it.
            chosen = max(self.logoCandidates.values(),
                         key=lambda l: l.get("timestamp", 0))
        if chosen is None:
            chosen = self.logoEmbedded
        if chosen is None:
            return
        current = self.media.get("logo")
        if (current is not None
                and current.get("name") == chosen.get("name")
                and current.get("data") == chosen.get("data")):
            return
        self.media["logo"] = chosen
        self._writeMeta(chosen)

    def _decodeEpgObject(self, obj):
        if not isinstance(obj, dict) or not obj.get("data"):
            return None
        try:
            raw = base64.b64decode(obj["data"], validate=True)
        except (binascii.Error, ValueError) as e:
            logger.warning("invalid base64 in DRM EPG object: %s", e)
            return None
        if len(raw) > MAX_MOT_BYTES:
            logger.warning("DRM EPG object too large (%d bytes)", len(raw))
            return None
        return decode_epg(raw)

    def _decodeLogoObject(self, obj):
        if not isinstance(obj, dict) or not obj.get("data"):
            return None
        try:
            raw = base64.b64decode(obj["data"], validate=True)
        except (binascii.Error, ValueError) as e:
            logger.warning("invalid base64 in DRM logo object: %s", e)
            return None
        if len(raw) > MAX_MOT_BYTES:
            logger.warning("DRM logo object too large (%d bytes)", len(raw))
            return None
        mime = detect_image_mime(raw, obj.get("mime", ""))
        if mime is None:
            logger.debug("unsupported DRM slideshow image type (name=%s)", obj.get("name"))
            return None
        return {
            "mode": "DRM",
            "drm_media": "logo",
            "tune_frequency": self.frequency,
            "timestamp": obj.get("timestamp", 0),
            "name": obj.get("name", ""),
            "mime": mime,
            "data": obj["data"],
        }
