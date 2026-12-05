from owrx.source.soapy import SoapyConnectorSource, SoapyConnectorDeviceDescription
from owrx.form.input import Input, TextInput, CheckboxInput, NumberInput
from owrx.form.input.device import RemoteInput, BiasTeeInput, GainInput
from owrx.form.input.converter import OptionalConverter
from owrx.form.input.validator import Range, RangeValidator
from typing import List
from owrx.soapy import SoapySettings


# DL0PTB - SDRplay SoapyRemote Extension
SDRPLAY_SETTINGS = {
    "bias_tee": "biasT_ctrl",
    "rf_notch": "rfnotch_ctrl",
    "dab_notch": "dabnotch_ctrl",
    "iq_correction": "iqcorr_ctrl",
    "rfgain_sel": "rfgain_sel",
    "agc_setpoint": "agc_setpoint",
}


def _value(values, key):
    return values[key] if key in values else None


def _remote_driver(values):
    driver = _value(values, "remote_driver")
    if driver is not None:
        return driver
    identifier = _value(values, "device")
    if identifier:
        for component in SoapySettings.parse(identifier):
            if isinstance(component, dict) and "remote:driver" in component:
                return component["remote:driver"]
    return None


class SoapyRemoteSource(SoapyConnectorSource):
    def getEventNames(self):
        return list(dict.fromkeys(
            super().getEventNames() + ["remote", "remote_driver"]
            + list(SDRPLAY_SETTINGS)
        ))

    def getDriver(self):
        return "remote"

    def getSoapySettingsMappings(self):
        mappings = super().getSoapySettingsMappings()
        if hasattr(self, "props") and _remote_driver(self.props) == "sdrplay":
            mappings.update(SDRPLAY_SETTINGS)
        return mappings

    def onPropertyChange(self, changes):
        if _remote_driver(self.props) != "sdrplay":
            changes = {k: v for k, v in changes.items() if k not in SDRPLAY_SETTINGS}
        elif any(k in SDRPLAY_SETTINGS for k in changes):
            # Use the same non-None filtering as the startup path.
            changes = {k: v for k, v in changes.items() if k not in SDRPLAY_SETTINGS}
            changes["settings"] = ",".join(
                "{}={}".format(k, v) for k, v in self.buildSoapySettings(self.props).items()
            )
        super().onPropertyChange(changes)

    def buildSoapyDeviceParameters(self, parsed, values):
        params = super().buildSoapyDeviceParameters(parsed, values)
        params = [v for v in params if not isinstance(v, dict) or "remote" not in v]
        params += [{"remote": values["remote"]}]
        driver = _value(values, "remote_driver")
        if driver is not None:
            params = [v for v in params if not isinstance(v, dict) or "remote:driver" not in v]
            params += [{"remote:driver": driver}]
        return params


class SoapyRemoteDeviceDescription(SoapyConnectorDeviceDescription):

    def __init__(self):
        super().__init__()
        self.device_config = {}

    def setDeviceConfig(self, config):
        self.device_config = config

    def isSdrplay(self):
        return _remote_driver(self.device_config) == "sdrplay"

    def getName(self):
        return "Device connected to a SoapyRemote server"

    def getInputs(self) -> List[Input]:
        inputs = super().getInputs() + [
            RemoteInput(),

            TextInput(
                "remote_driver",
                "Remote driver",
                infotext="SoapySDR driver to be used on the remote SoapySDRServer",
                converter=OptionalConverter(),
            ),
        ]
        if not self.isSdrplay():
            return inputs

        # Match the native SDRplay gain label (modified SoapySDRPlay3).
        inputs = [i for i in inputs if i.id != "rf_gain"]
        return inputs + [
            GainInput("rf_gain", "IF gain reduction", has_agc=self.hasAgc()),
            NumberInput(
                "rfgain_sel",
                "RF gain reduction",
                infotext="LNA gain state. Valid values depend on model and frequency; RSP1B supports up to 9.",
                validator=RangeValidator(0, 27),
            ),

            NumberInput(
                "agc_setpoint",
                "AGC setpoint",
                append="dBFS",
                infotext="Hardware AGC target level. Default: -30 dBFS.",
                validator=RangeValidator(-60, 0),
            ),

            CheckboxInput(
                "iq_correction",
                "Enable IQ correction",
            ),

            BiasTeeInput(),

            CheckboxInput(
                "rf_notch",
                "Enable RF notch filter",
            ),

            CheckboxInput(
                "dab_notch",
                "Enable DAB notch filter",
            ),
        ]

    def getDeviceMandatoryKeys(self):
        return super().getDeviceMandatoryKeys() + ["remote"]

    def getDeviceOptionalKeys(self):
        keys = super().getDeviceOptionalKeys() + ["remote_driver"]
        return keys + list(SDRPLAY_SETTINGS) if self.isSdrplay() else keys

    def getProfileOptionalKeys(self):
        keys = super().getProfileOptionalKeys()
        return keys + list(SDRPLAY_SETTINGS) if self.isSdrplay() else keys

    def getSampleRateRanges(self) -> List[Range]:
        return [Range(500000, 20000000)]
