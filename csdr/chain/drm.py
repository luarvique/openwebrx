from csdr.chain.demodulator import \
    BaseDemodulatorChain, FixedIfSampleRateChain, FixedAudioRateChain, \
    HdStereo, MetaProvider, DialFrequencyReceiver
from pycsdr.modules import Convert, Writer
from pycsdr.types import Format
from csdr.module.drm import DrmModule
from owrx.monitor import SocketMonitor
from owrx.feature import FeatureDetector
from owrx.drm_epg import decode_epg, detect_image_mime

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
                self._onMediaContent(media_content)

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
            if "logo" in self.media:
                media["slideshow"] = True

            if "mode" in status:
                status["drm_mode"] = status["mode"]
            status["mode"] = "DRM"
            self._writeMeta(status)
        except Exception as e:
            logger.error("DRM status error: {0}".format(e))

    def _onMediaContent(self, media_content: dict) -> None:
        """Decode Dream MOT media objects (EPG XML / station logo)."""
        if not self.metaWriter or not isinstance(media_content, dict):
            return

        if "program_guide" in media_content:
            obj = media_content["program_guide"]
            epg = self._decodeEpgObject(obj)
            if epg is not None:
                message = {
                    "mode": "DRM",
                    "drm_media": "epg",
                    "tune_frequency": self.frequency,
                    "timestamp": obj.get("timestamp", 0),
                    "name": obj.get("name", ""),
                    "epg": epg,
                }
                self.media["epg"] = message
                self._writeMeta(message)

        if "slideshow" in media_content:
            obj = media_content["slideshow"]
            logo = self._decodeLogoObject(obj)
            if logo is not None:
                self.media["logo"] = logo
                self._writeMeta(logo)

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
